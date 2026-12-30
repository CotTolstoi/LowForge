from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from router import VERSION
from router.engine import Engine, REPL_CODE_PROMPT, validate_project
from router.providers import Router
from router.repl import session as session_mod
from router.repl.blob_store import BlobStore
from router.repl.hooks import CompletionLoop, Progress
from router.repl.pytest_digest import TestDigest
from router.repl.repo_index import RepoGraph
from router.repl.session import Session
from router.repl.tool_registry import ToolHistory
from router.repl.verification_state import VerificationState
from router.schemas import tool_surface_digest
from router.store import Store
from router.verification import Verification, task_editable_tests
from tests.test_router import model


def test_task_editable_tests_semantics_and_scale_performance() -> None:
    paths = {f"pkg_{i // 100:02d}/mod_{i:04d}.py": "h" for i in range(4000)}
    for i in range(2000):
        paths[f"tests/pkg_{i // 100:02d}/test_mod_{i:04d}.py"] = "h"
    paths["tests/sub/Test_Special.py"] = "h"

    # Case-insensitive, backslashes, write/author/populate, update, and negations
    assert task_editable_tests(
        "Please write tests\\sub\\test_special.py after fixing.",
        paths,
    ) == ["tests/sub/Test_Special.py"]
    assert task_editable_tests(
        "Update `tests\\sub\\Test_Special.py` and keep others unchanged.",
        paths,
    ) == ["tests/sub/Test_Special.py"]
    assert task_editable_tests(
        "Do not modify tests/sub/Test_Special.py or any tests.\n"
        "Не змінюй tests/pkg_00/test_mod_0000.py",
        paths,
    ) == []
    assert len(task_editable_tests("Update existing tests for new flag.", paths)) == 2001

    # Performance on 6,000 files x 100 lines (< 0.2s)
    long_goal = "\n".join(
        [f"Step {i}: inspect pkg_{i % 20:02d}/mod_{i:04d}.py and check edge cases." for i in range(95)]
        + [
            "Do not modify tests/pkg_00/test_mod_0000.py.",
            "Please update the unit tests in tests/pkg_00/test_mod_0001.py to cover it.",
            "Author tests/pkg_00/test_mod_0002.py with new cases.",
            "Extra plain line without paths.",
            "Final check.",
        ]
    )
    t0 = time.monotonic()
    found = task_editable_tests(long_goal, paths)
    elapsed = time.monotonic() - t0
    assert found == ["tests/pkg_00/test_mod_0001.py", "tests/pkg_00/test_mod_0002.py"]
    assert elapsed < 0.2, f"task_editable_tests took too long: {elapsed:.3f}s"


def test_verification_uses_precomputed_cache_and_falls_back_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import router.verification as ver_mod

    before = {"app.py": "h1", "tests/test_app.py": "h2"}
    goal = "Update the unit tests in tests/test_app.py to cover it."
    goal_sha = hashlib.sha256(goal.encode("utf-8")).hexdigest()
    ws = SimpleNamespace(before=before)

    # 1. With matching cache from engine.py, task_editable_tests must NOT be called again.
    called = {"n": 0}
    orig_fn = ver_mod.task_editable_tests

    def spy_task_editable(g, p):
        called["n"] += 1
        return orig_fn(g, p)

    monkeypatch.setattr(ver_mod, "task_editable_tests", spy_task_editable)
    proj_cached = {
        "commands": "",
        "goal": goal,
        "editable_test_files": ["tests/test_app.py"],
        "_task_editable_tests_cache": {
            "goal_sha256": goal_sha,
            "paths_count": len(before),
            "declared": ["tests/test_app.py"],
        },
    }
    ver1 = Verification(ws, proj_cached, threading.Event(), lambda _: None)
    assert called["n"] == 0
    assert ver1.task_editable_tests == ["tests/test_app.py"]
    assert ver1.pinned == {}

    # 2. Direct Verification(...) without cache still computes task_editable_tests.
    proj_uncached = {"commands": "", "goal": goal}
    ver2 = Verification(ws, proj_uncached, threading.Event(), lambda _: None)
    assert called["n"] == 1
    assert ver2.task_editable_tests == ["tests/test_app.py"]


def test_phase_offload_count_persists_across_commits_and_resets_on_new_phase(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs.db")
    sess = object.__new__(Session)
    sess.workspace = tmp_path
    sess.phase = 0
    sess.progress = Progress(20, 5)
    sess.verification = VerificationState(collected=500, allow_scoped=True)
    sess.blobs = blobs
    sess.obs_archive_dir = None
    sess.behavioral_smoke_revision = None
    sess.history = ToolHistory()
    sess.patch_notice = ""
    sess.batch_reads = ""
    sess.collection_notice = ""
    sess.pending = None
    sess._phase_offload_count = 0
    sess._phase_start_python_fresh = False
    sess.repo_graph = SimpleNamespace(lazy=True)
    sess.profile = SimpleNamespace(mode="standard")
    sess.allow_scoped_verification = True
    sess.max_turns = 20
    sess.exploration_limit = 5

    blobs.put("a" * 6000, kind="stdout", turn_id="t1")
    blobs.put("b" * 6000, kind="stdout", turn_id="t2")
    blobs.put("c" * 13000, kind="stdout", turn_id="t3")
    rows = blobs.list()
    b1, b2, b3 = rows[0]["blob_id"], rows[1]["blob_id"], rows[2]["blob_id"]
    seq = {"n": 0}
    blob_order = [b1, b2, b3]

    def fake_req(op, **kw):
        idx = min(seq["n"], len(blob_order) - 1)
        seq["n"] += 1
        return {"status": "ok", "stdout": "[Output stored]", "stderr": "", "error": None, "blobs_created": [blob_order[idx]]}

    sess.container = SimpleNamespace(request=fake_req)

    # Turn 1 offload (6k) -> no hook yet, commit() must preserve _phase_offload_count == 1
    out1 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(1)"}}, "rev1")
    assert "Use read_files(paths=[...]" not in out1
    sess.pending = ([{"role": "user", "content": "g"}], {"role": "assistant", "content": ""}, False, False)
    sess.commit(out1, repl=True)
    assert sess._phase_offload_count == 1

    # Turn 2 offload (6k) -> >= 2 triggers [HARNESS HOOK], commit_batch() also preserves count
    out2 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(2)"}}, "rev1")
    assert "[HARNESS HOOK]" in out2
    assert "Use read_files(paths=[...]" in out2
    sess.pending = (
        [{"role": "user", "content": "g"}],
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "py_repl", "arguments": "{}"}}]},
        True,
        False,
    )
    sess.commit_batch([("c1", out2)])
    assert sess._phase_offload_count == 2

    # enter_phase(1, ...) resets _phase_offload_count, and a single >12k offload triggers hook immediately
    sess.enter_phase(1, "rev1", 15)
    assert sess._phase_offload_count == 0
    out3 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(3)"}}, "rev1")
    assert "[HARNESS HOOK]" in out3
    assert "Use read_files(paths=[...]" in out3


def test_constructive_guard_feedback_prompt_and_invariants() -> None:
    assert VERSION == "1.7.14"
    assert tool_surface_digest() == "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"
    assert "no git binary" in REPL_CODE_PROMPT
    assert "do NOT revert your correct production fix" in REPL_CODE_PROMPT

    ws = SimpleNamespace(before={"app.py": "h1", "tests/test_app.py": "h2"})
    ver = Verification(ws, {"commands": "", "goal": "Fix app.py"}, threading.Event(), lambda _: None)
    with pytest.raises(ValueError) as exc_info:
        ver.guard_actions([{"type": "edit", "path": "tests/test_app.py", "old": "a", "new": "b"}])
    msg = str(exc_info.value)
    assert "вимкніть захист у налаштуваннях" not in msg
    assert "py_repl assert" in msg
    assert "lf.test.run(targets=[...], k='...')" in msg

    state_deferred = VerificationState(
        collected=0,
        allow_scoped=True,
        collection_deferred=True,
        selected_digest=TestDigest("rev1", "selected", 5, 1, 0, 0, 0.2),
    )
    blocker = state_deferred.finish_blocker("rev1")
    assert blocker is not None
    assert "k='not <conflicting_test>'" in blocker
    assert state_deferred.passing_digest("rev1") is None


def test_parallel_repl_calls_emit_tool_executed_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class LocalSession(session_mod.Session):
        maybe_compact = None

        def __init__(self, workspace, run_dir, *args, **kwargs):
            self.workspace = workspace
            self.blobs = BlobStore(run_dir / "blobs.db")
            self.history = ToolHistory()
            self.repo_graph = RepoGraph(workspace)
            self.repository_ast_index = "app.py:"
            self.verification = VerificationState(
                collected=10,
                allow_scoped=True,
                digest=TestDigest(session_mod.repl_revision(workspace), "all", 10, 0, 0, 0, 0.1),
            )
            self.low_coverage = session_mod.LowCoverageGuard()
            self.progress = Progress(10, 5)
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

        def start(self):
            return None

        def close(self):
            return None

        def enter_phase(self, phase, revision, remaining_calls=None):
            self.phase = phase

        def sync_completion(self, revision):
            self.completion_loop.sync(revision, (revision, "all", 10, 0, 0))
            return self.completion_loop

        def finish_blocker(self, revision, smoke_paths):
            return None

    monkeypatch.setattr(session_mod, "Session", LocalSession)
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")

    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("VAL = 1\n", encoding="utf-8")
    (root / "other.py").write_text("X = 2\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    store = Store(tmp_path / "store")
    store.put("model", model(code_protocol="native"))
    store.put(
        "project",
        validate_project(
            {
                "id": "p_par",
                "name": "Parallel telemetry",
                "root": str(root),
                "goal": "Update VAL to 2 in app.py",
                "max_calls": 6,
                "max_steps": 6,
                "review": False,
                "commands": "{python} -B -c \"import app\"",
                "model_preflight": False,
            },
            store.folder,
        ),
    )

    turn = {"n": 0}

    def transport(base, route, key, body, timeout):
        turn["n"] += 1
        if turn["n"] == 1:
            return {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"]})}},
                            {"id": "c2", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["other.py"]})}},
                        ],
                    }
                }]
            }
        if turn["n"] == 2:
            return {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c2b", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"]})}},
                            {
                                "id": "c3",
                                "type": "function",
                                "function": {
                                    "name": "submit_actions",
                                    "arguments": json.dumps({
                                        "summary": "Update VAL",
                                        "actions": [{"type": "edit", "path": "app.py", "old": "VAL = 1", "new": "VAL = 2"}],
                                        "finish": False,
                                    }),
                                },
                            },
                        ],
                    }
                }]
            }
        return {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c4",
                            "type": "function",
                            "function": {
                                "name": "submit_actions",
                                "arguments": json.dumps({"summary": "Done", "actions": [], "finish": True}),
                            },
                        },
                    ],
                }
            }]
        }

    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        run = engine.start("p_par")
        engine.thread.join(10)
        assert not engine.thread.is_alive()
        saved = store.get("run", run["id"])
        assert saved["status"] == "done", (saved.get("error"), saved.get("traceback"))
        tool_events = [e for e in saved["repl_completion_events"] if e.get("event") == "tool_executed"]
        read_evs = [e for e in tool_events if e.get("tool") == "read_files"]
        submit_evs = [e for e in tool_events if e.get("tool") == "submit_actions"]
        assert len(read_evs) == 3
        assert all(e.get("paths_count") == 1 and e.get("status") == "ok" for e in read_evs)
        assert len(submit_evs) == 1
        assert submit_evs[0]["actions_count"] == 1
        assert submit_evs[0]["committed_count"] == 1
        assert submit_evs[0]["status"] == "ok"
    finally:
        engine.close()
        store.close()
