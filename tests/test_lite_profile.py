import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.engine import _with_first_turn_repo_outline
from router.repl import container as container_mod
from router.repl.lite import classify, scan_actions_unsafe, scan_python_unsafe
from router.repl.session import ServedFileRegistry, Session
from router.repl.source_reader import read_files
from router.repl.tool_registry import ToolHistory
from router.schemas import ExecutionProfile, tool_surface_digest


def test_classify_requires_all_four_conditions_and_opt_in(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text("from calc import add\n\ndef test_ok():\n    assert add(1, 2) == 3\n", encoding="utf-8")

    # Default lite_host_checks=False stays STANDARD.
    prof_off, _ = classify(tmp_path, "Fix add in calc.py", {"lite_host_checks": False})
    assert prof_off.mode == "standard"
    assert prof_off.reason == "lite_host_checks_disabled"

    # Opt-in True + small repo -> LITE.
    prof_on, preload = classify(tmp_path, "Fix add in calc.py", {"lite_host_checks": True})
    assert prof_on.mode == "lite"
    assert "calc.py" in preload

    # Prompt > 1500 chars -> STANDARD.
    prof_long, _ = classify(tmp_path, "x" * 1501, {"lite_host_checks": True})
    assert prof_long.mode == "standard"

    # Unsafe import -> STANDARD.
    (tmp_path / "runner.py").write_text("import subprocess\n", encoding="utf-8")
    prof_unsafe, _ = classify(tmp_path, "Fix runner.py", {"lite_host_checks": True})
    assert prof_unsafe.mode == "standard"
    assert "unsafe_marker" in prof_unsafe.reason


def test_classify_falls_back_to_standard_on_missing_host_third_party_import(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("import totally_nonexistent_pkg_xyz_123\n", encoding="utf-8")
    prof, _ = classify(tmp_path, "Update app.py", {"lite_host_checks": True})
    assert prof.mode == "standard"
    assert "missing_host_import" in prof.reason


def test_unsafe_patch_marker_triggers_escalation_before_host_pytest(tmp_path: Path) -> None:
    assert scan_python_unsafe("import subprocess\nsubprocess.run(['ls'])\n")
    assert not scan_python_unsafe("def add(a, b):\n    return a + b\n")

    (tmp_path / "mod.py").write_text(
        "def run():\n    import socket\n    return socket.gethostname()\n",
        encoding="utf-8",
    )
    hits = scan_actions_unsafe([], workspace_root=tmp_path, changed_paths=["mod.py"])
    assert "import:socket" in hits


def test_lazy_repl_proxy_zero_docker_starts_until_escalate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docker_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        docker_calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1000, raising=False)

    work = tmp_path / "work"
    skills = tmp_path / "skills"
    session_dir = tmp_path / "session"
    work.mkdir()
    skills.mkdir()
    session_dir.mkdir()

    proxy = container_mod.LazyReplProxy(work, skills, session_dir, "lowforge-repl:1.5-wsl")
    proxy.start()
    assert proxy.started is False
    assert docker_calls == []

    monkeypatch.setattr(proxy, "_ready", lambda: None)
    proxy.ensure_started()
    assert proxy.started is True
    assert any(cmd[0] == "docker" and cmd[1] == "run" for cmd in docker_calls)
    proxy.close()


def test_preload_placed_after_goal_and_registered_in_served_registry(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    session = object.__new__(Session)
    session.workspace = tmp_path
    session.repository_ast_index = "calc.py:\n  def add(a, b)"
    session.history = ToolHistory()
    session.served = ServedFileRegistry()
    session.current_epoch = 0

    payload = _with_first_turn_repo_outline({"goal": "TASK_PROMPT_BODY"}, session)
    payload["inline_preload"] = session.inline_preload(["calc.py"], "rev1")
    encoded = json.dumps(payload)

    assert encoded.index("repository_ast_index") < encoded.index("TASK_PROMPT_BODY") < encoded.index("inline_preload")

    # Subsequent read_files hits ServedFileRegistry deduplication stub.
    stub = read_files(tmp_path, ["calc.py"], registry=session.served, turn=2, epoch=0, workspace_rev="rev1")
    assert stub.startswith("[UNCHANGED_IN_CONTEXT: calc.py@rev=")


def test_escalation_preserves_tool_surface_digest_and_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    session = object.__new__(Session)
    session.profile = ExecutionProfile(mode="lite", reason="micro_task_qualified")
    session.progress = SimpleNamespace(turns_used=1)
    session.verification = SimpleNamespace(collected=None)
    session._rpc_started = False
    session.rpc = SimpleNamespace(start=lambda: None, path=tmp_path / "rpc.sock")
    session.container = SimpleNamespace(
        sandbox_ids=(1000, 1000),
        ensure_started=lambda: None,
        request=lambda op, **kw: {"status": "ok", "stdout": "3\n"},
    )
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)

    digest_before = tool_surface_digest()
    history = ToolHistory()
    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal"}]
    history.commit(
        initial,
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "submit_actions", "arguments": "{}"}},
        ]},
        "ok",
        native=True,
        responses=False,
    )
    prefix_before = history.request("sys", "goal")

    session.escalate("tool:py_repl", "rev1")
    assert session.profile.mode == "standard"
    assert session.profile.escalated_turn == 1
    assert session.verification.collected == 3
    assert tool_surface_digest() == digest_before
    assert history.request("sys", "goal") == prefix_before
