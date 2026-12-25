"""Epochal observation masking (Tier 1) and same-prefix handoff (Tier 2)."""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..schemas import flag_enabled

if TYPE_CHECKING:
    from .tool_registry import ToolHistory

DEFAULT_K = 15
DEFAULT_T_HIGH = 95_000
DEFAULT_KEEP_RECENT = 6
DEFAULT_TIER2_THRESHOLD = 180_000
DEFAULT_MIN_ARCHIVE_CHARS = 160

_SAFE_ARCHIVE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MASKABLE_TOOLS = frozenset({"read_files", "py_repl"})


def should_compact_tier1(
    prompt_tokens: int,
    turns_since_compaction: int,
    *,
    t_high: int = DEFAULT_T_HIGH,
    k: int = DEFAULT_K,
) -> bool:
    """Return True when both token pressure (T_high) and epoch turn cadence (k) are met."""
    return (
        flag_enabled("LOWFORGE_COMPACTION")
        and int(prompt_tokens) > int(t_high)
        and int(turns_since_compaction) >= int(k)
    )


def should_compact_tier2(
    prompt_tokens: int,
    *,
    threshold: int = DEFAULT_TIER2_THRESHOLD,
) -> bool:
    """Return True when context exceeds emergency Tier-2 threshold even after Tier-1."""
    return flag_enabled("LOWFORGE_COMPACTION") and int(prompt_tokens) > int(threshold)


def archive_observation(obs_archive_dir: Path, filename: str, content: str) -> str:
    """Persist an archived observation inside obs_archive_dir and return its virtual path."""
    if not isinstance(filename, str) or not _SAFE_ARCHIVE_FILENAME.fullmatch(filename):
        raise ValueError(f"Unsafe observation archive filename: {filename!r}")
    base = Path(obs_archive_dir)
    base.mkdir(parents=True, exist_ok=True)
    target = base / filename
    target.write_text(content, encoding="utf-8")
    if os.name == "posix" and os.getuid() == 0:
        try:
            st = base.stat()
            os.chown(target, st.st_uid, st.st_gid)
        except OSError:
            pass
    return f".lowforge/obs_archive/{filename}"


def compact_tier1(
    history: ToolHistory,
    obs_archive_dir: Path,
    *,
    current_turn: int,
    keep_recent: int = DEFAULT_KEEP_RECENT,
    exclude_mask: set[int] | None = None,
    min_chars: int = 0,
) -> dict[str, Any]:
    """Mask old read_files/py_repl observations into reversible .lowforge/obs_archive/ stubs."""
    excluded = exclude_mask or set()
    cutoff_turn = int(current_turn) - max(0, int(keep_recent))
    min_len = max(0, int(min_chars))
    masked_count = 0
    saved_chars = 0
    archived_paths: list[str] = []
    last_masked_idx: int | None = None

    messages = history._messages
    meta_list = history._meta

    for idx in range(2, len(messages)):
        msg = messages[idx]
        if msg.get("role") not in ("tool", "user"):
            continue
        if idx in excluded:
            continue
        meta = meta_list[idx] if idx < len(meta_list) else {}
        if meta.get("masked") or meta.get("protected"):
            continue
        tool_name = meta.get("tool_name")
        if tool_name not in _MASKABLE_TOOLS:
            continue
        msg_turn = int(meta.get("turn", 0))
        if msg_turn > cutoff_turn:
            continue
        raw = msg.get("content")
        if not isinstance(raw, str):
            continue
        if raw.lstrip().startswith("[UNCHANGED_IN_CONTEXT:") or len(raw) < min_len:
            continue

        base_name = f"turn_{msg_turn}.log"
        if (Path(obs_archive_dir) / base_name).exists():
            base_name = f"turn_{msg_turn}_{idx}.log"
        virtual_path = archive_observation(obs_archive_dir, base_name, raw)
        stub = (
            f"[ARCHIVED_OBSERVATION: turn={msg_turn} tool={tool_name} chars={len(raw)}; "
            f'inspect via read_files(paths=["{virtual_path}"])]'
        )
        msg["content"] = stub
        if idx < len(meta_list):
            meta["masked"] = True
            meta["archive_path"] = virtual_path
        saved_chars += max(0, len(raw) - len(stub))
        masked_count += 1
        last_masked_idx = idx
        archived_paths.append(virtual_path)

    if masked_count > 0:
        history.compact_epoch += 1
        history.last_compaction_turn = int(current_turn)
        history.last_epoch_boundary_index = last_masked_idx

    return {
        "masked_count": masked_count,
        "saved_chars": saved_chars,
        "epoch": history.compact_epoch,
        "archived_paths": archived_paths,
    }


def build_tier2_handoff_request(
    history: ToolHistory,
    *,
    summary_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """Fork the exact conversation prefix for 1-shot structured handoff summarization."""
    instruction = summary_prompt or (
        "Summarize the session state into a compact JSON object with keys: "
        '"goal_status", "completed_files", "pending_requirements", "failing_tests", "next_steps". '
        "Return only valid JSON."
    )
    forked = copy.deepcopy(history._messages)
    forked.append({"role": "user", "content": instruction})
    return forked


def apply_tier2_handoff(
    history: ToolHistory,
    obs_archive_dir: Path,
    handoff_json: str,
    *,
    current_turn: int,
) -> str:
    """Archive full history and reset ToolHistory tail to the immutable prefix + handoff."""
    next_epoch = history.compact_epoch + 1
    filename = f"handoff_epoch_{next_epoch}.json"
    archive_payload = json.dumps(history._messages, ensure_ascii=False, indent=2)
    virtual_path = archive_observation(obs_archive_dir, filename, archive_payload)

    prefix = copy.deepcopy(history._messages[:2])
    prefix_meta = copy.deepcopy(history._meta[:2])
    while len(prefix_meta) < len(prefix):
        prefix_meta.append({"turn": 0, "tool_name": None, "protected": True, "masked": False})

    handoff_msg = {
        "role": "user",
        "content": f"[TIER2_HANDOFF archive={virtual_path}]\n{handoff_json}",
    }
    history._messages = [*prefix, handoff_msg]
    history._meta = [
        *prefix_meta,
        {"turn": int(current_turn), "tool_name": "handoff", "protected": True, "masked": False},
    ]
    history.compact_epoch = next_epoch
    history.last_compaction_turn = int(current_turn)
    history.last_epoch_boundary_index = len(history._messages) - 1
    return virtual_path
