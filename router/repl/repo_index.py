"""Deterministic, bounded host-side Python repository outline."""
from __future__ import annotations

import ast
import builtins
import keyword
from pathlib import Path
import re

MAX_REPO_INDEX_CHARS = 4000
_EXCLUDED_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
                 ".ruff_cache", "test", "tests", "testing", "__tests__"}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_CODE_SPAN = re.compile(r"(?<!`)`([^`\r\n]+)`(?!`)")
_METHOD_REFERENCE = re.compile(r"([A-Z][A-Za-z0-9]*)\.([A-Za-z_]\w*)(?:\([^\r\n]*\))?")
_FUNCTION_REFERENCE = re.compile(r"(?:(?:[a-z_][a-z0-9_]*\.)+([a-z_][a-z0-9_]*)(?:\([^\r\n]*\))?|([a-z_][a-z0-9_]*)\([^\r\n]*\))")
_PLAIN_REFERENCE = re.compile(
    r"(?<![\w.])(?:(?:[a-z_][a-z0-9_]*\.)*([A-Z][A-Za-z0-9]*)\.([a-z_][a-z0-9_]*)\b(?!\.\w)"
    r"|(?:[a-z_][a-z0-9_]*\.)*([a-z_][a-z0-9_]*)(?=\())")
_IGNORED_FUNCTIONS = set(dir(builtins)) | set(keyword.kwlist) | {"pytest"}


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


def _production_trees(root: Path):
    root = Path(root).resolve()
    for path in sorted(root.rglob("*.py"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root)
        if _excluded(relative) or not path.is_file() or path.is_symlink():
            continue
        name = relative.as_posix()
        try:
            tree = ast.parse(path.read_bytes(), filename=name)
        except (OSError, UnicodeError, SyntaxError, ValueError, RecursionError):
            tree = None
        yield name, tree


def build_repo_ast_index(root: Path, max_chars: int = MAX_REPO_INDEX_CHARS) -> str:
    """Return a sorted outline of source paths, public declarations and class methods."""
    cap = min(MAX_REPO_INDEX_CHARS, max(0, int(max_chars)))
    if cap == 0:
        return ""
    lines: list[str] = []
    for name, tree in _production_trees(root):
        if tree is None:
            lines.append(f"{name}: [AST unavailable]")
            continue
        lines.append(name + ":")
        for node in tree.body:
            if isinstance(node, _FUNCTIONS):
                lines.append("  " + _signature(node))
            elif isinstance(node, ast.ClassDef):
                bases = "(" + ", ".join(ast.unparse(base) for base in node.bases) + ")" if node.bases else ""
                lines.append(f"  class {node.name}{bases}:")
                methods = [child for child in node.body
                           if isinstance(child, _FUNCTIONS)]
                lines.extend("    " + _signature(method) for method in methods)
    outline = "\n".join(lines)
    if len(outline) <= cap:
        return outline
    marker = "\n[repository AST index truncated]"
    if cap <= len(marker):
        return marker[:cap]
    return outline[:cap - len(marker)].rstrip() + marker


def _base_name(base: ast.expr) -> str | None:
    if isinstance(base, ast.Subscript):
        base = base.value
    if isinstance(base, ast.Name):
        return base.id
    if isinstance(base, ast.Attribute):
        return base.attr
    return None


def _assignment_targets(node: ast.AST):
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, ast.AnnAssign):
        return [node.target]
    return []


def _target_leaves(target: ast.expr):
    if isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _target_leaves(element)
    elif isinstance(target, ast.Starred):
        yield from _target_leaves(target.value)
    else:
        yield target


def _class_attributes(node: ast.ClassDef) -> set[str]:
    names = {target.id for statement in node.body for assignment in _assignment_targets(statement)
             for target in _target_leaves(assignment) if isinstance(target, ast.Name)}
    for method in node.body:
        if not isinstance(method, _FUNCTIONS):
            continue
        names.add(method.name)
        if method.name not in {"__init__", "__post_init__"}:
            continue
        pending: list[ast.AST] = list(method.body)
        while pending:
            statement = pending.pop()
            if isinstance(statement, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
                continue
            for assignment in _assignment_targets(statement):
                for target in _target_leaves(assignment):
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                        names.add(target.attr)
            pending.extend(ast.iter_child_nodes(statement))
    return names


def _prompt_references(task_prompt: str) -> dict[str, tuple[str | None, str]]:
    references: dict[str, tuple[str | None, str]] = {}

    def record(owner: str | None, name: str) -> None:
        if name not in _IGNORED_FUNCTIONS and not name.startswith(("test_", "__")):
            references[f"{owner}.{name}" if owner else name] = (owner, name)

    def scan_plain(start: int, end: int) -> None:
        for owner, method, function in _PLAIN_REFERENCE.findall(task_prompt, start, end):
            record(owner or None, method or function)

    cursor = 0
    for span in _CODE_SPAN.finditer(task_prompt):
        scan_plain(cursor, span.start())
        cursor = span.end()
        code = span[1].strip()
        if method := _METHOD_REFERENCE.fullmatch(code):
            record(*method.groups())
        elif function := _FUNCTION_REFERENCE.fullmatch(code):
            record(None, function[1] or function[2])
    scan_plain(cursor, len(task_prompt))
    return references


def unmatched_prompt_symbols(root: Path, task_prompt: str) -> list[str]:
    """Check quoted and plain code references against the uncapped production AST."""
    references = _prompt_references(task_prompt)
    if not references:
        return []

    functions: set[str] = set()
    attributes: dict[str, set[str]] = {}
    bases: dict[str, set[str]] = {}
    for _, tree in _production_trees(root):
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, _FUNCTIONS):
                functions.add(node.name)
            elif isinstance(node, ast.ClassDef):
                attributes.setdefault(node.name, set()).update(_class_attributes(node))
                bases.setdefault(node.name, set()).update(
                    name for base in node.bases if (name := _base_name(base)) is not None)

    def has_attribute(owner: str, name: str) -> bool:
        pending = [owner]
        visited: set[str] = set()
        while pending:
            cls = pending.pop()
            if cls in visited:
                continue
            visited.add(cls)
            if name in attributes.get(cls, ()):
                return True
            pending.extend(bases.get(cls, ()))
        return False

    missing = []
    for symbol, (owner, name) in references.items():
        if (owner is None and name not in functions
                or owner in attributes and not has_attribute(owner, name)):
            missing.append(symbol)
            if len(missing) == 8:
                break
    return missing
