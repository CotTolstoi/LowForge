"""Atomic-per-file, partial-per-batch action application with self-serving diff feedback."""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..workspace import SPEC_SMOKE_PATH, Workspace, _size_limit, atomic, encode_like, linked_part, safe, safe_spec_smoke
from .host_checks import ruff_check, syntax_check
from .source_reader import _line_hash
from .source_text import read_source, split_lines

BATCH_SOFT_LIMIT = 4
REWRITE_LINES = 200  # above this, writing the whole file again costs more than another edit

_UNICODE_TRANS = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201b": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u201e": '"',
    "\u201f": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u2212": "-",
    "\u00a0": " ",
    "\u202f": " ",
    "\u2007": " ",
})


@dataclass(frozen=True)
class SeekResult:
    status: str  # "matched" | "ambiguous" | "no_match"
    start: int = 0
    end: int = 0
    level: str = ""
    count: int = 0
    starts: tuple[int, ...] = ()  # where each match begins, when there are several


def _normalize_unicode_line(line: str) -> str:
    return line.translate(_UNICODE_TRANS).replace("\u2026", "...").strip(" \t")


def seek_sequence(source: str, pattern: str) -> SeekResult:
    """Locate pattern in source via strict 4-level cascade without fuzzy matching."""
    if not pattern:
        return SeekResult(status="no_match")

    first = source.find(pattern)
    if first != -1:
        if source.find(pattern, first + 1) != -1:
            starts = [first]
            while (pos := source.find(pattern, starts[-1] + len(pattern))) != -1:
                starts.append(pos)
            return SeekResult(status="ambiguous", level="exact", count=len(starts), starts=tuple(starts))
        return SeekResult(status="matched", start=first, end=first + len(pattern), level="exact", count=1)

    pat_lines = split_lines(pattern)
    if not pat_lines:
        return SeekResult(status="no_match")

    src_lines_keep = split_lines(source, keepends=True)
    if len(src_lines_keep) < len(pat_lines):
        return SeekResult(status="no_match")

    src_lines = [ln.rstrip("\r\n") for ln in src_lines_keep]
    offsets: list[tuple[int, int, int]] = []
    pos = 0
    for raw_ln, bare_ln in zip(src_lines_keep, src_lines):
        offsets.append((pos, pos + len(bare_ln), pos + len(raw_ln)))
        pos += len(raw_ln)

    pat_trailing_nl = pattern.endswith(("\n", "\r\n"))
    m = len(pat_lines)
    levels: list[tuple[str, Callable[[str], str]]] = [
        ("trailing_ws", lambda s: s.rstrip(" \t")),
        ("trimmed", lambda s: s.strip(" \t")),
        ("unicode", _normalize_unicode_line),
    ]

    for level_name, norm in levels:
        norm_pat = [norm(ln) for ln in pat_lines]
        norm_src = [norm(ln) for ln in src_lines]
        matches: list[tuple[int, int]] = []
        for idx in range(len(norm_src) - m + 1):
            if norm_src[idx : idx + m] == norm_pat:
                start_char = offsets[idx][0]
                end_char = offsets[idx + m - 1][2] if pat_trailing_nl else offsets[idx + m - 1][1]
                matches.append((start_char, end_char))
        if len(matches) == 1:
            return SeekResult(
                status="matched",
                start=matches[0][0],
                end=matches[0][1],
                level=level_name,
                count=1,
            )
        if len(matches) > 1:
            return SeekResult(status="ambiguous", level=level_name, count=len(matches), starts=tuple(m[0] for m in matches))

    return SeekResult(status="no_match")


def _closest_line(text: str, pattern: str) -> tuple[int, str] | None:
    """The line of text where the snippet most likely belongs and first differs, and how."""
    source, wanted = [ln.strip() for ln in split_lines(text)], [ln.strip() for ln in split_lines(pattern)]
    where: dict[str, list[int]] = {}
    for number, line in enumerate(source):
        where.setdefault(line, []).append(number)
    votes: dict[int, float] = {}
    for offset, line in enumerate(wanted):
        found = where.get(line, []) if line else []
        for number in found[:50]:
            votes[number - offset] = votes.get(number - offset, 0) + len(line) / len(found)
    if votes:
        start = max(votes, key=lambda at: (votes[at], -at))
        for offset, line in enumerate(wanted):
            if start + offset >= len(source):
                return len(source), "the file ends before edit.old does"
            if start + offset >= 0 and source[start + offset] != line:
                return start + offset + 1, f"it first differs at line {start + offset + 1}, where edit.old has {line[:200]!r}"
        return max(start, 0) + 1, "edit.old begins before the file does"
    longest = max(wanted, key=len, default="")
    near = difflib.get_close_matches(longest, where, n=1, cutoff=0.6) if longest else []
    return (where[near[0]][0] + 1, f"line {where[near[0]][0] + 1} is the most similar to {longest[:200]!r}") if near else None


def _explain_miss(path: str, text: str, working: str, seek: SeekResult, old: str, new: str) -> tuple[str, int]:
    """Why edit.old did not name one place, and the line of the unchanged file to show."""
    def line_of(position: int) -> int:
        return text.count("\n", 0, position) + 1

    in_file = seek if working == text else seek_sequence(text, old)
    if in_file.status == "matched":
        return ("An earlier edit in this batch already changed the text of edit.old; combine the two edits into one.",
                line_of(in_file.start))
    if seek.status == "ambiguous":
        at = [line_of(pos) for pos in in_file.starts]
        lines = f" (lines {', '.join(map(str, at[:8]))}{', ...' if len(at) > 8 else ''})" if at else ""
        return (f"edit.old matched {seek.count} times at level={seek.level} in {path}{lines}; "
                "add neighbouring lines so that it names one place.", at[0] if at else 1)
    detail = f"edit.old matched 0 times in {path}"
    if len(new.strip()) >= 10 and new.strip() not in old and text.count(new.strip()) == 1:
        at_line = line_of(text.index(new.strip()))
        return f"{detail}, but edit.new is already there at line {at_line}, so this change may already be applied.", at_line
    if (closest := _closest_line(text, old)) is None:
        return f"{detail}, and nothing similar was found. Read the file and copy the exact text.", 1
    return f"{detail}. The closest place is shown in fresh_window: {closest[1]}. Copy the exact text from there.", closest[0]


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def reindent_like(old: str, matched: str, new: str) -> str:
    """Carry the indentation shift between edit.old and the text it matched over to edit.new."""
    pairs = [(_indent(o), _indent(m)) for o, m in zip(split_lines(old), split_lines(matched)) if o.strip()]
    if not pairs or all(o == m for o, m in pairs):
        return new
    first = next((ln for ln in new.splitlines() if ln.strip()), "")
    if pairs[0][0] != pairs[0][1] and _indent(first) == pairs[0][1]:
        return new  # new already uses the file's own indentation
    rest = pairs[1:] or pairs
    o0, m0 = rest[0]
    if m0.endswith(o0) and all(m == m0[: len(m0) - len(o0)] + o for o, m in rest):
        add, cut = m0[: len(m0) - len(o0)], ""
    elif o0.endswith(m0) and all(o == o0[: len(o0) - len(m0)] + m for o, m in rest):
        add, cut = "", o0[: len(o0) - len(m0)]
    else:
        return new
    lines = split_lines(new, keepends=True)
    out = [add + ln.removeprefix(cut) if ln.strip() else ln for ln in lines]
    if out and lines[0].strip() and _indent(lines[0]) == pairs[0][0]:
        out[0] = pairs[0][1] + lines[0].lstrip(" \t")
    return "".join(out)


PLACEHOLDER_PATTERNS = (
    re.compile(r"(?im)^\s*#\s*\.\.\.\s*(?:existing|rest\s+of|remaining|unchanged|omitted)\b.*$"),
    re.compile(r"(?im)^\s*//\s*\.\.\.\s*(?:existing|rest\s+of|remaining|unchanged|omitted)\b.*$"),
    re.compile(r"(?im)^\s*#\s*\.\.\.\s*$"),
)


@dataclass
class FileOutcome:
    path: str
    status: str  # "ok" | "failed"
    code: str | None = None
    retryable: bool = True
    suggestion: str = ""
    fresh_window: str = ""
    diff: str = ""
    note: str = ""
    file_rev: str = ""
    ruff: dict[str, Any] | None = None
    caused_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"path": self.path, "status": self.status}
        if self.status == "ok":
            payload["file_rev"] = self.file_rev
            if self.diff:
                payload["diff"] = self.diff
            if self.note:
                payload["note"] = self.note
            if self.ruff is not None:
                payload["ruff"] = self.ruff
            if self.caused_by:
                payload["caused_by"] = self.caused_by
        else:
            payload["code"] = self.code or "E_INVALID"
            payload["retryable"] = bool(self.retryable)
            if self.suggestion:
                payload["suggestion"] = self.suggestion
            if self.fresh_window:
                payload["fresh_window"] = self.fresh_window
        return payload


@dataclass
class BatchResult:
    outcomes: list[FileOutcome] = field(default_factory=list)
    committed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    workspace_seq: int = 0
    advisory: str = ""
    ruff_report: dict[str, Any] | None = None


def file_rev(text: str) -> str:
    """Short 8-hex content revision for optimistic file locking."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _fresh_window(text: str, center_line: int | None = None, window: int = 20, *, line_style: str = "plain") -> str:
    lines = split_lines(text)
    rev = file_rev(text)
    if not lines:
        return f"rev:{rev} (empty file)"
    half = max(7, window // 2)
    anchor = max(1, min(len(lines), center_line or 1))
    start = max(1, anchor - half)
    end = min(len(lines), start + window - 1)
    if end - start + 1 < min(15, len(lines)):
        start = max(1, end - 14)
    if line_style == "hash":
        numbered = "\n".join(f"{n}:{_line_hash(lines[n - 1])}|{lines[n - 1]}" for n in range(start, end + 1))
    else:
        numbered = "\n".join(f"{n}|{lines[n - 1]}" for n in range(start, end + 1))
    return f"rev:{rev} lines {start}-{end}:\n{numbered}"


def _equal_ends(old: list[str], new: list[str]) -> tuple[int, int]:
    """How many lines are equal at the start and at the end. Comparing long files as a whole takes a minute."""
    shorter, start, end = min(len(old), len(new)), 0, 0
    while start < shorter and old[start] == new[start]:
        start += 1
    while end < shorter - start and old[-1 - end] == new[-1 - end]:
        end += 1
    return start, end


def _compact_diff(path: str, old: str, new: str) -> str:
    old_lines = split_lines(old)
    new_lines = split_lines(new)
    start, end = _equal_ends(old_lines, new_lines)
    start, end = max(0, start - 3), max(0, end - 3)  # the lines that a diff shows around a change
    diff_lines = [re.sub(r"^@@ -(\d+)(.*?) \+(\d+)", lambda m: f"@@ -{int(m[1]) + start}{m[2]} +{int(m[3]) + start}", line)
                  if line.startswith("@@ ") else line for line in difflib.unified_diff(
        old_lines[start:len(old_lines) - end],
        new_lines[start:len(new_lines) - end],
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=3,
        lineterm="",
    )]
    if not diff_lines:
        return ""
    if len(diff_lines) > 80:
        diff_lines = [*diff_lines[:75], f"... ({len(diff_lines) - 75} more diff lines omitted)"]
    return "\n".join(diff_lines)


def _diff_line_ranges(old: str, new: str) -> list[tuple[int, int]]:
    new_lines = split_lines(new)
    if not new_lines:
        return []
    old_lines = split_lines(old)
    first, last = _equal_ends(old_lines, new_lines)
    matcher = difflib.SequenceMatcher(None, old_lines[first:len(old_lines) - last], new_lines[first:len(new_lines) - last])
    ranges: list[tuple[int, int]] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        start = max(1, first + j1 + 1 - 3)
        end = min(len(new_lines), max(start, first + j2 + 3))
        if ranges and start <= ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((start, end))
    return ranges or [(1, min(len(new_lines), 20))]


def _has_new_placeholder(new_text: str, old_text: str) -> str | None:
    for pattern in PLACEHOLDER_PATTERNS:
        for match in pattern.finditer(new_text):
            marker = match.group(0).strip()
            if marker and marker not in old_text:
                return marker
    return None


def _static_imported_modules(text: str) -> set[str]:
    """Return dotted module names statically imported via ast.Import / ast.ImportFrom."""
    modules: set[str] = set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return modules
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
                modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            modules.add(node.module.split(".")[0])
    return modules


def _module_candidates(rel_path: str) -> set[str]:
    p = Path(rel_path)
    if p.suffix != ".py":
        return set()
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return set()
    candidates = {".".join(parts), parts[-1]}
    if len(parts) > 1:
        candidates.add(".".join(parts[-2:]))
    return candidates


def _normalize_rel_path(name: str) -> str:
    norm = name.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_obs_archive_path(name: str) -> bool:
    norm = _normalize_rel_path(name)
    return norm == ".lowforge/obs_archive" or norm.startswith(".lowforge/obs_archive/")


def _invalidate_workspace_cache(workspace: Workspace, name: str) -> None:
    cache = getattr(workspace, "_text_cache", None)
    if isinstance(cache, dict) and name in cache:
        removed = cache.pop(name)
        if hasattr(workspace, "_text_cache_bytes") and len(removed) >= 3:
            workspace._text_cache_bytes = max(0, workspace._text_cache_bytes - int(removed[2]))


def _fail_outcome(
    *,
    path: str,
    code: str,
    retryable: bool,
    suggestion: str,
    current_text: str,
    center_line: int | None,
    failure_counts: dict[str, int],
    was_edit_op: bool,
    registry: Any = None,
    workspace_rev: str = "",
    turn: int = 0,
    epoch: int = 0,
    line_style: str = "plain",
) -> FileOutcome:
    count = failure_counts.get(path, 0) + 1
    failure_counts[path] = count
    if retryable and was_edit_op and count >= 2 and len(split_lines(current_text)) <= REWRITE_LINES:
        suggestion = (
            f"{suggestion} Repeated edit failure ({count}x) on {path}; "
            'switch to type="write" with the complete file content.'
        ).strip()
    window = _fresh_window(current_text, center_line=center_line, line_style=line_style) if current_text else ""
    if registry is not None and current_text:
        lines = split_lines(current_text)
        half = 10
        anchor = max(1, min(len(lines), center_line or 1))
        start = max(1, anchor - half)
        end = min(len(lines), start + 19)
        registry.register_window(
            path,
            hashlib.sha256(current_text.encode("utf-8")).hexdigest(),
            workspace_rev,
            turn,
            [(start, end)],
            epoch,
            current_text,
        )
    return FileOutcome(
        path=path,
        status="failed",
        code=code,
        retryable=retryable,
        suggestion=suggestion,
        fresh_window=window,
    )


def apply_batch(
    workspace: Workspace,
    actions: list[dict[str, Any]],
    *,
    guard: Callable[[list[dict[str, Any]]], Any] | None = None,
    registry: Any = None,
    failure_counts: dict[str, int] | None = None,
    workspace_seq: int = 0,
    workspace_rev: str = "",
    turn: int = 0,
    epoch: int = 0,
    allow_spec_smoke: bool = False,
    batch_soft_limit: int = BATCH_SOFT_LIMIT,
) -> BatchResult:
    """Apply actions atomically per file; commit valid files even when siblings fail."""
    counts = failure_counts if failure_counts is not None else {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for action in actions:
        if not isinstance(action, dict):
            continue
        path = str(action.get("path") or "")
        grouped.setdefault(path, []).append(action)

    advisory = ""
    if len(grouped) > batch_soft_limit:
        advisory = (
            f"Batch touched {len(grouped)} files (soft limit is {batch_soft_limit}); "
            "prefer 3-4 files per submit_actions call."
        )

    outcomes: list[FileOutcome] = []
    committed: list[str] = []
    failed: list[str] = []
    committed_texts: dict[str, str] = {}

    for path, file_actions in grouped.items():
        if not path or _is_obs_archive_path(path):
            outcomes.append(
                FileOutcome(
                    path=path or "<missing>",
                    status="failed",
                    code="E_PROTECTED",
                    retryable=False,
                    suggestion="Writes to .lowforge/obs_archive/* or empty paths are forbidden.",
                )
            )
            failed.append(path or "<missing>")
            continue

        # Validate path & guard per file.
        is_spec_smoke = allow_spec_smoke and _normalize_rel_path(path) == SPEC_SMOKE_PATH
        try:
            if not is_spec_smoke and (link := linked_part(getattr(workspace, "root", None), path)):
                raise ValueError(f"{link} is a symbolic link in the project, so this path cannot be written. "
                                 "Change the file it points to instead.")
            target = safe_spec_smoke(workspace.work) if is_spec_smoke else safe(workspace.work, path)
            if guard is not None and not is_spec_smoke:
                guard(file_actions)
        except ValueError as err:
            outcomes.append(
                FileOutcome(
                    path=path,
                    status="failed",
                    code="E_PROTECTED",
                    retryable=getattr(err, "retryable", False),
                    suggestion=str(err),
                )
            )
            failed.append(path)
            continue

        if path in getattr(workspace, "oversized_skipped", ()):
            outcomes.append(
                FileOutcome(
                    path=path,
                    status="failed",
                    code="E_INVALID",
                    retryable=False,
                    suggestion=f"File is too large to edit (over {_size_limit(path)} bytes, oversized_skipped): {path}",
                )
            )
            failed.append(path)
            continue

        old_text = ""
        existed = target.is_file()
        if existed:
            try:
                old_text = read_source(target)
            except (OSError, UnicodeError) as err:
                outcomes.append(
                    FileOutcome(
                        path=path,
                        status="failed",
                        code="E_INVALID",
                        retryable=False,
                        suggestion=(
                            f"{path} is not UTF-8 and has no coding comment that names its encoding, so an edit would "
                            "damage it. It is unchanged; make the change in another file."
                            if isinstance(err, UnicodeError) else f"Cannot read existing file: {err}"
                        ),
                    )
                )
                failed.append(path)
                continue

        indexed = list(enumerate(file_actions, 1))
        merged: list[int] = []
        by_line = [item for item in indexed if item[1].get("type") == "edit_lines"]
        named = {
            act["file_rev"].strip()
            for _, act in by_line
            if isinstance(act.get("file_rev"), str) and act["file_rev"].strip()
        }
        if (
            by_line
            and len(named) <= 1
            and all(isinstance(act.get("edits"), list) and act["edits"] for _, act in by_line)
            and all(act.get("type") in ("edit_lines", "edit") for _, act in indexed)
        ):
            # Line numbers mean the file that the model read: use them together, before edits that move lines.
            hunks = [hunk for _, act in by_line for hunk in act["edits"]]
            first_pos, first_act = by_line[0]
            merged = [pos for pos, _ in by_line]
            indexed = [
                (first_pos, {**first_act, "file_rev": next(iter(named), None), "edits": hunks}),
                *((pos, act) for pos, act in indexed if act.get("type") != "edit_lines"),
            ]

        working: str | None = old_text if existed else None
        file_failed: FileOutcome | None = None
        empty_edits = []

        for position, act in indexed:
            before_action = working
            kind = act.get("type")
            if (old_text and working is old_text and not is_spec_smoke and registry is not None and registry.lookup(path) is None
                    and (kind == "write" or (kind == "write_chunk" and act.get("offset_bytes") == 0))):
                file_failed = _fail_outcome(
                    path=path,
                    code="E_EXISTS",
                    retryable=True,
                    suggestion=(
                        f"{path} already exists and you have not read it; this write would replace all of it. It is unchanged. "
                        "Choose a new name, use edit to add to it, or send the write again if replacing it is intended."
                    ),
                    current_text=old_text,
                    center_line=1,
                    failure_counts=counts,
                    was_edit_op=False,
                    registry=registry,
                    workspace_rev=workspace_rev,
                    turn=turn,
                    epoch=epoch,
                )
                break
            if kind == "write":
                content = act.get("content")
                if not isinstance(content, str):
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_INVALID",
                        retryable=True,
                        suggestion="write requires a string content field.",
                        current_text=old_text,
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=False,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                marker = _has_new_placeholder(content, old_text)
                if marker:
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_PLACEHOLDER",
                        retryable=True,
                        suggestion=f"Rejected placeholder ellipsis marker ({marker}); provide complete code.",
                        current_text=old_text,
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=False,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                working = content
            elif kind == "write_chunk":
                content = act.get("content")
                offset = act.get("offset_bytes")
                if not isinstance(content, str) or type(offset) is not int or offset < 0:
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_INVALID",
                        retryable=True,
                        suggestion="write_chunk requires string content and non-negative int offset_bytes.",
                        current_text=old_text,
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=False,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                existing_chunk = (working or "") if offset else ""
                if len(existing_chunk.encode("utf-8")) != offset:
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_STALE_CHECKSUM",
                        retryable=True,
                        suggestion=(
                            f"write_chunk.offset_bytes ({offset}) != current size "
                            f"({len(existing_chunk.encode('utf-8'))})."
                        ),
                        current_text=old_text,
                        center_line=len(split_lines(old_text)) or 1,
                        failure_counts=counts,
                        was_edit_op=False,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                working = existing_chunk + content
            elif kind == "edit":
                old_snip = act.get("old")
                new_snip = act.get("new")
                if working is None:
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_NO_MATCH",
                        retryable=True,
                        suggestion=f"Cannot edit non-existent file {path}; use write.",
                        current_text="",
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=True,
                    )
                    break
                if not isinstance(old_snip, str) or not old_snip or not isinstance(new_snip, str):
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_INVALID",
                        retryable=True,
                        suggestion="edit requires non-empty string old and string new.",
                        current_text=old_text,
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=True,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                seek = seek_sequence(working, old_snip)
                if seek.status != "matched":
                    detail, center = _explain_miss(path, old_text, working, seek, old_snip, new_snip)
                    if len(file_actions) > 1:
                        detail = f"Change {position} of {len(file_actions)} to this file failed, so none was applied. {detail}"
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_NO_MATCH",
                        retryable=True,
                        suggestion=detail,
                        current_text=old_text,
                        center_line=center,
                        failure_counts=counts,
                        was_edit_op=True,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                if seek.level in ("trimmed", "unicode"):
                    new_snip = reindent_like(old_snip, working[seek.start : seek.end], new_snip)
                working = working[: seek.start] + new_snip + working[seek.end :]
            elif kind == "edit_lines":
                if working is None:
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_NO_MATCH",
                        retryable=True,
                        suggestion=f"Cannot edit_lines on non-existent file {path}; use write.",
                        current_text="",
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=True,
                    )
                    break
                edits = act.get("edits")
                if not isinstance(edits, list) or not edits:
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_INVALID",
                        retryable=True,
                        suggestion="edit_lines requires a non-empty edits list.",
                        current_text=old_text,
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=True,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                expected_rev = act.get("file_rev")
                first_center = edits[0].get("start_line") if isinstance(edits[0], dict) and type(edits[0].get("start_line")) is int else 1
                if isinstance(expected_rev, str) and expected_rev.strip() and expected_rev.strip() != file_rev(working):
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_STALE_CHECKSUM",
                        retryable=True,
                        suggestion=(
                            f"An earlier action in this batch already changed {path}, so these line numbers are stale; "
                            "put all hunks into one edit_lines action."
                            if working != old_text else
                            f"Stale file_rev {expected_rev!r} (current {file_rev(working)!r}); retry using fresh_window."
                        ),
                        current_text=old_text,
                        center_line=first_center,
                        failure_counts=counts,
                        was_edit_op=True,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                    break
                lines = split_lines(working)
                had_trailing_nl = working.endswith("\n")
                parsed_hunks: list[dict[str, Any]] = []
                hunk_error: tuple[str, str, int, str] | None = None
                for h in edits:
                    if not isinstance(h, dict):
                        hunk_error = ("E_INVALID", "Each edit_lines item must be an object.", 1, "plain")
                        break
                    s_line = h.get("start_line")
                    e_line = h.get("end_line")
                    new_lines = h.get("new_lines")
                    s_hash = h.get("start_hash")
                    e_hash = h.get("end_hash")
                    if (
                        type(s_line) is not int
                        or type(e_line) is not int
                        or s_line < 1
                        or e_line < s_line
                        or e_line > len(lines)
                        or not isinstance(new_lines, str)
                    ):
                        hunk_error = (
                            "E_INVALID",
                            f"Invalid line range {s_line}..{e_line} for file with {len(lines)} lines.",
                            s_line if type(s_line) is int and s_line >= 1 else 1,
                            "plain",
                        )
                        break
                    if isinstance(s_hash, str) and s_hash.strip():
                        actual_s = _line_hash(lines[s_line - 1])
                        if s_hash.strip().lower() != actual_s.lower():
                            hunk_error = (
                                "E_STALE_CHECKSUM",
                                f"start_hash mismatch at line {s_line} (got {s_hash!r}, current {actual_s!r}).",
                                s_line,
                                "hash",
                            )
                            break
                    if isinstance(e_hash, str) and e_hash.strip():
                        actual_e = _line_hash(lines[e_line - 1])
                        if e_hash.strip().lower() != actual_e.lower():
                            hunk_error = (
                                "E_STALE_CHECKSUM",
                                f"end_hash mismatch at line {e_line} (got {e_hash!r}, current {actual_e!r}).",
                                e_line,
                                "hash",
                            )
                            break
                    parsed_hunks.append({"start_line": s_line, "end_line": e_line, "new_lines": new_lines})
                if hunk_error is None:
                    by_start = sorted(parsed_hunks, key=lambda item: (item["start_line"], item["end_line"]))
                    for prev_h, next_h in zip(by_start, by_start[1:]):
                        if prev_h["end_line"] >= next_h["start_line"]:
                            hunk_error = (
                                "E_OVERLAP",
                                f"Overlapping line ranges ({prev_h['start_line']}-{prev_h['end_line']} and {next_h['start_line']}-{next_h['end_line']}).",
                                next_h["start_line"],
                                "plain",
                            )
                            break
                if hunk_error is not None:
                    err_code, err_msg, err_line, err_style = hunk_error
                    file_failed = _fail_outcome(
                        path=path,
                        code=err_code,
                        retryable=True,
                        suggestion=err_msg,
                        current_text=old_text,
                        center_line=err_line,
                        failure_counts=counts,
                        was_edit_op=True,
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                        line_style=err_style,
                    )
                    break
                # Apply strictly bottom-up so earlier line indices never shift.
                for hunk in sorted(parsed_hunks, key=lambda item: item["start_line"], reverse=True):
                    replacement = split_lines(hunk["new_lines"]) if hunk["new_lines"] != "" else []
                    lines[hunk["start_line"] - 1 : hunk["end_line"]] = replacement
                working = "\n".join(lines) + ("\n" if had_trailing_nl and lines else "")
            elif kind == "delete":
                if working is None:
                    file_failed = _fail_outcome(
                        path=path,
                        code="E_INVALID",
                        retryable=False,
                        suggestion=f"File to delete does not exist: {path}",
                        current_text="",
                        center_line=1,
                        failure_counts=counts,
                        was_edit_op=False,
                    )
                    break
                working = None
            else:
                file_failed = _fail_outcome(
                    path=path,
                    code="E_INVALID",
                    retryable=False,
                    suggestion=f"Unsupported action type: {kind}",
                    current_text=old_text,
                    center_line=1,
                    failure_counts=counts,
                    was_edit_op=False,
                )
                break
            if before_action is not None and working == before_action:
                empty_edits.extend(str(pos) for pos in (merged if position in merged else [position]))

        if file_failed is None and existed and working is not None and working == old_text:
            # Reported as applied, it would look like a finished change and void the tests that ran on this same code.
            anchor = file_actions[0].get("old")
            position = old_text.find(anchor) if isinstance(anchor, str) else -1
            file_failed = _fail_outcome(
                path=path,
                code="E_NO_CHANGE",
                retryable=True,
                suggestion=(f"Nothing was changed: what you sent for {path} is the same as the text that is already there. "
                            "Send the changed text, or leave this file out."),
                current_text=old_text,
                center_line=old_text.count("\n", 0, max(position, 0)) + 1,
                failure_counts=counts,
                was_edit_op=False,
                registry=registry,
                workspace_rev=workspace_rev,
                turn=turn,
                epoch=epoch,
            )

        if file_failed is not None:
            if len(file_actions) > 1:
                file_failed.suggestion += f" None of the {len(file_actions)} actions for {path} were applied; resend them together."
            outcomes.append(file_failed)
            failed.append(path)
            continue

        if working is not None:
            # A lone surrogate from a broken JSON escape cannot be written as UTF-8.
            working = working.encode("utf-8", "replace").decode("utf-8")
        if working is not None and len(working.encode("utf-8")) > _size_limit(path):
            outcomes.append(
                _fail_outcome(
                    path=path,
                    code="E_INVALID",
                    retryable=False,
                    suggestion=f"File would be longer than {_size_limit(path)} bytes: {path}",
                    current_text=old_text,
                    center_line=1,
                    failure_counts=counts,
                    was_edit_op=False,
                )
            )
            failed.append(path)
            continue

        if working is not None:
            syn_err = syntax_check(path, working)
            # A template or Python 2 file never parsed, so its syntax cannot be a condition for editing it.
            if syn_err is not None and not (existed and syntax_check(path, old_text)):
                outcomes.append(
                    _fail_outcome(
                        path=path,
                        code="E_SYNTAX",
                        retryable=True,
                        suggestion=(
                            f"SyntaxError at line {syn_err.get('line')}: {syn_err.get('error')}\n"
                            f"{syn_err.get('context', '')}"
                        ),
                        current_text=old_text,
                        center_line=syn_err.get("line") or 1,
                        failure_counts=counts,
                        was_edit_op=any(a.get("type") in ("edit", "edit_lines") for a in file_actions),
                        registry=registry,
                        workspace_rev=workspace_rev,
                        turn=turn,
                        epoch=epoch,
                    )
                )
                failed.append(path)
                continue

        # Atomic disk commit for this file only.
        try:
            if hasattr(workspace, "accept"):
                workspace.accept(path)
        except ValueError as err:
            outcomes.append(FileOutcome(path=path, status="failed", code="E_INVALID", retryable=False, suggestion=f"Cannot write {err}"))
            failed.append(path)
            continue
        if working is None:
            if target.exists():
                target.unlink()
            if hasattr(workspace, "edited"):
                workspace.edited(path)
            _invalidate_workspace_cache(workspace, path)
            counts[path] = 0
            if registry is not None:
                registry.invalidate(path)
            outcomes.append(FileOutcome(path=path, status="ok", diff=f"--- a/{path}\n+++ /dev/null\n", file_rev="deleted"))
            committed.append(path)
        else:
            try:
                atomic(target, encode_like(target, working))
                if hasattr(workspace, "edited"):
                    workspace.edited(path)
            except UnicodeEncodeError as err:
                outcomes.append(FileOutcome(path=path, status="failed", code="E_INVALID", retryable=True,
                                            suggestion=f"{path} declares {err.encoding}, which cannot store "
                                            f"{err.object[err.start]!a}. Nothing was changed; use ASCII or an escape sequence."))
                failed.append(path)
                continue
            except (OSError, ValueError) as err:
                # E.g. a directory at this path: siblings are already committed, so report, do not raise.
                outcomes.append(FileOutcome(path=path, status="failed", code="E_INVALID", retryable=False,
                                            suggestion=f"Cannot write {path}: {err}"))
                failed.append(path)
                continue
            _invalidate_workspace_cache(workspace, path)
            counts[path] = 0
            rev = file_rev(working)
            diff_text = _compact_diff(path, old_text, working)
            if registry is not None:
                is_full_write = len(file_actions) == 1 and file_actions[0].get("type") == "write"
                line_count = max(1, len(split_lines(working)))
                ranges = [(1, line_count)] if is_full_write else _diff_line_ranges(old_text, working)
                registry.register_window(
                    path,
                    hashlib.sha256(working.encode("utf-8")).hexdigest(),
                    workspace_rev,
                    turn,
                    ranges,
                    epoch,
                    working,
                )
            note = ""
            if empty_edits:
                note = f"Change {', '.join(empty_edits)} of {len(file_actions)} to this file did nothing."
            outcomes.append(FileOutcome(path=path, status="ok", diff=diff_text, note=note, file_rev=rev))
            committed.append(path)
            committed_texts[path] = working

    ruff_report: dict[str, Any] | None = None
    if committed:
        workspace_seq += 1
        ruff_report = ruff_check(workspace.work, committed)
        by_file: dict[str, list[dict[str, Any]]] = {}
        for diag in ruff_report.get("diagnostics", []):
            by_file.setdefault(diag.get("path", ""), []).append(diag)
        for out in outcomes:
            if out.status == "ok" and out.path.endswith(".py"):
                file_diags = by_file.get(out.path, [])
                if ruff_report.get("available"):
                    out.ruff = {"ok": not file_diags, "diagnostics": file_diags}
                else:
                    out.ruff = {"ok": True, "status": "unavailable"}

    if failed and committed_texts:
        failed_module_map: dict[str, str] = {}
        for fpath in failed:
            for mod in _module_candidates(fpath):
                failed_module_map.setdefault(mod, fpath)
        for out in outcomes:
            if out.status == "ok" and out.path in committed_texts:
                imported = _static_imported_modules(committed_texts[out.path])
                for mod in imported:
                    if mod in failed_module_map:
                        out.caused_by = failed_module_map[mod]
                        break

    return BatchResult(
        outcomes=outcomes,
        committed=committed,
        failed=failed,
        workspace_seq=workspace_seq,
        advisory=advisory,
        ruff_report=ruff_report,
    )


def render_envelope(result: BatchResult) -> str:
    """Serialize BatchResult into a compact self-serving JSON envelope."""
    payload: dict[str, Any] = {
        "workspace_seq": result.workspace_seq,
        "committed": result.committed,
        "failed": result.failed,
        "files": [item.to_dict() for item in result.outcomes],
    }
    if result.advisory:
        payload["advisory"] = result.advisory
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
