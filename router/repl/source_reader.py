"""Host-side source reads with dedup registry, diff mode, and safe obs_archive access."""
from __future__ import annotations

import difflib
import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Any

from ..workspace import linked, safe
from .source_text import is_named_environment, read_source, split_lines

READ_BUDGET = 32_000
_SAFE_ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DIR_LIST_SKIP = {
    ".git", ".hg", ".svn", ".venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "node_modules",
}
_DIR_LIST_CAP = 80


def _omitted_note(hits: Any, what: str, advice: str) -> str:
    """Say what a capped search left out; silence would read as "there is nothing else"."""
    omitted = getattr(hits, "omitted", None) or {}
    if not omitted:
        return ""
    names = ", ".join(f"{name} (+{count})" for name, count in list(omitted.items())[:12])
    more = f" and {len(omitted) - 12} more" if len(omitted) > 12 else ""
    return f"[{sum(omitted.values())} more matches not shown, by {what}: {names}{more}. {advice}]\n"


def _format_directory_listing(name: str, path: Path, root: Path) -> str:
    """Return a bounded sorted directory listing for workspace directories."""
    norm = name.replace("\\", "/").strip().rstrip("/") or "."
    resolved_root = Path(root).resolve()
    dirs: list[str] = []
    files: list[str] = []
    try:
        entries = list(path.iterdir())
    except OSError as error:
        raise ValueError(f"Cannot list {name}: {type(error).__name__}") from error
    for entry in entries:
        ename = entry.name
        if ename in _DIR_LIST_SKIP or ename.startswith(".") or entry.is_symlink() or is_named_environment(entry):
            continue
        try:
            if not entry.resolve().is_relative_to(resolved_root):
                continue
            if entry.is_dir():
                dirs.append(f"  {ename}/\n")
            elif entry.is_file():
                files.append(f"  {ename}\n")
        except OSError:
            continue
    items = [*sorted(dirs), *sorted(files)]
    total = len(items)
    shown = items[:_DIR_LIST_CAP]
    body = "".join(shown) if shown else "  (empty)\n"
    if total > _DIR_LIST_CAP:
        body += f"  [+{total - _DIR_LIST_CAP} more entries]\n"
    return f"--- dir: {norm}/ ({total} entries) ---\n{body}"


def _line_hash(line: str) -> str:
    return hashlib.blake2s(line.rstrip().encode("utf-8"), digest_size=1).hexdigest()


def _format_lines(lines: list[str], start: int, end: int, line_style: str = "plain") -> list[str]:
    if line_style == "hash":
        return [f"{n}:{_line_hash(lines[n - 1])}|{lines[n - 1]}\n" for n in range(start, end + 1)]
    return [f"{n}|{lines[n - 1]}\n" for n in range(start, end + 1)]


def _resolve_obs_archive(obs_archive_dir: Path | None, name: str) -> Path:
    if obs_archive_dir is None:
        raise ValueError("Observation archive directory is not configured")
    if not isinstance(name, str) or "\\" in name or ":" in name or any(ord(c) < 32 for c in name):
        raise ValueError("Invalid observation archive path")
    posix = PurePosixPath(name)
    if posix.is_absolute() or len(posix.parts) != 3 or posix.parts[:2] != (".lowforge", "obs_archive"):
        raise ValueError("Observation archive path must match .lowforge/obs_archive/<file>")
    filename = posix.parts[2]
    if filename in ("", ".", "..") or not _SAFE_ARCHIVE_NAME.fullmatch(filename):
        raise ValueError("Unsafe observation archive filename")
    base = Path(obs_archive_dir).resolve()
    if linked(base):
        raise ValueError("Observation archive directory cannot be a symlink or junction")
    candidate = base / filename
    if linked(candidate):
        raise ValueError("Observation archive entry cannot be a symlink or junction")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError("Observation archive path escaped archive directory")
    return resolved


def _is_virtual_obs_archive(name: str) -> bool:
    norm = name.replace("\\", "/")
    return norm == ".lowforge/obs_archive" or norm.startswith(".lowforge/obs_archive/")


def _changed_line_ratio(old_text: str, new_text: str) -> float:
    old_lines = split_lines(old_text)
    new_lines = split_lines(new_text)
    total = max(1, len(old_lines), len(new_lines))
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    unchanged = sum(size for _, _, size in matcher.get_matching_blocks())
    return (total - unchanged) / total


def read_files(
    root: Path,
    paths: list[str] | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    *,
    registry: Any = None,
    force: bool = False,
    turn: int = 0,
    epoch: int = 0,
    workspace_rev: str = "",
    line_style: str = "plain",
    obs_archive_dir: Path | None = None,
    symbol_queries: list[str] | None = None,
    grep_pattern: str | None = None,
    repo_graph: Any = None,
) -> str:
    unique_paths = list(dict.fromkeys(paths or []))
    resolved: list[tuple[str, Path, bool]] = []
    for name in unique_paths:
        if _is_virtual_obs_archive(name):
            resolved.append((name, _resolve_obs_archive(obs_archive_dir, name), True))
        else:
            resolved.append((name, safe(root, name), False))

    sections: list[str] = []
    omitted: list[str] = []
    continuation = ""
    reserve = len(repr(unique_paths)) + 512

    if symbol_queries or grep_pattern:
        from .repo_index import RepoGraph

        graph = repo_graph if repo_graph is not None else RepoGraph(root)
        if symbol_queries:
            matches = graph.query_symbols(symbol_queries)
            sym_lines = ["--- symbol_queries ---\n"]
            if not matches:
                sym_lines.append("(no top-level or class-level definitions outside test directories; try grep_pattern)\n")
            else:
                for item in matches:
                    callers = ", ".join(item["callers"]) if item["callers"] else "none"
                    sym_lines.append(
                        f"{item['path']}:{item['start_line']}-{item['end_line']} | "
                        f"{item['qualname']} | {item['signature']} | callers: [{callers}]\n"
                    )
                if matches.unmatched:
                    sym_lines.append(f"(no top-level or class-level definition outside test directories: {', '.join(matches.unmatched)}; "
                                     "a base class may define it, or try grep_pattern)\n")
            sym_lines.append(_omitted_note(matches, "query", "Use Class.method or fewer queries."))
            sym_sec = "".join(sym_lines)
            available = READ_BUDGET - sum(map(len, sections)) - reserve
            if len(sym_sec) <= available:
                sections.append(sym_sec)
            elif available > 64:
                sections.append(sym_sec[: available - 18].rstrip() + "\n[truncated]\n")

        if grep_pattern:
            scope_paths = [name for name, _p, is_arc in resolved if not is_arc] or None
            hits = graph.grep(grep_pattern, paths=scope_paths)
            if scope_paths is None:
                prod_hits = [h for h in hits if not h.get("is_test")]
                test_hits = [h for h in hits if h.get("is_test")]
                grep_lines = [f"--- grep: {grep_pattern} ---\n"]
                if not prod_hits and not test_hits:
                    grep_lines.append("(no grep matches)\n")
                else:
                    if prod_hits:
                        for hit in prod_hits:
                            grep_lines.append(f"{hit['path']}:{hit['line']}|{hit['text']}\n")
                    else:
                        grep_lines.append("(no production grep matches)\n")
                    if test_hits:
                        grep_lines.append(f"--- grep (tests): {grep_pattern} ---\n")
                        for hit in test_hits:
                            grep_lines.append(f"{hit['path']}:{hit['line']}|{hit['text']}\n")
            else:
                grep_lines = [f"--- grep: {grep_pattern} ---\n"]
                if not hits:
                    grep_lines.append("(no grep matches)\n")
                else:
                    for hit in hits:
                        grep_lines.append(f"{hit['path']}:{hit['line']}|{hit['text']}\n")
            absent = [name for name, path, is_arc in resolved if not is_arc and not path.exists()]
            if absent:
                grep_lines.append(f"(not searched, no such file or directory: {', '.join(absent)})\n")
            if getattr(hits, "literal_fallback", False):
                grep_lines.append("(invalid regex; searched as literal text)\n")
            if start_line or end_line:
                grep_lines.append("(start_line/end_line are ignored together with grep_pattern)\n")
            grep_lines.append(_omitted_note(hits, "file", "Narrow grep_pattern or paths to see them."))
            grep_sec = "".join(grep_lines)
            available = READ_BUDGET - sum(map(len, sections)) - reserve
            if len(grep_sec) <= available:
                sections.append(grep_sec)
            elif available > 64:
                sections.append(grep_sec[: available - 18].rstrip() + "\n[truncated]\n")
            if not symbol_queries:
                return "".join(sections)

    for name, path, is_archive in resolved:
        available = READ_BUDGET - sum(map(len, sections)) - reserve
        if not is_archive and path.is_dir():
            listing = _format_directory_listing(name, path, root)
            if len(listing) <= available:
                sections.append(listing)
            elif sections:
                omitted.append(name)
            elif available > 64:
                sections.append(listing[: available - 18].rstrip() + "\n[truncated]\n")
            else:
                omitted.append(name)
            continue
        try:
            if not path.is_file():
                raise ValueError("Expected a regular file")
            raw_text = read_source(path)
        except (OSError, UnicodeError, ValueError) as error:
            reason = (str(error) if type(error) is ValueError else
                      "not UTF-8 text; use open(path, encoding=...) in py_repl" if isinstance(error, UnicodeError) else
                      type(error).__name__)
            if len(resolved) == 1:
                raise ValueError(f"Cannot read {name}: {reason}") from error
            # One bad path must not discard the other files of the same call.
            sections.append(f"--- {name} ---\n(cannot read: {reason})\n")
            continue

        lines = split_lines(raw_text)
        sha256 = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        sha8 = sha256[:8]
        start = start_line or 1
        end = min(end_line or len(lines), len(lines))
        available = READ_BUDGET - sum(map(len, sections)) - reserve
        if start > max(1, len(lines)):
            sections.append(f"--- {name} rev:{sha8} ---\n(start_line={start} is past the end: the file has {len(lines)} lines)\n")
            continue

        # Check ServedFileRegistry deduplication for workspace source files.
        if not is_archive and registry is not None and not force:
            entry = registry.lookup(name)
            if entry is not None and entry.compact_epoch == epoch:
                if entry.sha256 == sha256 and registry.covers(name, start, end):
                    stub = (
                        f"[UNCHANGED_IN_CONTEXT: {name}@rev={sha8}, "
                        f"loaded at turn {entry.loaded_turn}; pass force=true if needed]\n"
                    )
                    if len(stub) <= available:
                        sections.append(stub)
                    else:
                        omitted.append(name)
                    continue
                if (
                    entry.sha256 != sha256
                    and start_line is None
                    and end_line is None
                    and registry.covers_full(name)
                    and _changed_line_ratio(entry.text, raw_text) < 0.35
                ):
                    diff_body = "\n".join(
                        difflib.unified_diff(
                            split_lines(entry.text),
                            lines,
                            fromfile=f"a/{name}@turn{entry.loaded_turn}",
                            tofile=f"b/{name}@rev:{sha8}",
                            n=3,
                            lineterm="",
                        )
                    )
                    diff_section = (
                        f"--- {name} rev:{sha8} (diff vs turn {entry.loaded_turn}) ---\n"
                        + (diff_body + "\n" if diff_body else "")
                    )
                    if len(diff_section) <= available:
                        sections.append(diff_section)
                        registry.register(
                            name,
                            sha256,
                            workspace_rev,
                            turn,
                            [(1, len(lines))],
                            epoch,
                            raw_text,
                        )
                        continue

        header = f"--- {name} rev:{sha8} ---\n"
        numbered = _format_lines(lines, start, end, line_style=line_style)
        section = header + "".join(numbered)

        if len(section) <= available:
            sections.append(section)
            if not is_archive and registry is not None:
                rng = [(start, end)] if end >= start else [(1, 0)]
                registry.register(name, sha256, workspace_rev, turn, rng, epoch, raw_text)
        elif sections:
            omitted.append(name)
        else:
            section = header
            served_end = start - 1
            for n, line in enumerate(numbered, start):
                if len(section) + len(line) > available:
                    if n == start:
                        raise ValueError(f"{name}:{n} exceeds the budget for a single numbered line")
                    continuation = (
                        f"\nremaining_lines: {name}, start_line={n}, end_line={end}. "
                        "Call read_files again, or use symbol_queries / grep_pattern on this file "
                        "to jump directly to target definitions instead of paging linearly.\n"
                    )
                    break
                section += line
                served_end = n
            sections.append(section)
            if not is_archive and registry is not None and served_end >= start:
                registry.register(name, sha256, workspace_rev, turn, [(start, served_end)], epoch, raw_text)

    note = f"\nomitted_due_to_budget: {omitted!r}. Call read_files again for these paths.\n" if omitted else ""
    return "".join(sections) + continuation + note
