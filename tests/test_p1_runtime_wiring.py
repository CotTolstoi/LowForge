import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.engine import Engine, validate_project
from router.providers import Router
from router.repl import session as session_mod
from router.repl.blob_store import BlobStore
from router.repl.compaction import DEFAULT_K, DEFAULT_T_HIGH
from router.repl.edit_apply import apply_batch
from router.repl.hooks import CompletionLoop, Progress
from router.repl.session import ServedFileRegistry, Session
from router.repl.source_reader import _line_hash
from router.repl.test_tools import TestTools as PytestTools
from router.repl.tool_registry import ToolHistory
from router.repl.verification_state import LowCoverageGuard, VerificationState
from router.schemas import tool_surface_digest
from router.store import Store
from router.workspace import Workspace
from tests.test_router import model


def test_engine_live_loop_wires_maybe_compact_and_tier2_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("value = 1\n", encoding="utf-8")
    (root / "test_app.py").write_text("from app import value\n\ndef test_ok():\n    assert value == 1\n", encoding="utf-8")

    archive_dir = tmp_path / "obs_archive"

    class LocalSession(session_mod.Session):
        def __init__(self, workspace, run_dir, *args):
            self.workspace = workspace
            self.blobs = BlobStore(run_dir / "blobs.db")
            self.history = ToolHistory()
            self.repository_ast_index = "app.py:"
            self.verification = VerificationState(collected=1)
            self.progress = Progress(max_turns=30)
            self.active_skills = []
            self.pending = None
            self.phase = 0
            self.patch_notice = self.batch_reads = self.collection_notice = ""
            self.obs_archive_dir = archive_dir
            self.served = ServedFileRegistry()
            self.current_epoch = 0
            self.line_style = "plain"
            self.completion_loop = CompletionLoop()
            self.low_coverage = LowCoverageGuard()
            self.behavioral_smoke_revision = None
            self.phase_start_python = {}
            self.audit_rounds = 0
            self.container = SimpleNamespace(
                request=lambda op, **kw: {"status": "ok", "stdout": "ok\n", "stderr": "", "blobs_created": []}
            )

        def start(self):
            pass

        def close(self):
            pass

        def enter_phase(self, *args):
            pass

        def finish_blocker(self, revision, smoke_paths):
            return None

    monkeypatch.setattr(session_mod, "Session", LocalSession)
    monkeypatch.setattr("router.engine.run_checks", lambda *a, **kw: (True, "ok"))
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    monkeypatch.setenv("LOWFORGE_COMPACTION", "1")

    store = Store(tmp_path / "store")
    store.put("model", model(code_protocol="native"))
    store.put("project", validate_project({
        "id": "p",
        "name": "Compaction wiring",
        "root": str(root),
        "goal": "Read and finish.",
        "max_calls": 25,
        "max_steps": 25,
        "review": False,
        "commands": '{python} -B -c "import app"',
        "model_preflight": False,
    }, store.folder))

    call_idx = 0

    def transport(base, route, key, body, timeout):
        nonlocal call_idx
        call_idx += 1
        # First DEFAULT_K turns use py_repl; turn DEFAULT_K triggers Tier-1 (>T_high),
        # turn DEFAULT_K+1 reports >180k prompt_tokens to trigger Tier-2 handoff, then finishes.
        if call_idx <= DEFAULT_K + 1:
            prompt_tokens = 2_000
            if call_idx == DEFAULT_K:
                prompt_tokens = DEFAULT_T_HIGH + 5_000
            elif call_idx == DEFAULT_K + 1:
                prompt_tokens = 195_000
            return {
                "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 10},
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": f"c-{call_idx}",
                            "type": "function",
                            "function": {"name": "py_repl", "arguments": json.dumps({"code": f"1 + {call_idx}"})},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
            }
        return {
            "usage": {"prompt_tokens": 3_000, "completion_tokens": 10},
            "choices": [{
                "message": {
                    "role": "assistant",
                    "tool_calls": [{
                        "id": f"c-{call_idx}",
                        "type": "function",
                        "function": {"name": "submit_actions", "arguments": json.dumps({
                            "summary": "Done", "actions": [], "finish": True, "verify": False,
                        })},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }

    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        run = engine.start("p")
        engine.thread.join(15)
        assert not engine.thread.is_alive()
        saved = store.get("run", run["id"])
        assert saved["status"] == "done", (saved.get("error"), saved.get("traceback"))
        events = [e["event"] for e in saved["repl_completion_events"]]
        assert "compaction_tier1" in events
        assert "compaction_tier2" in events
        assert any(archive_dir.glob("turn_*.log"))
        assert any(archive_dir.glob("handoff_epoch_*.json"))
    finally:
        engine.close()
        store.close()


def test_session_line_style_hash_roundtrips_with_edit_lines(tmp_path: Path) -> None:
    src = tmp_path / "repo"
    src.mkdir()
    (src / "mod.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    ws = Workspace(src, tmp_path / "run")

    session = object.__new__(Session)
    session.workspace = ws.work
    session.served = ServedFileRegistry()
    session.current_epoch = 0
    session.line_style = "hash"
    session.progress = Progress(max_turns=5)

    out = session.action({"_repl_tool": "read_files", "_repl_args": {"paths": ["mod.py"]}}, "rev1")
    h2 = _line_hash("    return 1")
    assert f"2:{h2}|    return 1" in out

    res = apply_batch(
        ws,
        [{
            "type": "edit_lines",
            "path": "mod.py",
            "edits": [{"start_line": 2, "end_line": 2, "start_hash": h2, "end_hash": h2, "new_lines": "    return 9"}],
        }],
    )
    assert res.committed == ["mod.py"]
    assert "return 9" in (ws.work / "mod.py").read_text(encoding="utf-8")


def test_pytest_log_filter_wired_in_test_tools_and_session(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    passed = "\n".join(f"def test_ok_{i}():\n    assert True\n" for i in range(5))
    (work / "test_sample.py").write_text(
        passed + "\ndef test_fail():\n    assert 1 == 2\n",
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    archive_dir = run_dir / "obs_archive"
    blobs = BlobStore(run_dir / "blobs.db")

    tools = PytestTools(work, run_dir, blobs, obs_archive_dir=archive_dir)
    tools.turn_id = "t1"
    digest = tools.run()
    assert digest.failed == 1 and digest.passed == 5
    assert digest.filtered_log
    assert "assert 1 == 2" in digest.filtered_log
    assert "test_ok_0" not in digest.filtered_log
    assert ".lowforge/obs_archive/pytest_t1.log" in digest.filtered_log
    assert (archive_dir / "pytest_t1.log").is_file()

    # Session.action container digest path populates filtered_log + archives full blob
    session = object.__new__(Session)
    session.blobs = blobs
    session.obs_archive_dir = archive_dir
    session.phase = 0
    session.progress = Progress(max_turns=10)
    session.verification = VerificationState(collected=6)
    session.behavioral_smoke_revision = None
    session.container = SimpleNamespace(request=lambda *a, **kw: {
        "status": "ok",
        "stdout": "",
        "stderr": "",
        "blobs_created": [digest.full_log_blob_id],
        "test_digests": [{
            "workspace_rev": "revA",
            "scope": "all",
            "passed": 5,
            "failed": 1,
            "errors": 0,
            "skipped": 0,
            "duration_sec": 0.1,
            "failure_groups": [],
            "full_log_blob_id": digest.full_log_blob_id,
            "passed_nodeids": [],
        }],
    })
    obs = session.action({"_repl_tool": "py_repl", "_repl_args": {"code": "lf.test.run()"}}, "revA")
    assert "assert 1 == 2" in obs
    assert "pytest_phase-0-turn-0.log" in obs
    assert (archive_dir / "pytest_phase-0-turn-0.log").is_file()
    assert len(tool_surface_digest()) == 64
