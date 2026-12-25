"""Workspace-bounded Python code inspection."""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any


class AstTools:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        self._revision = ""
        self._cache: dict[Path, tuple[tuple[int, int], ast.Module]] = {}

    def set_revision(self, revision: str) -> None:
        if revision != self._revision:
            self._cache.clear()
            self._revision = revision

    def _path(self, path: str) -> Path:
        source = (self.workspace / path).resolve()
        if not source.is_relative_to(self.workspace) or source.suffix != ".py":
            raise ValueError("Expected a Python path within the workspace")
        return source

    def _tree(self, path: str) -> ast.Module:
        source = self._path(path)
        info = source.stat()
        signature = (info.st_mtime_ns, info.st_size)
        cached = self._cache.get(source)
        if cached is None or cached[0] != signature:
            if info.st_size > 2_000_000:
                raise ValueError("Python source exceeds the AST size limit")
            tree = ast.parse(source.read_bytes(), filename=path)
            self._cache[source] = (signature, tree)
            return tree
        return cached[1]

    def _paths(self, pattern: str = "**/*.py") -> list[str]:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError("Expected a workspace relative glob")
        return [item.relative_to(self.workspace).as_posix() for item in sorted(self.workspace.glob(pattern))
                if item.suffix == ".py" and item.is_file()
                and item.resolve().is_relative_to(self.workspace)
                and not any(part.startswith(".") or part == "__pycache__"
                            for part in item.relative_to(self.workspace).parts)]

    def _mentions(self, path: str, name: str) -> bool:
        """Cheap test that saves parsing (and caching) every file of a large repository."""
        return name.encode() in self._path(path).read_bytes()

    def outline(self, path: str) -> list[dict[str, Any]]:
        return [{"name": node.name, "kind": type(node).__name__, "line": node.lineno,
                 "end_line": node.end_lineno} for node in ast.walk(self._tree(path))
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]

    def symbol(self, name: str, path: str | None = None) -> list[dict[str, Any]]:
        matches: list[dict[str, Any]] = []
        for source in ([path] if path else self._paths()):
            try:
                if path is None and not self._mentions(source, name):
                    continue
                matches.extend({**entry, "path": source} for entry in self.outline(source) if entry["name"] == name)
            except (SyntaxError, OSError):
                if path:
                    raise
        return matches

    def imports(self, path: str) -> list[dict[str, Any]]:
        return [{"line": node.lineno, "statement": ast.unparse(node)}
                for node in ast.walk(self._tree(path)) if isinstance(node, (ast.Import, ast.ImportFrom))]

    def callers(self, name: str, glob: str = "**/*.py") -> list[dict[str, Any]]:
        result = []
        for path in self._paths(glob):
            try:
                if not self._mentions(path, name):
                    continue
                tree = self._tree(path)
            except (SyntaxError, OSError):
                continue
            parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                function = node.func
                if not ((isinstance(function, ast.Name) and function.id == name)
                        or (isinstance(function, ast.Attribute) and function.attr == name)):
                    continue
                parent = parents.get(node)
                while parent is not None and not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    parent = parents.get(parent)
                result.append({"path": path, "line": node.lineno,
                               "caller": parent.name if parent is not None else "<module>"})
        return result
