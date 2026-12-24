"""Offline unit tests for LowForge v1.6.2 Stage 3 (DeepSeek audit & token economy)."""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from router.audit import AUDIT_RUBRIC, run_diff_audit
from router.engine import (
    _build_repl_initial_payload,
    _dedup_repl_repo_index,
    _with_first_turn_repo_outline,
)
from router.providers import ProviderError, Router, validate_model
from router.repl.compaction import DEFAULT_MIN_ARCHIVE_CHARS, compact_tier1
from router.repl.session import ServedFileRegistry, Session
from router.repl.tool_registry import ToolHistory
from router.workspace import Workspace, files


def _make_audit_model(
    *,
    model: str = "deepseek-flash",
    base: str = "https://api.deepseek.com/v1",
    reasoning_effort: str = "high",
    response_protocol: str = "auto",
) -> dict:
    profile = validate_model({
        "name": f"audit-{model}",
        "model": model,
        "base": base,
        "roles": ["audit"],
        "reasoning_effort": reasoning_effort,
        "response_protocol": response_protocol,
        "max_output": 16384,
    })
    profile["id"] = f"audit-{model}-{reasoning_effort}"
    return profile


def test_deepseek_audit_disables_thinking_by_default_and_respects_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOWFORGE_AUDIT_REASONING_EFFORT", raising=False)
    for configured in ("high", "medium", "xhigh", "max", "low", ""):
        seen_bodies: list[dict] = []

        def transport(base, route, key, body, timeout, _seen=seen_bodies):
            _seen.append(body)
            return {
                "choices": [{"message": {"content": '{"findings": []}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 10},
            }

        router = Router([_make_audit_model(reasoning_effort=configured)], Event(), lambda _: None, transport=transport)
        try:
            result = run_diff_audit(router, "Spec", "--- a/x.py\n+++ b/x.py\n")
        finally:
            router.close()

        assert result.executable_blockers == []
        assert "reasoning_effort" not in seen_bodies[0]
        assert seen_bodies[0]["thinking"] == {"type": "disabled"}
        assert "response_format" not in seen_bodies[0]

    # Explicit env override takes precedence over default thinking disable.
    monkeypatch.setenv("LOWFORGE_AUDIT_REASONING_EFFORT", "low")
    seen_override: list[dict] = []

    def override_transport(base, route, key, body, timeout):
        seen_override.append(body)
        return {
            "choices": [{"message": {"content": '{"findings": []}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 10},
        }

    router = Router([_make_audit_model(reasoning_effort="high")], Event(), lambda _: None, transport=override_transport)
    try:
        run_diff_audit(router, "Spec", "--- a/x.py\n+++ b/x.py\n")
    finally:
        router.close()
    assert seen_override[0]["reasoning_effort"] == "low"
    assert "thinking" not in seen_override[0]

    # Explicit "none" override also disables thinking.
    monkeypatch.setenv("LOWFORGE_AUDIT_REASONING_EFFORT", "none")
    seen_none: list[dict] = []

    def none_transport(base, route, key, body, timeout):
        seen_none.append(body)
        return {
            "choices": [{"message": {"content": '{"findings": []}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 10},
        }

    router = Router([_make_audit_model(reasoning_effort="high")], Event(), lambda _: None, transport=none_transport)
    try:
        run_diff_audit(router, "Spec", "--- a/x.py\n+++ b/x.py\n")
    finally:
        router.close()
    assert "reasoning_effort" not in seen_none[0]
    assert seen_none[0]["thinking"] == {"type": "disabled"}


def test_non_deepseek_audit_preserves_reasoning_effort() -> None:
    for effort in ("medium", "high"):
        seen_bodies: list[dict] = []

        def transport(base, route, key, body, timeout, _seen=seen_bodies):
            _seen.append(body)
            return {
                "choices": [{"message": {"content": '{"findings": []}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 8},
            }

        model = _make_audit_model(
            model="gpt-6-luna",
            base="http://127.0.0.1:9999/v1",
            reasoning_effort=effort,
        )
        router = Router([model], Event(), lambda _: None, transport=transport)
        try:
            run_diff_audit(router, "Spec", "--- a/x.py\n+++ b/x.py\n")
        finally:
            router.close()
        assert seen_bodies[0]["reasoning_effort"] == effort


def test_audit_output_limit_does_not_set_24h_cooldown() -> None:
    calls = 0

    def transport(base, route, key, body, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "choices": [{"message": {"content": None, "reasoning_content": "thought"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 16384},
            }
        return {
            "choices": [{"message": {"content": '{"findings": []}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 12},
        }

    model = _make_audit_model(reasoning_effort="low")
    router = Router([model], Event(), lambda _: None, transport=transport)
    try:
        with pytest.raises(ProviderError) as exc_info:
            run_diff_audit(router, "Spec", "--- a/x.py\n+++ b/x.py\n")
        assert exc_info.value.kind == "output_limit"
        assert router.cooldowns[model["id"]] <= 0 or router.cooldowns[model["id"]] < 1e9
        # Second audit call in the same batch must still select the model without cooldown block.
        second = run_diff_audit(router, "Spec 2", "--- a/y.py\n+++ b/y.py\n")
        assert second.findings == []
        assert calls == 2
    finally:
        router.close()


def test_audit_rubric_requests_concise_findings() -> None:
    assert "at most 5" in AUDIT_RUBRIC
    assert '{"findings": []}' in AUDIT_RUBRIC


def test_compact_tier1_skips_short_and_unchanged_stubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOWFORGE_COMPACTION", "1")
    archive_dir = tmp_path / "obs_archive"

    history = ToolHistory()
    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal"}]

    # Turn 1: [UNCHANGED_IN_CONTEXT: ...] stub (always skipped, even when min_chars=0 or large)
    unchanged_stub = "[UNCHANGED_IN_CONTEXT: mod.py@rev=12345678, loaded at turn 1; pass force=true if needed]\n" + (" " * 400)
    history.commit(
        initial,
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": "{}"}},
        ]},
        unchanged_stub,
        native=True,
        responses=False,
        turn=1,
    )
    # Turn 2: short py_repl output (< DEFAULT_MIN_ARCHIVE_CHARS)
    history.commit(
        history.request("sys", "goal"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "py_repl", "arguments": "{}"}},
        ]},
        "ok: 42",
        native=True,
        responses=False,
        turn=2,
    )
    # Turn 3: large read_files output (>= DEFAULT_MIN_ARCHIVE_CHARS)
    large_content = "def big():\n" + ("    x = 1\n" * 60)
    assert len(large_content) >= DEFAULT_MIN_ARCHIVE_CHARS
    history.commit(
        history.request("sys", "goal"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c3", "type": "function", "function": {"name": "read_files", "arguments": "{}"}},
        ]},
        large_content,
        native=True,
        responses=False,
        turn=3,
    )

    session = object.__new__(Session)
    session.workspace = tmp_path
    session.obs_archive_dir = archive_dir
    session.history = history
    session.served = ServedFileRegistry()
    session.current_epoch = 0
    session.progress = SimpleNamespace(turns_used=20)

    report = session.maybe_compact(100_000, t_high=95_000, k=15, keep_recent=6, min_chars=DEFAULT_MIN_ARCHIVE_CHARS)
    assert report is not None
    assert report["masked_count"] == 1
    assert report["archived_paths"] == [".lowforge/obs_archive/turn_3.log"]

    msgs = history.request("sys", "goal")
    # Turns 1 and 2 remain byte-identical (preserving early KV-cache prefix).
    assert msgs[3]["content"] == unchanged_stub
    assert msgs[5]["content"] == "ok: 42"
    assert "[ARCHIVED_OBSERVATION: turn=3 tool=read_files" in msgs[7]["content"]

    # Also verify direct compact_tier1(..., min_chars=0) still skips UNCHANGED_IN_CONTEXT.
    report_zero = compact_tier1(history, archive_dir, current_turn=25, keep_recent=6, min_chars=0)
    assert report_zero["masked_count"] == 1  # only turn 2 short output masked now
    assert history.request("sys", "goal")[3]["content"] == unchanged_stub


def test_repl_turn1_dedup_repo_index_and_compact_payload(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (src / "ui.js").write_text("export function renderApp() { return true; }\n", encoding="utf-8")
    (src / "package.json").write_text('{"name": "demo", "scripts": {"test": "node tests/a.test.js"}}', encoding="utf-8")

    ws = Workspace(src, tmp_path / "run")
    snap = files(ws.work)

    session = object.__new__(Session)
    session.workspace = ws.work
    session.repository_ast_index = "app.py:\n  def compute(x: int) -> int"
    session.history = ToolHistory()
    session.served = ServedFileRegistry()
    session.current_epoch = 0

    # Mixed Python + JS repo: repository_index omits Python entries already in repository_ast_index, keeps JS/JSON.
    dedup_idx = _dedup_repl_repo_index(ws, snap, 12000, session, review=False)
    assert "app.py" not in dedup_idx
    assert "ui.js" in dedup_idx
    assert "package.json" in dedup_idx

    # Python-only repo: repository_index becomes empty when repository_ast_index covers it.
    py_only_snap = {k: v for k, v in snap.items() if k.endswith(".py")}
    assert _dedup_repl_repo_index(ws, py_only_snap, 12000, session, review=False) == ""

    # Empty repository_ast_index (e.g. JS-only repo) or review=True preserves full workspace.index().
    session.repository_ast_index = ""
    full_idx = _dedup_repl_repo_index(ws, snap, 12000, session, review=False)
    assert "app.py" in full_idx and "ui.js" in full_idx

    session.repository_ast_index = "app.py:\n  def compute(x: int) -> int"
    review_idx = _dedup_repl_repo_index(ws, snap, 12000, session, review=True)
    assert "app.py" in review_idx

    # Turn-1 payload omits empty non-REPL boilerplate keys and preserves key order.
    payload = _build_repl_initial_payload(
        goal="TASK_PROMPT_BODY",
        files_tree=list(snap),
        verification_commands=[["pytest"]],
        feedback="Inspect files",
        acceptance_criteria=[],
        available_check_stages=["fast"],
        repo_index=dedup_idx,
        git_status="",
        plan=[],
        evidence={},
    )
    payload = _with_first_turn_repo_outline(payload, session)
    payload["inline_preload"] = session.inline_preload(["app.py"], "rev1")

    for omitted_key in (
        "observations",
        "omitted_observations",
        "recent_steps",
        "history_digest",
        "mcp_tools",
        "step",
        "remaining_steps",
        "source_git_status",
        "plan",
        "verification",
    ):
        assert omitted_key not in payload

    encoded = json.dumps(payload, ensure_ascii=False)
    assert encoded.index("repository_ast_index") < encoded.index("TASK_PROMPT_BODY") < encoded.index("inline_preload")
