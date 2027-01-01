"""Offline unit and integration tests for LowForge v1.7.0 cost accounting and guardrails."""
from __future__ import annotations

import json
import time
from pathlib import Path
from threading import Event

import pytest

from router.engine import Engine
from router.guardrails import GuardrailsConfig, RunGuardrails, compute_request_cost_usd
from router.providers import ProviderError, Router, validate_model
from router.repl.hooks import CompletionLoop
from router.store import Store
from router.telemetry import compute_run_kpis, export_otel_jsonl


def test_compute_request_cost_usd_and_missing_pricing() -> None:
    assert compute_request_cost_usd(1000, 500, 200, None) == 0.0
    assert compute_request_cost_usd(1000, 500, 200, {}) == 0.0
    pricing = {
        "input_per_1m_usd": 0.27,
        "cached_input_per_1m_usd": 0.07,
        "output_per_1m_usd": 1.10,
    }
    # 800 uncached @ 0.27/M + 200 cached @ 0.07/M + 500 output @ 1.10/M
    expected = round((800 * 0.27 + 200 * 0.07 + 500 * 1.10) / 1_000_000.0, 8)
    assert compute_request_cost_usd(1000, 500, 200, pricing) == expected


def test_cost_usd_matches_otel_over_100_requests(tmp_path: Path) -> None:
    model = validate_model({
        "name": "ds-priced",
        "model": "deepseek-chat",
        "base": "https://api.deepseek.com/v1",
        "roles": ["code"],
        "pricing": {
            "input_per_1m_usd": 1.0,
            "cached_input_per_1m_usd": 0.25,
            "output_per_1m_usd": 2.0,
        },
    })
    model["id"] = "m-priced"

    def transport(base, route, key, body, timeout):
        return {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "summary": "inspect",
                        "actions": [{"type": "read", "path": "a.py"}],
                        "finish": False,
                    }),
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "prompt_tokens_details": {"cached_tokens": 400},
            },
        }

    router = Router([model], Event(), lambda _: None, transport=transport)
    router.limit = 150
    try:
        for _ in range(105):
            router.complete("code", "sys", lambda _: "user")
    finally:
        router.close()

    assert len(router.metrics["requests"]) == 100  # truncated window
    per_call = compute_request_cost_usd(1000, 500, 400, model["pricing"])
    expected_total = round(per_call * 105, 8)
    assert router.usage["cost_usd"] == pytest.approx(expected_total, abs=1e-7)

    run = {"id": "r" * 32, "status": "done", "calls": 105, "usage": dict(router.usage), "model_metrics": router.metrics}
    kpis = compute_run_kpis(run)
    assert kpis["total_cost_usd"] == pytest.approx(expected_total, abs=1e-7)

    otel_path = export_otel_jsonl(tmp_path / "otel.jsonl", run)
    rows = [json.loads(line) for line in otel_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert rows[0]["lowforge.cost_usd"] == pytest.approx(per_call, abs=1e-8)
    assert rows[-1]["lowforge.kpis"]["total_cost_usd"] == pytest.approx(expected_total, abs=1e-7)


def test_guardrails_unit_checks_and_completion_loop_non_interference() -> None:
    # max_step_tokens == 0 disables token check
    disabled = RunGuardrails(GuardrailsConfig(max_step_tokens=0))
    disabled.check_step_tokens(250_000)

    enabled = RunGuardrails(GuardrailsConfig(
        max_cost_usd=0.05,
        max_step_seconds=1.5,
        max_step_tokens=1000,
        circuit_breaker_repeats=3,
    ))
    with pytest.raises(ProviderError) as exc_cost:
        enabled.check_cost(0.05)
    assert exc_cost.value.kind == "cost_budget"

    with pytest.raises(ProviderError) as exc_time:
        enabled.check_step_timeout(1.6)
    assert exc_time.value.kind == "step_timeout"

    with pytest.raises(ProviderError) as exc_tok:
        enabled.check_step_tokens(1001)
    assert exc_tok.value.kind == "step_token_budget"

    # Circuit breaker trips on 3 identical turns on same revision, resets on new revision
    enabled.observe_tool_turn("sigA", "rev1", ("ev",))
    enabled.observe_tool_turn("sigA", "rev1", ("ev",))
    enabled.observe_tool_turn("sigA", "rev2", ("ev",))  # reset
    enabled.observe_tool_turn("sigA", "rev2", ("ev",))
    with pytest.raises(ProviderError) as exc_cb:
        enabled.observe_tool_turn("sigA", "rev2", ("ev",))
    assert exc_cb.value.kind == "circuit_breaker"

    # CompletionLoop Phase Done Guard host_verify trigger at guard_count==3 stays intact
    loop = CompletionLoop()
    loop.sync("rev1", None)
    assert loop.observe("guard", "Call py_repl", missing_verification=True) == "continue"
    assert loop.observe("guard", "Call py_repl", missing_verification=True) == "continue"
    assert loop.observe("guard", "Call py_repl", missing_verification=True) == "verify"


def _run_engine_with_guardrail(tmp_path: Path, guardrails: dict, transport) -> dict:
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    store = Store(tmp_path / "data")
    store.put("project", {
        "id": "p1",
        "name": "p1",
        "goal": "Update app.py",
        "root": str(proj),
        "commands": "{python} -c \"print('ok')\"",
        "max_steps": 10,
        "max_calls": 20,
        "guardrails": guardrails,
    })
    store.put("model", {
        "id": "m1",
        "name": "priced-mock",
        "model": "deepseek-chat",
        "base": "https://api.deepseek.com/v1",
        "roles": ["code"],
        "enabled": True,
        "pricing": {
            "input_per_1m_usd": 1000.0,
            "cached_input_per_1m_usd": 1000.0,
            "output_per_1m_usd": 1000.0,
        },
    })
    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport=transport))
    try:
        run = engine.start("p1")
        deadline = time.time() + 15
        while time.time() < deadline:
            cur = store.get("run", run["id"])
            if cur.get("status") not in ("queued", "running", "publishing"):
                return cur
            time.sleep(0.05)
        raise AssertionError("Engine timed out")
    finally:
        engine.close()


def test_engine_enforces_cost_budget_and_step_token_budget(tmp_path: Path) -> None:
    def transport(base, route, key, body, timeout):
        return {
            "choices": [{
                "message": {"content": json.dumps({"summary": "read", "actions": [{"type": "read", "path": "app.py"}], "finish": False})},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 500, "completion_tokens": 500},
        }

    # 1000 tokens @ $1000/1M = $1.00 per call -> hits max_cost_usd=0.50 immediately
    run_cost = _run_engine_with_guardrail(tmp_path / "cost", {"max_cost_usd": 0.50}, transport)
    assert run_cost["status"] == "failed"
    assert run_cost["termination_kind"] == "cost_budget"

    # max_step_tokens=900 -> 1000 tokens exceeds budget
    run_tok = _run_engine_with_guardrail(tmp_path / "tok", {"max_step_tokens": 900}, transport)
    assert run_tok["status"] == "failed"
    assert run_tok["termination_kind"] == "step_token_budget"


def test_engine_enforces_step_timeout(tmp_path: Path) -> None:
    def slow_transport(base, route, key, body, timeout):
        time.sleep(0.15)
        return {
            "choices": [{
                "message": {"content": json.dumps({"summary": "read", "actions": [{"type": "read", "path": "app.py"}], "finish": False})},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }

    run = _run_engine_with_guardrail(tmp_path / "time", {"max_step_seconds": 0.05}, slow_transport)
    assert run["status"] == "failed"
    assert run["termination_kind"] == "step_timeout"


def test_engine_repl_circuit_breaker_in_single_and_parallel_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from router.repl import session as session_mod

    class FakeSession:
        def __init__(self, workspace, *args, **kwargs):
            from router.repl.tool_registry import ToolHistory

            self.workspace = workspace
            self.history = ToolHistory()
            self.repository_ast_index = ""
            self.active_skills = []
            self.profile = None
            self.last_output_metrics = {}
            self.verification = type("V", (), {
                "digest": None,
                "collected": 0,
                "passing_digest": staticmethod(lambda rev: None),
                "finish_blocker": staticmethod(lambda rev, ch=None: None),
            })()
            self.low_coverage = type("LC", (), {"intervention_count": 0})()
            self._loop = CompletionLoop()
            self.progress = type("P", (), {"turns_used": 0})()

        def start(self):
            pass

        def commit(self, feedback, repl=False):
            pass

        def commit_batch(self, ordered_results):
            pass

        def sandbox_ready(self, wait=True):
            pass

        def enter_phase(self, phase, rev, rem):
            pass

        def turn(self, answer, calls):
            pass

        def sync_completion(self, rev):
            self._loop.sync(rev, None)
            return self._loop

        def action(self, answer, rev):
            return "ok"

        def close(self):
            pass

    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "fake-image:1.6")
    monkeypatch.setattr(session_mod, "Session", FakeSession)
    monkeypatch.setattr(session_mod, "resolve_ext4_run_dir", lambda root, run_dir, rid: (run_dir, False))
    monkeypatch.setattr(session_mod, "ensure_container_readable", lambda path: None)

    def make_transport(parallel: bool):
        def transport(base, route, key, body, timeout):
            if parallel:
                tool_calls = [
                    {"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"]})}},
                    {"id": "c2", "type": "function", "function": {"name": "py_repl", "arguments": json.dumps({"code": "1+1"})}},
                ]
            else:
                tool_calls = [
                    {"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"]})}},
                ]
            return {
                "choices": [{"message": {"content": None, "tool_calls": tool_calls}, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        return transport

    run_single = _run_engine_with_guardrail(tmp_path / "single", {"circuit_breaker_repeats": 3}, make_transport(False))
    assert run_single["status"] == "failed"
    assert run_single["termination_kind"] == "circuit_breaker"
    assert run_single["calls"] == 3

    run_parallel = _run_engine_with_guardrail(tmp_path / "parallel", {"circuit_breaker_repeats": 3}, make_transport(True))
    assert run_parallel["status"] == "failed"
    assert run_parallel["termination_kind"] == "circuit_breaker"
    assert run_parallel["calls"] == 3
