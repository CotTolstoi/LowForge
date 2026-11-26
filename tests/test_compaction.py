import json
import uuid
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from router.providers import Router, validate_model
from router.repl.compaction import (
    apply_tier2_handoff,
    build_tier2_handoff_request,
    compact_tier1,
    should_compact_tier1,
    should_compact_tier2,
)
from router.repl.session import ServedFileRegistry, Session
from router.repl.source_reader import read_files
from router.repl.tool_registry import ToolHistory
from router.responses import responses_payload
from router.schemas import tool_surface_digest


def _make_model(**extra):
    model = validate_model({
        "name": "test",
        "model": "gpt-6-luna",
        "base": "http://127.0.0.1:9999/v1",
        "roles": ["code"],
        "response_protocol": "native",
        "reasoning_effort": "low",
        **extra,
    })
    model["id"] = "m1"
    return model


def test_prompt_cache_key_is_uuid4_and_parallel_tool_calls_locked(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []

    def transport(base, route, key, body, timeout):
        requests.append(body)
        return {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": f"c-{len(requests)}", "type": "function",
             "function": {"name": "py_repl", "arguments": json.dumps({"code": "1 + 1"})}},
        ]}, "finish_reason": "tool_calls"}]}

    monkeypatch.setenv("LOWFORGE_PARALLEL_TOOLS", "1")
    router = Router([_make_model()], Event(), lambda msg: None, transport=transport)
    history = ToolHistory()
    parsed_uuid = uuid.UUID(history.cache_key)
    assert parsed_uuid.version == 4

    first, _ = router.complete("code", "sys", lambda _: "task", tool_history=history)
    assert requests[0]["prompt_cache_key"] == history.cache_key
    assert requests[0]["parallel_tool_calls"] is True
    assert "prompt_cache_options" not in requests[0]
    assert "cache_breakpoints" not in requests[0]

    # Toggle env var mid-session: parallel_tool_calls must stay locked to Turn 1 value.
    monkeypatch.setenv("LOWFORGE_PARALLEL_TOOLS", "0")
    msgs, assistant, native, resp_flag = first["_tool_exchange"]
    history.commit(msgs, assistant, "ok", native=native, responses=resp_flag)
    router.complete("code", "sys", lambda _: "task", tool_history=history)
    assert requests[1]["prompt_cache_key"] == history.cache_key
    assert requests[1]["parallel_tool_calls"] is True


def test_gated_cache_options_and_three_breakpoints() -> None:
    requests = []

    def transport(base, route, key, body, timeout):
        requests.append(body)
        return {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": f"c-{len(requests)}", "type": "function",
             "function": {"name": "py_repl", "arguments": json.dumps({"code": "1 + 1"})}},
        ]}, "finish_reason": "tool_calls"}]}

    model = _make_model(supports_prompt_cache_options=True, supports_cache_breakpoints=True)
    router = Router([model], Event(), lambda msg: None, transport=transport)
    history = ToolHistory()

    first, _ = router.complete("code", "sys", lambda _: "task", tool_history=history)
    assert requests[0]["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
    bp_turn1 = requests[0]["cache_breakpoints"]
    assert bp_turn1["bp1"]["message_index"] == 0
    assert bp_turn1["bp2"]["message_index"] == 1
    assert bp_turn1["bp3"] is None

    msgs, assistant, native, resp_flag = first["_tool_exchange"]
    history.commit(msgs, assistant, "ok", native=native, responses=resp_flag)
    router.complete("code", "sys", lambda _: "task", tool_history=history)
    bp_turn2 = requests[1]["cache_breakpoints"]
    assert bp_turn2["bp3"]["message_index"] == 3


def test_responses_payload_allows_and_forwards_prompt_cache_fields() -> None:
    payload = responses_payload({
        "model": "gpt-6-luna",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 128,
        "prompt_cache_key": "11111111-1111-4111-8111-111111111111",
        "prompt_cache_options": {"mode": "explicit", "ttl": "30m"},
    })
    assert payload["prompt_cache_key"] == "11111111-1111-4111-8111-111111111111"
    assert payload["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}


def test_tier1_epochal_masking_preserves_protected_and_replays_via_obs_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOWFORGE_COMPACTION", "1")
    assert should_compact_tier1(96_000, 14) is False
    assert should_compact_tier1(94_000, 15) is False
    assert should_compact_tier1(96_000, 15) is True

    work = tmp_path / "work"
    work.mkdir()
    (work / "mod.py").write_text("VALUE = 42\n", encoding="utf-8")
    archive_dir = tmp_path / "artifacts" / "obs_archive"

    session = object.__new__(Session)
    session.workspace = work
    session.obs_archive_dir = archive_dir
    session.history = ToolHistory()
    session.served = ServedFileRegistry()
    session.current_epoch = 0
    session.progress = SimpleNamespace(turns_used=0)

    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal"}]
    # Turn 1: read_files (old -> will be masked)
    r1 = read_files(work, ["mod.py"], registry=session.served, turn=1, epoch=session.current_epoch)
    session.history.commit(
        initial,
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["mod.py"]}'}},
        ]},
        r1,
        native=True,
        responses=False,
        turn=1,
    )
    # Turn 2: submit_actions with requirements_matrix (protected -> never masked)
    session.history.commit(
        session.history.request("sys", "goal"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t2", "type": "function", "function": {"name": "submit_actions", "arguments": "{}"}},
        ]},
        '{"requirements_matrix":[{"id":"R1"}]}',
        native=True,
        responses=False,
        turn=2,
        protected=True,
    )
    # Turn 3: py_repl with unresolved error (protected -> never masked)
    session.history.commit(
        session.history.request("sys", "goal"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t3", "type": "function", "function": {"name": "py_repl", "arguments": "{}"}},
        ]},
        "Traceback (most recent call last):\nAssertionError: boom",
        native=True,
        responses=False,
        turn=3,
    )
    # Turn 4: py_repl normal output (old -> will be masked)
    session.history.commit(
        session.history.request("sys", "goal"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t4", "type": "function", "function": {"name": "py_repl", "arguments": "{}"}},
        ]},
        "normal repl output " * 20,
        native=True,
        responses=False,
        turn=4,
    )
    # Turn 15: recent read_files (within keep_recent=6 -> never masked)
    session.history.commit(
        session.history.request("sys", "goal"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t15", "type": "function", "function": {"name": "read_files", "arguments": "{}"}},
        ]},
        "recent read output",
        native=True,
        responses=False,
        turn=15,
    )

    session.progress.turns_used = 15
    digest_before = tool_surface_digest()
    report = session.maybe_compact(105_000, t_high=95_000, k=15, keep_recent=6)
    assert report is not None
    assert report["masked_count"] == 2
    assert report["epoch"] == 1
    assert session.current_epoch == 1
    assert tool_surface_digest() == digest_before

    msgs = session.history.request("sys", "goal")
    assert msgs[:2] == initial
    assert "[ARCHIVED_OBSERVATION: turn=1 tool=read_files" in msgs[3]["content"]
    assert "requirements_matrix" in msgs[5]["content"]
    assert "AssertionError: boom" in msgs[7]["content"]
    assert "[ARCHIVED_OBSERVATION: turn=4 tool=py_repl" in msgs[9]["content"]
    assert msgs[11]["content"] == "recent read output"

    # Reversible archive read via read_files
    restored = read_files(
        work,
        [".lowforge/obs_archive/turn_1.log"],
        obs_archive_dir=archive_dir,
    )
    assert "VALUE = 42" in restored

    # Epoch bump forces ServedFileRegistry to serve full file instead of stale stub
    fresh = read_files(work, ["mod.py"], registry=session.served, turn=16, epoch=session.current_epoch)
    assert "1|VALUE = 42" in fresh
    assert "[UNCHANGED_IN_CONTEXT" not in fresh


def test_tier2_handoff_uses_exact_prefix_fork_and_archives_history(tmp_path: Path) -> None:
    assert should_compact_tier2(181_000) is True
    assert should_compact_tier2(150_000) is False

    history = ToolHistory()
    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal"}]
    history.commit(
        initial,
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "py_repl", "arguments": "{}"}},
        ]},
        "heavy stdout",
        native=True,
        responses=False,
        turn=1,
    )
    forked_req = build_tier2_handoff_request(history)
    assert forked_req[:-1] == history._messages
    assert forked_req[-1]["role"] == "user"

    archive_dir = tmp_path / "obs_archive"
    handoff_json = json.dumps({"goal_status": "in_progress", "next_steps": ["fix bug"]})
    vpath = apply_tier2_handoff(history, archive_dir, handoff_json, current_turn=16)
    assert vpath == ".lowforge/obs_archive/handoff_epoch_1.json"
    assert (archive_dir / "handoff_epoch_1.json").is_file()
    assert history._messages[:2] == initial
    assert len(history._messages) == 3
    assert "TIER2_HANDOFF" in history._messages[2]["content"]
    assert history.compact_epoch == 1
