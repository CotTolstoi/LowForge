"""Synchronous host-side syntax and bug-rule checks for edited files."""
from __future__ import annotations

import ast
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

RUFF_BUG_RULES = "E9,F63,F7,F82,B006,B007,B015"


def _numbered_context(text: str, center_line: int | None, radius: int = 5) -> str:
    lines = text.splitlines()
    if not lines:
        return ""
    anchor = max(1, min(len(lines), center_line or 1))
    start = max(1, anchor - radius)
    end = min(len(lines), anchor + radius)
    return "\n".join(f"{n}|{lines[n - 1]}" for n in range(start, end + 1))


def syntax_check(name: str, text: str) -> dict[str, Any] | None:
    """Validate Python source in memory; return structured error with ±5 context lines or None."""
    if not name.endswith(".py"):
        return None
    try:
        tree = ast.parse(text, filename=name)
        compile(tree, name, "exec")
    except (SyntaxError, IndentationError, ValueError) as error:
        lineno = getattr(error, "lineno", None)
        return {
            "path": name,
            "line": lineno,
            "error": str(error),
            "context": _numbered_context(text, lineno, radius=5),
        }
    return None


def ruff_available() -> bool:
    """Return True when the ruff CLI binary is available on PATH."""
    return bool(shutil.which("ruff"))


def ruff_check(root: Path, paths: list[str], timeout: float = 5.0) -> dict[str, Any]:
    """Run isolated ruff bug-only rules on changed Python files. Always non-blocking."""
    resolved_root = Path(root).resolve()
    py_paths: list[str] = []
    for rel in paths:
        if not rel.endswith(".py"):
            continue
        candidate = (resolved_root / rel).resolve()
        try:
            if candidate.is_relative_to(resolved_root) and candidate.is_file():
                py_paths.append(rel)
        except OSError:
            continue

    if not py_paths:
        return {"ok": True, "available": ruff_available(), "status": "ok", "diagnostics": []}

    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        return {"ok": True, "available": False, "status": "unavailable", "diagnostics": []}

    cmd = [
        ruff_bin,
        "check",
        "--isolated",
        "--no-cache",
        "--select",
        RUFF_BUG_RULES,
        "--output-format",
        "json",
        "--",
        *py_paths,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=resolved_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": True, "available": True, "status": "timeout", "diagnostics": []}
    except OSError:
        return {"ok": True, "available": True, "status": "error", "diagnostics": []}

    raw_output = (proc.stdout or "").strip()
    if not raw_output:
        status = "ok" if proc.returncode == 0 else "error"
        return {"ok": True, "available": True, "status": status, "diagnostics": []}

    try:
        parsed = json.loads(raw_output)
    except json.JSONDecodeError:
        return {"ok": True, "available": True, "status": "error", "diagnostics": []}

    if not isinstance(parsed, list):
        return {"ok": True, "available": True, "status": "error", "diagnostics": []}

    diagnostics: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or "")
        try:
            rel_path = Path(filename).resolve().relative_to(resolved_root).as_posix()
        except (OSError, ValueError):
            rel_path = filename.replace("\\", "/")
        loc = item.get("location") or {}
        diagnostics.append({
            "path": rel_path,
            "line": loc.get("row"),
            "col": loc.get("column"),
            "code": item.get("code"),
            "message": str(item.get("message") or ""),
        })

    return {
        "ok": not diagnostics,
        "available": True,
        "status": "ok",
        "diagnostics": diagnostics,
    }
