from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from router.checks import sandbox_command
from router.engine import _build_repl_initial_payload, validate_project
from router.repl import container as container_mod
from router.repl.blob_store import BlobStore
from router.repl.edit_apply import apply_batch
from router.repl.lite import classify as classify_lite
from router.repl.pytest_digest import TestDigest
from router.repl.repo_index import MAX_INDEXED_PY_FILES, RepoGraph
from router.repl.session import Session
from router.repl.test_tools import TestTools
from router.repl.verification_state import VerificationState
from router.schemas import ExecutionProfile
from router.verification import Verification
from router.workspace import MAX_FILE, Workspace, files


def test_oversized_python_file_skipped_from_index_but_preserved_in_work_and_protected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "normal.py").write_text("from pkg import big_rules\nVALUE = big_rules.NUM\n", encoding="utf-8")
    big_content = "NUM = 42\n" + ("# padding\n" * 240_000)
    assert len(big_content.encode("utf-8")) > MAX_FILE
    (root / "pkg" / "big_rules.py").write_text(big_content, encoding="utf-8")

    skipped: list[str] = []
    tracked = files(root, skipped=skipped)
    assert "pkg/normal.py" in tracked
    assert "pkg/big_rules.py" not in tracked
    assert skipped == ["pkg/big_rules.py"]

    ws = Workspace(root, tmp_path / "run")
    assert ws.oversized_skipped == ["pkg/big_rules.py"]
    assert (ws.work / "pkg" / "big_rules.py").is_file()
    assert ws.changes() == []

    # Mutating or reading the oversized skipped file remains blocked.
    try:
        ws.text("pkg/big_rules.py")
        raise AssertionError("Expected ws.text to reject oversized file")
    except ValueError as err:
        assert "завеликий" in str(err).lower()

    try:
        ws.apply([{"type": "write", "path": "pkg/big_rules.py", "content": "NUM = 1\n"}])
        raise AssertionError("Expected ws.apply to reject oversized_skipped file")
    except ValueError as err:
        assert "oversized_skipped" in str(err)

    batch = apply_batch(ws, [{"type": "write", "path": "pkg/big_rules.py", "content": "NUM = 1\n"}])
    assert batch.failed == ["pkg/big_rules.py"]
    assert batch.outcomes[0].code == "E_INVALID"
    assert "oversized_skipped" in batch.outcomes[0].suggestion


def test_large_repo_over_6000_files_does_not_fail_workspace_init(tmp_path: Path) -> None:
    root = tmp_path / "big_repo"
    root.mkdir()
    for bucket in range(62):
        subdir = root / f"pkg_{bucket:02d}"
        subdir.mkdir()
        for idx in range(100):
            (subdir / f"m_{idx:02d}.py").write_text(f"V = {idx}\n", encoding="utf-8")

    tracked = files(root)
    assert len(tracked) == 6200

    ws = Workspace(root, tmp_path / "run")
    assert len(ws.before) == 6200


def test_turn1_payload_and_repograph_stay_bounded_on_large_repos(tmp_path: Path) -> None:
    many_files = [f"pkg_{i // 100:02d}/sub_{i % 10}/mod_{i}.py" for i in range(6500)]
    payload = _build_repl_initial_payload(
        goal="Fix bug",
        files_tree=many_files,
        verification_commands=[["{python}", "-m", "compileall", "-q", "."]],
        feedback="start",
        acceptance_criteria={},
        available_check_stages=["fast"],
        oversized_skipped=["sympy/rubi/sine.py"],
    )
    assert len(payload["files"]) == 200
    assert payload["files_truncated"] is True
    assert payload["files_total_count"] == 6500
    assert len(payload["top_level_dirs"]) == 30
    assert payload["oversized_skipped"] == ["sympy/rubi/sine.py"]
    assert payload["oversized_skipped_count"] == 1

    small_payload = _build_repl_initial_payload(
        goal="Fix small",
        files_tree=["a.py", "b.py"],
        verification_commands=[],
        feedback="start",
        acceptance_criteria={},
        available_check_stages=[],
    )
    assert small_payload["files"] == ["a.py", "b.py"]
    assert "files_truncated" not in small_payload

    repo = tmp_path / "graph_repo"
    repo.mkdir()
    (repo / "core.py").write_text("def core_entry():\n    return 1\n", encoding="utf-8")
    (repo / "huge.py").write_text("X = 1\n" * 360_000, encoding="utf-8")
    graph = RepoGraph(repo)
    outline = graph.render_outline(target_tokens=4000)
    assert len(outline) <= 16_000
    assert "core_entry" in outline
    assert "huge.py" not in outline
    assert graph.ranked_files() == ["core.py"]
    assert MAX_INDEXED_PY_FILES == 2500


def test_pytest_collect_handles_filterwarnings_error_and_degrades_gracefully(tmp_path: Path) -> None:
    ws = tmp_path / "pylint_like"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nfilterwarnings = ["error"]\naddopts = "-W error"\n',
        encoding="utf-8",
    )
    (ws / "test_mod.py").write_text(
        "import warnings\n"
        "warnings.warn('legacy api', DeprecationWarning)\n\n"
        "def test_ok():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    run_dir = tmp_path / "run_ok"
    tools = TestTools(ws, run_dir, BlobStore(run_dir / "blobs.db"))
    tools.revision = "r1"
    collected = tools.collect()
    assert collected == 1
    assert tools.last_collection_warning == ""

    digest = tools.run(targets=["test_mod.py"])
    assert digest.scope == "selected"
    assert digest.passed == 1 and digest.failed == 0 and digest.errors == 0

    # Broken conftest (exit 2/4) or collection timeout degrades to 0 without raising RuntimeError.
    broken = tmp_path / "broken_collect"
    broken.mkdir()
    (broken / "conftest.py").write_text("raise RuntimeError('plugin missing')\n", encoding="utf-8")
    (broken / "test_good.py").write_text("def test_pass():\n    assert True\n", encoding="utf-8")
    run_dir2 = tmp_path / "run_broken"
    tools2 = TestTools(broken, run_dir2, BlobStore(run_dir2 / "blobs.db"))
    assert tools2.collect() == 0
    assert "pytest collection degraded" in tools2.last_collection_warning

    # Session.enter_phase degrades cleanly when REPL collect fails.
    session = object.__new__(Session)
    session.workspace = broken
    session.phase = None
    session.max_turns = 20
    session.exploration_limit = 5
    session.profile = ExecutionProfile(mode="standard", reason="default")
    session.container = SimpleNamespace(
        request=lambda op, **kw: {"status": "error", "stdout": "", "error": {"type": "RuntimeError", "message": "boom"}}
    )
    session.enter_phase(0, "rev-broken")
    assert session.verification.collected == 0
    assert "collection degraded" in session.collection_notice


def test_scoped_verification_state_and_after_patch_reset() -> None:
    # Small repo (allow_scoped=False, collected=10): selected does NOT satisfy finish_blocker until full_suite_unviable.
    small = VerificationState(collected=10, allow_scoped=False)
    sel_ok = TestDigest(workspace_rev="rev1", scope="selected", passed=3, failed=0, errors=0, skipped=0, duration_sec=0.2)
    aff_ok = TestDigest(workspace_rev="rev1", scope="affected", passed=3, failed=0, errors=0, skipped=0, duration_sec=0.2)
    small.selected_digest = sel_ok
    assert small.finish_blocker("rev1") is not None

    # Scope 'affected' never satisfies finish_blocker even when allow_scoped=True.
    scoped = VerificationState(collected=200, allow_scoped=True)
    scoped.digest = aff_ok
    assert scoped.finish_blocker("rev1") is not None

    # Green 'selected' satisfies finish_blocker on matching rev when allow_scoped=True.
    scoped.selected_digest = sel_ok
    assert scoped.finish_blocker("rev1") is None
    assert scoped.finish_blocker("rev2") is not None

    # Env/network failure in full suite enables scoped acceptance.
    small.digest = TestDigest(
        workspace_rev="rev1",
        scope="all",
        passed=10,
        failed=2,
        errors=0,
        skipped=0,
        duration_sec=5.0,
        filtered_log="ConnectionError: httpbin.org unreachable",
    )
    small.full_suite_unviable = True
    assert small.finish_blocker("rev1") is None

    # after_patch resets both digest and selected_digest.
    sess = object.__new__(Session)
    sess.workspace = Path(".")
    sess.behavioral_smoke_revision = "rev1"
    sess.verification = scoped
    sess.progress = SimpleNamespace(patch_applied=lambda: None)
    sess.blobs = SimpleNamespace(put=lambda *a, **k: "b1")
    with patch("router.repl.session.admit", return_value=SimpleNamespace(text="ok")), \
         patch("router.repl.session.pyrefly_check", return_value={"status": "skipped_untyped"}):
        sess.after_patch(["app.py"], "rev2", batch_report={"ok": True})
    assert sess.verification.digest is None
    assert sess.verification.selected_digest is None


def test_container_and_sandbox_mount_writable_tmp_and_pycache_prefix(tmp_path: Path, monkeypatch) -> None:
    docker_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        docker_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1000, raising=False)

    ws = tmp_path / "ws"
    skills = tmp_path / "skills"
    session_dir = tmp_path / "session"
    ws.mkdir()
    skills.mkdir()
    rc = container_mod.ReplContainer(ws, skills, session_dir, "lowforge-repl:1.6.4-dev-wsl")
    monkeypatch.setattr(rc, "_ready", lambda: None)
    rc.start()
    cmd = docker_cmds[0]
    tmp_idx = cmd.index("/tmp:rw,nosuid,nodev,size=256m,mode=1777")
    mount_idx = next(i for i, v in enumerate(cmd) if "target=/tmp/lf_run" in v)
    assert tmp_idx < mount_idx
    assert "PYTHONPYCACHEPREFIX=/tmp/lf_run/pycache" in cmd
    rc.close()

    strict_args = sandbox_command(ws, ["{python}", "-m", "compileall", "-q", "."], "img:1", strict=True)
    assert "/tmp:rw,nosuid,nodev,size=256m,mode=1777" in strict_args
    assert "/tmp/lf_run:rw,nosuid,nodev,size=512m,mode=1777" in strict_args
    assert strict_args.index("/tmp:rw,nosuid,nodev,size=256m,mode=1777") < strict_args.index(
        "/tmp/lf_run:rw,nosuid,nodev,size=512m,mode=1777"
    )
    assert "PYTHONPYCACHEPREFIX=/tmp/lf_run/pycache" in strict_args
    assert "PYTHONDONTWRITEBYTECODE=1" in strict_args


def test_verification_skips_blind_full_pytest_when_repl_verified_and_large_static_skips_untouched(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "import pytest\nfrom app import VALUE\n\ndef test_v():\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    project = validate_project(
        {
            "name": "Requests-like",
            "root": str(root),
            "goal": "Fix app",
            "commands": "{python} -m compileall -q .",
        },
        tmp_path / "data",
    )
    ws = Workspace(root, tmp_path / "run")
    ws.apply([{"type": "edit", "path": "app.py", "old": "VALUE = 1", "new": "VALUE = 2"}])

    seen_cmds: list[list[list[str]]] = []

    def checker(_root, commands, *_args):
        seen_cmds.append(commands)
        return True, "compileall ok"

    ver = Verification(ws, project, threading.Event(), lambda _m: None, checker=checker)
    repl_digest = TestDigest(
        workspace_rev="rev2",
        scope="selected",
        passed=4,
        failed=0,
        errors=0,
        skipped=0,
        duration_sec=0.3,
    )
    ok, report = ver.run_all(final=True, repl_test_digest=repl_digest, repl_guard_passed=True)
    assert ok, report
    assert seen_cmds == [[["{python}", "-m", "compileall", "-q", "."]]]
    assert "REPL verified tests" in report

    # Without repl_test_digest on a small repo, discovered_existing_tests still runs.
    seen_cmds.clear()
    ver2 = Verification(ws, project, threading.Event(), lambda _m: None, checker=checker)
    ok2, _ = ver2.run_all(final=True)
    assert ok2
    assert len(seen_cmds) == 2

    # Large repo (>200 files): static(final=True) ignores pre-existing syntax errors in untouched files.
    big_root = tmp_path / "big_static"
    big_root.mkdir()
    for i in range(205):
        (big_root / f"m_{i:03d}.py").write_text(f"X = {i}\n", encoding="utf-8")
    (big_root / "bad_fixture.py").write_text("def broken(\n", encoding="utf-8")
    big_proj = validate_project(
        {
            "name": "Big",
            "root": str(big_root),
            "goal": "Edit m_000.py",
            "commands": "{python} -m compileall -q .",
        },
        tmp_path / "big_data",
    )
    big_ws = Workspace(big_root, tmp_path / "big_run")
    big_ws.apply([{"type": "write", "path": "m_000.py", "content": "X = 999\n"}])
    big_ver = Verification(big_ws, big_proj, threading.Event(), lambda _m: None, checker=checker)
    assert big_ver.static(final=True)[0] is True


def test_lite_classifier_rejects_js_only_and_large_repos(tmp_path: Path) -> None:
    js_repo = tmp_path / "js_repo"
    js_repo.mkdir()
    (js_repo / "package.json").write_text('{"name":"alphametics"}\n', encoding="utf-8")
    (js_repo / "alphametics.js").write_text("export const solve = () => null;\n", encoding="utf-8")
    (js_repo / "alphametics.spec.js").write_text("test('x', () => {});\n", encoding="utf-8")
    prof_js, preload_js = classify_lite(js_repo, "Solve alphametics puzzle.", {"lite_host_checks": True})
    assert prof_js.mode == "standard"
    assert prof_js.reason == "no_python_sources"
    assert preload_js == []

    big_repo = tmp_path / "django_like"
    big_repo.mkdir()
    (big_repo / "manage.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    for idx in range(55):
        (big_repo / f"asset_{idx:02d}.txt").write_text("data\n", encoding="utf-8")
    prof_big, preload_big = classify_lite(big_repo, "Update manage.py", {"lite_host_checks": True})
    assert prof_big.mode == "standard"
    assert prof_big.reason == "repo_too_large_for_lite"
    assert preload_big == []

    small_py = tmp_path / "small_py"
    small_py.mkdir()
    (small_py / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (small_py / "test_calc.py").write_text("from calc import add\n\ndef test_ok():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    prof_small, preload_small = classify_lite(small_py, "Fix add in calc.py", {"lite_host_checks": True})
    assert prof_small.mode == "lite"
    assert preload_small == ["calc.py"]


def test_repl_container_modules_import_without_router_workspace(tmp_path: Path) -> None:
    import subprocess
    import sys

    probe = (
        "import importlib.abc, sys\n"
        "class BlockHostOnly(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname in ('router.workspace', 'router.checks', 'router.verification', 'router.engine'):\n"
        "            raise ModuleNotFoundError(f'No module named {fullname!r}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, BlockHostOnly())\n"
        "import router.repl.repo_index\n"
        "import router.repl.lf_repl_daemon\n"
        "print('container_imports_ok')\n"
    )
    res = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "container_imports_ok" in res.stdout
