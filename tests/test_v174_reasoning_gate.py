"""Offline tests for the opt-in patch gate on pre-edit reasoning tokens (LOWFORGE_PATCH_GATE_REASONING)."""
from __future__ import annotations

from pathlib import Path

import pytest

from router.providers import Router
from router.repl.hooks import Progress
from router.schemas import flag_tokens
from tests import test_v173_patch_gate as gate_tests
from tests.test_v173_patch_gate import BROAD, _edit, _phase_session, _run, _tool, _tool_texts

FLAG = "LOWFORGE_PATCH_GATE_REASONING"


def _spend(prog: Progress, *tokens: int) -> list[str]:
    for amount in tokens:
        prog.turn(repl=True)
        prog.note_reasoning(amount)
    return prog.notices()


def test_gate_warns_first_then_refuses_until_a_patch_lands() -> None:
    prog = Progress(60, 5, patch_gate_reasoning=12_000)
    assert not any("Research is now closed" in n for n in _spend(prog, 6_000, 5_999))
    assert prog.patch_gate_refusal("py_repl", {}) is None
    prog.turn(repl=True)
    prog.note_reasoning(1)
    # The turn that crosses the limit still gets its own tool result, together with the notice.
    assert prog.patch_gate_refusal("py_repl", {}) is None
    assert any("Research is now closed" in n for n in prog.notices())
    refusal = prog.patch_gate_refusal("py_repl", {})
    assert refusal is not None and "submit_actions" in refusal
    assert prog.drain_patch_gate_events()[0] == {"action": "opened", "reason": "reasoning", "research_turns": 3}
    prog.patch_applied()
    _spend(prog, 50_000)
    assert prog.patch_gate_refusal("py_repl", {}) is None
    assert prog.pre_edit_reasoning == 12_000


@pytest.mark.parametrize("raw, limit", [(None, 0), ("", 0), ("0", 0), ("-5", 0), ("many", 0), ("12000", 12_000), ("12_000", 12_000)])
def test_switch_is_off_by_default_and_reaches_only_the_first_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str | None, limit: int
) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    if raw is not None:
        monkeypatch.setenv(FLAG, raw)
    assert flag_tokens(FLAG) == limit
    sess = _phase_session(tmp_path)
    sess.run_window = None
    sess.enter_phase(0, "rev")
    assert sess.progress.patch_gate_reasoning == limit
    _spend(sess.progress, 40_000)
    assert (sess.progress.patch_gate_refusal("py_repl", {}) is not None) is bool(limit)
    sess.enter_phase(1, "rev")
    _spend(sess.progress, 40_000)
    assert sess.progress.patch_gate_refusal("py_repl", {}) is None


@pytest.mark.parametrize("limit", [0, 12_000])
def test_engine_counts_reported_reasoning_before_the_first_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    def metered(models, stop, log, transport):
        def with_usage(*args):
            return {**transport(*args), "usage": {
                "prompt_tokens": 100, "completion_tokens": 6_100, "completion_tokens_details": {"reasoning_tokens": 6_000}}}
        return Router(models, stop, log, with_usage)

    monkeypatch.setattr(gate_tests, "Router", metered)
    monkeypatch.setattr(gate_tests, "Progress", lambda *a, **kw: Progress(*a, **kw, patch_gate_reasoning=limit))
    turns = [
        [_tool("a", "py_repl", {"code": "first()"})],
        [_tool("b1", "py_repl", {"code": "second()"}), _tool("b2", "read_files", BROAD)],
        [_tool("c", "py_repl", {"code": "third()"})],
        [_tool("d", "submit_actions", _edit("VAL = 1", "VAL = 3"))],
        [_tool("e", "py_repl", {"code": "after_patch()"})],
    ]
    record, executed, requests, _ = _run(tmp_path, monkeypatch, turns, gated=False)
    assert {"first()", "second()", "after_patch()"} <= set(executed)
    assert ("third()" in executed) is (limit == 0)
    assert ("Research is now closed" in _tool_texts(requests[2])) is (limit > 0)
    events = [(e["action"], e.get("reason") or e.get("tool")) for e in record["repl_completion_events"]
              if e["event"] == "pre_edit_gate"]
    assert events == ([("opened", "reasoning"), ("refused", "py_repl")] if limit else [])
