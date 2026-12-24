"""Deterministic, bounded host-side Python repository outline."""
from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass
import keyword
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

from ..workspace import MAX_FILE

MAX_REPO_INDEX_CHARS = 4000
MAX_INDEXED_PY_FILES = 2500
_EXCLUDED_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
                 ".ruff_cache", "test", "tests", "testing", "__tests__"}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_CODE_SPAN = re.compile(r"(?<!`)`([^`\r\n]+)`(?!`)")
_METHOD_REFERENCE = re.compile(r"([A-Z][A-Za-z0-9]*)\.([A-Za-z_]\w*)(?:\([^\r\n]*\))?")
_FUNCTION_REFERENCE = re.compile(r"(?:(?:[a-z_][a-z0-9_]*\.)+([a-z_][a-z0-9_]*)(?:\([^\r\n]*\))?|([a-z_][a-z0-9_]*)\([^\r\n]*\))")
_PLAIN_REFERENCE = re.compile(
    r"(?<![\w.])(?:(?:[a-z_][a-z0-9_]*\.)*([A-Z][A-Za-z0-9]*)\.([a-z_][a-z0-9_]*)\b(?!\.\w)"
    r"|(?:[a-z_][a-z0-9_]*\.)*([a-z_][a-z0-9_]*)(?=\())")
_IGNORED_FUNCTIONS = set(dir(builtins)) | set(keyword.kwlist) | {
    "pytest", "dumps", "loads", "sleep", "monotonic", "fromtimestamp", "isoformat", "strftime", "strptime",
}
_IGNORED_QUALIFIERS = {"self", "cls", "super"}
_STDLIB_MODULES = set(getattr(sys, "stdlib_module_names", ()))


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


def _walk_py_files(
    root: Path,
    excluded_dirs: set[str],
    *,
    exclude_tests: bool = False,
    allow_paths: set[str] | None = None,
) -> list[tuple[str, Path]]:
    root = Path(root).resolve()
    found: list[tuple[str, Path]] = []
    for base, dirs, names in os.walk(root, followlinks=False):
        base_path = Path(base)
        rel_base = base_path.relative_to(root)
        next_dirs: list[str] = []
        for d in sorted(dirs):
            dp = base_path / d
            if dp.is_symlink():
                continue
            rel_dir = (rel_base / d).as_posix()
            if allow_paths and any(p.startswith(rel_dir + "/") for p in allow_paths):
                next_dirs.append(d)
                continue
            if d.lower() in excluded_dirs or d.startswith("."):
                continue
            next_dirs.append(d)
        dirs[:] = next_dirs
        for name in sorted(names):
            if not name.endswith(".py"):
                continue
            fp = base_path / name
            if fp.is_symlink() or not fp.is_file():
                continue
            rel = (rel_base / name).as_posix()
            if allow_paths and rel in allow_paths:
                found.append((rel, fp))
                continue
            rel_path = Path(rel)
            if exclude_tests and _excluded(rel_path):
                continue
            if not exclude_tests and any(
                part.lower() in excluded_dirs or part.startswith(".") for part in rel_path.parts
            ):
                continue
            found.append((rel, fp))
    found.sort(key=lambda item: item[0])
    return found


def _production_trees(root: Path):
    root = Path(root).resolve()
    for name, path in _walk_py_files(root, _EXCLUDED_DIRS, exclude_tests=True):
        try:
            if path.stat().st_size > MAX_FILE:
                yield name, None
                continue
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


def _prompt_reference_details(task_prompt: str) -> dict[str, tuple[str | None, str, str | None, bool]]:
    references: dict[str, tuple[str | None, str, str | None, bool]] = {}

    def record(owner: str | None, name: str, qualifier: str | None = None, has_parens: bool = False) -> None:
        if qualifier and (qualifier in _STDLIB_MODULES or qualifier in _IGNORED_QUALIFIERS):
            return
        if name not in _IGNORED_FUNCTIONS and not name.startswith(("test_", "__")):
            references[f"{owner}.{name}" if owner else name] = (owner, name, qualifier, has_parens)

    def scan_plain(start: int, end: int) -> None:
        for owner, method, function in _PLAIN_REFERENCE.findall(task_prompt, start, end):
            record(owner or None, method or function, has_parens=True)

    cursor = 0
    for span in _CODE_SPAN.finditer(task_prompt):
        scan_plain(cursor, span.start())
        cursor = span.end()
        code = span[1].strip()
        has_parens = "(" in code
        if method := _METHOD_REFERENCE.fullmatch(code):
            record(*method.groups(), has_parens=has_parens)
        elif function := _FUNCTION_REFERENCE.fullmatch(code):
            if function[1]:
                prefix = code.split("(", 1)[0].rsplit(".", 1)[0]
                qualifier = prefix.split(".")[0] if prefix else None
                record(None, function[1], qualifier=qualifier, has_parens=has_parens)
            else:
                record(None, function[2], has_parens=has_parens)
    scan_plain(cursor, len(task_prompt))
    return references


def _prompt_references(task_prompt: str) -> dict[str, tuple[str | None, str]]:
    return {
        symbol: (owner, name)
        for symbol, (owner, name, _qual, _parens) in _prompt_reference_details(task_prompt).items()
    }


def unmatched_prompt_symbols(root: Path, task_prompt: str) -> list[str]:
    """Check quoted and plain code references against the uncapped production AST."""
    references = _prompt_reference_details(task_prompt)
    if not references:
        return []

    functions: set[str] = set()
    attributes: dict[str, set[str]] = {}
    bases: dict[str, set[str]] = {}
    param_names: set[str] = set()
    module_names: set[str] = set()
    for rel, tree in _production_trees(root):
        rel_path = Path(rel)
        module_names.add(rel_path.stem)
        module_names.update(rel_path.parts[:-1])
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, _FUNCTIONS):
                functions.add(node.name)
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    param_names.add(arg.arg)
                if node.args.vararg is not None:
                    param_names.add(node.args.vararg.arg)
                if node.args.kwarg is not None:
                    param_names.add(node.args.kwarg.arg)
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
    for symbol, (owner, name, qualifier, has_parens) in references.items():
        if owner is None:
            if name in functions or name in param_names:
                continue
            if qualifier is not None and not has_parens and qualifier not in module_names:
                continue
            missing.append(symbol)
            if len(missing) == 8:
                break
        elif owner in attributes and not has_attribute(owner, name):
            missing.append(symbol)
            if len(missing) == 8:
                break
    return missing


@dataclass(frozen=True)
class SymbolDef:
    name: str
    qualname: str
    kind: str
    path: str
    start_line: int
    end_line: int
    signature: str


class RepoGraph:
    """Task-independent AST dependency graph with PageRank 4k outline and navigation."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self._files: dict[str, str] = {}
        self._lines: dict[str, list[str]] = {}
        self._defs: dict[str, list[SymbolDef]] = {}
        self._refs: dict[str, dict[str, int]] = {}
        self._def_index: dict[str, set[str]] = {}
        self._scores: dict[str, float] = {}
        self._blocks: dict[str, str] = {}
        self._build()

    def _build(self) -> None:
        self._files.clear()
        self._lines.clear()
        self._defs.clear()
        self._refs.clear()
        self._blocks.clear()
        candidates = _walk_py_files(self.root, _EXCLUDED_DIRS, exclude_tests=True)
        if len(candidates) > MAX_INDEXED_PY_FILES:
            candidates.sort(key=lambda item: (item[0].count("/"), item[0]))
            candidates = candidates[:MAX_INDEXED_PY_FILES]
        for rel, path in candidates:
            self._index_file(rel, path)
        self._recompute_pagerank()

    def _index_file(self, rel: str, abs_path: Path | None = None) -> None:
        target = abs_path if abs_path is not None else (self.root / rel)
        try:
            if target.stat().st_size > MAX_FILE:
                self._remove_file(rel)
                return
            text = target.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            self._remove_file(rel)
            return
        self._files[rel] = text
        self._lines[rel] = text.splitlines()

        try:
            tree = ast.parse(text, filename=rel)
        except (SyntaxError, ValueError, RecursionError):
            self._defs[rel] = []
            self._refs[rel] = {}
            self._blocks[rel] = f"{rel}: [AST unavailable]"
            return

        defs: list[SymbolDef] = []
        block_lines: list[str] = [f"{rel}:"]
        for node in tree.body:
            if isinstance(node, _FUNCTIONS):
                sig = _signature(node)
                kind = "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function"
                defs.append(SymbolDef(
                    name=node.name,
                    qualname=node.name,
                    kind=kind,
                    path=rel,
                    start_line=node.lineno,
                    end_line=node.end_lineno or node.lineno,
                    signature=sig,
                ))
                block_lines.append("  " + sig)
            elif isinstance(node, ast.ClassDef):
                bases = "(" + ", ".join(ast.unparse(base) for base in node.bases) + ")" if node.bases else ""
                cls_sig = f"class {node.name}{bases}"
                defs.append(SymbolDef(
                    name=node.name,
                    qualname=node.name,
                    kind="class",
                    path=rel,
                    start_line=node.lineno,
                    end_line=node.end_lineno or node.lineno,
                    signature=cls_sig,
                ))
                block_lines.append(f"  {cls_sig}:")
                for child in node.body:
                    if isinstance(child, _FUNCTIONS):
                        msig = _signature(child)
                        defs.append(SymbolDef(
                            name=child.name,
                            qualname=f"{node.name}.{child.name}",
                            kind="method",
                            path=rel,
                            start_line=child.lineno,
                            end_line=child.end_lineno or child.lineno,
                            signature=msig,
                        ))
                        block_lines.append("    " + msig)

        refs: dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                refs[node.id] = refs.get(node.id, 0) + 1
            elif isinstance(node, ast.Attribute):
                refs[node.attr] = refs.get(node.attr, 0) + 1
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    leaf = alias.name.split(".")[-1]
                    refs[leaf] = refs.get(leaf, 0) + 1
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    refs[alias.name] = refs.get(alias.name, 0) + 1
                if node.module:
                    mod_leaf = node.module.split(".")[-1]
                    refs[mod_leaf] = refs.get(mod_leaf, 0) + 1

        self._defs[rel] = defs
        self._refs[rel] = refs
        self._blocks[rel] = "\n".join(block_lines)

    def _remove_file(self, rel: str) -> None:
        self._files.pop(rel, None)
        self._lines.pop(rel, None)
        self._defs.pop(rel, None)
        self._refs.pop(rel, None)
        self._blocks.pop(rel, None)

    def _recompute_pagerank(self, alpha: float = 0.85, iterations: int = 25) -> None:
        files = sorted(self._files.keys())
        if not files:
            self._def_index = {}
            self._scores = {}
            return

        def_index: dict[str, set[str]] = {}
        for rel in files:
            for sym in self._defs.get(rel, ()):
                def_index.setdefault(sym.name, set()).add(rel)
        self._def_index = def_index

        outgoing: dict[str, dict[str, float]] = {rel: {} for rel in files}
        for src in files:
            for sym_name, num_refs in self._refs.get(src, {}).items():
                targets = def_index.get(sym_name)
                if not targets:
                    continue
                is_compound = ("_" in sym_name) or (any(c.isupper() for c in sym_name) and any(c.islower() for c in sym_name))
                if sym_name.startswith("_") or len(targets) > 5:
                    mul = 0.1
                elif is_compound and len(sym_name) >= 8:
                    mul = 10.0
                else:
                    mul = 1.0
                weight = mul * math.sqrt(num_refs)
                for dst in targets:
                    if dst != src:
                        outgoing[src][dst] = outgoing[src].get(dst, 0.0) + weight

        out_totals = {src: sum(edges.values()) for src, edges in outgoing.items()}
        n = len(files)
        scores = {rel: 1.0 / n for rel in files}
        base = (1.0 - alpha) / n

        for _ in range(iterations):
            dangling = sum(scores[src] for src in files if out_totals[src] == 0.0)
            next_scores = {rel: base + alpha * (dangling / n) for rel in files}
            for src in files:
                total = out_totals[src]
                if total <= 0.0:
                    continue
                share = alpha * scores[src] / total
                for dst, w in outgoing[src].items():
                    next_scores[dst] += share * w
            scores = next_scores
        self._scores = scores

    def update(self, changed_paths: list[str]) -> None:
        """Incrementally update modified, added, or deleted Python files and recompute PageRank."""
        for raw in changed_paths:
            rel = raw.replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            rel_path = Path(rel)
            target = self.root / rel_path
            if (
                not rel
                or rel_path.suffix != ".py"
                or _excluded(rel_path)
                or not target.is_file()
                or target.is_symlink()
            ):
                self._remove_file(rel)
            else:
                self._index_file(rel, target)
        self._recompute_pagerank()

    @property
    def scores(self) -> dict[str, float]:
        return dict(self._scores)

    def ranked_files(self) -> list[str]:
        return sorted(self._files.keys(), key=lambda p: (-self._scores.get(p, 0.0), p))

    def render_outline(self, target_tokens: int = 4000, *, chars_per_token: float = 4.0) -> str:
        """Pack PageRank-ordered AST signatures into ~target_tokens via binary search."""
        max_chars = max(0, int(target_tokens * chars_per_token))
        if max_chars == 0:
            return ""
        ranked = self.ranked_files()
        if not ranked:
            return ""
        blocks = [self._blocks[p] for p in ranked if p in self._blocks]
        if not blocks:
            return ""

        marker = "\n[repository AST index truncated]"

        def render_k(k: int) -> str:
            text = "\n".join(blocks[:k])
            if k < len(blocks):
                text += marker
            return text

        lo, hi = 0, len(blocks)
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if mid == 0:
                best = max(best, 0)
                lo = mid + 1
                continue
            candidate = render_k(mid)
            if len(candidate) <= max_chars:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1

        if best == 0:
            if max_chars <= len(marker):
                return marker[:max_chars]
            return blocks[0][: max_chars - len(marker)].rstrip() + marker
        return render_k(best)

    def query_symbols(self, queries: list[str], *, max_results: int = 20) -> list[dict[str, Any]]:
        """Return matching symbol definitions with line ranges, signatures, and 1-hop callers."""
        results: list[dict[str, Any]] = []
        seen: set[tuple[str, str, int]] = set()
        all_defs = [
            sym
            for path in self.ranked_files()
            for sym in self._defs.get(path, ())
        ]
        for query in queries:
            q = str(query or "").strip()
            if not q:
                continue
            ql = q.lower()
            exact: list[SymbolDef] = []
            partial: list[SymbolDef] = []
            for sym in all_defs:
                if sym.qualname == q or sym.name == q:
                    exact.append(sym)
                elif ql in sym.qualname.lower() or ql in sym.name.lower():
                    partial.append(sym)
            for sym in [*exact, *partial]:
                key = (sym.path, sym.qualname, sym.start_line)
                if key in seen:
                    continue
                seen.add(key)
                callers = sorted(
                    src
                    for src, ref_map in self._refs.items()
                    if src != sym.path and sym.name in ref_map
                )
                results.append({
                    "query": q,
                    "path": sym.path,
                    "start_line": sym.start_line,
                    "end_line": sym.end_line,
                    "qualname": sym.qualname,
                    "kind": sym.kind,
                    "signature": sym.signature,
                    "callers": callers[:8],
                })
                if len(results) >= max_results:
                    return results
        return results

    def grep(
        self,
        pattern: str,
        *,
        paths: list[str] | None = None,
        max_hits: int = 50,
    ) -> list[dict[str, Any]]:
        """Search cached production file lines (or specified paths) for pattern."""
        if not pattern:
            return []
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))

        if paths:
            targets = []
            for raw in paths:
                norm = raw.replace("\\", "/")
                while norm.startswith("./"):
                    norm = norm[2:]
                if norm not in targets:
                    targets.append(norm)
        else:
            targets = self.ranked_files()

        hits: list[dict[str, Any]] = []
        for rel in targets:
            lines = self._lines.get(rel)
            if lines is None:
                target = self.root / rel
                if target.is_file() and not target.is_symlink():
                    try:
                        lines = target.read_text(encoding="utf-8-sig").splitlines()
                    except (OSError, UnicodeError):
                        lines = []
                else:
                    lines = []
            for idx, line in enumerate(lines, 1):
                if rx.search(line):
                    hits.append({"path": rel, "line": idx, "text": line})
                    if len(hits) >= max_hits:
                        return hits
        return hits


def build_pagerank_repo_map(root: Path, target_tokens: int = 4000) -> str:
    """Build a deterministic, task-independent PageRank repo outline bounded to ~target_tokens."""
    return RepoGraph(root).render_outline(target_tokens=target_tokens)


_IMPORT_GRAPH_EXCLUDED = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "node_modules",
}


class ImportGraph:
    """AST import graph for transitive affected-test selection (src/-layout aware)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self._mod_to_path: dict[str, str] = {}
        self._reverse_deps: dict[str, set[str]] = {}
        self._all_files: set[str] = set()
        self._build()

    @staticmethod
    def is_test_path(rel: str) -> bool:
        norm = rel.replace("\\", "/").lstrip("./")
        if norm == ".lowforge/spec_smoke_test.py":
            return True
        p = Path(norm)
        name = p.name.lower()
        parts = {part.lower() for part in p.parts[:-1]}
        return (
            name.startswith("test_")
            or name.endswith("_test.py")
            or bool(parts & {"test", "tests", "testing", "__tests__"})
        )

    def _register_module_aliases(self, rel: str) -> None:
        p = Path(rel)
        if p.suffix != ".py":
            return
        parts = list(p.with_suffix("").parts)
        if not parts:
            return

        variants: list[list[str]] = [parts]
        if parts[0] == "src" and len(parts) > 1:
            variants.append(parts[1:])

        for seq in variants:
            self._mod_to_path.setdefault(".".join(seq), rel)
            if seq[-1] == "__init__" and len(seq) > 1:
                self._mod_to_path.setdefault(".".join(seq[:-1]), rel)

    def _build(self) -> None:
        candidates: list[tuple[str, Path]] = []
        for rel, path in _walk_py_files(
            self.root,
            _IMPORT_GRAPH_EXCLUDED,
            exclude_tests=False,
            allow_paths={".lowforge/spec_smoke_test.py"},
        ):
            try:
                if path.stat().st_size > MAX_FILE:
                    continue
            except OSError:
                continue
            candidates.append((rel, path))
            self._all_files.add(rel)
            self._register_module_aliases(rel)

        for rel, path in candidates:
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
            except (OSError, UnicodeError, SyntaxError, ValueError, RecursionError):
                continue
            pkg_parts = list(Path(rel).parent.parts)
            for node in ast.walk(tree):
                imported_names: list[str] = []
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported_names.append(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        imported_names.append(node.module)
                        for alias in node.names:
                            if alias.name != "*":
                                imported_names.append(f"{node.module}.{alias.name}")
                    elif node.level > 0:
                        trim = node.level - 1
                        if len(pkg_parts) >= trim:
                            anchor = pkg_parts[: len(pkg_parts) - trim]
                            base = [*anchor, *(node.module.split(".") if node.module else [])]
                            if base:
                                imported_names.append(".".join(base))
                                for alias in node.names:
                                    if alias.name != "*":
                                        imported_names.append(".".join([*base, alias.name]))
                for mod_name in imported_names:
                    cur = mod_name
                    while cur:
                        target = self._mod_to_path.get(cur)
                        if target and target != rel:
                            self._reverse_deps.setdefault(target, set()).add(rel)
                            break
                        if "." not in cur:
                            break
                        cur = cur.rsplit(".", 1)[0]

    def dependent_tests(self, modified_paths: list[str]) -> list[str]:
        """Return sorted test files transitively depending on modified_paths."""
        queue: list[str] = []
        visited: set[str] = set()
        for raw in modified_paths:
            norm = raw.replace("\\", "/").lstrip("./")
            if norm and norm not in visited:
                visited.add(norm)
                queue.append(norm)

        tests: set[str] = set()
        idx = 0
        while idx < len(queue):
            cur = queue[idx]
            idx += 1
            if self.is_test_path(cur) and cur in self._all_files:
                tests.add(cur)
            for dep in sorted(self._reverse_deps.get(cur, ())):
                if dep not in visited:
                    visited.add(dep)
                    queue.append(dep)
        return sorted(tests)
