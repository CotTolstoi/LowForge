"""Run pytest in the workspace and return structured evidence."""
from __future__ import annotations

import importlib.util
import logging
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from uuid import uuid4
from xml.etree.ElementTree import ParseError

from .blob_store import BlobStore
from .pytest_digest import TestDigest, filter_pytest_log, parse_junit
from .repo_index import ImportGraph

SPEC_SMOKE_NORECURSEDIRS = (
    ".git .hg .svn .venv venv __pycache__ node_modules "
    ".tox .nox .mypy_cache .pytest_cache .ruff_cache .eggs"
)
LARGE_REPO_PY_THRESHOLD = 300
LARGE_TEST_FILE_THRESHOLD = 80
_PROBE_EXCLUDED_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "__pycache__",
    "node_modules", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".eggs",
}


def _django_target_to_label(workspace: Path, raw: str) -> str:
    """Convert a Django test file/node target or dotted module label into a runtests.py label."""
    target = str(raw or "").strip()
    if not target or target.startswith("-") or "\x00" in target:
        raise ValueError("Invalid Django test target")
    if target.endswith(".py") or "::" in target or "/" in target or "\\" in target:
        filename, _, node_tail = target.replace("\\", "/").partition("::")
        if not filename or filename.startswith("-") or ".." in filename.split("/"):
            raise ValueError("Invalid Django test path")
        resolved = (workspace / filename).resolve()
        if not resolved.is_relative_to(workspace):
            raise ValueError("Django test target escapes workspace")
        rel = resolved.relative_to(workspace).as_posix()
        parts = list(Path(rel).with_suffix("").parts)
        if parts and parts[0] == "tests":
            parts = parts[1:]
        if not parts:
            raise ValueError("Invalid Django test target path")
        label = ".".join(parts)
        if node_tail:
            suffix_parts = [seg for seg in node_tail.split("::") if seg]
            if any(not re.fullmatch(r"[A-Za-z_]\w*", seg) for seg in suffix_parts):
                raise ValueError("Invalid Django test node selector")
            label = ".".join([label, *suffix_parts])
        return label
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", target):
        raise ValueError("Invalid Django test label")
    return target


def _parse_unittest_output(
    output: str,
    status: int,
    revision: str,
    scope: str,
    elapsed: float,
    blob: str,
) -> TestDigest:
    """Parse unittest/Django runtests.py output into a TestDigest."""
    ran = 0
    if match := re.search(r"\bRan\s+(\d+)\s+tests?\b", output):
        ran = int(match.group(1))
    failures = 0
    errors = 0
    skipped = 0
    if match := re.search(r"\bFAILED\s*\(([^)]+)\)", output):
        detail = match.group(1)
        if m_fail := re.search(r"failures=(\d+)", detail):
            failures = int(m_fail.group(1))
        if m_err := re.search(r"errors=(\d+)", detail):
            errors = int(m_err.group(1))
        if m_skip := re.search(r"skipped=(\d+)", detail):
            skipped = int(m_skip.group(1))
    elif match := re.search(r"\bOK\s*\(([^)]+)\)", output):
        if m_skip := re.search(r"skipped=(\d+)", match.group(1)):
            skipped = int(m_skip.group(1))
    if status != 0 and failures == 0 and errors == 0:
        errors = 1
    passed = max(0, ran - failures - errors - skipped)
    return TestDigest(
        workspace_rev=revision,
        scope=scope,
        passed=passed,
        failed=failures,
        errors=errors,
        skipped=skipped,
        duration_sec=elapsed,
        full_log_blob_id=blob,
    )


class TestTools:
    __test__ = False

    def __init__(self, workspace: Path, run_dir: Path, blobs: BlobStore,
                 obs_archive_dir: Path | None = None):
        self.workspace = workspace.resolve()
        self.run_dir = run_dir
        self.blobs = blobs
        self.obs_archive_dir = obs_archive_dir
        self.revision = ""
        self.turn_id = ""
        self.last_collection_warning = ""
        self.last_collection_deferred = False
        self.detected_runner = "pytest"
        self.completed: list[TestDigest] = []
        self._jobs: dict[str, tuple[Future[TestDigest], Event]] = {}
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lf-pytest")

    def _command(self, args: list[str], timeout: int, *, pytest: bool = True,
                 cancelled: Event | None = None) -> tuple[int, str, float]:
        started = time.monotonic()
        temp = self.run_dir / "tmp"
        temp.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPYCACHEPREFIX": str(self.run_dir / "pycache"),
               "TMPDIR": str(temp), "TEMP": str(temp), "TMP": str(temp)}
        command = [sys.executable, *(["-m", "pytest"] if pytest else []), *args]
        process = subprocess.Popen(command,
                                   cwd=self.workspace, env=env, start_new_session=os.name == "posix",
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise InterruptedError("pytest cancelled")
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    output, _ = process.communicate(timeout=min(remaining, 0.1) if cancelled else remaining)
                    break
                except subprocess.TimeoutExpired:
                    if cancelled is None:
                        raise
            status = process.returncode
        except BaseException as error:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            output, _ = process.communicate()
            if not isinstance(error, (subprocess.TimeoutExpired, InterruptedError)):
                raise
            status = 130 if isinstance(error, InterruptedError) else 124
            output += b"\npytest cancelled\n" if status == 130 else b"\npytest timed out\n"
        return status, output.decode("utf-8", errors="replace"), time.monotonic() - started

    def smoke_imports(self, paths: list[str]) -> list[str]:
        modules = []
        for name in paths:
            path = self.workspace / name
            if path.suffix != ".py" or not path.is_file():
                continue
            parts = list(path.resolve().relative_to(self.workspace).with_suffix("").parts)
            if parts[0] == "src":
                parts.pop(0)
            if parts and parts[-1] == "__init__":
                parts.pop()
            if parts and all(part.isidentifier() for part in parts):
                module = ".".join(parts)
                if module not in modules:
                    modules.append(module)
        if not modules:
            return []
        driver = ("import importlib, pathlib, sys; "
                  "sys.path.append(str(pathlib.Path.cwd() / 'src')); "
                  "[importlib.import_module(name) for name in sys.argv[1:]]")
        status, output, _ = self._command(["-c", driver, *modules], 25, pytest=False)
        if status:
            blob = self.blobs.put(output, kind="smoke", turn_id=self.turn_id)
            raise RuntimeError(f"Smoke imports failed (exit {status}, log {blob})")
        return modules

    def probe_runner(self) -> dict[str, Any]:
        """Lightweight host-side check for test runner type and repo scale without running pytest."""
        django_runtests = (self.workspace / "tests" / "runtests.py").is_file()
        py_files = 0
        test_py_files = 0
        stack = [str(self.workspace)]
        while stack:
            cur_dir = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    entries = list(it)
            except OSError:
                continue
            for entry in entries:
                if entry.is_symlink():
                    continue
                name = entry.name
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if name.lower() in _PROBE_EXCLUDED_DIRS or name.startswith("."):
                        continue
                    stack.append(entry.path)
                elif name.endswith(".py"):
                    py_files += 1
                    low = name.lower()
                    if low.startswith("test_") or low.endswith("_test.py"):
                        test_py_files += 1
                    if py_files > LARGE_REPO_PY_THRESHOLD and test_py_files > LARGE_TEST_FILE_THRESHOLD:
                        break
            if py_files > LARGE_REPO_PY_THRESHOLD and test_py_files > LARGE_TEST_FILE_THRESHOLD:
                break
        pytest_ok = importlib.util.find_spec("pytest") is not None
        runner = "django_runtests" if django_runtests else ("pytest" if pytest_ok else "unittest")
        return {
            "runner": runner,
            "django_runtests": django_runtests,
            "is_large": py_files > LARGE_REPO_PY_THRESHOLD or test_py_files > LARGE_TEST_FILE_THRESHOLD,
            "py_files": py_files,
            "test_py_files": test_py_files,
            "has_tests": test_py_files > 0 or django_runtests,
        }

    def collect(self, targets: list[str] | None = None, *, force_full: bool = False) -> int:
        self.last_collection_warning = ""
        self.last_collection_deferred = False
        if targets:
            paths = []
            for target in targets:
                filename, _, _ = target.partition("::")
                resolved = (self.workspace / filename).resolve()
                if not filename or filename.startswith("-") or not resolved.is_relative_to(self.workspace):
                    raise ValueError("pytest target must be a workspace path or node ID")
                paths.append(target)
            base_args = ["--collect-only", "-q", "-p", "no:cacheprovider", "-W", "default", "--", *paths]
            status, output, _ = self._command(base_args, 20)
            if status in (3, 4) or (status == 2 and "Warning" in output):
                fallback_args = ["--collect-only", "-q", "-p", "no:cacheprovider", "-W", "default",
                                 "-o", "filterwarnings=default", "--", *paths]
                status, output, _ = self._command(fallback_args, 20)
            if status == 5:
                return 0
            if status == 0:
                match = re.search(r"\b(\d+)\s+tests? collected\b", output)
                if match:
                    return int(match[1])
            ref = self.blobs.put(output, kind="pytest", turn_id=self.turn_id, meta={"collect_exit_code": status})
            self.last_collection_warning = f"pytest collection degraded (exit {status}, log {ref})"
            logging.getLogger(__name__).warning(self.last_collection_warning)
            return 0
        if not force_full:
            probe = self.probe_runner()
            self.detected_runner = probe["runner"]
            if probe["django_runtests"]:
                self.last_collection_deferred = True
                self.last_collection_warning = "deferred: Django test runner detected (tests/runtests.py); skipped full pytest collection"
                return 0
            if probe["is_large"]:
                self.last_collection_deferred = True
                self.last_collection_warning = f"deferred: large repo ({probe['py_files']}+ .py files); run targeted tests via lf.test.run(targets=[...])"
                return 0
        base_args = ["--collect-only", "-q", "-p", "no:cacheprovider", "-W", "default"]
        status, output, _ = self._command(base_args, 30)
        if status in (3, 4) or (status == 2 and "Warning" in output):
            fallback_args = ["--collect-only", "-q", "-p", "no:cacheprovider", "-W", "default",
                             "-o", "filterwarnings=default"]
            status, output, _ = self._command(fallback_args, 30)
        if status == 5:
            return 0
        if status == 0:
            match = re.search(r"\b(\d+)\s+tests? collected\b", output)
            if match:
                return int(match[1])
        ref = self.blobs.put(output, kind="pytest", turn_id=self.turn_id, meta={"collect_exit_code": status})
        self.last_collection_warning = f"pytest collection degraded (exit {status}, log {ref})"
        logging.getLogger(__name__).warning(self.last_collection_warning)
        return 0

    def _run(self, targets: list[str] | None, k: str | None, maxfail: int, timeout: int,
             revision: str, turn: str, cancelled: Event | None = None,
             *, scope: str = "all", modified: list[str] | None = None) -> TestDigest:
        if not 1 <= maxfail <= 50 or not 1 <= timeout <= 120:
            raise ValueError("Invalid pytest maxfail or timeout")
        if scope not in ("all", "affected", "selected"):
            raise ValueError(f"Unsupported pytest scope: {scope!r}")

        if (self.workspace / "tests" / "runtests.py").is_file() and scope != "affected":
            if not targets:
                return TestDigest(
                    revision,
                    "selected",
                    0,
                    0,
                    1,
                    0,
                    0.0,
                    filtered_log=(
                        "Django repo detected (tests/runtests.py): pass targeted test file(s) or "
                        "label(s) via lf.test.run(targets=['tests/.../test_x.py'])."
                    ),
                )
            labels = [_django_target_to_label(self.workspace, t) for t in targets]
            status, log, elapsed = self._command(
                ["tests/runtests.py", "--parallel=1", "--verbosity=2", *labels],
                timeout,
                pytest=False,
                cancelled=cancelled,
            )
            blob = self.blobs.put(log, kind="pytest", turn_id=turn, meta={"exit_code": status, "runner": "django_runtests"})
            digest = _parse_unittest_output(log, status, revision, "selected", elapsed, blob)
            digest.filtered_log = filter_pytest_log(
                log,
                obs_archive_dir=self.obs_archive_dir,
                turn_id=turn,
            )
            return digest

        paths = []
        for target in targets or []:
            filename, _, _ = target.partition("::")
            resolved = (self.workspace / filename).resolve()
            if not filename or filename.startswith("-") or not resolved.is_relative_to(self.workspace):
                raise ValueError("pytest target must be a workspace path or node ID")
            paths.append(target)

        if scope == "affected":
            dep_tests = ImportGraph(self.workspace).dependent_tests(list(modified or [])) if modified else []
            run_targets = list(dict.fromkeys([*paths, *dep_tests]))
            if not run_targets:
                return TestDigest(revision, "affected", 0, 0, 0, 0, 0.0)
            xml = self.run_dir / (f"junit-{uuid4().hex}.xml" if cancelled else "junit.xml")
            xml.unlink(missing_ok=True)
            cache_dir = self.run_dir / "pytest_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            # --lf requires cacheprovider enabled; cache_dir points to writable run_dir so RO /workspace stays untouched.
            args = ["--lf", "-x", "--tb=short", "-q", f"--maxfail={maxfail}",
                    "-o", f"cache_dir={cache_dir}", f"--junitxml={xml}"]
            if k:
                args.extend(("-k", k))
            if ".lowforge/spec_smoke_test.py" in run_targets:
                args.extend(["-o", f"norecursedirs={SPEC_SMOKE_NORECURSEDIRS}"])
            effective_scope = "affected"
        else:
            xml = self.run_dir / (f"junit-{uuid4().hex}.xml" if cancelled else "junit.xml")
            xml.unlink(missing_ok=True)
            args = ["-q", "--tb=short", "-p", "no:cacheprovider", f"--maxfail={maxfail}",
                    f"--junitxml={xml}"]
            if k:
                args.extend(("-k", k))
            run_targets = list(paths)
            has_spec_smoke = (self.workspace / ".lowforge" / "spec_smoke_test.py").is_file()
            if not paths and has_spec_smoke:
                args.extend(["-o", f"norecursedirs={SPEC_SMOKE_NORECURSEDIRS}"])
                run_targets = ["."]
            elif ".lowforge/spec_smoke_test.py" in run_targets:
                args.extend(["-o", f"norecursedirs={SPEC_SMOKE_NORECURSEDIRS}"])
            effective_scope = "selected" if paths or k else "all"

        status, log, elapsed = self._command([*args, "--", *run_targets], timeout, cancelled=cancelled)
        if status in (3, 4) or (status == 2 and (not xml.exists() or "Warning" in log)):
            xml.unlink(missing_ok=True)
            status, log, retry_elapsed = self._command(
                ["-W", "default", "-o", "filterwarnings=default", *args, "--", *run_targets],
                timeout,
                cancelled=cancelled,
            )
            elapsed += retry_elapsed
        blob = self.blobs.put(log, kind="pytest", turn_id=turn, meta={"exit_code": status})
        try:
            digest = parse_junit(xml, revision, effective_scope, elapsed, blob, self.workspace)
        except (OSError, ParseError):
            digest = TestDigest(revision, effective_scope, 0, 0, 1, 0, elapsed, full_log_blob_id=blob)
        finally:
            xml.unlink(missing_ok=True)
        if status not in (0, 1, 5) or (status == 1 and not (digest.failed or digest.errors)):
            digest.errors = max(1, digest.errors)
        digest.filtered_log = filter_pytest_log(
            log,
            obs_archive_dir=self.obs_archive_dir,
            turn_id=turn,
        )
        return digest

    def run(self, targets: list[str] | None = None, k: str | None = None,
            maxfail: int = 5, timeout: int = 45,
            *, scope: str = "all", modified: list[str] | None = None) -> TestDigest:
        result = self._run(targets, k, maxfail, timeout, self.revision, self.turn_id,
                           scope=scope, modified=modified)
        self.completed.append(result)
        return result

    def start(self, targets: list[str] | None = None, k: str | None = None) -> str:
        job = uuid4().hex
        cancelled = Event()
        with self._lock:
            if len(self._jobs) >= 16:
                raise ValueError("Too many uncollected pytest jobs")
            future = self._executor.submit(self._run, targets, k, 5, 45, self.revision, self.turn_id, cancelled)
            self._jobs[job] = (future, cancelled)
        return job

    def has_job(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._jobs

    def poll(self, job_id: str, wait: int = 0, cancel: bool = False) -> TestDigest | None:
        with self._lock:
            future, cancelled = self._jobs[job_id]
        if cancel:
            cancelled.set()
        try:
            result = future.result(timeout=wait)
        except TimeoutError:
            return None
        with self._lock:
            self._jobs.pop(job_id, None)
        return result
