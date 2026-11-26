import ast
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.fixtures_v16.generate_fixtures import generate_micro_suite, generate_stress_repo
from router.repl.blob_store import BlobStore
from router.repl.lite import classify, scan_actions_unsafe
from router.repl.session import Session
from router.repl.test_tools import TestTools
from router.schemas import ExecutionProfile, tool_surface_digest


def _mock_lite_session(tmp_path: Path) -> Session:
    session = object.__new__(Session)
    session.profile = ExecutionProfile(mode="lite", reason="micro_task_qualified")
    session.progress = SimpleNamespace(turns_used=1)
    session.verification = SimpleNamespace(collected=None)
    session._rpc_started = False
    session.rpc = SimpleNamespace(start=lambda: None, path=tmp_path / "rpc.sock")
    session.container = SimpleNamespace(
        sandbox_ids=(1000, 1000),
        ensure_started=lambda: None,
        request=lambda op, **kw: {"status": "ok", "stdout": "1\n"},
    )
    return session


def test_micro_suite_generates_7_pure_lite_and_3_midrun_escalation_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    manifest = generate_micro_suite(tmp_path / "micro_suite")
    assert len(manifest) == 10

    baseline_digest = tool_surface_digest()
    pure_lite_count = 0
    escalation_triggers: list[str] = []

    for item in manifest:
        task_dir = Path(item["path"])
        profile, _preload = classify(task_dir, item["goal"], {"lite_host_checks": True})
        assert profile.mode == "lite"
        assert item["expected_initial_mode"] == "lite"

        blobs = BlobStore(tmp_path / f"blobs_{item['id']}.db")
        tools = TestTools(task_dir, tmp_path / f"run_{item['id']}", blobs)

        if item["escalation_trigger"] is None:
            pure_lite_count += 1
            digest = tools.run()
            assert digest.passed >= 1 and digest.failed == 0 and digest.errors == 0
            continue

        session = _mock_lite_session(tmp_path)
        trigger = item["escalation_trigger"]
        escalation_triggers.append(trigger)

        if trigger == "py_repl":
            session.escalate("tool:py_repl", "rev1")
            assert session.profile.mode == "standard"
            assert session.profile.reason == "tool:py_repl"
        elif trigger == "host_test_failure":
            digest = tools.run()
            assert digest.failed >= 1 or digest.errors >= 1
            assert digest.full_log_blob_id
            hits = blobs.grep(digest.full_log_blob_id, r"ModuleNotFoundError", ctx=1, max_hits=5)
            assert hits
            session.escalate("host_import_error", "rev1")
            assert session.profile.mode == "standard"
            assert session.profile.reason == "host_import_error"
        elif trigger == "unsafe_patch":
            unsafe_hits = scan_actions_unsafe([
                {"type": "write", "path": item["target_file"], "content": item["proposed_patch"]},
            ])
            assert "import:subprocess" in unsafe_hits
            session.escalate(f"unsafe_patch:{unsafe_hits[0]}", "rev1")
            assert session.profile.mode == "standard"
            assert session.profile.reason == "unsafe_patch:import:subprocess"
        else:
            raise AssertionError(f"Unexpected escalation trigger: {trigger}")

        assert tool_surface_digest() == baseline_digest

    assert pure_lite_count == 7
    assert escalation_triggers == ["py_repl", "host_test_failure", "unsafe_patch"]


def test_stress_repo_generator_produces_200_valid_ast_modules(tmp_path: Path) -> None:
    info = generate_stress_repo(tmp_path / "stress_repo", module_count=200)
    assert info["module_count"] == 200
    assert len(info["modules"]) == 200
    for rel in info["modules"]:
        src = (tmp_path / "stress_repo" / rel).read_text(encoding="utf-8")
        ast.parse(src, filename=rel)
