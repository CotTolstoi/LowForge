"""A change is not reported as verified while the model's own latest check fails on that revision."""
from __future__ import annotations

import json
import threading
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.engine import Engine
from router.providers import Router
from router.repl import session as session_mod
from router.repl.blob_store import BlobStore
from router.repl.hooks import CompletionLoop, Progress
from router.repl.pytest_digest import TestDigest
from router.repl.repo_index import RepoGraph
from router.repl.session import Session
from router.repl.tool_registry import ToolHistory
from router.repl.verification_state import VerificationState
from router.store import Store
from tests.test_router import model

CHECK = "import app\nassert app.value() == {}"


def _error(kind: str, message: str = "") -> dict:
    return {"status": "error", "stdout": "", "stderr": "", "blobs_created": [],
            "error": {"type": kind, "message": message, "tb": ""}}


OK = {"status": "ok", "stdout": "", "stderr": "", "error": None, "blobs_created": []}


def _session(workspace: Path, reply) -> Session:
    sess = object.__new__(Session)
    sess.workspace = workspace
    sess.blobs = BlobStore(workspace / ".blobs.db")
    sess.phase = 0
    sess.progress = Progress(max_turns=30)
    sess.verification = VerificationState(collected=0, allow_scoped=True, collection_deferred=True)
    sess.behavioral_smoke_revision = None
    sess.patch_notice = ""
    sess.container = SimpleNamespace(request=lambda op, **kw: dict(reply(kw.get("code", ""))))
    return sess


def _run(sess: Session, code: str, revision: str) -> None:
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": code}}, revision)


def test_failed_assert_is_tracked_per_revision_until_a_check_passes(tmp_path: Path) -> None:
    replies = {"1": _error("AssertionError", "got 2"), "2": OK, "3": _error("NameError", "x")}
    sess = _session(tmp_path, lambda code: replies[code[-1]])
    assert sess.own_check_status("a") == "none"
    _run(sess, CHECK.format(2), "a")
    assert sess.own_check_status("a") == "passed"
    _run(sess, CHECK.format(1), "a")  # a later failure outweighs an earlier pass
    assert sess.own_check_status("a") == "failed"
    assert sess.own_check_status("b") == "none"
    _run(sess, CHECK.format(3), "a")  # a broken script neither resolves nor adds a failure
    assert sess.own_check_status("a") == "failed"
    _run(sess, CHECK.format(2), "a")
    assert sess.own_check_status("a") == "passed"


def test_setup_errors_and_non_behavioral_asserts_do_not_count(tmp_path: Path) -> None:
    sess = _session(tmp_path, lambda code: _error("AssertionError") if "len(" in code else _error("RuntimeError"))
    _run(sess, CHECK.format(1), "a")
    _run(sess, "items = [1]\nassert len(items) == 2", "a")
    assert sess.own_check_status("a") == "none"


def test_reminder_is_given_once_per_revision_and_a_patch_clears_the_failure(tmp_path: Path) -> None:
    sess = _session(tmp_path, lambda code: _error("AssertionError", "got 2"))
    _run(sess, CHECK.format(1), "a")
    assert "(got 2)" in sess.failed_check_reminder("a")
    assert sess.failed_check_reminder("a") is None
    assert sess.own_check_status("a") == "failed"
    sess._reset_behavioral_smoke()
    assert sess.own_check_status("a") == "none"


class LocalSession(session_mod.Session):
    """Session without Docker: `lf.test.run` passes, and asserts on 1 fail."""
    maybe_compact = None

    def __init__(self, workspace, run_dir, *args, **kwargs):
        self.workspace = workspace
        self.blobs = BlobStore(run_dir / "blobs.db")
        self.history = ToolHistory()
        self.repo_graph = RepoGraph(workspace)
        self.repository_ast_index = "app.py:"
        self.verification = VerificationState(collected=5, allow_scoped=True, collection_deferred=True)
        self.low_coverage = session_mod.LowCoverageGuard()
        self.progress = Progress(60, 5)
        self.completion_loop = CompletionLoop()
        self.phase = 0
        self.pending = None
        self.patch_notice = self.batch_reads = self.collection_notice = ""
        self.active_skills = []
        self.profile = SimpleNamespace(mode="standard", reason="test", escalated_turn=None)
        self.behavioral_smoke_revision = None
        self.audit_rounds = self.workspace_seq = self.current_epoch = self._phase_offload_count = 0
        self.edit_failure_counts = {}
        self.line_style = "plain"
        self.served = session_mod.ServedFileRegistry()
        self._served_lock = threading.Lock()
        self.phase_start_python = session_mod._snapshot_python_sources(workspace)
        self._last_test_selector = ([], "")
        self.last_output_metrics = {}
        self.container = SimpleNamespace(request=self._request)

    def _request(self, op, workspace_rev="", code="", **kwargs):
        if "lf.test.run" in code:
            digest = TestDigest(workspace_rev=workspace_rev, scope="selected", passed=5, failed=0, errors=0,
                                skipped=0, duration_sec=0.1)
            return {**OK, "test_digests": [asdict(digest)]}
        return dict(_error("AssertionError", "got 2") if code.endswith("== 1") else OK)

    def start(self):
        return None

    def close(self):
        return None

    def enter_phase(self, phase, revision, remaining_calls=None):
        self.phase = phase


PATCH = ("submit_actions", {"summary": "patch", "verify": False, "finish": False, "actions": [
    {"type": "edit", "path": "app.py", "old": "return 1", "new": "return 2"}]})
TESTS = ("py_repl", {"code": "print(lf.test.run(targets=['tests/test_app.py']))"})
FAILED = ("py_repl", {"code": CHECK.format(1)})
PASSED = ("py_repl", {"code": CHECK.format(2)})
FINISH = ("submit_actions", {"summary": "done", "verify": True, "finish": True, "actions": []})


@pytest.mark.parametrize("script, status, own_check, reminders", [
    ([PATCH, TESTS, PASSED, FINISH], "verified", "passed", 0),
    ([PATCH, TESTS, FINISH], "verified", "none", 0),
    ([PATCH, FAILED, TESTS, FINISH, PASSED, FINISH], "verified", "passed", 1),
    ([PATCH, FAILED, TESTS, FINISH, FINISH], "unverified", "failed", 1),
])
def test_engine_reports_the_evidence_behind_the_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script, status, own_check, reminders
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    monkeypatch.setattr(session_mod, "Session", LocalSession)
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    monkeypatch.setattr("router.engine.run_checks", lambda *args, **kwargs: (True, "ok"))
    store = Store(tmp_path / "store")
    store.put("model", model(code_protocol="native"))
    store.put("project", {
        "id": "p", "name": "p", "root": str(root), "goal": "Fix app.py", "commands": "{python} -m compileall -q .",
        "max_steps": 12, "max_calls": 12, "review": False, "model_preflight": False,
    })
    steps = iter(script)

    def transport(base, route, key, body, timeout):
        name, arguments = next(steps)
        return {"choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}}]}

    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        run = engine.start("p")
        engine.thread.join(30)
        saved = store.get("run", run["id"])
    finally:
        engine.close()
        store.close()
    assert saved["status"] == "done", saved.get("error")
    assert saved["verification_status"] == status
    assert saved["published_unverified"] is (status == "unverified")
    assert saved["verification_evidence"] == {"tests_passed": 5, "test_scope": "selected", "own_check": own_check,
                                              "old_tests_not_compared": True}  # this sandbox runs no tests
    events = saved["repl_completion_events"]
    assert sum(event.get("hook") == "failed_own_check" for event in events) == reminders
    assert (root / "app.py").read_text(encoding="utf-8") == "def value():\n    return 2\n"
    assert next(steps, None) is None
