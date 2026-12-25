"""Offline tests for the v1.7.3 time-aware patch gate and the opt-in run trace."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.engine import Engine
from router.providers import Router
from router.repl import session as session_mod
from router.repl.blob_store import BlobStore
from router.repl.hooks import CompletionLoop, Progress
from router.repl.repo_index import RepoGraph
from router.repl.tool_registry import ToolHistory
from router.repl.verification_state import VerificationState
from router.runner import HeadlessRunConfig, run_headless
from router.store import Store
from tests.test_router import model
from tests.test_v173_stall_and_verification import _make_session

BROAD = {"paths": ["app.py"]}
TARGETED = {"paths": ["app.py"], "start_line": 1, "end_line": 1}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _progress(clock: Clock, *, gate_at: float | None = 150.0, max_turns: int = 60) -> Progress:
    return Progress(max_turns, 5, patch_gate_at=gate_at, clock=clock)


def _research(progress: Progress, turns: int) -> None:
    for _ in range(turns):
        progress.turn(repl=True)


def test_time_gate_closes_research_until_a_patch_lands() -> None:
    clock = Clock()
    prog = _progress(clock)
    _research(prog, 20)
    clock.now = 149.9
    assert prog.patch_gate_refusal("py_repl", {"code": "1"}) is None
    clock.now = 150.0
    refusal = prog.patch_gate_refusal("py_repl", {"code": "1"})
    assert refusal is not None and refusal.startswith("py_repl rejected:") and "submit_actions" in refusal
    assert prog.patch_gate_refusal("read_files", BROAD) is not None
    assert any("Research is now closed" in n for n in prog.notices())
    assert prog.drain_patch_gate_events()[0] == {"action": "opened", "reason": "time", "research_turns": 20}
    assert prog.drain_patch_gate_events() == []

    prog.patch_applied()
    clock.now = 299.0
    assert prog.patch_gate_refusal("py_repl", {"code": "1"}) is None
    assert prog.patch_gate_refusal("read_files", BROAD) is None


def test_slowest_archived_successes_never_reach_the_gate() -> None:
    clock = Clock()
    prog = _progress(clock)
    clock.now = 134.0  # latest first edit of an archived passing run (300s limit)
    _research(prog, 14)
    assert prog.patch_gate_open() is False

    clock.now = 124.0  # most research calls before the first edit of an archived passing run
    prog = _progress(clock)
    _research(prog, 37)
    assert prog.patch_gate_open() is False


def test_no_timeout_leaves_only_the_turn_trigger() -> None:
    clock = Clock()
    clock.now = 1e9
    prog = _progress(clock, gate_at=None)
    _research(prog, 41)
    assert prog.patch_gate_open() is False
    _research(prog, 1)
    assert prog.patch_gate_open() is True
    assert prog.drain_patch_gate_events()[0]["reason"] == "turns"
    assert prog.is_pre_edit_stalled() is False


def test_targeted_reads_have_a_small_allowance_renewed_by_a_failed_edit() -> None:
    clock = Clock()
    clock.now = 200.0
    prog = _progress(clock)
    assert prog.patch_gate_refusal("read_files", TARGETED) is None
    assert prog.patch_gate_refusal("read_files", {"paths": ["app.py"], "symbol_queries": ["f"]}) is None
    assert prog.patch_gate_refusal("read_files", TARGETED) is not None
    prog.edit_failed()
    prog.edit_failed()
    assert prog.patch_gate_refusal("read_files", TARGETED) is None
    assert prog.patch_gate_refusal("read_files", TARGETED) is not None
    # Polling a job that is already running is never blocked.
    assert prog.patch_gate_refusal("py_poll", {"cancel": False}) is None


def test_disabled_gate_never_opens() -> None:
    clock = Clock()
    clock.now = 1e9
    prog = Progress(60, 5, patch_gate_enabled=False, patch_gate_at=1.0, clock=clock)
    _research(prog, 44)
    assert prog.patch_gate_refusal("py_repl", {"code": "1"}) is None


def _phase_session(workspace: Path, *, patch_gate: bool = True) -> session_mod.Session:
    (workspace / "tests").mkdir()
    (workspace / "tests" / "runtests.py").write_text("", encoding="utf-8")
    sess = object.__new__(session_mod.Session)
    sess.workspace = workspace
    sess.repo_graph = None
    sess.phase = None
    sess.max_turns, sess.exploration_limit = 60, 5
    sess.run_window, sess.patch_gate = (1000.0, 300.0), patch_gate
    return sess


def test_only_the_first_phase_of_a_fresh_run_is_gated(tmp_path: Path) -> None:
    sess = _phase_session(tmp_path)
    sess.enter_phase(0, "rev")
    assert sess.progress.patch_gate_enabled is True
    assert sess.progress.patch_gate_at == 1150.0
    sess.enter_phase(1, "rev")
    assert sess.progress.patch_gate_enabled is False
    assert sess.progress.patch_gate_at is None


def test_resumed_run_is_not_gated(tmp_path: Path) -> None:
    sess = _phase_session(tmp_path, patch_gate=False)
    sess.enter_phase(0, "rev")
    assert sess.progress.patch_gate_enabled is False


def _tool(cid: str, name: str, args: dict) -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turns: list[list[dict]], *, gated: bool,
         message: dict | None = None, collected: int = 0, lite: bool = False):
    """Drive the real engine and Session.action through a scripted native-tool transport."""
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    (root / "app.py").write_text("VAL = 1\nOTHER = 2\n", encoding="utf-8")
    executed: list[str] = []
    seen: list[dict] = []

    class LocalSession(session_mod.Session):
        maybe_compact = None

        def __init__(self, workspace, run_dir, *args, run_window=None, patch_gate=True, **kwargs):
            self.workspace = workspace
            self.blobs = BlobStore(run_dir / "blobs.db")
            self.history = ToolHistory()
            self.repo_graph = RepoGraph(workspace)
            self.repository_ast_index = "app.py:"
            self.verification = VerificationState(
                collected=collected, allow_scoped=not collected, collection_deferred=not collected)
            self.low_coverage = session_mod.LowCoverageGuard()
            seen.append({"run_window": run_window, "patch_gate": patch_gate})
            self.progress = Progress(60, 5, patch_gate_at=0.0 if gated else None)
            self.completion_loop = CompletionLoop()
            self.phase = 0
            self.pending = None
            self.patch_notice = self.batch_reads = self.collection_notice = ""
            self.active_skills = []
            self.profile = SimpleNamespace(mode="lite" if lite else "standard", reason="test", escalated_turn=None)
            self.lite_preload_paths, self.lite_extra_reads = [], set()
            self.behavioral_smoke_revision = None
            self.audit_rounds = self.workspace_seq = self.current_epoch = self._phase_offload_count = 0
            self.edit_failure_counts = {}
            self.line_style = "plain"
            self.served = session_mod.ServedFileRegistry()
            self._served_lock = threading.Lock()
            self.phase_start_python = session_mod._snapshot_python_sources(workspace)
            self._last_test_selector = ([], "")
            self.last_output_metrics = {}

            def request(op, **kw):
                executed.append(str(kw.get("code")))
                result = {"status": "ok", "stdout": "ok\n", "stderr": "", "error": None, "blobs_created": []}
                if "lf.test.run()" in str(kw.get("code")):
                    result["test_digests"] = [{
                        "workspace_rev": kw["workspace_rev"], "scope": "all", "passed": 1, "failed": 0, "errors": 0,
                        "skipped": 0, "duration_sec": 0.1, "failure_groups": [], "full_log_blob_id": "",
                        "passed_nodeids": [], "filtered_log": "1 passed"}]
                return result

            self.container = SimpleNamespace(request=request)

        def start(self):
            return None

        def close(self):
            return None

        def escalate(self, reason, revision, remaining=None):
            executed.append("ESCALATED")
            self.profile = SimpleNamespace(mode="standard", reason=reason, escalated_turn=1)

        def enter_phase(self, phase, revision, remaining_calls=None):
            self.phase = phase

    monkeypatch.setattr(session_mod, "Session", LocalSession)
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    script = iter(turns)
    requests: list[dict] = []

    def transport(base, route, key, body, timeout):
        requests.append(json.loads(json.dumps(body)))
        calls = next(script)
        return {"choices": [{"message": {"content": None, **(message or {}), "tool_calls": calls},
                             "finish_reason": "tool_calls"}]}

    outcome = run_headless(
        HeadlessRunConfig(
            workspace=root, goal="Fix app.py", models=[model(code_protocol="native")],
            commands="{python} -m compileall -q .", max_steps=len(turns), max_calls=len(turns),
            run_timeout=30, command_sandbox="docker", sandbox_image="test-repl",
            data_dir=tmp_path / "data", cleanup_data_dir=False,
        ),
        engine_cls=lambda store: Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport)),
    )
    return outcome["run_record"], executed, requests, seen


def _tool_texts(body: dict) -> str:
    return "\n".join(str(m.get("content")) for m in body["messages"] if m.get("role") == "tool")


def _edit(old: str, new: str) -> dict:
    return {"summary": "edit", "actions": [{"type": "edit", "path": "app.py", "old": old, "new": new}],
            "verify": False, "finish": False}


def test_engine_refuses_single_and_parallel_research_then_reopens_after_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = [
        [_tool("a", "py_repl", {"code": "blocked_probe()"})],
        [_tool("b1", "read_files", BROAD), _tool("b2", "read_files", TARGETED)],
        [_tool("c", "submit_actions", _edit("VAL = 1", "VAL = 3"))],
        [_tool("d", "py_repl", {"code": "allowed_probe()"})],
        [_tool("e", "read_files", BROAD)],
    ]
    record, executed, requests, seen = _run(tmp_path, monkeypatch, turns, gated=True)

    # The runner's timeout reaches the session, and this fresh run is eligible for gating.
    assert seen[0]["run_window"][1] == 30.0 and seen[0]["patch_gate"] is True
    assert "blocked_probe()" not in executed and "allowed_probe()" in executed
    texts = _tool_texts(requests[2])
    assert "py_repl rejected: research is closed" in texts
    assert "read_files rejected: research is closed" in texts
    assert "VAL = 1" in texts  # the targeted read in the same parallel batch still ran

    events = [e for e in record["repl_completion_events"] if e["event"] == "pre_edit_gate"]
    assert [e["action"] for e in events] == ["opened", "refused", "refused"]
    assert {e["tool"] for e in events if e["action"] == "refused"} == {"py_repl", "read_files"}


def test_ungated_engine_run_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, executed, requests, _ = _run(
        tmp_path, monkeypatch, [[_tool("a", "py_repl", {"code": "probe()"})], [_tool("b", "read_files", BROAD)]],
        gated=False,
    )
    assert "probe()" in executed
    assert not any(e["event"] == "pre_edit_gate" for e in record["repl_completion_events"])
    assert "rejected" not in _tool_texts(requests[1])


@pytest.mark.parametrize("parallel", [False, True])
def test_failed_edit_grants_one_more_targeted_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parallel: bool
) -> None:
    failing = [_tool("c", "submit_actions", _edit("NOT THERE", "x"))]
    if parallel:
        failing.append(_tool("c2", "py_repl", {"code": "sibling()"}))
    turns = [
        [_tool("a", "read_files", TARGETED)],
        [_tool("b", "read_files", {**TARGETED, "end_line": 2})],
        failing,
        [_tool("d", "read_files", {**TARGETED, "start_line": 2, "end_line": 2})],
        [_tool("e", "read_files", {**TARGETED, "start_line": 2, "end_line": 3})],
    ]
    record, executed, _, _ = _run(tmp_path, monkeypatch, turns, gated=True)
    refused = [e for e in record["repl_completion_events"]
               if e["event"] == "pre_edit_gate" and e.get("tool") == "read_files"]
    assert [e["call"] for e in refused] == [5]
    assert "sibling()" not in executed


SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"


def test_trace_records_redacted_text_reasoning_and_parallel_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setenv("LOWFORGE_JSON_DIAGNOSTICS", str(trace))
    turns = [
        [_tool("a", "py_repl", {"code": f"probe('{SECRET}')"})],
        [_tool("b1", "read_files", BROAD), _tool("b2", "read_files", TARGETED)],
    ]
    message = {"content": f"plan {SECRET}", "reasoning_content": f"why {SECRET} " + "x" * 30_000}
    _, executed, _, _ = _run(tmp_path, monkeypatch, turns, gated=False, message=message)

    text = trace.read_text(encoding="utf-8")
    assert SECRET not in text
    single, parallel = [r for r in map(json.loads, text.splitlines()) if r["event"] == "accepted"]
    assert single["tool"] == "py_repl" and single["content"].startswith("plan ")
    assert single["reasoning"].startswith("why ") and "chars omitted]" in single["reasoning"]
    assert len(single["reasoning"]) < 21_000
    assert [c["tool"] for c in parallel["calls"]] == ["read_files", "read_files"]
    # Masking applies to the trace only; the tool still receives the original arguments.
    assert any(SECRET in code for code in executed)


def test_trace_is_absent_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOWFORGE_JSON_DIAGNOSTICS", raising=False)
    _run(tmp_path, monkeypatch, [[_tool("a", "read_files", BROAD)]], gated=False)
    assert not list(tmp_path.rglob("trace.jsonl"))


FINISH = {"summary": "already correct", "actions": [], "verify": False, "finish": True}


def test_no_edit_finish_can_still_be_verified_by_the_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    turns = [[_tool(f"f{i}", "submit_actions", FINISH)] for i in range(4)]
    record, executed, _, _ = _run(tmp_path, monkeypatch, turns, gated=True, collected=1)
    assert "print(lf.test.run())" in executed
    assert [e["passed"] for e in record["repl_completion_events"] if e["event"] == "host_verify"] == [True]
    assert record["status"] != "loop_detected"


def test_rejected_no_edit_finish_allows_the_model_to_verify_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = [
        [_tool("a", "py_repl", {"code": "blocked_probe()"})],
        [_tool("b", "submit_actions", FINISH)],
        [_tool("c", "py_repl", {"code": "print(lf.test.run())  # model"})],
        [_tool("d", "submit_actions", FINISH)],
    ]
    record, executed, _, _ = _run(tmp_path, monkeypatch, turns, gated=True, collected=1)
    assert executed == ["print(lf.test.run())  # model"]
    assert any(e["event"] == "guard_pass" for e in record["repl_completion_events"])


def test_verification_allowance_is_granted_once() -> None:
    clock = Clock()
    clock.now = 200.0
    prog = _progress(clock)
    prog.finish_rejected()
    assert prog.patch_gate_blocks_repl() is False
    assert [prog.patch_gate_refusal("py_repl", {}) is None for _ in range(4)] == [True, True, True, False]
    prog.finish_rejected()
    assert prog.patch_gate_blocks_repl() is True


@pytest.mark.parametrize("native", [True, False])
def test_transports_without_native_reads_are_not_gated(tmp_path: Path, native: bool) -> None:
    sess = _make_session(tmp_path)
    sess.progress = Progress(60, 5, patch_gate_at=0.0)
    sess.pending = ([], {}, native, False)
    out = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "1"}}, "rev")
    assert out.startswith("py_repl rejected:") is native


@pytest.mark.parametrize("parallel", [False, True])
def test_refused_call_does_not_escalate_a_lite_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parallel: bool
) -> None:
    calls = [_tool("a", "py_repl", {"code": "probe()"})]
    if parallel:
        calls.append(_tool("b", "read_files", TARGETED))
    record, executed, _, _ = _run(tmp_path, monkeypatch, [calls], gated=True, lite=True)
    assert executed == []
    assert any(e["event"] == "pre_edit_gate" and e["action"] == "refused" for e in record["repl_completion_events"])


def test_trace_never_raises_and_masks_every_event(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    router = object.__new__(Router)
    router.json_diagnostics = str(trace)
    router._json_trace("odd", text="bad \ud83d surrogate", other=object())
    router._json_rejection({"call": 1}, ValueError("x"), {"message": {"content": SECRET}}, None, "native")
    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in rows] == ["odd", "json_format"]
    assert SECRET not in trace.read_text(encoding="utf-8")
