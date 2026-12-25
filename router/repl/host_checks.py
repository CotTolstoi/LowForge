"""Synchronous host-side syntax and bug-rule checks for edited files."""
from __future__ import annotations

import ast
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .source_text import split_lines

RUFF_BUG_RULES = "E9,F63,F7,F82,B006,B007,B015"


def _numbered_context(text: str, center_line: int | None, radius: int = 5) -> str:
    lines = split_lines(text)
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
                candidate.read_bytes().decode("utf-8")  # ruff reads nothing else, even with a coding comment
                py_paths.append(rel)
        except (OSError, UnicodeError):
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


def is_typed_project(root: Path) -> bool:
    """Return True when root shows explicit type-checking configuration or py.typed markers."""
    resolved = Path(root).resolve()
    if (resolved / "py.typed").is_file() or (resolved / "pyrefly.toml").is_file() or (resolved / "mypy.ini").is_file() or (resolved / ".mypy.ini").is_file():
        return True
    src = resolved / "src"
    if src.is_dir():
        for child in src.iterdir():
            if child.is_dir() and (child / "py.typed").is_file():
                return True
    pyproject = resolved / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="replace")
            if "[tool.pyrefly]" in text or "[tool.mypy]" in text:
                return True
        except OSError:
            pass
    return False


def pyrefly_check(root: Path, paths: list[str], timeout: float = 0.3) -> dict[str, Any]:
    """Optional non-blocking pyrefly basic check (300 ms timeout) on typed Python projects."""
    resolved_root = Path(root).resolve()
    py_paths = [rel for rel in paths if rel.endswith(".py") and (resolved_root / rel).is_file()]
    pyrefly_bin = shutil.which("pyrefly")
    if not is_typed_project(resolved_root):
        return {"ok": True, "available": bool(pyrefly_bin), "status": "skipped_untyped", "diagnostics": []}
    if not py_paths:
        return {"ok": True, "available": bool(pyrefly_bin), "status": "ok", "diagnostics": []}
    if not pyrefly_bin:
        return {"ok": True, "available": False, "status": "unavailable", "diagnostics": []}

    cmd = [pyrefly_bin, "check", "--mode", "basic", "--output-format", "json", *py_paths]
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
        return {"ok": True, "available": True, "status": "ok" if proc.returncode == 0 else "error", "diagnostics": []}
    try:
        parsed = json.loads(raw_output)
    except json.JSONDecodeError:
        return {"ok": True, "available": True, "status": "error", "diagnostics": []}
    errors = parsed.get("errors", []) if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
    diags = [item for item in errors if isinstance(item, dict)][:32]
    return {"ok": not diags, "available": True, "status": "ok", "diagnostics": diags}
