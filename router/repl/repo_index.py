"""Deterministic, bounded host-side Python repository outline."""
from __future__ import annotations

import ast
from pathlib import Path

MAX_REPO_INDEX_CHARS = 4000
_EXCLUDED_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
                 ".ruff_cache", "test", "tests", "testing", "__tests__"}


def _excluded(path: Path) -> bool:
    parts = path.parts
    name = path.name.lower()
    return (any(part.lower() in _EXCLUDED_DIRS or part.startswith(".") for part in parts)
            or name.startswith("test_") or name.endswith("_test.py") or ".test." in name)


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    result = f"{prefix} {node.name}({ast.unparse(node.args)})"
    if node.returns is not None:
        result += " -> " + ast.unparse(node.returns)
    return result


def build_repo_ast_index(root: Path, max_chars: int = MAX_REPO_INDEX_CHARS) -> str:
    """Return a sorted outline of source paths, public declarations and class methods."""
    cap = min(MAX_REPO_INDEX_CHARS, max(0, int(max_chars)))
    if cap == 0:
        return ""
    root = Path(root).resolve()
    lines: list[str] = []
    for path in sorted(root.rglob("*.py"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root)
        if _excluded(relative) or not path.is_file() or path.is_symlink():
            continue
        name = relative.as_posix()
        try:
            tree = ast.parse(path.read_bytes(), filename=name)
        except (OSError, UnicodeError, SyntaxError, ValueError, RecursionError):
            lines.append(f"{name}: [AST unavailable]")
            continue
        lines.append(name + ":")
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines.append("  " + _signature(node))
            elif isinstance(node, ast.ClassDef):
                bases = "(" + ", ".join(ast.unparse(base) for base in node.bases) + ")" if node.bases else ""
                lines.append(f"  class {node.name}{bases}:")
                methods = [child for child in node.body
                           if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))]
                lines.extend("    " + _signature(method) for method in methods)
    outline = "\n".join(lines)
    if len(outline) <= cap:
        return outline
    marker = "\n[repository AST index truncated]"
    if cap <= len(marker):
        return marker[:cap]
    return outline[:cap - len(marker)].rstrip() + marker
