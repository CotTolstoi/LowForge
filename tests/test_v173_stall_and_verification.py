"""Offline unit tests for LowForge v1.7.3 (P1 stall escalation, P2 selected_digest guard, P3 Cancelled OTel flush)."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from router import VERSION
from router.engine import Engine
from router.providers import Cancelled, Router
from router.repl import session as session_mod
from router.repl.blob_store import BlobStore
from router.repl.hooks import CompletionLoop, Progress
from router.repl.pytest_digest import FailureGroup, TestDigest
from router.repl.repo_index import RepoGraph
from router.repl.session import Session
from router.repl.tool_registry import ToolHistory
from router.repl.verification_state import VerificationState
from router.schemas import PROFILES, tool_surface_digest
from router.store import Store
from router.telemetry import compute_run_kpis, export_otel_jsonl
from tests.test_router import model


def _make_session(workspace: Path, *, max_turns: int = 30, detected_runner: str = "pytest") -> Session:
    blobs = BlobStore(workspace / ".blobs.db")
    sess = object.__new__(Session)
    sess.workspace = workspace
    sess.blobs = blobs
    sess.obs_archive_dir = None
    sess.phase = 0
    sess.progress = Progress(max_turns=max_turns)
    sess.verification = VerificationState(
        collected=0,
        allow_scoped=True,
        collection_deferred=True,
        detected_runner=detected_runner,
    )
    sess.behavioral_smoke_revision = None
    sess.patch_notice = ""
    sess.repo_graph = None
    sess.last_output_metrics = {}
    sess._last_test_selector = ([], "")
    sess.container = SimpleNamespace(
        request=lambda op, **kw: {"status": "ok", "stdout": "", "stderr": "", "error": None, "blobs_created": []}
    )
    return sess


def test_p1_progress_unshadowed_stall_escalation_and_reread_tracking() -> None:
    prog = Progress(max_turns=60, exploration_limit=5, research_limit=8)

    # 5 py_repl + 3 read_files => repl_turns=5 AND research_turns=8; neither shadows the other
    for i in range(5):
        prog.turn(repl=True)
    for i in range(3):
        prog.turn(repl=False)
        prog.record_read_files(1, paths=[f"mod_{i}.py"])

    notices_8 = prog.notices()
    assert any("5 exploration turns without a patch" in n for n in notices_8)
    assert any("8 research turns without a patch" in n for n in notices_8)

    # At 30 turns (e.g., sphinx-9658), stall_escalation (>30) must NOT fire and is_pre_edit_stalled is False
    for i in range(22):
        prog.turn(repl=False)
        prog.record_read_files(1, paths=[f"extra_{i}.py"])
    assert prog.research_turns_since_patch == 30
    assert prog.stall_escalation_threshold() == 36
    assert prog.hard_stall_threshold() == 45
    assert prog.is_pre_edit_stalled() is False
    assert not any("Stop re-reading already inspected files" in n for n in prog.notices())

    # Post-compaction re-read emits reminder naming already inspected files
    prog.note_compaction()
    prog.record_read_files(1, paths=["./mod_0.py"])
    assert prog.post_compaction_rereads == {"mod_0.py": 1}
    reread_notices = prog.notices()
    assert any("Re-reading already inspected file(s) after compaction (mod_0.py)" in n for n in reread_notices)
    # Consumed once
    assert not any("Re-reading already inspected file(s)" in n for n in prog.notices())

    # At 36 turns, stall escalation directive fires
    for _ in range(6):
        prog.turn(repl=False)
    assert prog.research_turns_since_patch == 36
    assert any("Stop re-reading already inspected files" in n for n in prog.notices())

    # At 43 turns, final warning fires; at 45 turns, is_pre_edit_stalled() becomes True
    for _ in range(7):
        prog.turn(repl=False)
    assert prog.research_turns_since_patch == 43
    assert any("near pre-edit limit 45" in n for n in prog.notices())
    for _ in range(2):
        prog.turn(repl=False)
    assert prog.is_pre_edit_stalled() is True

    # Applying a patch resets counters and re-read tracking
    prog.patch_applied(suggested_test="tests/test_mod.py")
    assert prog.research_turns_since_patch == 0
    assert prog.compaction_seen is False
    assert prog.seen_read_paths == set()
    assert prog.post_compaction_rereads == {}
    assert prog.is_pre_edit_stalled() is False


def test_p1_parallel_repl_calls_completion_loop_and_pre_edit_stall_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run_scenario(mode: str, tmp_sub: Path) -> tuple[dict, list[dict]]:
        root = tmp_sub / "repo"
        root.mkdir(parents=True)
        (root / "app.py").write_text("VAL = 1\n", encoding="utf-8")

        class LocalSession(session_mod.Session):
            maybe_compact = None

            def __init__(self, workspace, run_dir, *args, **kwargs):
                self.workspace = workspace
                self.blobs = BlobStore(run_dir / "blobs.db")
                self.history = ToolHistory()
                self.repo_graph = RepoGraph(workspace)
                self.repository_ast_index = "app.py:"
                self.verification = VerificationState(collected=0, allow_scoped=True, collection_deferred=True)
                self.low_coverage = session_mod.LowCoverageGuard()
                self.progress = Progress(60, 5, hard_stall_limit=3 if mode == "stall" else 60)
                self.completion_loop = CompletionLoop()
                self.phase = 0
                self.pending = None
                self.patch_notice = ""
                self.batch_reads = ""
                self.collection_notice = ""
                self.active_skills = []
                self.profile = SimpleNamespace(mode="standard", reason="test", escalated_turn=None)
                self.behavioral_smoke_revision = None
                self.audit_rounds = 0
                self.workspace_seq = 0
                self.edit_failure_counts = {}
                self.current_epoch = 0
                self.line_style = "plain"
                self.served = session_mod.ServedFileRegistry()
                self._served_lock = threading.Lock()
                self.phase_start_python = session_mod._snapshot_python_sources(workspace)
                self._phase_offload_count = 0
                self._last_test_selector = ([], "")
                self.last_output_metrics = {}
                self.container = SimpleNamespace(
                    request=lambda op, **kw: {"status": "ok", "stdout": "ok\n", "stderr": "", "error": None, "blobs_created": []}
                )

            def start(self):
                return None

            def close(self):
                return None

            def enter_phase(self, phase, revision, remaining_calls=None):
                self.phase = phase

            def sync_completion(self, revision):
                self.completion_loop.sync(revision, None)
                return self.completion_loop

            def finish_blocker(self, revision, smoke_paths):
                return "missing tests"

        monkeypatch.setattr(session_mod, "Session", LocalSession)
        monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")

        store = Store(tmp_sub / "store")
        store.put("model", model(code_protocol="native"))
        store.put("project", {
            "id": "p",
            "name": "p",
            "root": str(root),
            "goal": "Fix app.py",
            "commands": "{python} -m compileall -q .",
            "max_steps": 12,
            "max_calls": 12,
            "review": False,
            "model_preflight": False,
            "command_sandbox": "docker",
            "sandbox_image": "test-repl",
        })

        calls = {"n": 0}

        def transport(base, route, key, body, timeout):
            calls["n"] += 1
            if mode == "loop":
                # Identical parallel batch 5 times => CompletionLoop must trip on _repl_calls
                tc = [{"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"]})}}]
            else:
                # Varied arguments 3 times => pre_edit_research_stall stops cleanly as blocked
                tc = [{"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"], "start_line": calls["n"], "end_line": calls["n"]})}}]
            return {"choices": [{"message": {"content": None, "tool_calls": tc}, "finish_reason": "tool_calls"}]}

        eng = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
        try:
            run = eng.start("p")
            eng.thread.join(20)
            saved = store.get("run", run["id"])
            return saved, list(saved.get("repl_completion_events") or [])
        finally:
            eng.close()
            store.close()

    loop_run, _ = run_scenario("loop", tmp_path / "loop_case")
    assert loop_run["status"] == "loop_detected"
    assert loop_run["termination_kind"] == "loop_detected"
    assert loop_run["calls"] == 6

    stall_run, stall_events = run_scenario("stall", tmp_path / "stall_case")
    assert stall_run["status"] == "blocked"
    assert stall_run["termination_kind"] == "pre_edit_research_stall"
    assert stall_run["calls"] == 3
    assert any(
        e.get("event") == "pre_edit_research_stall" and e.get("reason") == "pre_edit_research_stall"
        for e in stall_events
    )


def test_p2_failed_selected_digest_protected_from_narrower_or_unrelated_overwrite(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("X = 1\n", encoding="utf-8")
    sess = _make_session(tmp_path, max_turns=30, detected_runner="pytest")

    fail_digest = {
        "workspace_rev": "rev1",
        "scope": "selected",
        "passed": 0,
        "failed": 2,
        "errors": 0,
        "skipped": 0,
        "duration_sec": 0.3,
        "failure_groups": [
            {"exception_type": "AssertionError", "location": "tests/_core/test_plot.py:10", "traceback": "tb", "sample_nodeid": "tests._core.test_plot::test_a", "count": 1},
            {"exception_type": "AssertionError", "location": "tests/test_relational.py:20", "traceback": "tb", "sample_nodeid": "tests.test_relational::test_b", "count": 1},
        ],
        "full_log_blob_id": "b1",
        "passed_nodeids": [],
        "filtered_log": "2 failed",
    }
    pass_unrelated = {
        "workspace_rev": "rev1",
        "scope": "selected",
        "passed": 255,
        "failed": 0,
        "errors": 0,
        "skipped": 6,
        "duration_sec": 0.5,
        "failure_groups": [],
        "full_log_blob_id": "b2",
        "passed_nodeids": ["tests._core.test_scales::test_ok"],
        "filtered_log": "255 passed",
    }
    pass_same_target = {
        "workspace_rev": "rev1",
        "scope": "selected",
        "passed": 2,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
        "duration_sec": 0.2,
        "failure_groups": [],
        "full_log_blob_id": "b3",
        "passed_nodeids": ["tests._core.test_plot::test_a", "tests.test_relational::test_b"],
        "filtered_log": "2 passed",
    }

    responses = [fail_digest, pass_unrelated]
    idx = {"i": 0}

    def fake_req(op, **kw):
        if "smoke_imports" in str(kw.get("code", "")):
            return {"status": "ok", "stdout": "", "stderr": "", "error": None, "blobs_created": []}
        row = dict(responses[idx["i"]])
        idx["i"] += 1
        return {
            "status": "ok", "stdout": "", "stderr": "", "error": None, "blobs_created": [],
            "test_digests": [row],
        }

    sess.container = SimpleNamespace(request=fake_req)

    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/_core/test_plot.py', 'tests/test_relational.py']))"}}, "rev1")
    assert sess.verification.failed_selected_rev == "rev1"
    assert sess.finish_blocker("rev1", []) is not None

    # Narrow/unrelated passing run on same rev1 MUST NOT clear the failure
    out_unrel = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/_core/test_scales.py']))"}}, "rev1")
    assert "[HARNESS HOOK] Verification passed" not in out_unrel
    assert sess.verification.passing_digest("rev1") is None
    blocker = sess.finish_blocker("rev1", [])
    assert blocker is not None
    assert "tests/_core/test_plot.py" in blocker

    # Case (a): re-running the failed targets without narrowing k and passing DOES clear failure
    idx["i"] = 0
    responses[:] = [pass_same_target]
    out_same = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/_core/test_plot.py', 'tests/test_relational.py']))"}}, "rev1")
    assert "[HARNESS HOOK] Verification passed" in out_same
    assert sess.finish_blocker("rev1", []) is None

    # Case (c): k='not ...' narrowed pass requires behavioral smoke on rev1 before clearing
    idx["i"] = 0
    responses[:] = [fail_digest, {**pass_same_target, "passed": 1, "passed_nodeids": ["tests.test_relational::test_b"]}]
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/_core/test_plot.py', 'tests/test_relational.py']))"}}, "rev1")
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/_core/test_plot.py', 'tests/test_relational.py'], k='not test_a'))"}}, "rev1")
    assert sess.verification.passing_digest("rev1") is None
    assert "behavioral assert" in (sess.finish_blocker("rev1", []) or "")

    # Running a behavioral py_repl assert sets behavioral_smoke_revision='rev1' and promotes narrowed pass
    sess.behavioral_smoke_revision = "rev1"
    assert sess.finish_blocker("rev1", []) is None

    # Case (b): scope="all" passing clears selected failure on rev1
    st_all = VerificationState(collected=10, allow_scoped=True)
    st_all.record_digest(TestDigest("rev1", "selected", 0, 1, 0, 0, 0.1), targets=["tests/test_a.py"])
    assert st_all.passing_digest("rev1") is None
    st_all.record_digest(TestDigest("rev1", "all", 10, 0, 0, 0, 0.2))
    assert st_all.passing_digest("rev1") is not None

    # Case (d): after_patch on rev2 clears prior rev1 failure; 0-test overwrite guard stays intact
    sess.after_patch(["mod.py"], "rev2", batch_report={"ok": True})
    assert sess.verification.failed_selected_rev is None
    st_zero = VerificationState(collected=10, allow_scoped=True)
    st_zero.record_digest(TestDigest("rev2", "selected", 5, 0, 0, 0, 0.1), targets=["tests/test_a.py"])
    assert st_zero.record_digest(TestDigest("rev2", "selected", 0, 0, 0, 0, 0.1), targets=["tests/test_a.py"]) is False
    assert st_zero.selected_digest.passed == 5


def test_p3_dispatch_flushes_usage_and_otel_on_cancelled_timeout(tmp_path: Path) -> None:
    stop = threading.Event()
    prof = model(pricing={"input_per_1m_usd": 0.15, "cached_input_per_1m_usd": 0.003, "output_per_1m_usd": 0.60})

    # Case A: HTTP 200 payload completes right as stop is set -> usage & cost flushed before Cancelled
    def fast_transport(base, route, key, body, timeout):
        stop.set()
        return {
            "choices": [{"message": {"content": '{"summary":"ok","actions":[],"finish":false}'}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 1234,
                "completion_tokens": 56,
                "prompt_tokens_details": {"cached_tokens": 800},
                "completion_tokens_details": {"reasoning_tokens": 20},
            },
        }

    router = Router([prof], stop, lambda _: None, transport=fast_transport)
    metric = {"call": 1, "model": prof["model"], "status": "pending", "input_tokens": None, "output_tokens": None}
    router.metrics["requests"].append(metric)
    with pytest.raises(Cancelled):
        router._dispatch(prof, "", {"model": prof["model"], "messages": []}, metric, "code")

    assert metric["status"] == "ok"
    assert metric["input_tokens"] == 1234
    assert metric["cached_input_tokens"] == 800
    assert metric["output_tokens"] == 56
    assert metric["reasoning_tokens"] == 20
    assert metric["usage_accounted"] is True
    assert metric["cost_usd"] > 0.0
    assert router.cost_usd == metric["cost_usd"]

    # Calling _finalize_usage_and_cost again is idempotent (zero double-accounting)
    router._finalize_usage_and_cost(prof, {"choices": [{}], "usage": {"prompt_tokens": 999, "completion_tokens": 99}}, metric)
    assert router.cost_usd == metric["cost_usd"]

    otel_path = export_otel_jsonl(
        tmp_path / "otel.jsonl",
        {"id": "run1", "status": "stopped", "calls": 1, "cost_usd": router.cost_usd, "model_metrics": router.metrics},
    )
    rows = [json.loads(l) for l in otel_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert rows[0]["gen_ai.usage.input_tokens"] == 1234
    assert rows[0]["gen_ai.usage.output_tokens"] == 56
    assert rows[0]["gen_ai.usage.cache_read.input_tokens"] == 800
    assert rows[-1]["lowforge.kpis"]["total_input_tokens"] == 1234
    assert rows[-1]["lowforge.kpis"]["total_cost_usd"] == router.cost_usd

    # Case B: truly incomplete request when stop is set -> status='cancelled'
    stop2 = threading.Event()
    release = threading.Event()

    def slow_transport(base, route, key, body, timeout):
        stop2.set()
        release.wait(2.0)
        return {"choices": [{"message": {"content": "{}"}}]}

    router2 = Router([prof], stop2, lambda _: None, transport=slow_transport)
    metric2 = {"call": 1, "model": prof["model"], "status": "pending"}
    router2.metrics["requests"].append(metric2)
    try:
        with pytest.raises(Cancelled):
            router2._dispatch(prof, "", {"model": prof["model"], "messages": []}, metric2, "code")
        assert metric2["status"] == "cancelled"
    finally:
        release.set()


def test_v173_invariants() -> None:
    assert tool_surface_digest() == "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"
    assert VERSION == "1.7.13"
    assert PROFILES["fast_low_reasoning"].t_high == 95_000
