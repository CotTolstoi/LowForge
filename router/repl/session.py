"""Connect the host harness to one isolated REPL execution session."""
from __future__ import annotations

import ast
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import difflib
import hashlib
import re
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .blob_store import BlobStore
from .compaction import (
    DEFAULT_K,
    DEFAULT_KEEP_RECENT,
    DEFAULT_T_HIGH,
    DEFAULT_TIER2_THRESHOLD,
    apply_tier2_handoff,
    build_tier2_handoff_request,
    compact_tier1,
    should_compact_tier1,
    should_compact_tier2,
)
from .container import LazyReplProxy, ReplContainer
from .fast_gate import check_syntax
from .hooks import PATCH_GATE_TIME_FRACTION, CompletionLoop, Progress
from .host_checks import pyrefly_check, ruff_check
from .host_rpc import HostRpcServer
from .ingress import admit
from .pytest_digest import MISSING_FIXTURE, FailureGroup, TestDigest, filter_pytest_log
from .repo_index import RepoGraph, build_repo_ast_index
from .skills import SAFE_STEM, Skills
from .source_text import is_named_environment, read_source, split_lines
from .test_tools import TestTools
from .tool_registry import ToolHistory, render_result
from ..redaction import redact
from ..schemas import PROFILES, ExecutionProfile, ModelCapabilityProfile, flag_enabled, flag_tokens
from ..verification import fingerprint
from ..workspace import MAX_FILE, SPEC_SMOKE_PATH, files as workspace_files
from .verification_state import RequirementsMatrix, VerificationState, LowCoverageGuard, validate_spec_smoke_file


_NON_BEHAVIORAL_CALL_ROOTS = {
    "print", "len", "repr", "str", "int", "float", "bool", "list", "tuple", "dict", "set",
    "sorted", "enumerate", "range", "zip", "sum", "min", "max", "any", "all", "isinstance",
    "open", "Path", "PurePath", "Decimal", "date", "datetime", "time", "UUID", "Exception",
    "pytest", "unittest", "subprocess", "os", "sys", "pathlib", "glob", "json", "ast",
    "hasattr", "getattr", "callable", "type", "vars", "dir",
}
_NON_BEHAVIORAL_CALLS = {
    "read", "readline", "readlines", "read_text", "read_bytes", "open", "exists", "is_file",
    "is_dir", "stat", "glob", "rglob", "iterdir", "listdir", "walk",
}
_SNAPSHOT_EXCLUDED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache",
                           ".mypy_cache", ".ruff_cache", ".tox", "node_modules"}
_WSL_MNT_RE = re.compile(r"^/mnt/[a-zA-Z](/|$)")


def _is_empty_zero_test_overwrite(current: TestDigest | None, candidate: TestDigest) -> bool:
    return (
        current is not None
        and current.workspace_rev == candidate.workspace_rev
        and current.passed > 0
        and current.failed == 0
        and current.errors == 0
        and candidate.passed == 0
        and candidate.failed == 0
        and candidate.errors == 0
    )


def _test_run_seconds(code: str) -> int:
    """Seconds that the lf.test.run() calls in this code may take, plus time for the log; the sandbox allows 120."""
    limits = [int(value) for value in re.findall(r"\btimeout\s*=\s*(\d{1,3})\b", code)]
    return min(120, max(60, max(limits, default=0) + 15))


def _extract_test_run_selector(code: str) -> tuple[list[str], str]:
    """Extract literal targets and k expression from lf.test.run(...) / lf.test.start(...) calls."""
    targets: list[str] = []
    k_expr = ""
    if not code or "test" not in code:
        return targets, k_expr
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return targets, k_expr
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in ("run", "start"):
            continue
        raw_targets = None
        raw_k = None
        if node.args:
            raw_targets = node.args[0]
        if len(node.args) >= 2:
            raw_k = node.args[1]
        for kw in node.keywords:
            if kw.arg == "targets":
                raw_targets = kw.value
            elif kw.arg == "k":
                raw_k = kw.value
        if raw_targets is not None:
            try:
                val = ast.literal_eval(raw_targets)
                if isinstance(val, (list, tuple, set)):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            targets.append(item.strip())
                elif isinstance(val, str) and val.strip():
                    targets.append(val.strip())
            except (ValueError, TypeError):
                pass
        if raw_k is not None:
            try:
                val = ast.literal_eval(raw_k)
                if isinstance(val, str):
                    k_expr = val.strip()
            except (ValueError, TypeError):
                pass
    return targets, k_expr


def is_wsl(proc_version: Path = Path("/proc/version")) -> bool:
    """Return True when running inside Windows Subsystem for Linux."""
    if os.name != "posix":
        return False
    try:
        return "microsoft" in proc_version.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False


def is_wsl_mnt_path(path: Path | str) -> bool:
    """Return True when path is under a WSL2 9P Windows drive mount (/mnt/<drive>/...)."""
    return bool(_WSL_MNT_RE.match(str(path)))


def ext4_runs_root() -> Path:
    return Path.home() / ".cache" / "lowforge" / "runs"


def resolve_ext4_run_dir(
    project_root: Path,
    store_run_dir: Path,
    run_id: str,
    *,
    cache_root: Path | None = None,
    proc_version: Path = Path("/proc/version"),
) -> tuple[Path, bool]:
    """Stage run working copies onto native WSL2 ext4 when root or store sits on /mnt/<drive>."""
    if is_wsl(proc_version) and (is_wsl_mnt_path(project_root) or is_wsl_mnt_path(store_run_dir)):
        base = cache_root if cache_root is not None else ext4_runs_root()
        return (base / run_id, True)
    return (store_run_dir, False)


def ensure_container_readable(work_dir: Path) -> None:
    """Ensure staged directories (0755) and files (0644/0755) are readable by non-root UID 1000."""
    if os.name != "posix":
        return
    root = Path(work_dir)
    if not root.is_dir():
        return
    os.chmod(root, 0o755)
    for base, dirs, names in os.walk(root, followlinks=False):
        base_path = Path(base)
        for d in dirs:
            dp = base_path / d
            if not dp.is_symlink():
                if (dp.stat().st_mode & 0o777) != 0o755:
                    os.chmod(dp, 0o755)
        for name in names:
            fp = base_path / name
            if not fp.is_symlink() and fp.is_file():
                mode = fp.stat().st_mode
                target_mode = 0o755 if (mode & 0o111) else 0o644
                if (mode & 0o777) != target_mode:
                    os.chmod(fp, target_mode)


def _is_test_source(name: str) -> bool:
    path = Path(name)
    parts = {part.lower() for part in path.parts}
    lowered = path.name.lower()
    return bool(parts & {"test", "tests", "testing", "__tests__"}
                or lowered.startswith("test_") or lowered.endswith("_test.py"))


def _snapshot_python_sources(root: Path) -> dict[str, str]:
    snapshot = {}
    root = Path(root).resolve()
    for base, dirs, names in os.walk(root, followlinks=False):
        base_path = Path(base)
        dirs[:] = sorted(
            d for d in dirs
            if not (base_path / d).is_symlink()
            and d.lower() not in _SNAPSHOT_EXCLUDED_DIRS
            and not is_named_environment(base_path / d)
            and not d.startswith(".")
        )
        for name in sorted(names):
            if not name.endswith(".py") or name.startswith("."):
                continue
            path = base_path / name
            if path.is_symlink() or not path.is_file():
                continue
            try:
                if path.stat().st_size > MAX_FILE:
                    continue
                snapshot[path.relative_to(root).as_posix()] = read_source(path)
            except (OSError, UnicodeError):
                continue
    return dict(sorted(snapshot.items()))


def _python_diff_metrics(before: dict[str, str], after: dict[str, str]) -> tuple[list[str], int, int]:
    """Cumulative phase diff counts, with universal-newline normalization."""
    production_files = []
    production_lines = 0
    added_tests = 0
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name, ""), after.get(name, "")
        if old == new:
            continue
        if _is_test_source(name):
            try:
                old_tree = ast.parse(old) if old else ast.parse("")
                new_tree = ast.parse(new) if new else ast.parse("")
                old_tests = {node.name for node in ast.walk(old_tree)
                             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                             and node.name.startswith("test_")}
                new_tests = {node.name for node in ast.walk(new_tree)
                             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                             and node.name.startswith("test_")}
                added_tests += len(new_tests - old_tests)
            except (SyntaxError, ValueError, RecursionError):
                pass
            continue
        production_files.append(name)
        delta = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="")
        production_lines += sum(line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
                                for line in delta)
    return production_files, production_lines, added_tests


def _call_name(node: ast.AST) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


_BUILTIN_METHODS = {*dir(str), *dir(list), *dir(dict)}


def _behavioral_contract_check(code: str) -> bool:
    """Require assertions over a project call; pytest and inspection alone do not qualify."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    def is_project_call(node: ast.Call) -> bool:
        name = _call_name(node.func)
        root = name.split(".", 1)[0]
        tail = name.rsplit(".", 1)[-1]
        return (root not in _NON_BEHAVIORAL_CALL_ROOTS
                and tail not in _NON_BEHAVIORAL_CALLS
                and not name.startswith("lf."))

    def expects_exception(node: ast.Try) -> bool:
        """`try: call() / except SpecificError: ... / else: raise` proves that the call raises that error."""
        names = [[_call_name(item) for item in (handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type])]
                 for handler in node.handlers if handler.type is not None]
        broad = {"", "Exception", "BaseException", "AssertionError"}
        return (len(names) == len(node.handlers) > 0 and not broad & {name for group in names for name in group}
                and any(isinstance(item, ast.Raise) for item in (*node.orelse, node.body[-1]))
                and any(isinstance(call, ast.Call) and is_project_call(call)
                        for item in node.body if not isinstance(item, ast.Raise) for call in ast.walk(item)))

    if any(isinstance(node, ast.Try) and expects_exception(node) for node in tree.body):
        return True
    assertions = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    if not assertions:
        return False
    if any(is_project_call(call) for assertion in assertions
           for call in ast.walk(assertion.test) if isinstance(call, ast.Call)):
        return True

    direct = {child.id for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign))
              and isinstance(node.value, ast.Call) and is_project_call(node.value)
              for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
              for child in ast.walk(target) if isinstance(child, ast.Name)}
    # Follow assignments, so `r = api.call(...); v = float(r.x[0]); assert v == 1` also counts.
    derived: set[str] = set()
    assignments = [(node.targets if isinstance(node, ast.Assign) else [node.target], node.value)
                   for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None]
    grew = True
    while grew:
        grew = False
        for targets, value in assignments:
            names = {child.id for target in targets for child in ast.walk(target) if isinstance(child, ast.Name)}
            if names <= derived:
                continue
            # Text methods do not start a chain: slicing the source of a file is inspection, not behaviour.
            if any((isinstance(child, ast.Call) and is_project_call(child)
                    and _call_name(child.func).rsplit(".", 1)[-1] not in _BUILTIN_METHODS)
                   or (isinstance(child, ast.Name) and child.id in derived) for child in ast.walk(value)):
                derived |= names
                grew = True
    return any(isinstance(node, ast.Name) and node.id in derived | direct
               for assertion in assertions for node in ast.walk(assertion.test))


@dataclass
class ServedEntry:
    sha256: str
    workspace_rev: str
    loaded_turn: int
    line_ranges: list[tuple[int, int]] = field(default_factory=list)
    compact_epoch: int = 0
    text: str = ""
    total_lines: int = 0


class ServedFileRegistry:
    """Track file versions and line ranges currently present in active ToolHistory."""

    def __init__(self) -> None:
        self._entries: dict[str, ServedEntry] = {}

    def lookup(self, path: str) -> ServedEntry | None:
        return self._entries.get(path)

    def register(
        self,
        path: str,
        sha256: str,
        workspace_rev: str,
        turn: int,
        line_ranges: list[tuple[int, int]],
        epoch: int,
        text: str,
    ) -> None:
        total_lines = len(split_lines(text))
        existing = self._entries.get(path)
        merged_ranges = list(line_ranges)
        if existing and existing.sha256 == sha256 and existing.compact_epoch == epoch:
            merged_ranges = self._merge_ranges([*existing.line_ranges, *line_ranges])
        else:
            merged_ranges = self._merge_ranges(line_ranges)
        self._entries[path] = ServedEntry(
            sha256=sha256,
            workspace_rev=workspace_rev,
            loaded_turn=turn,
            line_ranges=merged_ranges,
            compact_epoch=epoch,
            text=text,
            total_lines=total_lines,
        )

    def register_window(
        self,
        path: str,
        sha256: str,
        workspace_rev: str,
        turn: int,
        line_ranges: list[tuple[int, int]],
        epoch: int,
        text: str,
    ) -> None:
        # Window registration replaces prior ranges when sha changed so partial diffs
        # or error windows never falsely claim the full file is in context.
        total_lines = len(split_lines(text))
        self._entries[path] = ServedEntry(
            sha256=sha256,
            workspace_rev=workspace_rev,
            loaded_turn=turn,
            line_ranges=self._merge_ranges(line_ranges),
            compact_epoch=epoch,
            text=text,
            total_lines=total_lines,
        )

    def covers(self, path: str, start: int, end: int) -> bool:
        entry = self._entries.get(path)
        if entry is None:
            return False
        if end < start:
            return True
        for lo, hi in entry.line_ranges:
            if lo <= start and end <= hi:
                return True
        return False

    def covers_full(self, path: str) -> bool:
        entry = self._entries.get(path)
        if entry is None:
            return False
        if entry.total_lines == 0:
            return bool(entry.line_ranges)
        return self.covers(path, 1, entry.total_lines)

    def invalidate(self, path: str) -> None:
        self._entries.pop(path, None)

    @staticmethod
    def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
        clean = sorted((int(a), int(b)) for a, b in ranges if a <= b)
        if not clean:
            return []
        merged: list[tuple[int, int]] = [clean[0]]
        for lo, hi in clean[1:]:
            prev_lo, prev_hi = merged[-1]
            if lo <= prev_hi + 1:
                merged[-1] = (prev_lo, max(prev_hi, hi))
            else:
                merged.append((lo, hi))
        return merged


def repl_revision(workspace_work: Path, *, workspace: Any = None) -> str:
    """Workspace revision hash including .lowforge/spec_smoke_test.py while keeping it out of publish()."""
    snap_fn = getattr(workspace, "snapshot", None) if workspace is not None else None
    snapshot = dict(snap_fn() if callable(snap_fn) else workspace_files(workspace_work))
    smoke = workspace_work / SPEC_SMOKE_PATH
    if smoke.is_file() and not smoke.is_symlink():
        try:
            snapshot[SPEC_SMOKE_PATH] = hashlib.sha256(smoke.read_bytes()).hexdigest()
        except OSError:
            pass
    return fingerprint(snapshot)


NOT_INSTALLED = {MISSING_FIXTURE, "FileNotFoundError", "PermissionError", "ConnectionError", "ConnectionRefusedError", "socket.gaierror"}
ABOUT_TESTS = re.compile(r"(?i)\b(?:fail|broken|red)\w*\s+(?:\w+\s+){0,2}tests?\b|\btests?\s+(?:\w+\s+){0,2}(?:fail|broken|pass|red\b|green)|\b(?:fix|repair)\w*\s+(?:\w+\s+){0,3}tests?\b")
_ENV_SUITE_ERROR_RE = re.compile(
    r"ConnectionError|NameResolutionError|Temporary failure in name resolution|"
    r"Network is unreachable|httpbin|pytest timed out|Read-only file system|"
    r"Errno 101|Errno -3",
    re.I,
)


def _is_env_suite_failure(digest: TestDigest, collected: int | None = None) -> bool:
    # A test module that was collected at phase entry and no longer is was broken by the change, not by the sandbox.
    if collected and any("::" not in group.sample_nodeid for group in digest.failure_groups):
        return False
    if digest.errors > 0 or digest.duration_sec >= 40.0:
        return True
    if digest.filtered_log and _ENV_SUITE_ERROR_RE.search(digest.filtered_log):
        return True
    for group in digest.failure_groups:
        if _ENV_SUITE_ERROR_RE.search(group.exception_type) or _ENV_SUITE_ERROR_RE.search(group.traceback):
            return True
    return False


class Session:
    _starter: ThreadPoolExecutor | None = None
    _starting: Future[tuple[int, str] | None] | None = None  # until sandbox_ready() has taken its result
    _closing = False

    def __init__(self, workspace: Path, run_dir: Path, image: str, skills: Path | None,
                 mcp_servers: list[dict[str, Any]], lsp_servers: dict[str, Any],
                 max_turns: int, exploration_limit: int = 5,
                 active_skills: list[str] | None = None,
                 profile: ExecutionProfile | None = None,
                 preload_paths: list[str] | None = None,
                 capability_profile: ModelCapabilityProfile | None = None,
                 allow_scoped_verification: bool = False,
                 goal: str = "",
                 run_window: tuple[float, float] | None = None,
                 patch_gate: bool = True,
                 reviewing: bool = False):
        if os.name != "posix":
            raise RuntimeError("LowForge REPL requires a Linux host process and a shared Unix socket filesystem")
        if not 1 <= exploration_limit <= 200:
            raise ValueError("Invalid REPL exploration threshold")
        run_dir.mkdir(parents=True, exist_ok=True)
        self._skills_dir = tempfile.TemporaryDirectory(dir=run_dir, prefix="skills-")
        staged_skills = Path(self._skills_dir.name)
        staged_skills.chmod(0o755)
        if skills is not None:
            catalog = skills.resolve(strict=True)
            if not catalog.is_dir():
                raise ValueError("Skills catalog must be a directory")
            for path in sorted(catalog.glob("*.md")):
                if SAFE_STEM.fullmatch(path.stem) and path.is_file() and not path.is_symlink():
                    shutil.copyfile(path, staged_skills / path.name)
            ensure_container_readable(staged_skills)
        self.available_skills = Skills(staged_skills).list()
        active_names = list(active_skills or [])
        known_names = {item["name"] for item in self.available_skills}
        unknown_names = sorted(set(active_names) - known_names)
        if unknown_names:
            raise ValueError("Configured active skill is not available: " + ", ".join(unknown_names))
        active_set = set(active_names)
        self.active_skills = [item for item in self.available_skills if item["name"] in active_set]
        self.profile = profile or ExecutionProfile(mode="standard", reason="default")
        self.capability_profile = capability_profile or PROFILES["fast_low_reasoning"]
        self.allow_scoped_verification = bool(allow_scoped_verification)
        self.lite_preload_paths: list[str] = list(preload_paths or [])
        self.lite_extra_reads: set[str] = set()
        self.lite_edited_lines: int = 0
        self.repo_graph = RepoGraph(workspace)
        outline = self.repo_graph.render_outline(target_tokens=4000, query_text=goal or None)
        self.repository_ast_index = outline if (outline or self.repo_graph.lazy) else build_repo_ast_index(workspace)
        proxy_cls = LazyReplProxy if self.profile.mode == "lite" else ReplContainer
        self.container = proxy_cls(workspace, staged_skills, run_dir, image)
        self.blobs = BlobStore(self.container.artifacts / "blobs.db")
        if os.getuid() == 0:
            os.chown(self.blobs.path, *self.container.sandbox_ids)
            self.blobs.path.chmod(0o600)
        self.rpc = HostRpcServer(self.container.sockets / "host_rpc.sock", workspace,
                                 mcp_servers, lsp_servers, self.blobs)
        self._rpc_started = False
        self.workspace = workspace
        self.max_turns = max_turns
        self.exploration_limit = exploration_limit
        self.history = ToolHistory()
        self.history.capability_profile = self.capability_profile.name
        self.run_window = run_window
        self.goal = str(goal or "")
        self.older_failures: tuple[str, list[str]] = ("", [])  # failed tests that did not count, and their revision
        self.project_changes: Any = None  # the Workspace that knows the original project, set by the engine
        self._results_before: dict[str, Any] = {}  # test file -> its results on the original project
        self.patch_gate = bool(patch_gate)
        self.reviewing = bool(reviewing)  # the change exists already, so research without an edit is the work itself
        self.progress = Progress(max_turns, exploration_limit, patch_gate_enabled=False)
        self.verification = VerificationState()
        self.low_coverage = LowCoverageGuard()
        self.behavioral_smoke_revision: str | None = None
        self.smoke_failed_before_rev: str | None = None
        self.failed_check: tuple[str, str] | None = None  # (revision, message) of the latest failed own check
        self._failed_check_reminders: set[str] = set()
        self.workspace_seq: int = 0
        self.edit_failure_counts: dict[str, int] = {}
        self.current_epoch: int = 0
        self.line_style: str = "hash" if self.capability_profile.line_hashes else "plain"
        self.served = ServedFileRegistry()
        self._served_lock = threading.Lock()
        self.obs_archive_dir = self.container.artifacts / "obs_archive"
        self.audit_rounds: int = 0
        self.phase_start_python = _snapshot_python_sources(self.workspace)
        self._phase_start_python_fresh = True
        self.completion_loop = CompletionLoop()
        self.phase: int | None = None
        self.pending: tuple[Any, ...] | None = None
        self.patch_notice = ""
        self.batch_reads = ""
        self.collection_notice = ""
        self._phase_offload_count = 0
        self._verified_hook_revisions: set[str] = set()
        self._last_changed_files: list[str] = []

    def start(self) -> None:
        """Start the sandbox beside the first requests to the model; sandbox_ready() waits for it."""
        if self.profile.mode == "lite":
            return
        client = self.container.client
        stopped = client.check_stop

        def check_stop() -> None:
            if self._closing:
                raise RuntimeError("The run ended before its sandbox was ready")
            if stopped is not None:
                stopped()

        client.check_stop = check_stop
        self._starter = ThreadPoolExecutor(1, thread_name_prefix="lf-sandbox-start")
        self._starting = self._starter.submit(self._start_runtime)

    def sandbox_ready(self, wait: bool = True) -> None:
        """Take over what start() began, and raise here what it raised.

        To be called before the sandbox is used and before the first edit, because the tests are still being counted.
        """
        starting = self._starting
        if starting is None or not (wait or starting.done()):
            return
        self._starting = None
        found = starting.result()
        if found is not None:
            self._note_tests(*found)

    def _start_runtime(self) -> None:
        if self._closing:
            raise RuntimeError("The run ended before its sandbox was ready")
        if not self._rpc_started:
            self.rpc.start()
            if os.getuid() == 0:
                os.chown(self.rpc.path, *self.container.sandbox_ids)
            self._rpc_started = True
        self.container.project_root = getattr(getattr(self, "project_changes", None), "root", None)
        if hasattr(self.container, "ensure_started"):
            self.container.ensure_started()
        else:
            self.container.start()

    def close(self) -> None:
        self._closing = True
        if self._starter is not None:
            self._starter.shutdown(cancel_futures=True)  # a container that is still being created would outlive the run
        try:
            self.container.close()
        finally:
            try:
                if self._rpc_started:
                    self.rpc.close()
                    self._rpc_started = False
            finally:
                self.container.release_sockets()
                self._skills_dir.cleanup()

    def inline_preload(self, paths: list[str], revision: str) -> dict[str, str]:
        """Load target micro-task files after task_prompt and register them in ServedFileRegistry."""
        from .source_reader import read_files

        loaded: dict[str, str] = {}
        for rel in paths:
            try:
                loaded[rel] = read_files(
                    self.workspace,
                    [rel],
                    registry=self.served,
                    force=True,
                    turn=1,
                    epoch=self.current_epoch,
                    workspace_rev=revision,
                    line_style=getattr(self, "line_style", "plain"),
                )
            except ValueError:
                continue
        return loaded

    def escalate(self, reason: str, revision: str, remaining_calls: int | None = None) -> None:
        """Seamlessly transition LITE -> STANDARD without mutating ToolHistory or tool surface."""
        if self.profile.mode == "standard":
            return
        self._start_runtime()
        self.verification.collected, note = self._collect_tests(revision)
        if note:
            self.collection_notice = (
                "Pytest collection degraded during escalation; "
                "run targeted tests with lf.test.run(targets=[...])."
            )
        self.profile = ExecutionProfile(
            mode="standard",
            reason=reason,
            escalated_turn=self.progress.turns_used,
        )

    def run_lite_host_pytest(self, revision: str, targets: list[str] | None = None) -> tuple[TestDigest, str]:
        """Run lightweight targeted or full pytest in the trusted host environment."""
        obs_dir = getattr(self, "obs_archive_dir", None)
        tools = TestTools(self.workspace, self.container.artifacts, self.blobs, obs_archive_dir=obs_dir)
        tools.revision = revision
        tools.turn_id = f"lite-{self.progress.turns_used}"
        digest = tools.run(targets=targets, maxfail=5, timeout=30)
        if digest.scope == "all":
            self.verification.digest = digest
        raw_log = ""
        if digest.full_log_blob_id:
            try:
                rows = self.blobs.grep(digest.full_log_blob_id, r"ImportError|ModuleNotFoundError|FAILED|ERROR", ctx=1, max_hits=10)
                raw_log = "\n".join(str(r.get("line_text") or r.get("text") or "") for r in rows)
            except Exception:
                raw_log = ""
        return digest, (digest.filtered_log or raw_log)

    def _collect_tests(self, revision: str) -> tuple[int, str]:
        """Number of tests in the workspace, and why that number cannot be trusted (empty if it can)."""
        response = self.container.request("exec", code="print(lf.test.collect(), lf.test.last_collection_warning)",
                                          workspace_rev=revision, timeout_sec=70)
        count, _, note = str(response.get("stdout", "")).strip().partition(" ")
        if response.get("status") == "ok" and count.isdecimal():
            return int(count), note.strip()
        return 0, f"collection degraded ({response.get('error') or response.get('status')})"

    def _note_tests(self, count: int, note: str) -> None:
        """Record how many tests the phase starts with, and tell the model."""
        phase = (self.phase or 0) + 1
        uncounted = "(exit 124," in note  # too slow to list, which does not mean that there are none
        self.verification.collected = count
        self.verification.allow_scoped = self.verification.allow_scoped or uncounted or count >= 100
        if uncounted:
            self.collection_notice = (
                f"Phase {phase}: listing all tests took too long, so their number is unknown; "
                "run targeted tests via print(lf.test.run(targets=['path/to/test_file.py'])) after editing."
            )
        elif note:
            self.collection_notice = (
                f"Phase {phase}: pytest collected {count} tests ({note}; "
                "use lf.test.run(targets=[...]) for targeted verification)."
            )
        else:
            self.collection_notice = f"Phase {phase}: pytest collected {count} tests."

    def enter_phase(self, phase: int, revision: str, remaining_calls: int | None = None) -> None:
        if phase == self.phase:
            return
        count: int | None = None
        degraded_note = ""
        deferred = False
        detected_runner = "pytest"
        is_django = (self.workspace / "tests" / "runtests.py").is_file()
        is_large_py = bool(getattr(getattr(self, "repo_graph", None), "lazy", False))
        if is_django:
            count = 0
            deferred = True
            detected_runner = "django_runtests"
        elif is_large_py:
            count = 0
            deferred = True
        elif self.profile.mode == "lite":
            tools = TestTools(self.workspace, self.container.artifacts, self.blobs)
            count = tools.collect()
            degraded_note = tools.last_collection_warning
            deferred = tools.last_collection_deferred
            detected_runner = tools.detected_runner
        elif self._starter is not None and self._starting is not None:
            started = self._starting
            self._starting = self._starter.submit(lambda: started.result() or self._collect_tests(revision))
        else:
            count, degraded_note = self._collect_tests(revision)
        if self.phase is None and getattr(self, "_phase_start_python_fresh", False):
            self._phase_start_python_fresh = False
        else:
            self.phase_start_python = _snapshot_python_sources(self.workspace)
        # Later phases may need no edits at all, so only the first one can close research.
        gate_enabled = self.phase is None and getattr(self, "patch_gate", True)
        window = getattr(self, "run_window", None) if gate_enabled else None
        self.phase = phase
        self._reset_behavioral_smoke()
        self._phase_offload_count = 0
        self._verified_hook_revisions = set()
        phase_budget = self.max_turns if remaining_calls is None else max(1, remaining_calls)
        self.progress = Progress(
            phase_budget, self.exploration_limit,
            patch_gate_enabled=gate_enabled,
            patch_gate_at=window[0] + PATCH_GATE_TIME_FRACTION * window[1] if window else None,
            patch_gate_reasoning=flag_tokens("LOWFORGE_PATCH_GATE_REASONING"),
            reviewing=getattr(self, "reviewing", False),
        )
        allow_scoped = bool(getattr(self, "allow_scoped_verification", False) or deferred)
        self.verification = VerificationState(
            collected=count,
            allow_scoped=allow_scoped,
            collection_deferred=deferred,
            detected_runner=detected_runner,
        )
        self.completion_loop = CompletionLoop()
        if is_django:
            self.collection_notice = (
                f"Phase {phase + 1}: Django test runner detected (tests/runtests.py); skipped full pytest "
                "collection. After editing, run targeted tests via "
                "print(lf.test.run(targets=['tests/.../test_file.py'])) to record verification."
            )
        elif deferred:
            self.collection_notice = (
                f"Phase {phase + 1}: deferred full pytest collection on large repository; "
                "run targeted tests via print(lf.test.run(targets=['path/to/test_file.py'])) after editing."
            )
        elif count is not None:
            self._note_tests(count, degraded_note)

    def turn(self, answer: dict[str, Any], used: int) -> None:
        self.pending = answer.pop("_tool_exchange")
        has_repl = (
            answer.get("_repl_tool") == "py_repl"
            or any(c.get("tool") == "py_repl" for c in (answer.get("_repl_calls") or []))
        )
        self.progress.turn(repl=has_repl)
        self.progress.turns_used += max(0, used - 1)

    def _get_served_lock(self) -> threading.Lock:
        lock = getattr(self, "_served_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._served_lock = lock
        return lock

    def _native_tools(self) -> bool:
        """Without native tools py_repl is the only way to read source, so research cannot be closed."""
        pending = getattr(self, "pending", None)
        return pending is None or bool(pending[2])

    def refuses_repl(self) -> bool:
        blocks = getattr(getattr(self, "progress", None), "patch_gate_blocks_repl", None)
        return blocks is not None and self._native_tools() and blocks()

    def action(self, answer: dict[str, Any], revision: str) -> str:
        args = dict(answer["_repl_args"])
        gate = getattr(getattr(self, "progress", None), "patch_gate_refusal", None)
        gated = gate is not None and not answer.get("_host") and self._native_tools()
        refusal = gate(answer["_repl_tool"], args) if gated else None
        if refusal is not None:
            if answer["_repl_tool"] == "py_repl":
                self.last_output_metrics = {"repl_status": "refused"}
            return refusal
        if answer["_repl_tool"] == "read_files":
            from .source_reader import read_files

            with self._get_served_lock():
                if getattr(self, "profile", None) and self.profile.mode == "lite":
                    preload_set = set(getattr(self, "lite_preload_paths", []))
                    for p in args.get("paths") or []:
                        if p not in preload_set:
                            self.lite_extra_reads.add(p)

                progress = getattr(self, "progress", None)
                if progress is not None and hasattr(progress, "record_read_files"):
                    progress.record_read_files(
                        len(args.get("paths") or []),
                        has_search=bool(args.get("symbol_queries") or args.get("grep_pattern")),
                        has_line_range=bool(args.get("start_line") is not None or args.get("end_line") is not None),
                        parallel_batch=bool(answer.get("_repl_parallel_batch", False)),
                        paths=args.get("paths") or [],
                    )
                turn = progress.turns_used if progress is not None else 0
                try:
                    return read_files(
                        self.workspace,
                        paths=args.get("paths") or [],
                        start_line=args.get("start_line"),
                        end_line=args.get("end_line"),
                        registry=getattr(self, "served", None),
                        force=bool(args.get("force", False)),
                        turn=turn,
                        epoch=getattr(self, "current_epoch", 0),
                        workspace_rev=revision,
                        obs_archive_dir=getattr(self, "obs_archive_dir", None),
                        line_style=getattr(self, "line_style", "plain"),
                        symbol_queries=args.get("symbol_queries"),
                        grep_pattern=args.get("grep_pattern"),
                        repo_graph=getattr(self, "repo_graph", None),
                    )
                except ValueError as error:
                    return "read_files rejected: " + str(error)
        if answer["_repl_tool"] == "py_repl":
            code = str(args.get("code", ""))
            op = "exec"
        else:
            op = "cancel" if args.pop("cancel") else "poll"
        if op == "exec" and re.search(r"\blf\.test\.run\b", code):
            # lf.test.run() stops itself after 45 s, or its own timeout=, with a log; a shorter limit here would discard that log.
            args["timeout_sec"] = max(int(args.get("timeout_sec") or 30), _test_run_seconds(code))
        result = self.container.request(op, workspace_rev=revision, **args)
        if answer["_repl_tool"] == "py_poll" and (result.get("error") or {}).get("type") == "ExecutionTimeout":
            # Read as "the poll timed out", the original message makes models poll a dead job again and again.
            result["error"] = {**result["error"], "message": (
                f"The background job itself was stopped at its time limit ({round(result.get('duration_ms', 0) / 1000)}s) and is over. "
                "Polling or cancelling it again returns this same answer. Run fewer test files or a k= filter per call, "
                "or start the job with timeout_sec up to 120.")}
        reset_note = self._repl_reset_note(op, revision, result)
        if answer["_repl_tool"] == "py_repl" and _behavioral_contract_check(code):
            if result.get("status") == "ok":
                self.behavioral_smoke_revision = revision
                self.failed_check = None
            elif (result.get("error") or {}).get("type") == "AssertionError":
                self.failed_check = (revision, str(result["error"].get("message") or "")[:300])
        digests = result.pop("test_digests", [])
        for row in digests:
            printed = repr(TestDigest(**{**row, "failure_groups": [FailureGroup(**group) for group in row["failure_groups"]]}))
            if printed in str(result.get("stdout") or ""):  # the same follows in full below
                result["stdout"] = result["stdout"].replace(printed, "[see test_digests]")
        sel_targets, sel_k = ([], "")
        if answer["_repl_tool"] == "py_repl":
            sel_targets, sel_k = _extract_test_run_selector(code)
            if sel_targets or sel_k:
                self._last_test_selector = (sel_targets, sel_k)
        elif answer["_repl_tool"] == "py_poll":
            sel_targets, sel_k = getattr(self, "_last_test_selector", ([], ""))
        runner_passed = False
        if (answer["_repl_tool"] == "py_repl" and result.get("status") == "ok"
                and not digests and re.search(r"runtests\.py|\bunittest\b", code)):
            parts = [str(result.get("stdout", "")), str(result.get("stderr", ""))]
            for bid in result.get("blobs_created", []):
                try:
                    parts.append(self.blobs.slice(bid, 1, 100_000))
                except Exception:
                    pass
            runner_kind = "django_runtests" if "runtests.py" in code else "unittest"
            runner_digest = self.verification.record_repl_runner_pass(
                revision, "\n".join(parts), runner=runner_kind
            )
            runner_passed = runner_digest is not None
            if runner_digest is not None:
                self.progress.test_completed(0, frozenset(), passed=runner_digest.passed)
        obs_dir = getattr(self, "obs_archive_dir", None)
        env_unviable_hook = False
        for row in digests:
            if not row.get("filtered_log") and row.get("full_log_blob_id") and getattr(self, "blobs", None) is not None:
                try:
                    raw_blob = self.blobs.slice(row["full_log_blob_id"], 1, 1_000_000)
                    row["filtered_log"] = filter_pytest_log(
                        raw_blob,
                        obs_archive_dir=obs_dir,
                        turn_id=f"phase-{self.phase}-turn-{self.progress.turns_used}",
                    )
                except Exception:
                    pass
        older_note, only_older = self._older_failures(digests, revision)
        for row in digests:
            data = dict(row)
            groups = [FailureGroup(**group) for group in data.pop("failure_groups")]
            digest = TestDigest(**data, failure_groups=groups)
            if only_older and digest.passed and (digest.failed or digest.errors):
                # The rest passed, and these say nothing about the change. The model still sees them.
                digest = replace(digest, failed=0, errors=0, failure_groups=[])
            if digest.workspace_rev == revision:
                synthetic_no_targets = (
                    digest.passed == 0
                    and digest.failed == 0
                    and digest.errors > 0
                    and ("pass targeted test file(s)" in str(digest.filtered_log or "") or digest.only_missing_files)
                )
                self.progress.test_completed(
                    digest.failed + digest.errors,
                    frozenset(group.fingerprint for group in digest.failure_groups),
                    passed=digest.passed,
                    synthetic_error=synthetic_no_targets,
                )
                if digest.only_missing_files:
                    pass  # it says nothing about the code, neither good nor bad
                elif digest.scope == "all":
                    if hasattr(self.verification, "record_digest"):
                        self.verification.record_digest(
                            digest,
                            targets=sel_targets if digest.targets is None else digest.targets,
                            k_expr=sel_k if digest.targets is None else digest.k_expr,
                            behavioral_smoke_rev=getattr(self, "behavioral_smoke_revision", None),
                            synthetic_error=synthetic_no_targets,
                        )
                    elif not _is_empty_zero_test_overwrite(self.verification.digest, digest):
                        self.verification.digest = digest
                    if (digest.failed or digest.errors) and _is_env_suite_failure(digest, self.verification.collected):
                        self.verification.full_suite_unviable = True
                        env_unviable_hook = True
                elif digest.scope == "selected":
                    if hasattr(self.verification, "record_digest"):
                        self.verification.record_digest(
                            digest,
                            targets=sel_targets if digest.targets is None else digest.targets,
                            k_expr=sel_k if digest.targets is None else digest.k_expr,
                            behavioral_smoke_rev=getattr(self, "behavioral_smoke_revision", None),
                            synthetic_error=synthetic_no_targets,
                        )
                    elif not _is_empty_zero_test_overwrite(self.verification.selected_digest, digest):
                        self.verification.selected_digest = digest
        redirect = reset_note + older_note
        if answer["_repl_tool"] in ("py_repl", "py_poll"):
            ids = result.get("blobs_created", [])
            streams = {row["kind"]: row["char_len"] for row in self.blobs.list()
                       if row["blob_id"] in ids and row["kind"] in ("stdout", "stderr")} if ids else {}
            error = result.get("error")
            self.last_output_metrics = {
                "stdout_chars": streams.get("stdout", len(result.get("stdout", ""))),
                "stdout_offloaded": "stdout" in streams,
                "stderr_offloaded": "stderr" in streams,
                "repl_status": result.get("status"),
                "repl_stderr": redact(result.get("stderr", "")),
                "repl_error": {key: redact(value) for key, value in error.items()} if error else None,
            }
            if (answer["_repl_tool"] == "py_repl" and "stdout" in streams
                    and re.search(r"\b(?:open|Path)\s*\(|\.\s*(?:read_text|read_bytes)\s*\(", code)):
                result["stdout"] = re.sub(r"(?m)^\[Output stored as b\d+\. Inspect with lf\.blobs\.[^\n]*\]\n?",
                                          "", result["stdout"], count=1)
                redirect = (f"\n[HARNESS HOOK] py_repl stdout was truncated ({streams['stdout']} chars -> "
                            "4,000-char limit). Do NOT read or print source files in py_repl. "
                            "Call read_files(paths=[...]) to inspect complete line-numbered files "
                            "(up to 32,000 chars per call) without truncation.")
            elif answer["_repl_tool"] == "py_repl" and "stdout" in streams and not digests:
                self._phase_offload_count = getattr(self, "_phase_offload_count", 0) + 1
                if self._phase_offload_count >= 2 or streams["stdout"] > 12000:
                    label = "again " if self._phase_offload_count >= 2 else ""
                    redirect = (f"\n[HARNESS HOOK] py_repl stdout was truncated {label}({streams['stdout']} chars -> "
                                "4,000-char limit). Use read_files(paths=[...], grep_pattern=..., symbol_queries=...) "
                                "for source reading and code search (32,000-char budget per call) instead of "
                                "printing large output in py_repl.")
        if env_unviable_hook:
            redirect += (
                "\n[HARNESS HOOK] Full pytest suite failed due to sandbox environment/network limits. "
                "Do NOT re-run the full suite; run targeted offline tests with "
                "print(lf.test.run(targets=['path/to/test_file.py'], k='keyword')) on the relevant test file(s)."
            )
        last_changed = getattr(self, "_last_changed_files", None)
        if digests and last_changed and any(
            isinstance(row, dict)
            and row.get("errors")
            and "pass targeted test file(s)" in str(row.get("filtered_log") or "")
            and "Suggested targeted test files:" not in str(row.get("filtered_log") or "")
            for row in digests
        ):
            from .test_tools import suggest_candidate_tests

            candidates = suggest_candidate_tests(self.workspace, last_changed, limit=5)
            if candidates:
                self.progress.suggested_test_target = candidates[0]
                redirect += (
                    f"\nNext: call print(lf.test.run(targets=[{candidates[0]!r}]))"
                    "\nSuggested targeted test files: " + ", ".join(candidates)
                )
        if (digests or runner_passed) and answer["_repl_tool"] in ("py_repl", "py_poll"):
            passing = self.verification.passing_digest(
                revision,
                behavioral_smoke_rev=getattr(self, "behavioral_smoke_revision", None),
            )
            if passing is not None:
                verified_revs = getattr(self, "_verified_hook_revisions", None)
                if verified_revs is None:
                    verified_revs = set()
                    self._verified_hook_revisions = verified_revs
                if revision not in verified_revs:
                    verified_revs.add(revision)
                    redirect += (
                        f"\n[HARNESS HOOK] Verification passed on current revision "
                        f"(passed={passing.passed}, skipped={passing.skipped}). "
                        "Finish now without redundant test re-runs, or run one concise py_repl assert "
                        "only if an uncovered requirement remains."
                    )
        # Keep the exception at the head and stderr at the tail of a bounded observation.
        # An ID that cannot be polled only invites a useless py_poll.
        unusable = {"stderr", "req_id"} | (set() if result.get("status") == "running" else {"job_id"})
        observation = {"status": result.get("status"), "error": result.get("error"),
                       **{key: value for key, value in result.items() if key not in unusable},
                       "stderr": result.get("stderr", "")}
        admitted = admit(render_result(observation), self.blobs, kind="repl_result",
                         turn_id=f"phase-{self.phase}-turn-{self.progress.turns_used}")
        if answer["_repl_tool"] in ("py_repl", "py_poll"):
            self.last_output_metrics["result_offloaded"] = admitted.blob_id is not None
        text = admitted.text
        if digests:
            compact_digests = []
            for row in digests:
                item = dict(row)
                nodeids = item.pop("passed_nodeids", None)
                item.pop("targets", None)
                item.pop("k_expr", None)
                item.pop("unfinished", None)  # named in the log
                if isinstance(nodeids, list):
                    item["passed_nodeids_count"] = len(nodeids)
                elif "passed_nodeids_count" not in item:
                    item["passed_nodeids_count"] = 0
                compact_digests.append(item)
            text += "\n" + render_result({"test_digests": compact_digests})
        return text + redirect

    def _older_failures(self, digests: list[dict[str, Any]], revision: str) -> tuple[str, bool]:
        """Name the failed tests that also fail without the change, so that no code is changed for their sake.

        Also whether these are all of the failures, so that they do not have to pass before the task is finished.
        """
        from ..providers import Cancelled
        from . import regression

        failing = [row for row in digests if row.get("workspace_rev") == revision and (row.get("failed") or row.get("errors"))]
        log = "\n".join(self._full_log(row) for row in failing)
        if not log or getattr(self, "project_changes", None) is None or self.profile.mode == "lite" or not regression.enabled():
            return "", False
        try:
            old, all_of_them = regression.failed_before(self, self.project_changes, revision, log, self._results_before)
        except Cancelled:
            raise
        except Exception:  # an extra check must never cost a run
            return "", False
        if not old:
            return "", False
        # A long log is shortened, and then some failures are not in it.
        all_of_them = all_of_them and len(old) >= sum((row.get("failed") or 0) + (row.get("errors") or 0) for row in failing)
        # After the fifth failure the other tests do not run at all, so nothing is known about them.
        free = all_of_them and not any("[INCOMPLETE" in str(row.get("filtered_log") or "") for row in failing) and self._cannot_start_here(failing) and not self._task_names_tests(old)
        if free:
            self.older_failures = (revision, old)
        return ("\n[HARNESS HOOK] " + ("All of these failures are older than your change: they" if all_of_them else "These tests")
                + " also fail on the original project: " + ", ".join(old[:10]) + (f" (+{len(old) - 10} more)" if len(old) > 10 else "")
                + ". Do not change code only to make them pass, unless the task asks for it."
                + (" They do not keep you from finishing." if free else
                   " Before you finish, run the same files with k='not ...' for these tests, and one py_repl check of the required "
                   "behavior with assert." if all_of_them else ""), free)

    def _full_log(self, row: dict[str, Any]) -> str:
        """The whole log: the one for the model is shortened and may not name every failed test."""
        try:
            log = self.blobs.slice(row["full_log_blob_id"], 1, 1_000_000)
            return log[max(0, log.rfind("short test summary info")):]  # a tested program may print similar lines
        except Exception:
            return str(row.get("filtered_log") or "")

    def _cannot_start_here(self, failing: list[dict[str, Any]]) -> bool:
        """Whether the sandbox kept these tests from starting. One that ran and failed may be the very test that the task is about."""
        def reason(group: dict[str, Any]) -> bool:
            if group["exception_type"] == "ModuleNotFoundError":
                missing = re.search(r"No module named '([^'.]+)", group["traceback"])
                return bool(missing) and not any((folder / name).exists() for folder in (self.workspace, self.workspace / "src")
                                                 for name in (missing[1], missing[1] + ".py"))
            return group["exception_type"] in NOT_INSTALLED
        return all(not row.get("failed") and sum(group["count"] for group in row["failure_groups"]) == row["errors"]
                   and all(map(reason, row["failure_groups"])) for row in failing)

    def _task_names_tests(self, tests: list[str]) -> bool:
        """Whether the task may be about these failed tests."""
        goal = getattr(self, "goal", "")
        return bool(ABOUT_TESTS.search(goal)) or any(
            word in goal for test in tests for word in (Path(test.partition("::")[0]).stem, test.rpartition("::")[2].partition("[")[0]) if word)

    def _repl_reset_note(self, op: str, revision: str, result: dict[str, Any]) -> str:
        """Every new workspace revision, timeout or crash starts a fresh interpreter; say so when it matters."""
        previous, self._repl_seen_revision = getattr(self, "_repl_seen_revision", None), revision
        kind = (result.get("error") or {}).get("type")
        if op != "exec" or kind == "ReplBusy":
            return ""
        if result.get("status") == "timeout" or kind in ("ChildCrashed", "ReplRestarted"):
            return ("\n[HARNESS HOOK] The py_repl interpreter was reset: variables and imports are gone, and so is output "
                    "not shown above (possible causes: time limit, 1 GB memory limit).")
        if kind == "NameError" and previous not in (None, revision):
            return ("\n[HARNESS HOOK] Your edit started a fresh py_repl interpreter; re-run the imports and "
                    "definitions this check needs.")
        return ""

    def after_patch(self, changed: list[str], revision: str,
                    batch_report: dict[str, Any] | None = None) -> None:
        # A smoke check is evidence only for the exact workspace state it inspected.
        self._reset_behavioral_smoke()
        self._last_changed_files = list(changed)
        if changed:
            self._verified_hook_revisions = set()
            self.verification.digest = None
            self.verification.selected_digest = None
            if hasattr(self.verification, "clear_revision_failures"):
                self.verification.clear_revision_failures()
        self.progress.patch_applied()
        if getattr(self, "repo_graph", None) is not None:
            self.repo_graph.update(changed)
        if batch_report is not None:
            report = dict(batch_report)
        else:
            report = check_syntax(self.workspace, changed)
            report["ruff"] = ruff_check(self.workspace, changed)
        pyrefly = pyrefly_check(self.workspace, changed)
        if pyrefly.get("status") != "skipped_untyped":
            report["pyrefly"] = pyrefly
        if flag_enabled("LOWFORGE_PATCH_LSP"):
            try:
                report["lsp"] = self.rpc.dispatch("lsp.diagnostics", {"paths": changed}, revision)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                report["lsp_unavailable"] = type(error).__name__
        details = admit(render_result(report), self.blobs, kind="fast_gate", turn_id=revision).text
        self.patch_notice = "Auto Fast Gate: " + details
        ver_state = getattr(self, "verification", None)
        if changed and (
            getattr(ver_state, "collection_deferred", False)
            or getattr(ver_state, "allow_scoped", False)
        ):
            from .test_tools import suggest_candidate_tests

            candidates = suggest_candidate_tests(self.workspace, changed, limit=5)
            if candidates:
                self.progress.suggested_test_target = candidates[0]
                self.patch_notice += (
                    f"\nNext: call print(lf.test.run(targets=[{candidates[0]!r}]))"
                    "\nSuggested targeted test files: " + ", ".join(candidates)
                )
        self.verification.fast_revision = revision if report.get("ok", True) else None
        self.verification.smoke_revision = None

    def phase_edit_metrics(self) -> tuple[list[str], int, int]:
        return _python_diff_metrics(self.phase_start_python, _snapshot_python_sources(self.workspace))

    def phase_repo_prod_file_count(self) -> int:
        return sum(not _is_test_source(name) for name in self.phase_start_python)

    def _reset_behavioral_smoke(self) -> None:
        self.behavioral_smoke_revision = None
        self.failed_check = None

    def own_check_status(self, revision: str) -> str:
        """Outcome of the latest behavioral assert on this exact revision: passed, failed or none."""
        failed = getattr(self, "failed_check", None)
        if failed is not None and failed[0] == revision:
            return "failed"
        return "passed" if getattr(self, "behavioral_smoke_revision", None) == revision else "none"

    def failed_full_run(self, revision: str) -> dict[str, Any] | None:
        """Full test run that failed on this exact revision and that no later run resolved.

        `cause` is "change" only when it is certain: every module was importable at phase entry and one no longer is.
        Other failures are often older than the change, so they are reported but prove nothing.
        """
        full = self.verification.digest
        if (full is None or full.scope != "all" or full.workspace_rev != revision
                or not (full.failed or full.errors)):
            return None
        failing = {group.sample_nodeid for group in full.failure_groups}
        again = self.verification.selected_digest
        if failing and again is not None and again.workspace_rev == revision and failing.issubset(again.passed_nodeids):
            return None  # e.g. a flaky test that passed when it was run again
        cause = "unknown"
        if self.verification.collected and any("::" not in nodeid for nodeid in failing):
            cause = "change"
        elif _is_env_suite_failure(full, self.verification.collected):
            cause = "environment"
        return {"failed": full.failed, "errors": full.errors, "cause": cause}

    def open_failures(self, revision: str, known: dict[str, Any]) -> dict[str, Any]:
        """What failed on exactly this code and is still open: an own check, chosen tests, a full test run.

        A new session, or one that has edited the code and taken the edit back, knows nothing about it. Therefore
        only a check or a run that passes closes a failure that is already known.
        """
        state, own, found = self.verification, self.own_check_status(revision), dict(known)
        if own == "failed":
            found["own_check"] = "an own check of the required behavior failed"
        elif own == "passed":
            found.pop("own_check", None)
        narrowed = state.narrowed_passing_rev == revision and own == "passed"
        if state.failed_selected_rev == revision and not narrowed:
            found["tests"] = "tests fail: " + (", ".join(sorted(state.failed_selected_targets)[:5]) or "targeted run")
        elif narrowed or state.passing_digest(revision) is not None:
            found.pop("tests", None)
        full = self.failed_full_run(revision)
        if full:
            found["full_run"] = full
        elif state.digest is not None and state.digest.scope == "all" and state.digest.workspace_rev == revision:
            found.pop("full_run", None)
        return found

    def failed_check_reminder(self, revision: str) -> str | None:
        """Ask once per revision to resolve a failed own check; a second finish is accepted as unverified."""
        if self.own_check_status(revision) != "failed":
            return None
        reminded = getattr(self, "_failed_check_reminders", None)
        if reminded is None:
            reminded = self._failed_check_reminders = set()
        if revision in reminded:
            return None
        reminded.add(revision)
        detail = f" ({redact(self.failed_check[1])})" if self.failed_check[1] else ""
        return (
            f"Your latest py_repl assert check failed on this revision{detail} and was not re-run. Fix the code, or, "
            "if the expectation was wrong, re-run the corrected check so that it passes. "
            "Finishing again without a passing check will report this change as unverified."
        )

    def sync_completion(self, revision: str) -> CompletionLoop:
        digest = (
            self.verification.passing_digest(
                revision,
                behavioral_smoke_rev=getattr(self, "behavioral_smoke_revision", None),
            )
            or self.verification.digest
            or self.verification.selected_digest
        )
        evidence = ((digest.workspace_rev, digest.scope, digest.passed, digest.failed, digest.errors)
                    if digest is not None else None)
        self.completion_loop.sync(revision, evidence)
        return self.completion_loop

    def host_verify(self, revision: str) -> str:
        loop = self.sync_completion(revision)
        if loop.host_attempted:
            raise ValueError("Host already attempted verification for this revision")
        loop.host_attempted = True
        return self.action({"_host": True, "_repl_tool":"py_repl", "_repl_args":{"code":"print(lf.test.run())",
                           "timeout_sec":60, "background":False}}, revision)

    def record_requirements_matrix(self, entries: list[dict[str, Any]]) -> str | None:
        if self.verification.matrix is None:
            self.verification.matrix = RequirementsMatrix()
        return self.verification.matrix.lock(entries, self.progress.turns_used)

    def spec_smoke_status(self) -> tuple[int, bool]:
        matrix = self.verification.matrix
        if matrix is None or not matrix.requirements:
            return 0, True
        smoke_path = self.workspace / SPEC_SMOKE_PATH
        res = validate_spec_smoke_file(smoke_path, self.workspace, matrix.requirements)
        return len(matrix.requirements), bool(res["ok"])

    def _imports_failed_before(self, paths: list[str], revision: str) -> bool:
        """The sandbox may lack something that the project needs, and no change can make up for that."""
        from ..providers import Cancelled
        from . import regression

        if getattr(self, "project_changes", None) is None or self.profile.mode == "lite" or not regression.enabled():
            return False
        try:
            return regression.imports_failed_before(self, self.project_changes, revision, paths)
        except Cancelled:
            raise
        except Exception:  # an extra check must never cost a run
            return False

    def finish_blocker(self, revision: str, smoke_paths: list[str]) -> str | None:
        if (self.verification.collected == 0
                and not self.verification.has_passing_digest(revision)
                and self.verification.smoke_revision != revision):
            report = check_syntax(self.workspace, smoke_paths)
            if report["ok"]:
                self.verification.fast_revision = revision
                # Importing setup.py runs it, and without a command it exits with an error.
                paths = [path for path in smoke_paths if Path(path).name != "setup.py"]
                code = f"lf.test.smoke_imports({paths!r})"
                response = self.container.request("exec", code=code, workspace_rev=revision)
                if response.get("status") == "ok":
                    self.verification.smoke_revision = revision
                elif self._imports_failed_before(paths, revision):
                    self.verification.smoke_revision = revision
                    self.smoke_failed_before_rev = revision
                else:
                    self.verification.smoke_failed_rev = revision
                    return "Smoke imports failed: " + render_result(response)
        return self.verification.finish_blocker(
            revision,
            self.workspace,
            behavioral_smoke_rev=getattr(self, "behavioral_smoke_revision", None),
        )

    def commit(self, result: str, *, repl: bool = False) -> None:
        if self.pending is None:
            return
        messages, assistant, native, responses = self.pending
        turn_id = f"phase-{self.phase}-turn-{self.progress.turns_used}"
        # Each REPL output stream is already admitted inside the daemon. Keep
        # structured pytest digests intact and admit host action reports here.
        text = result if repl else admit("\n".join(filter(None, (self.batch_reads if self.batch_reads not in result else "", result))),
                                         self.blobs, kind="batch", turn_id=turn_id).text
        if self.patch_notice:
            text += "\n" + self.patch_notice
        if self.collection_notice:
            text += "\n" + self.collection_notice
        self.history.commit(messages, assistant, self.progress.append_to(text),
                            native=native, responses=responses)
        self.pending = None
        self.patch_notice = ""
        self.batch_reads = ""
        self.collection_notice = ""

    def commit_batch(self, ordered_results: list[tuple[str, str]]) -> None:
        """Commit parallel tool results in deterministic tool_call_id order."""
        if self.pending is None:
            return
        messages, assistant, native, responses = self.pending
        pairs = list(ordered_results)
        if pairs:
            cid, last_text = pairs[-1]
            if self.patch_notice:
                last_text += "\n" + self.patch_notice
            if self.collection_notice:
                last_text += "\n" + self.collection_notice
            pairs[-1] = (cid, self.progress.append_to(last_text))
        self.history.commit(messages, assistant, pairs, native=native, responses=responses)
        self.pending = None
        self.patch_notice = ""
        self.batch_reads = ""
        self.collection_notice = ""

    def maybe_compact(
        self,
        prompt_tokens: int,
        *,
        t_high: int | None = None,
        k: int | None = None,
        keep_recent: int | None = None,
        exclude_mask: set[int] | None = None,
        min_chars: int = 0,
    ) -> dict[str, Any] | None:
        """Run Tier-1 epochal compaction when token pressure and cadence criteria hold."""
        obs_dir = getattr(self, "obs_archive_dir", None)
        if obs_dir is None or not getattr(self.history, "has_entries", False):
            return None
        cap = getattr(self, "capability_profile", None)
        eff_t_high = t_high if t_high is not None else (cap.t_high if cap is not None else DEFAULT_T_HIGH)
        eff_k = k if k is not None else (cap.k if cap is not None else DEFAULT_K)
        eff_keep = keep_recent if keep_recent is not None else (cap.keep_recent if cap is not None else DEFAULT_KEEP_RECENT)
        # History turns, not progress.turns_used: a reply without a tool call adds no history.
        turns_since = max(0, self.history.last_turn - self.history.last_compaction_turn)
        if not should_compact_tier1(prompt_tokens, turns_since, t_high=eff_t_high, k=eff_k):
            return None
        report = compact_tier1(
            self.history,
            obs_dir,
            current_turn=self.history.last_turn,
            keep_recent=eff_keep,
            exclude_mask=exclude_mask,
            min_chars=min_chars,
        )
        self.current_epoch = self.history.compact_epoch
        if report and report.get("masked_count", 0) > 0 and hasattr(self.progress, "note_compaction"):
            self.progress.note_compaction()
        return report

    def maybe_escalate_reasoning(self) -> bool:
        """Append tail-only configuration_update (low -> medium) after 2 identical test failures."""
        if not flag_enabled("LOWFORGE_GPT6_CONFIG_UPDATE"):
            return False
        cap = getattr(self, "capability_profile", None)
        if cap is not None and cap.reasoning_escalation != "configuration_update":
            return False
        if getattr(self.progress, "consecutive_identical_failures", 0) < 2:
            return False
        return self.history.append_configuration_update("medium")

    def maybe_tier2_handoff(
        self,
        prompt_tokens: int,
        summarize_fn: Any,
        *,
        threshold: int = DEFAULT_TIER2_THRESHOLD,
    ) -> str | None:
        """Run Tier-2 same-prefix structured handoff when still over threshold."""
        obs_dir = getattr(self, "obs_archive_dir", None)
        if obs_dir is None or not getattr(self.history, "has_entries", False):
            return None
        if not should_compact_tier2(prompt_tokens, threshold=threshold):
            return None
        fork_messages = build_tier2_handoff_request(self.history)
        handoff_json = summarize_fn(fork_messages)
        vpath = apply_tier2_handoff(
            self.history,
            obs_dir,
            handoff_json,
            current_turn=self.history.last_turn,
        )
        self.current_epoch = self.history.compact_epoch
        return vpath
