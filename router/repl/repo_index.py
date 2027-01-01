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

from .source_text import is_named_environment, read_source, split_lines

MAX_FILE = 1024 * 1024
MAX_REPO_INDEX_CHARS = 4000
MAX_INDEXED_PY_FILES = 2500
MAX_SIGNATURE_CHARS = 600
LAZY_PY_FILE_THRESHOLD = 300
_EXCLUDED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache",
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
_PROMPT_STOPWORDS = {
    "about", "above", "actual", "actually", "after", "again", "against", "already", "also",
    "always", "among", "another", "anyone", "anything", "anywhere", "args", "around", "assert",
    "attribute", "because", "before", "behavior", "behaviour", "being", "below", "between",
    "both", "build", "built", "called", "calling", "calls", "cannot", "case", "cases", "cause",
    "causes", "change", "changed", "changes", "check", "checked", "class", "classes", "clone",
    "code", "comment", "comments", "correctly", "could", "create", "current", "currently",
    "data", "default", "define", "defined", "describe", "description", "detail", "details",
    "different", "does", "doesn", "doing", "done", "down", "during", "each", "either", "else",
    "empty", "enough", "error", "errors", "even", "every", "everything", "example", "examples",
    "except", "exception", "exist", "exists", "expect", "expected", "experiencing", "failing",
    "fails", "failure", "false", "file", "files", "find", "first", "fixed", "fixes", "following",
    "found", "from", "full", "function", "functions", "getting", "given", "gives", "good",
    "great", "happened", "have", "having", "help", "helpful", "here", "however", "http", "https",
    "ideally", "implemented", "import", "imported", "importing", "imports", "include", "including",
    "incorrect", "info", "information", "inside", "instead", "into", "issue", "issues", "item",
    "items", "just", "keep", "know", "kwargs", "large", "last", "later", "least", "left", "less",
    "like", "line", "lines", "list", "listed", "local", "look", "looking", "looks", "made",
    "main", "make", "makes", "many", "maybe", "mean", "means", "method", "methods", "might",
    "minimal", "missing", "mode", "module", "modules", "more", "most", "much", "must", "name",
    "named", "names", "need", "needs", "neither", "never", "next", "none", "normal", "note",
    "nothing", "null", "number", "object", "objects", "only", "open", "other", "others", "output",
    "over", "package", "part", "pass", "passed", "passing", "path", "paths", "perform", "performing",
    "place", "please", "point", "possible", "print", "problem", "produce", "produces", "project",
    "properly", "provide", "provided", "python", "raise", "raised", "raises", "rather", "read",
    "really", "related", "relevant", "repo", "report", "reproduce", "require", "required",
    "requires", "result", "results", "return", "returned", "returning", "returns", "right",
    "running", "runs", "same", "sample", "screenshot", "screenshots", "section", "seems", "self",
    "separate", "several", "should", "show", "shown", "shows", "similar", "simple", "simply",
    "since", "single", "site", "some", "something", "sometimes", "soon", "source", "spec",
    "specific", "start", "state", "statement", "step", "steps", "still", "stop", "string",
    "such", "summary", "support", "supported", "sure", "system", "take", "takes", "task", "test",
    "testing", "tests", "than", "that", "their", "them", "then", "there", "these", "they",
    "thing", "things", "think", "this", "those", "though", "three", "through", "thus", "time",
    "traceback", "tried", "true", "trying", "type", "types", "under", "understand", "unless",
    "until", "used", "user", "using", "usually", "value", "values", "variable", "version",
    "versions", "very", "want", "well", "were", "what", "when", "where", "whether", "which",
    "while", "whose", "will", "with", "within", "without", "word", "work", "working", "works",
    "would", "write", "wrong", "your",
}


def extract_prompt_hint_tokens(text: str, *, max_tokens: int = 64) -> list[str]:
    """Extract general technical identifiers and path/symbol hint tokens from goal text."""
    if not text or max_tokens <= 0:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        tok = raw.strip("`'\".,:;()[]{}<>").lower()
        if len(tok) < 3 or tok in _PROMPT_STOPWORDS or tok.isdigit():
            return
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
        if tok.endswith("s") and len(tok) >= 5:
            stem = tok[:-1]
            if stem not in _PROMPT_STOPWORDS and stem not in seen:
                seen.add(stem)
                tokens.append(stem)
        elif tok.endswith("ed") and len(tok) >= 6:
            stem = tok[:-2]
            if stem not in _PROMPT_STOPWORDS and stem not in seen:
                seen.add(stem)
                tokens.append(stem)

    cleaned = re.sub(r"https?://\S+", " ", text)

    # 0. Issue title (first non-empty line) first so key domain terms are not crowded out.
    first_line = next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), "")
    if first_line:
        for ident in re.findall(r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*\b", first_line):
            add(ident)
            for camel in re.findall(r"[A-Z][a-z0-9]{2,}", ident):
                add(camel)
        for ident in re.findall(r"\b[a-z_][a-z0-9]*_[a-z0-9_]+\b", first_line):
            add(ident)
            for sub in ident.split("_"):
                if len(sub) >= 4:
                    add(sub)
        for word in re.findall(r"\b[A-Za-z][A-Za-z0-9]{3,}\b", first_line):
            add(word)

    # 1. Explicit Python file paths (skip non-Python doc/HTML/shell paths).
    for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z0-9_.-]+)+\.py)\b", cleaned):
        for seg in m.group(1).split("/"):
            if seg.endswith(".py"):
                add(seg[:-3])
            else:
                add(seg)

    # 2. Code spans and Method/Function references.
    for m in _CODE_SPAN.finditer(cleaned):
        span = m.group(1)
        for part in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", span):
            add(part)
            if "_" in part:
                for sub in part.split("_"):
                    add(sub)
            for camel in re.findall(r"[A-Z][a-z0-9]{2,}", part):
                add(camel)

    # 3. CamelCase and snake_case identifiers in prose.
    for ident in re.findall(r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*\b", cleaned):
        add(ident)
        for camel in re.findall(r"[A-Z][a-z0-9]{2,}", ident):
            add(camel)
    for ident in re.findall(r"\b[a-z_][a-z0-9]*_[a-z0-9_]+\b", cleaned):
        add(ident)
        for sub in ident.split("_"):
            if len(sub) >= 4:
                add(sub)
    for ident in re.findall(r"\b[A-Z][a-z]{3,}\b", cleaned):
        add(ident)

    # 4. Remaining plain lowercase technical nouns (e.g. proxy, nominal, blueprint).
    for word in re.findall(r"\b[a-z][a-z0-9]{3,}\b", cleaned):
        add(word)

    return tokens[:max_tokens]


def _compact_file_block(block: str, max_file_chars: int, hint_set: set[str]) -> str:
    """Bound a single file's AST outline block while keeping classes and hinted symbols."""
    if len(block) <= max_file_chars:
        return block
    lines = block.splitlines()
    if len(lines) <= 1:
        return block[:max_file_chars]
    header = lines[0]
    body = lines[1:]
    scored: list[tuple[int, int, str]] = []
    for idx, line in enumerate(body):
        low = line.lower()
        is_top = not line.startswith("    ")
        hint_hit = any(tok in low for tok in hint_set) if hint_set else False
        priority = (0 if hint_hit else 1, 0 if is_top else 1, idx)
        scored.append((priority[0] * 2 + priority[1], idx, line))

    # Select highest-priority lines within budget, then re-emit in declaration order.
    reserve = len(header) + 32
    budget = max(0, max_file_chars - reserve)
    chosen_indices: list[int] = []
    used = 0
    for _prio, idx, line in sorted(scored):
        cost = len(line) + 1
        if used + cost <= budget:
            chosen_indices.append(idx)
            used += cost
    chosen_set = set(chosen_indices)
    kept = [body[i] for i in range(len(body)) if i in chosen_set]
    omitted = len(body) - len(kept)
    out_lines = [header, *kept]
    if omitted > 0:
        out_lines.append(f"  [+{omitted} more symbols]")
    result = "\n".join(out_lines)
    if len(result) > max_file_chars:
        return result[: max(0, max_file_chars - 24)].rstrip() + f"\n  [+{omitted} more symbols]"[:max_file_chars]
    return result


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
    if len(result) > MAX_SIGNATURE_CHARS:
        # Annotated[..., Doc("...")] can make one signature as long as a whole answer: keep the names only.
        args = node.args
        bare = ast.arguments(
            posonlyargs=[ast.arg(a.arg) for a in args.posonlyargs],
            args=[ast.arg(a.arg) for a in args.args],
            vararg=args.vararg and ast.arg(args.vararg.arg),
            kwonlyargs=[ast.arg(a.arg) for a in args.kwonlyargs],
            kw_defaults=[d and ast.Constant(...) for d in args.kw_defaults],
            kwarg=args.kwarg and ast.arg(args.kwarg.arg),
            defaults=[ast.Constant(...) for _ in args.defaults],
        )
        result = f"{prefix} {node.name}({ast.unparse(bare)})"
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

    def scan(abs_dir: str, rel_dir: str) -> None:
        try:
            with os.scandir(abs_dir) as it:
                entries = list(it)
        except OSError:
            return
        dirs = []
        files = []
        for entry in entries:
            if entry.is_symlink():
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            name = entry.name
            if is_dir:
                sub_rel = f"{rel_dir}/{name}" if rel_dir else name
                if allow_paths and any(p.startswith(sub_rel + "/") for p in allow_paths):
                    dirs.append((name, entry.path, sub_rel))
                    continue
                if name.lower() in excluded_dirs or name.startswith(".") or is_named_environment(entry.path):
                    continue
                dirs.append((name, entry.path, sub_rel))
            elif name.endswith(".py"):
                files.append((name, entry.path))

        for name, fpath in files:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if allow_paths and rel in allow_paths:
                found.append((rel, Path(fpath)))
                continue
            rel_parts = rel.split("/")
            if any(part.lower() in excluded_dirs or part.startswith(".") for part in rel_parts[:-1]):
                continue
            if exclude_tests:
                lower = name.lower()
                if lower.startswith((".", "test_")) or lower.endswith("_test.py") or ".test." in lower:
                    continue
            elif name.startswith("."):
                continue
            found.append((rel, Path(fpath)))

        dirs.sort(key=lambda item: item[0])
        for _name, dpath, sub_rel in dirs:
            scan(dpath, sub_rel)

    scan(str(root), "")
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
    candidates = _walk_py_files(root, _EXCLUDED_DIRS, exclude_tests=True)
    if len(candidates) > LAZY_PY_FILE_THRESHOLD:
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


class Matches(list):
    """Search results plus a per-key count of the matches that were left out."""

    def __init__(self, items: Any = ()) -> None:
        super().__init__(items)
        self.omitted: dict[str, int] = {}
        self.unmatched: list[str] = []
        self.literal_fallback: bool = False


class RepoGraph:
    """Task-independent AST dependency graph with PageRank 4k outline and navigation."""

    def __init__(self, root: Path, *, lazy_threshold: int = LAZY_PY_FILE_THRESHOLD) -> None:
        self.root = Path(root).resolve()
        self.lazy_threshold = int(lazy_threshold)
        self.lazy = False
        self._candidate_paths: list[str] = []
        self._parsed_files: set[str] = set()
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
        self._def_index.clear()
        self._blocks.clear()
        self._candidate_paths.clear()
        self._parsed_files.clear()
        candidates = _walk_py_files(self.root, _EXCLUDED_DIRS, exclude_tests=True)
        bounded: list[tuple[str, Path]] = []
        for rel, path in candidates:
            try:
                if path.stat().st_size <= MAX_FILE:
                    bounded.append((rel, path))
            except OSError:
                continue
        if len(bounded) > self.lazy_threshold:
            self.lazy = True
            self._candidate_paths = [rel for rel, _ in bounded]
            self._scores = {rel: 1.0 / (1 + rel.count("/")) for rel in self._candidate_paths}
            return
        self.lazy = False
        for rel, path in bounded:
            self._index_file(rel, path)
            self._parsed_files.add(rel)
        self._recompute_pagerank()

    def _index_file(self, rel: str, abs_path: Path | None = None) -> None:
        target = abs_path if abs_path is not None else (self.root / rel)
        try:
            if target.stat().st_size > MAX_FILE:
                self._remove_file(rel)
                return
            text = read_source(target)
        except (OSError, UnicodeError):
            self._remove_file(rel)
            return
        self._files[rel] = text
        self._lines[rel] = split_lines(text)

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

    def ensure_indexed(self, rel: str) -> None:
        """Lazily parse and register one file's AST symbols without full-repo PageRank."""
        if rel in self._parsed_files:
            return
        target = self.root / rel
        if not target.is_file() or target.is_symlink():
            return
        self._index_file(rel, target)
        if rel in self._files:
            self._parsed_files.add(rel)
            for sym in self._defs.get(rel, ()):
                self._def_index.setdefault(sym.name, set()).add(rel)

    def update(self, changed_paths: list[str]) -> None:
        """Incrementally update modified, added, or deleted Python files and recompute PageRank."""
        if self.lazy:
            candidate_set = set(self._candidate_paths)
            for raw in changed_paths:
                rel = raw.replace("\\", "/")
                while rel.startswith("./"):
                    rel = rel[2:]
                rel_path = Path(rel)
                target = self.root / rel_path
                for name_set in self._def_index.values():
                    name_set.discard(rel)
                self._parsed_files.discard(rel)
                if (
                    not rel
                    or rel_path.suffix != ".py"
                    or _excluded(rel_path)
                    or not target.is_file()
                    or target.is_symlink()
                ):
                    self._remove_file(rel)
                    candidate_set.discard(rel)
                    self._scores.pop(rel, None)
                else:
                    if rel not in candidate_set:
                        candidate_set.add(rel)
                    self._scores[rel] = 1.0 / (1 + rel.count("/"))
                    self._index_file(rel, target)
                    if rel in self._files:
                        self._parsed_files.add(rel)
                        for sym in self._defs.get(rel, ()):
                            self._def_index.setdefault(sym.name, set()).add(rel)
            self._candidate_paths = sorted(candidate_set)
            return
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
                self._parsed_files.discard(rel)
            else:
                self._index_file(rel, target)
                self._parsed_files.add(rel)
        self._recompute_pagerank()

    @property
    def scores(self) -> dict[str, float]:
        return dict(self._scores)

    def ranked_files(self) -> list[str]:
        if self.lazy:
            return sorted(self._candidate_paths, key=lambda p: (-self._scores.get(p, 0.0), p))
        return sorted(self._files.keys(), key=lambda p: (-self._scores.get(p, 0.0), p))

    @staticmethod
    def _path_hint_score(rel: str, hint_tokens: list[str]) -> float:
        if not hint_tokens:
            return 0.0
        p = Path(rel)
        stem = p.stem.lower()
        parts_low = {part.lower() for part in p.parent.parts}
        low_rel = rel.lower()
        score = 0.0
        for tok in hint_tokens:
            if tok == stem:
                score += 5.0
            elif len(tok) >= 4 and (tok in stem or (len(stem) >= 4 and stem in tok)):
                score += 3.0
            elif tok in parts_low:
                score += 2.0
            elif len(tok) >= 5 and tok in low_rel:
                score += 1.0
        return score

    def _render_lazy_outline(self, max_chars: int, *, hint_tokens: list[str] | None = None) -> str:
        if max_chars == 0 or not self._candidate_paths:
            return ""
        pkg_counts: dict[str, int] = {}
        for rel in self._candidate_paths:
            parts = rel.split("/")
            pkg = "/".join(parts[:2]) if len(parts) > 2 else (parts[0] if len(parts) == 2 else ".")
            pkg_counts[pkg] = pkg_counts.get(pkg, 0) + 1
        lines = [
            f"[lazy repo index: {len(self._candidate_paths)} production .py files; "
            "use read_files(symbol_queries=[...]) or read_files(grep_pattern=...) for AST symbols]"
        ]
        lines.append("packages:")
        for pkg, count in sorted(pkg_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:40]:
            lines.append(f"  {pkg}: {count} .py")
        lines.append("modules:")
        tokens = [t.lower() for t in (hint_tokens or []) if t]
        ordered_mods = sorted(
            self._candidate_paths,
            key=lambda p: (-self._path_hint_score(p, tokens) if tokens else 0.0, p.count("/"), p),
        )
        for rel in ordered_mods[:120]:
            lines.append(f"  {rel}")
        outline = "\n".join(lines)
        if len(outline) <= max_chars:
            return outline
        marker = "\n[repository AST index truncated]"
        if max_chars <= len(marker):
            return marker[:max_chars]
        return outline[: max_chars - len(marker)].rstrip() + marker

    def render_outline(
        self,
        target_tokens: int = 4000,
        *,
        chars_per_token: float = 4.0,
        hint_tokens: list[str] | None = None,
        query_text: str | None = None,
        max_file_chars: int = 2200,
    ) -> str:
        """Pack PageRank- and hint-ordered bounded AST signatures into ~target_tokens."""
        max_chars = max(0, int(target_tokens * chars_per_token))
        if max_chars == 0:
            return ""
        tokens: list[str] = []
        seen_tok: set[str] = set()
        for raw in [*(hint_tokens or []), *(extract_prompt_hint_tokens(query_text) if query_text else [])]:
            low = str(raw or "").strip().lower()
            if low and low not in seen_tok:
                seen_tok.add(low)
                tokens.append(low)
        if self.lazy:
            return self._render_lazy_outline(max_chars, hint_tokens=tokens)
        ranked = self.ranked_files()
        if not ranked:
            return ""
        if tokens:
            scored_files: list[tuple[int, float, float, str]] = []
            for p in ranked:
                score = self._path_hint_score(p, tokens)
                defs = self._defs.get(p, ())
                for sym in defs:
                    sname = sym.name.lower()
                    qname = sym.qualname.lower()
                    if any(tok == sname or tok == qname for tok in tokens):
                        score += 6.0
                    elif any(len(tok) >= 4 and (tok in sname or tok in qname) for tok in tokens):
                        score += 2.5
                scored_files.append((0 if score > 0 else 1, -score, -self._scores.get(p, 0.0), p))
            scored_files.sort()
            ranked = [item[3] for item in scored_files]

        adaptive_cap = max(350, max_chars // 24) if len(ranked) > 20 else max_file_chars
        effective_file_cap = min(max(300, int(max_file_chars)), adaptive_cap, max(400, max_chars // 4))
        hint_set = set(tokens)
        blocks = [
            _compact_file_block(self._blocks[p], effective_file_cap, hint_set)
            for p in ranked
            if p in self._blocks
        ]
        if not blocks:
            return ""

        marker = "\n[repository AST index truncated]"
        budget = max_chars - len(marker)
        chosen: list[str] = []
        used = 0
        for blk in blocks:
            sep = 1 if chosen else 0
            if used + sep + len(blk) <= budget:
                chosen.append(blk)
                used += sep + len(blk)
            elif not chosen:
                if max_chars <= len(marker):
                    return marker[:max_chars]
                return blk[: max_chars - len(marker)].rstrip() + marker
            else:
                break

        if len(chosen) == len(blocks):
            full = "\n".join(chosen)
            if len(full) <= max_chars:
                return full
        return "\n".join(chosen) + marker

    def query_symbols(self, queries: list[str], *, max_results: int = 20) -> list[dict[str, Any]]:
        """Return matching symbol definitions with line ranges, signatures, and 1-hop callers.

        Exact matches of every query come before partial matches of any query; the returned list's
        ``omitted`` attribute maps each query to the number of matches that did not fit.
        """
        wanted: list[tuple[str, list[SymbolDef], list[SymbolDef]]] = []
        for query in dict.fromkeys(queries):
            q = re.sub(r"^(?:async\s+def|def|class)\s+", "", str(query or "").strip()).split("(", 1)[0].strip()
            if not q:
                continue
            if self.lazy:
                self._index_candidates(q.rsplit(".", 1)[-1])
            exact: list[SymbolDef] = []
            partial: list[SymbolDef] = []
            ql = q.lower()
            for path in self.ranked_files():
                for sym in self._defs.get(path, ()):
                    if sym.qualname == q or sym.name == q:
                        exact.append(sym)
                    elif ql in sym.qualname.lower():
                        partial.append(sym)
            wanted.append((str(query), exact, partial))
        chosen: list[tuple[str, SymbolDef]] = []
        seen: set[tuple[str, str, int]] = set()
        for column in (1, 2):
            queues = [(row[0], iter(row[column])) for row in wanted]
            while queues and len(chosen) < max_results:
                alive = []
                for query, pending in queues:
                    sym = next((s for s in pending if (s.path, s.qualname, s.start_line) not in seen), None)
                    if sym is None:
                        continue
                    alive.append((query, pending))
                    if len(chosen) < max_results:
                        seen.add((sym.path, sym.qualname, sym.start_line))
                        chosen.append((query, sym))
                queues = alive
        order = {row[0]: index for index, row in enumerate(wanted)}
        chosen.sort(key=lambda item: order[item[0]])
        callers = self._callers({sym.name for _query, sym in chosen})
        results = Matches({
            "query": query,
            "path": sym.path,
            "start_line": sym.start_line,
            "end_line": sym.end_line,
            "qualname": sym.qualname,
            "kind": sym.kind,
            "signature": sym.signature,
            "callers": [path for path in callers.get(sym.name, ()) if path != sym.path][:8],
        } for query, sym in chosen)
        for query, exact, partial in wanted:
            hidden = sum((s.path, s.qualname, s.start_line) not in seen for s in [*exact, *partial])
            if hidden:
                results.omitted[query] = hidden
        results.unmatched = [query for query, exact, partial in wanted if not exact and not partial]
        return results

    def _index_candidates(self, tail: str) -> None:
        """Parse the lazy candidates that declare ``tail``: exact declarations first, then up to 40 partial ones."""
        exact_rx = re.compile(r"(?m)^\s*(?:async\s+def|def|class)\s+" + re.escape(tail) + r"\b")
        partial_rx = re.compile(r"(?m)^\s*(?:async\s+def|def|class)\s+\w*" + re.escape(tail), re.I)
        partial: list[str] = []
        for rel in sorted(self._candidate_paths,
                          key=lambda p: (0 if tail.lower() in p.lower() else 1, p.count("/"), p)):
            if rel in self._parsed_files:
                continue
            text = self._source_text(rel)
            if exact_rx.search(text):
                self.ensure_indexed(rel)
            elif len(partial) < 40 and partial_rx.search(text):
                partial.append(rel)
        for rel in partial:
            self.ensure_indexed(rel)

    def _source_text(self, rel: str) -> str:
        if rel in self._files:
            return self._files[rel]
        target = self.root / rel
        try:
            if target.is_symlink() or target.stat().st_size > MAX_FILE:
                return ""
            return read_source(target)
        except (OSError, UnicodeError):
            return ""

    def _callers(self, names: set[str]) -> dict[str, list[str]]:
        """Files that mention each name; a lazy graph has parsed only a few files, so it scans their text."""
        found: dict[str, list[str]] = {}
        if not names:
            return found
        if not self.lazy:
            for name in names:
                found[name] = sorted(src for src, refs in self._refs.items() if name in refs)
            return found
        rx = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(names))) + r")\b")
        for rel in self._candidate_paths:
            text = self._source_text(rel)
            if rel in self._refs:
                present = names & self._refs[rel].keys()
            else:
                present = {name for name in names if name in text}
                present = present and present & set(rx.findall(text))
            for name in present:
                found.setdefault(name, []).append(rel)
        return found

    def _expand_grep_paths(self, paths: list[str]) -> list[str]:
        targets: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            norm = str(raw or "").replace("\\", "/").strip()
            while norm.startswith("./"):
                norm = norm[2:]
            norm = norm.rstrip("/")
            if not norm or norm == ".":
                candidate = self.root
                rel_prefix = ""
            else:
                parts = Path(norm).parts
                if Path(norm).is_absolute() or ".." in parts or any(p == ".git" for p in parts):
                    continue
                candidate = (self.root / norm)
                try:
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(self.root):
                    continue
                rel_prefix = norm
            if candidate.is_symlink():
                continue
            if candidate.is_file():
                if rel_prefix and rel_prefix not in seen:
                    seen.add(rel_prefix)
                    targets.append(rel_prefix)
                continue
            if not candidate.is_dir():
                continue
            dir_files: list[str] = []
            for base, dirs, names in os.walk(candidate, followlinks=False):
                base_path = Path(base)
                dirs[:] = sorted(
                    d for d in dirs
                    if not (base_path / d).is_symlink()
                    and d.lower() not in _IMPORT_GRAPH_EXCLUDED
                    and not is_named_environment(base_path / d)
                    and not d.startswith(".")
                )
                for fname in sorted(names):
                    if fname.startswith("."):
                        continue
                    fpath = base_path / fname
                    if fpath.is_symlink() or not fpath.is_file():
                        continue
                    try:
                        if fpath.stat().st_size > MAX_FILE:
                            continue
                    except OSError:
                        continue
                    if not (fname.endswith((".py", ".pyi", ".rst", ".md", ".txt", ".cfg", ".ini", ".toml", ".yaml", ".yml", ".json", ".js", ".ts"))):
                        continue
                    rel = fpath.relative_to(self.root).as_posix()
                    dir_files.append(rel)
            for rel in sorted(dir_files):
                if rel not in seen:
                    seen.add(rel)
                    targets.append(rel)
        return targets

    def _scan_grep_targets(
        self,
        rx: re.Pattern[str],
        targets: list[str],
        limit: int,
        *,
        is_test: bool = False,
    ) -> Matches:
        by_file: list[list[dict[str, Any]]] = []
        counts: list[int] = []
        for rel in targets:
            lines = self._lines.get(rel)
            if lines is None:
                lines = split_lines(self._source_text(rel))
            found = []
            total = 0
            for idx, line in enumerate(lines, 1):
                match = rx.search(line)
                if match:
                    total += 1
                    if len(found) >= limit:
                        continue
                    if len(line) > 400:  # e.g. minified code: one line must not use up the whole answer
                        at = max(0, match.start() - 100)
                        line = f"[...]{line[at:at + 300]}[...]"
                    hit: dict[str, Any] = {"path": rel, "line": idx, "text": line}
                    if is_test:
                        hit["is_test"] = True
                    found.append(hit)
            if found:
                by_file.append(found)
                counts.append(total)
        # Share the limit between files, so that one noisy file cannot hide all the others.
        quota = [0] * len(by_file)
        room = max(0, limit)
        while room and any(q < len(f) for q, f in zip(quota, by_file)):
            for index, found in enumerate(by_file):
                if room and quota[index] < len(found):
                    quota[index] += 1
                    room -= 1
        hits = Matches(hit for q, found in zip(quota, by_file) for hit in found[:q])
        hits.omitted = {found[0]["path"]: total - q for q, found, total in zip(quota, by_file, counts) if total > q}
        return hits

    def grep(
        self,
        pattern: str,
        *,
        paths: list[str] | None = None,
        max_hits: int = 50,
        include_tests: bool = True,
        prod_limit: int = 30,
        test_limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search cached production file lines (or specified paths/directories and tests) for pattern."""
        if not pattern:
            return []
        literal = False
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
            literal = True

        if paths:
            targets = self._expand_grep_paths(paths)
            hits = self._scan_grep_targets(rx, targets, max_hits)
            hits.literal_fallback = literal
            return hits

        prod_targets = self.ranked_files()
        effective_prod_limit = min(max_hits, prod_limit) if include_tests else max_hits
        prod_hits = self._scan_grep_targets(rx, prod_targets, effective_prod_limit, is_test=False)
        if not include_tests or test_limit <= 0 or len(prod_hits) >= max_hits:
            prod_hits.literal_fallback = literal
            return prod_hits

        prod_set = set(prod_targets)
        test_targets = [
            rel
            for rel, fpath in _walk_py_files(self.root, _IMPORT_GRAPH_EXCLUDED, exclude_tests=False)
            if rel not in prod_set and ImportGraph.is_test_path(rel) and fpath.stat().st_size <= MAX_FILE
        ]
        rem = min(test_limit, max_hits - len(prod_hits))
        test_hits = self._scan_grep_targets(rx, test_targets, rem, is_test=True)
        hits = Matches([*prod_hits, *test_hits])
        hits.omitted = {**prod_hits.omitted, **test_hits.omitted}
        hits.literal_fallback = literal
        return hits


def build_pagerank_repo_map(root: Path, target_tokens: int = 4000) -> str:
    """Build a deterministic, task-independent PageRank repo outline bounded to ~target_tokens."""
    return RepoGraph(root).render_outline(target_tokens=target_tokens)


_IMPORT_GRAPH_EXCLUDED = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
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

    def _register_nested_package(self, rel: str) -> None:
        """Name libs/core/pkg/mod.py "pkg.mod" too when libs/core is not a package, as in a monorepo."""
        parts = Path(rel).with_suffix("").parts
        start = len(parts) - 1
        while start > 0 and "/".join([*parts[:start], "__init__.py"]) in self._all_files:
            start -= 1
        if start == 0 or start == len(parts) - 1 or self.is_test_path(rel):
            return
        name = parts[start:-1] if parts[-1] == "__init__" else parts[start:]
        self._mod_to_path.setdefault(".".join(name), rel)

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
        for rel, _ in candidates:
            self._register_nested_package(rel)

        for rel, path in candidates:
            try:
                tree = ast.parse(read_source(path), filename=rel)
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

    def dependent_tests(self, modified_paths: list[str], *, nearest_first: bool = False) -> list[str]:
        """Return test files transitively depending on modified_paths: sorted, or the most direct importers first."""
        queue: list[str] = []
        visited: set[str] = set()
        for raw in modified_paths:
            norm = raw.replace("\\", "/").lstrip("./")
            if norm and norm not in visited:
                visited.add(norm)
                queue.append(norm)

        tests: dict[str, None] = {}
        idx = 0
        while idx < len(queue):
            cur = queue[idx]
            idx += 1
            if self.is_test_path(cur) and cur in self._all_files:
                tests[cur] = None
            for dep in sorted(self._reverse_deps.get(cur, ())):
                if dep not in visited:
                    visited.add(dep)
                    queue.append(dep)
        return list(tests) if nearest_first else sorted(tests)
