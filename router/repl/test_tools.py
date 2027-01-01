"""Run pytest in the workspace and return structured evidence."""
from __future__ import annotations

import ast
import difflib
import heapq
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from typing import Any
from uuid import uuid4
from xml.etree.ElementTree import ParseError

from .blob_store import BlobStore
from .pytest_addopts import addopts_without_missing_plugins
from .pytest_digest import NO_SUCH_TEST_FILE, FailureGroup, TestDigest, filter_pytest_log, only_missing_fixtures, parse_junit
from .repo_index import ImportGraph
from .source_text import is_named_environment

SPEC_SMOKE_NORECURSEDIRS = (
    ".git .hg .svn .venv venv __pycache__ node_modules "
    ".tox .nox .mypy_cache .pytest_cache .ruff_cache .eggs"
)
LARGE_REPO_PY_THRESHOLD = 300
LARGE_TEST_FILE_THRESHOLD = 80
_PROBE_EXCLUDED_DIRS = {
    ".git", ".hg", ".svn", ".venv", "__pycache__",
    "node_modules", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".eggs",
}


def _not_copied(folder, names):
    """Names in a folder that a copy of the project leaves out: version control, caches, environments and compiled builds."""
    return {name for name in names if name in _PROBE_EXCLUDED_DIRS or is_named_environment(Path(folder) / name)
            or (Path(folder) / name / "meson-python-native-file.ini").is_file()}  # imported from its fixed place


PROGRESS_LINE = "lf-progress: "
HANGING = 20  # seconds without a result after which a stopped test is reported as failed and not only as slow
# Results of a run that is stopped by its time limit would be lost with pytest's own report.
PROGRESS_PLUGIN = """import json, os, pytest, time
_out = open(os.environ["LF_PROGRESS"], "a", encoding="utf-8", buffering=1)
def _write(kind, *row):
    if kind == "files":
        if row[0]:
            _out.write(json.dumps([time.time(), kind, *row]) + "\\n")
    elif "PYTEST_XDIST_WORKER" not in os.environ:  # otherwise the main process of pytest-xdist reports the same
        _out.write(json.dumps([time.time(), kind, *row]) + "\\n")
_tests = {}
_failed = set()
def pytest_collection_finish(session):
    for item in session.items:
        name, _, test = item.nodeid.partition("::")
        _tests.setdefault(name, {})[test.partition("[")[0]] = None
    _write("files", list(_tests))
def pytest_runtest_logstart(nodeid, location):
    name = nodeid.partition("::")[0]
    if tests := _tests.pop(name, None):
        _write("tests", name, list(tests))
    _write("start", nodeid)
def pytest_runtest_logreport(report):
    if report.failed or report.skipped or report.when == "call":
        reason = []
        if report.failed:
            if report.nodeid not in _failed and len(_failed) < 5:
                reason = [report.longreprtext[-4000:]]
            _failed.add(report.nodeid)
        _write(report.outcome, report.nodeid, *reason)
@pytest.hookimpl(trylast=True)
def pytest_sessionfinish():
    if "PYTEST_XDIST_WORKER" not in os.environ:  # a worker ends before the run does
        _write("end", "")
"""
# Imports every module. A package that the project itself declares but that is not installed here is not the change's fault.
SMOKE_DRIVER = """import importlib, pathlib, re, sys, traceback
here = pathlib.Path.cwd()
sys.path.append(str(here / 'src'))
declared = ''.join(path.read_text(encoding='utf-8', errors='replace') for pattern in
                   ('pyproject.toml', 'setup.py', 'setup.cfg', 'requirements*.txt', 'requirements/*.txt') for path in here.glob(pattern))
failed = 0
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except BaseException as error:
        package = (error.name or '').partition('.')[0] if isinstance(error, ModuleNotFoundError) else ''
        words = '[-_.]?'.join(map(re.escape, re.split('[-_.]', package)))
        own = any((folder / package).exists() or (folder / (package + '.py')).exists() for folder in (here, here / 'src'))
        if package and not own and re.search(r'(?i)(?<![\\w-])' + words + r'(?![\\w-])', declared):
            continue
        traceback.print_exc()
        failed = 3 if failed != 1 and getattr(error, 'errno', None) == 30 else 1  # 3: only the read-only project is in the way
sys.exit(failed)
"""
ESCAPES = re.compile(r"\x1b\[[0-9;]*m")  # colours
READ_ONLY = re.compile(r"Read-only file system|\[Errno 30\]")
NO_TIME_FOR_COPY = ("\n[Some of these tests write into the project folder, which is read-only. The time was too short to repeat them in "
                    "a writable copy. Run them again: the next run starts in one.]\n")
PASSED = re.compile(r'"passed": (\d+)|(\d+) passed\b')
PYTEST_SUMMARY = re.compile(r"\d (?:passed|failed|skipped|deselected|errors?)\b.* in \d|no tests ran")
MAX_COPY_FILES = 20_000
MAX_COPY_BYTES = 200 * 1024 * 1024
MAX_RUN_SECONDS = 105


def _passed(output: str) -> int:
    """Number of passed tests in pytest's log, or in the record of a run that its time limit stopped."""
    counts = PASSED.findall(output.rpartition("\n" + PROGRESS_LINE)[2])
    return int("".join(counts[-1])) if counts else 0


def _pytest_installed() -> bool:
    return importlib.util.find_spec("pytest") is not None


def _django_target_to_label(workspace: Path, raw: str, *, django: bool = True) -> str:
    """Convert a test file/node target or dotted module label into a runtests.py label, or a unittest one."""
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
        if django and parts and parts[0] == "tests":  # runtests.py starts in that folder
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


def _is_actual_test_file(rel: str) -> bool:
    """Return True for genuine test modules and False for framework test helpers/fixtures."""
    norm = str(rel or "").replace("\\", "/").lstrip("./")
    p = Path(norm)
    low = p.name.lower()
    if not low.endswith(".py") or low in {"__init__.py", "conftest.py", "runtests.py", "setup.py", "manage.py"}:
        return False
    dir_parts_low = {part.lower() for part in p.parts[:-1]}
    if dir_parts_low & {"testing", "fixtures", "roots"}:
        return False
    return low.startswith("test_") or low.endswith("_test.py") or low == "tests.py"


def suggest_candidate_tests(
    workspace: Path,
    modified: list[str] | None,
    *,
    limit: int = 5,
) -> list[str]:
    """Suggest targeted test files from import dependencies and path/stem heuristics."""
    workspace = workspace.resolve()
    norm_modified = [str(p).replace("\\", "/").lstrip("./") for p in (modified or []) if p]
    if not norm_modified or limit <= 0:
        return []

    stems: set[str] = set()
    dir_tokens: set[str] = set()
    for rel in norm_modified:
        p = Path(rel)
        stem = p.stem.lower()
        if stem and stem != "__init__":
            stems.add(stem)
        for part in p.parent.parts:
            low = part.lower()
            if low and low not in {"src", "lib", "pkg", "core", "utils"}:
                dir_tokens.add(low)

    py_files = 0
    test_files: list[str] = []
    stack = [str(workspace)]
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
                if name.lower() in _PROBE_EXCLUDED_DIRS or name.startswith(".") or is_named_environment(entry.path):
                    continue
                stack.append(entry.path)
            elif name.endswith(".py"):
                py_files += 1
                rel = Path(entry.path).relative_to(workspace).as_posix()
                if _is_actual_test_file(rel):
                    test_files.append(rel)

    dep_set: set[str] = set()
    if py_files <= LARGE_REPO_PY_THRESHOLD:
        try:
            dep_set = {
                rel for rel in ImportGraph(workspace).dependent_tests(norm_modified)
                if _is_actual_test_file(rel)
            }
        except OSError:
            dep_set = set()

    scored: list[tuple[int, int, int, str]] = []
    seen: set[str] = set()
    for rel in sorted(dict.fromkeys([*dep_set, *test_files])):
        if rel in seen:
            continue
        seen.add(rel)
        score = 100 if rel in dep_set else 0
        p = Path(rel)
        low_rel = rel.lower()
        t_stem = p.stem.lower()
        stripped_stem = t_stem[5:] if t_stem.startswith("test_") else (t_stem[:-5] if t_stem.endswith("_test") else t_stem)
        parent_low = p.parent.name.lower() if p.parent.name else ""
        parts_low = {part.lower() for part in p.parts}
        for s in stems:
            if t_stem == "tests" and parent_low:
                if parent_low == s:
                    score += 28
                elif len(s) >= 4 and (
                    parent_low.startswith(s + "_")
                    or parent_low.endswith("_" + s)
                    or s in parent_low
                ):
                    score += 22
            if stripped_stem == s or t_stem == f"test_{s}":
                score += 25
            elif len(s) >= 4 and (s in stripped_stem or (stripped_stem in s and len(stripped_stem) >= 4)):
                score += 12
            elif len(s) >= 4 and s in low_rel:
                score += 6
        for tok in dir_tokens:
            if tok in parts_low:
                score += 15
            elif len(tok) >= 4 and any(tok in part for part in parts_low):
                score += 8
        if score > 0:
            scored.append((-score, len(p.parts), len(rel), rel))

    scored.sort()
    return [rel for _, _, _, rel in scored[:limit]]


def _parse_unittest_output(
    output: str,
    status: int,
    revision: str,
    scope: str,
    elapsed: float,
    blob: str,
    workspace: Path = Path("/workspace"),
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

    groups: dict[tuple[str, str], FailureGroup] = {}
    lines = output.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.startswith(("FAIL: ", "ERROR: ")):
            kind = "FAIL" if line.startswith("FAIL: ") else "ERROR"
            header_match = re.match(r"^(?:FAIL|ERROR):\s+(.+?)\s+\(([^)]+)\)\s*$", line)
            if header_match:
                test_name, test_loc = header_match.group(1).strip(), header_match.group(2).strip()
                sample_nodeid = f"{test_loc}::{test_name}"
            else:
                test_name = line.split(":", 1)[1].strip()
                test_loc = test_name
                sample_nodeid = test_name
            idx += 1
            if idx < len(lines) and len(lines[idx].strip()) >= 10 and set(lines[idx].strip()) == {"-"}:
                idx += 1
            tb_lines: list[str] = []
            while idx < len(lines):
                cur = lines[idx]
                s_cur = cur.strip()
                if (
                    (len(s_cur) >= 10 and set(s_cur) in ({"-"}, {"="}))
                    or re.match(r"^Ran\s+\d+\s+tests?\b", s_cur)
                ):
                    break
                tb_lines.append(cur)
                idx += 1
            location = test_loc or sample_nodeid
            for tb_line in reversed(tb_lines):
                m_loc = re.search(r'([^\s"]+\.py)(?::(\d+)|", line (\d+))', tb_line)
                if m_loc:
                    cand = Path(m_loc.group(1))
                    if not cand.is_absolute() or cand.is_relative_to(workspace):
                        if cand.is_absolute():
                            cand = cand.relative_to(workspace)
                        location = f"{cand}:{m_loc.group(2) or m_loc.group(3)}"
                        break
            exc_type = "AssertionError" if kind == "FAIL" else "Error"
            for tb_line in reversed(tb_lines):
                m_exc = re.search(r"(?:^|\s)([\w.]+(?:Error|Exception|Failure|Exit))(?=[:\s]|$)", tb_line)
                if m_exc:
                    exc_type = m_exc.group(1)
                    break
            key = (exc_type, location)
            if key in groups:
                groups[key].count += 1
            else:
                groups[key] = FailureGroup(
                    exc_type,
                    location,
                    "\n".join(tb_lines[-9:])[-1300:],
                    sample_nodeid,
                )
            continue
        idx += 1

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
        failure_groups=list(groups.values()),
        full_log_blob_id=blob,
    )


def _extract_negated_k_tokens(k: str) -> list[str] | None:
    """Parse simple pytest negation expressions like 'not foo' or 'not (a or b)'."""
    text = k.strip()
    if not text:
        return None
    text = re.sub(r"\bnot\s*\(([^()]+)\)", lambda m: " and ".join(f"not {part.strip()}" for part in re.split(r"\bor\b", m.group(1)) if part.strip()), text)
    clauses = [c.strip().strip("()") for c in re.split(r"\band\b", text) if c.strip()]
    if not clauses:
        return None
    tokens: list[str] = []
    for clause in clauses:
        m = re.fullmatch(r"not\s+([A-Za-z0-9_.\-]+)", clause)
        if not m:
            return None
        tokens.append(m.group(1))
    return tokens


def _resolve_unittest_target_file(workspace: Path, raw: str, *,
                                  django: bool = True) -> tuple[Path | None, str, str | None, str | None]:
    """Return (file_path_or_None, module_label, class_filter, method_filter) for a Django target."""
    target = str(raw or "").strip()
    label = _django_target_to_label(workspace, target, django=django)
    if target.endswith(".py") or "::" in target or "/" in target or "\\" in target:
        filename, _, node_tail = target.replace("\\", "/").partition("::")
        resolved = (workspace / filename).resolve()
        parts = [seg for seg in node_tail.split("::") if seg] if node_tail else []
        mod_label = label
        for _ in parts:
            mod_label = mod_label.rsplit(".", 1)[0]
        cls_filter = parts[0] if len(parts) >= 1 else None
        meth_filter = parts[1] if len(parts) >= 2 else None
        return (resolved if resolved.is_file() else None), mod_label, cls_filter, meth_filter

    seg_parts = label.split(".")
    for cut in (len(seg_parts), len(seg_parts) - 1, len(seg_parts) - 2):
        if cut <= 0:
            continue
        mod_parts = seg_parts[:cut]
        rest = seg_parts[cut:]
        for base in (workspace / "tests", workspace):
            cand = base.joinpath(*mod_parts[:-1], f"{mod_parts[-1]}.py")
            if cand.is_file():
                cls_filter = rest[0] if len(rest) >= 1 else None
                meth_filter = rest[1] if len(rest) >= 2 else None
                return cand, ".".join(mod_parts), cls_filter, meth_filter
    return None, label, None, None


def _resolve_unittest_k(
    workspace: Path,
    targets: list[str],
    labels: list[str],
    k: str,
    *,
    django: bool = True,
) -> tuple[list[str], str | None]:
    """Translate k filter for unittest/runtests.py or return a structured diagnostic."""
    expr = k.strip()
    if not expr:
        return list(labels), None
    if not re.search(r"\b(?:not|and|or)\b", expr) and not expr.startswith("-"):
        return ["-k", expr, *labels], None

    neg_tokens = _extract_negated_k_tokens(expr)
    resolved_labels: list[str] = []
    available_samples: list[str] = []
    excluded_any = False

    if neg_tokens is not None:
        neg_low = [tok.lower() for tok in neg_tokens]
        for raw in targets:
            fpath, mod_label, cls_filter, meth_filter = _resolve_unittest_target_file(workspace, raw, django=django)
            if fpath is None:
                resolved_labels = []
                break
            try:
                tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            except (OSError, UnicodeError, SyntaxError):
                resolved_labels = []
                break
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                if cls_filter and node.name != cls_filter:
                    continue
                methods = [
                    item.name
                    for item in node.body
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name.startswith("test_")
                    and (not meth_filter or item.name == meth_filter)
                ]
                if not methods:
                    continue
                for m_name in methods:
                    if len(available_samples) < 15:
                        available_samples.append(f"{mod_label}.{node.name}.{m_name}")
                cls_low = node.name.lower()
                if any(tok in cls_low for tok in neg_low):
                    excluded_any = True
                    continue
                kept_methods = [
                    m_name for m_name in methods if not any(tok in m_name.lower() for tok in neg_low)
                ]
                if len(kept_methods) < len(methods):
                    excluded_any = True
                if not kept_methods:
                    continue
                if len(kept_methods) == len(methods) and not meth_filter:
                    resolved_labels.append(f"{mod_label}.{node.name}")
                else:
                    resolved_labels.extend(f"{mod_label}.{node.name}.{m_name}" for m_name in kept_methods)

        if excluded_any and resolved_labels:
            return resolved_labels, None

    if not available_samples:
        for raw in targets:
            fpath, mod_label, cls_filter, _ = _resolve_unittest_target_file(workspace, raw, django=django)
            if fpath is None:
                continue
            try:
                tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            except (OSError, UnicodeError, SyntaxError):
                continue
            for node in tree.body:
                if not isinstance(node, ast.ClassDef) or (cls_filter and node.name != cls_filter):
                    continue
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                        available_samples.append(f"{mod_label}.{node.name}.{item.name}")
                        if len(available_samples) >= 15:
                            break
                if len(available_samples) >= 15:
                    break

    hint = (
        f"unittest/runtests.py does not support pytest boolean k={expr!r}. "
        "Target compatible test class(es)/method(s) explicitly via "
        "lf.test.run(targets=['tests/.../test_file.py::ClassName::test_method']) "
        "or pass a positive substring k='pattern'."
    )
    if available_samples:
        hint += " Available tests: " + ", ".join(available_samples)
    return [], hint


def _ended(path: Path) -> bool:
    """Check only the tail of the progress file for pytest_sessionfinish."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 256))
            last = handle.read().splitlines()
        return bool(last) and json.loads(last[-1])[1] == "end"
    except (OSError, ValueError, IndexError, TypeError):
        return False


def _progress(path: Path) -> dict[str, Any]:
    """What a stopped pytest run had done: counts, failed tests, the test it was in, and the files and tests it did not finish."""
    counts = {"passed": 0, "failed": 0, "skipped": 0}
    files, failed, current, since, entered, left, ended = [], {}, "", 0.0, 0.0, {}, False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            when, kind, value, *reason = json.loads(line)
        except ValueError:  # the last line may be cut
            continue
        if kind == "files":
            if value:
                files = value
        elif kind == "tests":
            if reason and isinstance(value, str):
                left[value] = dict.fromkeys(reason[0])
            else:
                left[""] = dict.fromkeys(value)
        elif kind == "start":
            prev_file, _, prev_test = current.partition("::")
            cur_file, _, cur_test = value.partition("::")
            if cur_file != prev_file:
                entered = when
            before = prev_test.partition("[")[0]
            if prev_file and (cur_file != prev_file or before != cur_test.partition("[")[0]):
                left.get(prev_file, {}).pop(before, None)
            current, since = value, when
        elif kind == "end":
            ended = True
        else:
            counts[kind] += 1
            if kind == "failed":
                failed.setdefault(value, "".join(reason))
    name, now = current.partition("::")[0], time.time()
    return {**counts, "failed_tests": list(failed.items())[:20], "left": list(left.get(name, ())), "current": current, "ended": ended, "silent": round(now - since) if current else 0,
            "file_seconds": round(now - entered) if current else 0, "unfinished": files[files.index(name):] if name in files else files}


def _use_progress(digest: TestDigest, reached: dict[str, Any]) -> str:
    """Put the results of a stopped run into its digest, and say how to go on."""
    digest.unfinished = reached["unfinished"]
    current, silent = reached["current"], reached["silent"]
    if not current:
        return "\n[It was still loading the test files. Choose fewer of them.]" if not digest.unfinished else ""
    if reached["ended"]:
        if not (digest.passed or digest.failed or digest.skipped):
            digest.passed, digest.failed, digest.skipped = reached["passed"], reached["failed"], reached["skipped"]
        return ("\n[All tests had finished, but the pytest process did not end. "
                "A thread or a child process that is still running keeps it alive.]")
    digest.passed, digest.failed, digest.skipped = reached["passed"], reached["failed"], reached["skipped"]
    hanging = silent >= HANGING
    # Slow tests say nothing against the change. A run of the whole suite stays unusable, because its first files may have nothing to do with it.
    digest.errors = int(hanging or not (digest.passed or digest.failed) or digest.scope == "all")
    digest.failure_groups = [FailureGroup("StoppedRun", test.partition("::")[0],
                                          "\n".join(reason.splitlines()[-9:])[-1300:] if index < 5 and reason else
                                          "failed before the time limit; run it alone for its traceback", test)
                             for index, (test, reason) in enumerate(reached["failed_tests"])]
    if hanging:
        digest.failure_groups.append(FailureGroup("NoResult", current.partition("::")[0], f"no result after {silent}s", current))
    rest, left = digest.unfinished[1:], reached["left"]
    return (f"\n[Until then {digest.passed} passed and {digest.failed} failed. "
            + (f"{current} gave no result for {silent}s, so it may hang. " if hanging else
               f"It was in {current.partition('::')[0]}, which had taken {reached['file_seconds']}s. ")
            + (f"Not finished in that file: {', '.join(left[:20])}{f' (+{len(left) - 20} more)' if len(left) > 20 else ''}. " if left else "")
            + (f"Not run: {', '.join(rest[:12])}{f' (+{len(rest) - 12} more)' if len(rest) > 12 else ''}. " if rest else "")
            + "The same call would stop again: run what is missing separately, and only the part of the slow file that matters.]")


def _use_crash(digest: TestDigest, reached: dict[str, Any], status: int) -> str:
    """Put what is known into the digest of a run whose process was gone before pytest could report anything."""
    digest.passed, digest.failed, digest.skipped, digest.errors = reached["passed"], reached["failed"], reached["skipped"], 1
    cause = (f"was killed by signal {-status}" + (", usually because of the 1 GB memory limit" if status == -9 else "")
             if status < 0 else f"ended with exit code {status}")
    current = reached["current"]
    digest.failure_groups = [FailureGroup("CrashedRun", current.partition("::")[0], f"the pytest process {cause} in this test", current)]
    return (f"[INCOMPLETE: the pytest process {cause} in {current}, so the later tests did not run. Until then {digest.passed} passed and "
            f"{digest.failed} failed{': ' + ', '.join(test for test, _ in reached['failed_tests']) if digest.failed else ''}.]\n")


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
        status, output, seconds = self._execute(args, timeout, pytest=pytest, cancelled=cancelled)
        if pytest and status == 4 and (addopts := addopts_without_missing_plugins(output, args)) is not None:
            status, output, more = self._execute(["-o", f"addopts={addopts}", *args], max(1, int(timeout - seconds)),
                                                 pytest=True, cancelled=cancelled)
            seconds += more
        return status, output, seconds

    def _execute(self, args: list[str], timeout: int, *, pytest: bool,
                 cancelled: Event | None) -> tuple[int, str, float]:
        """Run tests in the read-only workspace, or in a temporary writable copy when they write into the project."""
        known = self.run_dir / "tests-write-into-project"
        status, output, seconds = 1, "", 0.0
        suite = pytest or args[0] != "-c"  # unittest and Django's runner too; the import check never starts in the copy
        if not (suite and known.exists()):
            status, output, seconds = self._start(args, timeout, self.workspace, pytest=pytest, cancelled=cancelled)
            # A plugin may ignore the read-only error for its folder, and then crash pytest when it saves its file there.
            crashed = pytest and f"No such file or directory: '{self.workspace}/" in output and not PYTEST_SUMMARY.search(output)
            if status in (0, 124, 130) or not (crashed or READ_ONLY.search(output)):
                return status, output, seconds
            if timeout - seconds < 5:
                if suite:
                    known.touch()  # so that the next run starts in the copy
                return status, output + NO_TIME_FOR_COPY, seconds
        copy = self.run_dir / f"project-{uuid4().hex}"
        try:
            began = time.monotonic()
            if self._copy_workspace(copy):
                left = max(1, int(timeout - seconds - (time.monotonic() - began)))
                again, text, _ = self._start(args, left, copy, pytest=pytest, cancelled=cancelled)
                seconds += time.monotonic() - began
                if suite:
                    known.touch()
                if again == 124 and output and _passed(text) <= _passed(output):  # otherwise the copy got further
                    output += NO_TIME_FOR_COPY
                else:
                    note = "[These tests write into the project folder, so they ran in a temporary copy of it.]\n"
                    status, output = again, note + text.replace(str(copy), str(self.workspace))
            elif not output:
                status, output, seconds = self._start(args, timeout, self.workspace, pytest=pytest, cancelled=cancelled)
        finally:
            shutil.rmtree(copy, ignore_errors=True)
        return status, output, seconds

    def _copy_workspace(self, target: Path) -> bool:
        """Copy the project without version control and environments; False when it is too large or cannot be copied."""
        files = size = 0
        for folder, folders, names in os.walk(self.workspace):
            left_out = _not_copied(folder, folders)
            folders[:] = [name for name in folders if name not in left_out]
            files += len(names)
            for name in names:
                try:
                    size += os.lstat(os.path.join(folder, name)).st_size
                except OSError:
                    return False
            if files > MAX_COPY_FILES or size > MAX_COPY_BYTES:
                return False
        try:
            shutil.copytree(self.workspace, target, symlinks=True, ignore=_not_copied)
        except OSError:
            return False
        return True

    def _start(self, args: list[str], timeout: int, folder: Path, *, pytest: bool,
               cancelled: Event | None) -> tuple[int, str, float]:
        started = time.monotonic()
        temp = self.run_dir / "tmp"
        temp.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPYCACHEPREFIX": str(self.run_dir / "pycache"),
               "TMPDIR": str(temp), "TEMP": str(temp), "TMP": str(temp)}
        src = Path(folder) / "src"
        # src/logging.py and the like would replace the standard library and stop Python itself.
        layout = [str(src)] if src.is_dir() and not {p.stem for p in src.iterdir()} & sys.stdlib_module_names else []
        if not pytest:
            # A script such as tests/runtests.py puts only its own folder on sys.path, unlike "python -m pytest".
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [
                str(folder), *(layout if args[:2] == ["-m", "unittest"] else []), env.get("PYTHONPATH", "")]))
        elif layout:
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [*layout, env.get("PYTHONPATH", "")]))
        # A project that sets "--cov" by default would write .coverage and reports into the read-only workspace and stop there.
        progress = self.run_dir / f"progress-{uuid4().hex}.jsonl"
        if pytest:
            plugins = self.run_dir / "plugins"
            plugins.mkdir(exist_ok=True)
            (plugins / "lf_progress_writer.py").write_text(PROGRESS_PLUGIN, encoding="utf-8")
            env["LF_PROGRESS"] = str(progress)
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [env.get("PYTHONPATH", ""), str(plugins)]))
        no_cov = ["--no-cov"] if pytest and importlib.util.find_spec("pytest_cov") else []
        command = [sys.executable, *(["-m", "pytest", "-p", "lf_progress_writer", *no_cov, "--color=no", "-rfE"] if pytest else []), *args]
        process = subprocess.Popen(command,
                                   cwd=folder, env=env, start_new_session=os.name == "posix",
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
        try:
            if status != 130 and progress.is_file() and (status == 124 or not _ended(progress)):
                reached = _progress(progress)
                if status == 124 or reached["current"] and not reached["ended"]:
                    output += b"\n" + PROGRESS_LINE.encode() + json.dumps(reached).encode() + b"\n"
        except (OSError, ValueError):
            pass
        progress.unlink(missing_ok=True)
        return status, ESCAPES.sub("", output.decode("utf-8", errors="replace")).replace("\r\n", "\n"), time.monotonic() - started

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
        driver = SMOKE_DRIVER
        status, output, _ = self._command(["-c", driver, *modules], 25, pytest=False)
        if status and status != 3:  # 3: the project is read-only here and too large for a copy, so nothing is known against the change
            blob = self.blobs.put(output, kind="smoke", turn_id=self.turn_id)
            reason = next((line for line in reversed(output.splitlines()) if line.strip()), "")[:300]
            raise RuntimeError(f"Smoke imports failed (exit {status}, log {blob}): {reason}")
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
                    if name.lower() in _PROBE_EXCLUDED_DIRS or name.startswith(".") or is_named_environment(entry.path):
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
        pytest_ok = _pytest_installed()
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
        if not _pytest_installed() and not (self.workspace / "tests" / "runtests.py").is_file():
            self.detected_runner = "unittest"
            self.last_collection_warning = "pytest is not installed here, so lf.test.run uses unittest"
            return 0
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

    def _unittest_folder(self) -> list[str]:
        """Where "unittest discover" has to look: it does not enter a tests folder that is not a package."""
        for name in ("tests", "test"):
            if (self.workspace / name).is_dir():
                return ["-s", name, "-t", "." if (self.workspace / name / "__init__.py").is_file() else name]
        return []

    def _missing_files(self, targets: list[str] | None) -> list[str]:
        """Targets whose test file does not exist. A label such as ``app.tests.TestX`` is not a file."""
        django = (self.workspace / "tests" / "runtests.py").is_file()
        roots = [self.workspace, self.workspace / "tests"] if django or not _pytest_installed() else [self.workspace]
        return [t for t in targets or [] if (name := str(t).partition("::")[0]).endswith(".py") and not name.startswith("-")
                and (self.workspace / name).resolve().is_relative_to(self.workspace)
                and not any((root / name).exists() for root in roots)]

    def _missing_note(self, missing: list[str], others: bool) -> str:
        names = list(dict.fromkeys(str(t).partition("::")[0] for t in missing))
        files: dict[str, str] = {}
        until = time.monotonic() + 1.5
        for folder, folders, found in os.walk(self.workspace):
            if time.monotonic() > until:  # a hint is not worth more
                break
            folders[:] = [f for f in folders if not f.startswith(".") and f not in _PROBE_EXCLUDED_DIRS]
            for name in found:
                path = (Path(folder) / name).relative_to(self.workspace).as_posix()
                if name.endswith(".py") and _is_actual_test_file(path):
                    files.setdefault(name, path)
        near = []
        for name in names[:10]:
            wanted = name.rpartition("/")[2]
            stem = wanted.rpartition(".")[0].removeprefix("test_").removesuffix("_test")
            pieces = {stem[i:i + size] for size in (2, 4) for i in range(len(stem) - size + 1)}
            alike = (heapq.nlargest(200, files, key=lambda n: sum(len(piece) for piece in pieces if piece in n))  # a comparison is slow
                     if len(files) > 200 else files)
            near += [files[n] for n in difflib.get_close_matches(wanted, alike, n=3, cutoff=0.6)]
        return (f"[{NO_SUCH_TEST_FILE}: {', '.join(names)}. " + ("Only the other targets ran." if others else "No test ran.")
                + (f" Similar files: {', '.join(dict.fromkeys(near))}." if near else "") + "]\n")

    def _run(self, targets: list[str] | None, k: str | None, maxfail: int, timeout: int, revision: str, turn: str,
             *args: Any, **kwargs: Any) -> TestDigest:
        missing = self._missing_files(targets) if kwargs.get("scope", "all") != "affected" else []
        found = [t for t in targets or [] if t not in missing]
        note = self._missing_note(missing, bool(found)) if missing else ""
        if missing and not found:
            digest = TestDigest(revision, "selected", 0, 0, 1, 0, 0.0, only_missing_files=True,
                                full_log_blob_id=self.blobs.put(note, kind="pytest", turn_id=turn))
        else:
            digest = self._run_tests(found or targets, k, maxfail, timeout, revision, turn, *args, **kwargs)
        if missing:  # pytest would not run the others either
            digest.filtered_log = note + digest.filtered_log
        digest.targets, digest.k_expr = [str(t) for t in found or targets or []], k or ""
        if digest.unfinished and not (digest.failed or digest.errors):  # the others still have to run
            digest.targets = [t for t in digest.targets if not any(
                name == t.partition("::")[0] or name.startswith(t.rstrip("/") + "/") for name in digest.unfinished)]
        return digest

    def _run_tests(self, targets: list[str] | None, k: str | None, maxfail: int, timeout: int,
                   revision: str, turn: str, cancelled: Event | None = None,
                   *, scope: str = "all", modified: list[str] | None = None) -> TestDigest:
        if maxfail < 1 or timeout < 1:
            raise ValueError("Invalid pytest maxfail or timeout")
        maxfail, timeout = min(maxfail, 50), min(timeout, 120)
        if scope not in ("all", "affected", "selected"):
            raise ValueError(f"Unsupported pytest scope: {scope!r}")

        django = (self.workspace / "tests" / "runtests.py").is_file()
        if (django or not _pytest_installed()) and scope != "affected":
            if not targets and django:
                msg = (
                    "Django repo detected (tests/runtests.py): pass targeted test file(s) or "
                    "label(s) via lf.test.run(targets=['tests/.../test_x.py'])."
                )
                candidates = suggest_candidate_tests(self.workspace, modified, limit=5) if modified else []
                if candidates:
                    msg += "\nSuggested targeted test files: " + ", ".join(candidates)
                return TestDigest(
                    revision,
                    "selected",
                    0,
                    0,
                    1,
                    0,
                    0.0,
                    filtered_log=msg,
                )
            labels = [_django_target_to_label(self.workspace, t, django=django) for t in targets or []]
            run_args = labels
            if k:
                run_args, k_error = _resolve_unittest_k(self.workspace, targets or [], labels, k, django=django)
                if k_error:
                    return TestDigest(
                        revision,
                        "selected",
                        0,
                        0,
                        1,
                        0,
                        0.0,
                        filtered_log=k_error,
                    )
            if django:
                command = ["tests/runtests.py", "--parallel=1", "--verbosity=2", *run_args]
            elif targets:
                command = ["-m", "unittest", "-v", *run_args]
            else:
                command = ["-m", "unittest", "discover", "-v", *run_args, *self._unittest_folder()]
            status, log, elapsed = self._command(
                command,
                timeout,
                pytest=False,
                cancelled=cancelled,
            )
            blob = self.blobs.put(log, kind="pytest", turn_id=turn, meta={"exit_code": status, "runner": "django_runtests" if django else "unittest"})
            digest = _parse_unittest_output(log, status, revision, "selected" if targets or k else "all", elapsed, blob, self.workspace)
            digest.filtered_log = filter_pytest_log(
                log,
                obs_archive_dir=self.obs_archive_dir,
                turn_id=turn,
            )
            if not django:
                digest.filtered_log = f"[pytest is not installed here, so the tests ran with unittest]\n{digest.filtered_log}"
            if status == 124:
                digest.filtered_log = f"[test run stopped after its {timeout}s time limit]\n{digest.filtered_log}"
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
            if paths:  # one test file that needs a missing package must not keep the others from running
                args.append("--continue-on-collection-errors")
            has_spec_smoke = (self.workspace / ".lowforge" / "spec_smoke_test.py").is_file()
            if not paths and has_spec_smoke:
                args.extend(["-o", f"norecursedirs={SPEC_SMOKE_NORECURSEDIRS}"])
                run_targets = ["."]
            elif ".lowforge/spec_smoke_test.py" in run_targets:
                args.extend(["-o", f"norecursedirs={SPEC_SMOKE_NORECURSEDIRS}"])
            effective_scope = "selected" if paths or k else "all"

        status, log, elapsed = self._command([*args, "--", *run_targets], timeout, cancelled=cancelled)
        if status in (3, 4) or (status == 2 and (not xml.exists() or "Warning" in log)) or (
                status == 1 and re.search(r"(?m)^ERROR [^\s:]+\.py\b", log) and re.search(r"(?m)^E\s+\S*Warning\b", log)):
            xml.unlink(missing_ok=True)
            status, log, retry_elapsed = self._command(
                ["-W", "default", "-o", "filterwarnings=default", *args, "--", *run_targets],
                timeout,
                cancelled=cancelled,
            )
            elapsed += retry_elapsed
        before, sep, after = log.rpartition("\n" + PROGRESS_LINE)
        reached_data = None
        if sep:
            raw, _, more = after.partition("\n")
            try:
                candidate = json.loads(raw)
            except ValueError:
                candidate = None
            if isinstance(candidate, dict) and {"current", "passed", "failed", "skipped", "ended"} <= candidate.keys():
                reached_data = candidate
                log = before + more
                if candidate["failed_tests"]:  # so that they are compared with the original project
                    log += "\n=== short test summary info ===\n" + "".join(f"FAILED {test}\n" for test, _ in candidate["failed_tests"])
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
        if only_missing_fixtures(digest):
            digest.filtered_log = ("[These tests need a fixture that does not exist here, usually from a pytest plugin that is not "
                                   "installed. They say nothing about your change: run other tests.]\n" + digest.filtered_log)
        if status == 124:
            note = _use_progress(digest, reached_data) if reached_data else ""
            digest.filtered_log = f"[test run stopped after its {timeout}s time limit]{note}\n{digest.filtered_log}"
        elif reached_data:
            digest.filtered_log = _use_crash(digest, reached_data, status) + digest.filtered_log
        elif stopped := re.search(r"^!+ stopping after (\d+) failures !+$", log, re.M):
            digest.filtered_log = (
                f"[INCOMPLETE: pytest stopped after {stopped[1]} failures; the remaining tests did NOT run and may fail too. "
                f"If these failures are unrelated to your change, exclude them with k='not ...'{'' if int(stopped[1]) >= 50 else ' or pass maxfail=50'}.]\n"
                f"{digest.filtered_log}"
            )
        if NO_TIME_FOR_COPY.strip() in log:
            digest.only_missing_files = bool(digest.failure_groups) and all(READ_ONLY.search(group.traceback) for group in digest.failure_groups)
            digest.filtered_log = NO_TIME_FOR_COPY.lstrip() + digest.filtered_log
        return digest

    def run(self, targets: list[str] | None = None, k: str | None = None,
            maxfail: int = 50, timeout: int = 45,
            *, scope: str = "all", modified: list[str] | None = None) -> TestDigest:
        # A py_repl call ends after 120 s at the latest; a test run that reaches that point loses its log.
        result = self._run(targets, k, maxfail, min(timeout, MAX_RUN_SECONDS), self.revision, self.turn_id,
                           scope=scope, modified=modified)
        self.completed.append(result)
        return result

    def start(self, targets: list[str] | None = None, k: str | None = None) -> str:
        job = uuid4().hex
        cancelled = Event()
        with self._lock:
            if len(self._jobs) >= 16:
                raise ValueError("Too many uncollected pytest jobs")
            future = self._executor.submit(self._run, targets, k, 50, MAX_RUN_SECONDS, self.revision, self.turn_id, cancelled)
            self._jobs[job] = (future, cancelled)
        return job

    def jobs(self) -> list[str]:
        with self._lock:
            return list(self._jobs)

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
