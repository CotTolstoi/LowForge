"""Verify the syntax of changed Python sources before the next model turn."""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any


def check_syntax(workspace: Path, changed: list[str]) -> dict[str, object]:
    root = workspace.resolve()
    failures: list[dict[str, Any]] = []
    checked = []
    for name in changed:
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            failures.append({"path": name, "error": "Path is outside the workspace"})
            continue
        if path.suffix != ".py" or not path.is_file():
            continue
        checked.append(name)
        try:
            tree = ast.parse(path.read_bytes(), filename=name)
            compile(tree, name, "exec")
        except (SyntaxError, OSError, ValueError) as error:
            failures.append({"path": name, "error": str(error), "line": getattr(error, "lineno", None)})
    return {"checked": checked, "errors": failures, "ok": not failures}
