"""Deterministic pre-Turn-1 classification and safety guards for ExecutionProfile.LITE."""
from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
import textwrap
from pathlib import Path
from typing import Any

from ..schemas import ExecutionProfile, flag_enabled
from .repo_index import _prompt_references
from .source_text import is_named_environment

UNSAFE_IMPORT_ROOTS = frozenset({
    "subprocess",
    "socket",
    "ctypes",
    "requests",
    "httpx",
    "docker",
    "paramiko",
    "urllib3",
    "aiohttp",
    "multiprocessing",
    "pty",
    "fcntl",
})

UNSAFE_CALL_NAMES = frozenset({
    "os.system",
    "os.popen",
    "os.execv",
    "os.execve",
    "os.execvp",
    "os.spawnl",
    "os.spawnv",
    "os.fork",
    "eval",
    "exec",
    "__import__",
})

_EXCLUDED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".lowforge"}
_PATH_HINT_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.py)\b")
_MULTIPHASE_RE = re.compile(r"(?im)^(?:#{1,3}\s*(?:phase|stage)\s+[12]|\s*(?:phase|stage)\s+[12]\s*:)")
LITE_MAX_TOTAL_FILES = 50
LITE_MAX_PY_FILES = 30


def _call_dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    parts.reverse()
    return ".".join(parts)


def scan_python_unsafe(text: str) -> list[str]:
    """Detect env-dependent or potentially unsafe imports/calls via AST."""
    if not text or not text.strip():
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return ["syntax_unparseable"]

    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in UNSAFE_IMPORT_ROOTS:
                    hits.append(f"import:{root}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in UNSAFE_IMPORT_ROOTS:
                hits.append(f"import:{root}")
        elif isinstance(node, ast.Call):
            dotted = _call_dotted_name(node.func)
            if dotted in UNSAFE_CALL_NAMES:
                hits.append(f"call:{dotted}")
    return sorted(set(hits))


def scan_actions_unsafe(actions: list[dict[str, Any]], workspace_root: Path | None = None,
                        changed_paths: list[str] | None = None) -> list[str]:
    """Scan newly proposed/committed Python files for unsafe markers before host pytest."""
    hits: list[str] = []
    if workspace_root is not None and changed_paths is not None:
        for rel in changed_paths:
            if not rel.endswith(".py"):
                continue
            target = workspace_root / rel
            if target.is_file():
                try:
                    hits.extend(scan_python_unsafe(target.read_text(encoding="utf-8-sig")))
                except (OSError, UnicodeError):
                    hits.append("unreadable_patch")
        return sorted(set(hits))

    for act in actions:
        if not isinstance(act, dict):
            continue
        path = str(act.get("path") or "")
        if not path.endswith(".py"):
            continue
        for key in ("content", "new"):
            val = act.get(key)
            if isinstance(val, str) and val.strip():
                hits.extend(scan_python_unsafe(textwrap.dedent(val)))
    return sorted(set(hits))


def _count_workspace_files(workspace: Path, limit: int) -> int:
    root = Path(workspace).resolve()
    count = 0
    for base, dirs, names in os.walk(root, followlinks=False):
        base_path = Path(base)
        dirs[:] = [
            d for d in dirs
            if not (base_path / d).is_symlink()
            and d.lower() not in _EXCLUDED_DIRS
            and not is_named_environment(base_path / d)
            and not d.startswith(".")
        ]
        for name in names:
            if name.startswith("."):
                continue
            fp = base_path / name
            if fp.is_symlink() or not fp.is_file():
                continue
            count += 1
            if count >= limit:
                return count
    return count


def _workspace_py_files(workspace: Path) -> list[str]:
    root = Path(workspace).resolve()
    result: list[str] = []
    for base, dirs, names in os.walk(root, followlinks=False):
        base_path = Path(base)
        dirs[:] = sorted(
            d for d in dirs
            if not (base_path / d).is_symlink()
            and d.lower() not in _EXCLUDED_DIRS
            and not is_named_environment(base_path / d)
            and not d.startswith(".")
        )
        for name in sorted(names):
            if not name.endswith(".py") or name.startswith("."):
                continue
            fp = base_path / name
            if fp.is_symlink() or not fp.is_file():
                continue
            result.append(fp.relative_to(root).as_posix())
    return sorted(result)


def _workspace_local_roots(workspace: Path, py_files: list[str]) -> set[str]:
    roots: set[str] = set()
    for rel in py_files:
        parts = Path(rel).parts
        if not parts:
            continue
        if parts[0] == "src" and len(parts) > 1:
            roots.add(Path(parts[1]).stem)
        else:
            roots.add(Path(parts[0]).stem)
    return roots


def missing_third_party_imports(workspace: Path, paths: list[str]) -> list[str]:
    """Return third-party imports not resolvable in the current host Python environment."""
    py_files = _workspace_py_files(workspace)
    local_roots = _workspace_local_roots(workspace, py_files)
    stdlib = getattr(sys, "stdlib_module_names", frozenset())
    missing: list[str] = []
    checked: set[str] = set()

    for rel in paths:
        target = workspace / rel
        if not target.is_file() or target.suffix != ".py":
            continue
        try:
            tree = ast.parse(target.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            roots: list[str] = []
            if isinstance(node, ast.Import):
                roots.extend(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                roots.append(node.module.split(".")[0])
            for root in roots:
                if not root or root in checked or root in local_roots or root in stdlib or root == "pytest":
                    continue
                checked.add(root)
                if importlib.util.find_spec(root) is None:
                    missing.append(root)
    return sorted(missing)


def localize_target_files(workspace: Path, task_prompt: str) -> list[str]:
    """Identify 1-3 likely target files from explicit path hints or prompt symbol matches."""
    py_files = _workspace_py_files(workspace)
    by_norm = {p: p for p in py_files}
    by_name: dict[str, list[str]] = {}
    for p in py_files:
        by_name.setdefault(Path(p).name, []).append(p)

    matched: list[str] = []
    for hint in _PATH_HINT_RE.findall(task_prompt or ""):
        norm = hint.replace("\\", "/").lstrip("./")
        if norm in by_norm and norm not in matched:
            matched.append(norm)
        elif Path(norm).name in by_name and len(by_name[Path(norm).name]) == 1:
            candidate = by_name[Path(norm).name][0]
            if candidate not in matched:
                matched.append(candidate)

    refs = _prompt_references(task_prompt or "")
    if refs and len(matched) < 3:
        sym_names = {name for _owner, name in refs.values()} | {owner for owner, _ in refs.values() if owner}
        for rel in py_files:
            if rel in matched:
                continue
            try:
                text = (workspace / rel).read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                continue
            if any(re.search(rf"\b(?:def|class)\s+{re.escape(sym)}\b", text) for sym in sym_names):
                matched.append(rel)
                if len(matched) >= 3:
                    break
    return matched


def _count_loc(workspace: Path, paths: list[str]) -> int:
    total = 0
    for rel in paths:
        try:
            total += len((workspace / rel).read_text(encoding="utf-8-sig").splitlines())
        except (OSError, UnicodeError):
            total += 10_000
    return total


def classify(
    workspace: Path,
    task_prompt: str,
    project: dict[str, Any],
) -> tuple[ExecutionProfile, list[str]]:
    """Deterministically select LITE or STANDARD before Turn 1 with zero LLM calls."""
    if not flag_enabled("LOWFORGE_LITE"):
        return ExecutionProfile(mode="standard", reason="feature_flag_disabled"), []
    if project.get("execution_profile", "auto") == "standard":
        return ExecutionProfile(mode="standard", reason="project_forced_standard"), []
    # Condition 3: trusted workspace & explicit opt-in for host venv checks.
    if project.get("lite_host_checks") is not True:
        return ExecutionProfile(mode="standard", reason="lite_host_checks_disabled"), []

    # Condition 4: short prompt and no multi-phase specification.
    prompt = str(task_prompt or "")
    if len(prompt) > 1500 or project.get("benchmark_stages") or _MULTIPHASE_RE.search(prompt):
        return ExecutionProfile(mode="standard", reason="prompt_too_large_or_multiphase"), []

    if _count_workspace_files(workspace, limit=LITE_MAX_TOTAL_FILES + 1) > LITE_MAX_TOTAL_FILES:
        return ExecutionProfile(mode="standard", reason="repo_too_large_for_lite"), []

    # Condition 1: <=5 modules (<500 LOC) OR 1-3 localized files (<300 LOC).
    all_py = _workspace_py_files(workspace)
    non_test_py = [p for p in all_py if not (Path(p).name.startswith("test_") or "/tests/" in f"/{p}")]
    if not all_py or not non_test_py:
        return ExecutionProfile(mode="standard", reason="no_python_sources"), []
    if len(all_py) > LITE_MAX_PY_FILES:
        return ExecutionProfile(mode="standard", reason="repo_too_large_for_lite"), []
    localized = localize_target_files(workspace, prompt)

    preload_paths: list[str] = []
    if len(non_test_py) <= 5 and _count_loc(workspace, all_py) < 500:
        preload_paths = (localized or non_test_py)[:3]
    elif 1 <= len(localized) <= 3 and _count_loc(workspace, localized) < 300:
        preload_paths = localized
    else:
        return ExecutionProfile(mode="standard", reason="scope_exceeds_lite_threshold"), []

    # Condition 2: no unsafe/env-dependent markers and all third-party imports exist on host.
    scan_targets = list(dict.fromkeys([*all_py[:5], *preload_paths])) if len(non_test_py) <= 5 else preload_paths
    for rel in scan_targets:
        try:
            text = (workspace / rel).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return ExecutionProfile(mode="standard", reason="unreadable_source"), []
        unsafe = scan_python_unsafe(text)
        if unsafe:
            return ExecutionProfile(mode="standard", reason=f"unsafe_marker:{unsafe[0]}"), []

    missing = missing_third_party_imports(workspace, scan_targets)
    if missing:
        return ExecutionProfile(mode="standard", reason=f"missing_host_import:{missing[0]}"), []

    return ExecutionProfile(mode="lite", reason="micro_task_qualified"), preload_paths
