from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from router.engine import validate_project
from router.repl.blob_store import BlobStore
from router.repl.hooks import Progress
from router.repl.repo_index import LAZY_PY_FILE_THRESHOLD, RepoGraph, unmatched_prompt_symbols
from router.repl.session import Session
from router.repl.test_tools import LARGE_REPO_PY_THRESHOLD, TestTools
from router.repl.verification_state import VerificationState
from router.verification import Verification, is_test_runner
from router.workspace import LAZY_HASH_THRESHOLD, MAX_FILE, Workspace


def test_lazy_workspace_6200_files_perf_tamper_conflict_and_resume(tmp_path: Path) -> None:
    root = tmp_path / "big_repo"
    root.mkdir()
    for bucket in range(62):
        sub = root / f"pkg_{bucket:02d}"
        sub.mkdir()
        for idx in range(100):
            (sub / f"mod_{idx:02d}.py").write_text(f"VAL = {idx}\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_core.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    big_content = "DATA = 1\n" + ("# pad\n" * 360_000)
    assert len(big_content.encode("utf-8")) > MAX_FILE
    (root / "pkg_00" / "oversized_rules.py").write_text(big_content, encoding="utf-8")

    run_dir = tmp_path / "run_ws"
    t0 = time.monotonic()
    ws = Workspace(root, run_dir)
    init_sec = time.monotonic() - t0
    assert init_sec < 10.0, f"Workspace init too slow: {init_sec:.2f}s"
    assert ws._lazy_mode is True
    assert len(ws.before) == 6201
    assert ws.oversized_skipped == ["pkg_00/oversized_rules.py"]
    assert (ws.work / "pkg_00" / "oversized_rules.py").is_file()
    assert LAZY_HASH_THRESHOLD == 300

    t1 = time.monotonic()
    assert ws.changes() == []
    snap = ws.snapshot()
    assert len(snap) == 6201
    assert (time.monotonic() - t1) < 2.0

    # Edit one file -> detected cleanly; revert bytes -> changes() returns [].
    ws.apply([{"type": "edit", "path": "pkg_00/mod_00.py", "old": "VAL = 0", "new": "VAL = 99"}])
    assert ws.changes() == ["pkg_00/mod_00.py"]
    ws.apply([{"type": "edit", "path": "pkg_00/mod_00.py", "old": "VAL = 99", "new": "VAL = 0"}])
    assert ws.changes() == []

    # Re-apply edit, test protected test anti-tamper, resume, and external conflict detection.
    ws.apply([{"type": "edit", "path": "pkg_00/mod_00.py", "old": "VAL = 0", "new": "VAL = 77"}])
    proj = validate_project(
        {"name": "Big", "root": str(root), "goal": "Edit mod_00.py", "commands": "{python} -m compileall -q ."},
        tmp_path / "data",
    )
    ver = Verification(ws, proj, threading.Event(), lambda _m: None)
    ver.guard_tests()
    (ws.work / "tests" / "test_core.py").write_text("def test_ok():\n    assert 2 == 2\n", encoding="utf-8")
    try:
        ver.guard_tests()
        raise AssertionError("Expected guard_tests to detect tampered pinned test in lazy mode")
    except ValueError as err:
        assert "Початкові тести змінені" in str(err)
    (ws.work / "tests" / "test_core.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    ver.guard_tests()

    resumed = Workspace.resume(root, run_dir)
    assert resumed._lazy_mode is True
    assert resumed.changes() == ["pkg_00/mod_00.py"]

    published = resumed.publish()
    assert published == ["pkg_00/mod_00.py"]
    assert (root / "pkg_00" / "mod_00.py").read_text(encoding="utf-8") == "VAL = 77\n"

    # An external edit of the same file must block publication; an edit elsewhere is only reported.
    ws2 = Workspace(root, tmp_path / "run_ws2")
    ws2.apply([{"type": "edit", "path": "pkg_00/mod_00.py", "old": "VAL = 77", "new": "VAL = 88"}])
    (root / "pkg_00" / "mod_00.py").write_text("VAL = 555\n", encoding="utf-8")
    try:
        ws2.publish()
        raise AssertionError("Expected publish to fail on modified root")
    except ValueError as err:
        assert "Конфлікт" in str(err)
    ws3 = Workspace(root, tmp_path / "run_ws3")
    ws3.apply([{"type": "edit", "path": "pkg_00/mod_00.py", "old": "VAL = 555", "new": "VAL = 88"}])
    (root / "pkg_01" / "mod_00.py").write_text("VAL = 555\n", encoding="utf-8")
    assert ws3.publish() == ["pkg_00/mod_00.py"] and ws3.source_drift == ["pkg_01/mod_00.py"]
    assert (root / "pkg_01" / "mod_00.py").read_text(encoding="utf-8") == "VAL = 555\n"


def test_lazy_repograph_and_unmatched_prompt_symbols_on_large_repo(tmp_path: Path) -> None:
    repo = tmp_path / "large_py"
    repo.mkdir()
    for i in range(LAZY_PY_FILE_THRESHOLD + 50):
        sub = repo / f"pkg_{i // 50:02d}"
        sub.mkdir(exist_ok=True)
        (sub / f"m_{i:03d}.py").write_text(f"def fn_{i}(x):\n    return x + {i}\n", encoding="utf-8")
    (repo / "pkg_03" / "target.py").write_text(
        "class TargetEngine:\n    def unique_target_fn(self, val):\n        return val * 2\n",
        encoding="utf-8",
    )

    t0 = time.monotonic()
    graph = RepoGraph(repo)
    outline = graph.render_outline(target_tokens=4000)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert graph.lazy is True
    assert len(graph._parsed_files) == 0
    assert "lazy repo index" in outline
    assert len(outline) <= 16_000

    hits = graph.query_symbols(["unique_target_fn"])
    assert len(hits) == 1
    assert hits[0]["path"] == "pkg_03/target.py"
    assert hits[0]["qualname"] == "TargetEngine.unique_target_fn"
    assert 1 <= len(graph._parsed_files) <= 5

    grep_hits = graph.grep("unique_target_fn")
    assert any(item["path"] == "pkg_03/target.py" for item in grep_hits)

    (repo / "pkg_03" / "target.py").write_text(
        "class TargetEngine:\n    def updated_target_fn(self, val):\n        return val * 3\n",
        encoding="utf-8",
    )
    graph.update(["pkg_03/target.py"])
    assert graph.query_symbols(["unique_target_fn"]) == []
    assert graph.query_symbols(["updated_target_fn"])[0]["path"] == "pkg_03/target.py"

    # Large repo skips expensive full-repo AST scan in unmatched_prompt_symbols.
    assert unmatched_prompt_symbols(repo, "Call missing_fn() and `inspect.getsource`") == []

    # Small repo still catches genuinely missing symbols.
    small = tmp_path / "small_py"
    small.mkdir()
    (small / "app.py").write_text("class Calc:\n    def add(self, a, b):\n        return a + b\n", encoding="utf-8")
    assert unmatched_prompt_symbols(small, "Fix `Calc.nonexistent()`") == ["Calc.nonexistent"]


def test_deferred_test_collection_and_django_runtests_support(tmp_path: Path) -> None:
    django_ws = tmp_path / "django_like"
    (django_ws / "tests" / "utils_tests").mkdir(parents=True)
    (django_ws / "tests" / "runtests.py").write_text("print('runner')\n", encoding="utf-8")
    (django_ws / "tests" / "utils_tests" / "test_autoreload.py").write_text("def test_x(): pass\n", encoding="utf-8")

    run_dir = tmp_path / "run_dj"
    tools = TestTools(django_ws, run_dir, BlobStore(run_dir / "blobs.db"))
    with patch.object(tools, "_command", side_effect=AssertionError("collect must not spawn pytest")) as mocked:
        assert tools.collect() == 0
        mocked.assert_not_called()
    assert tools.last_collection_deferred is True
    assert tools.detected_runner == "django_runtests"

    with patch.object(tools, "_command", return_value=(0, "Ran 12 tests in 0.15s\n\nOK\n", 0.15)) as mocked_run:
        digest = tools.run(targets=["tests/utils_tests/test_autoreload.py"])
        mocked_run.assert_called_once()
        cmd_args = mocked_run.call_args.args[0]
        assert cmd_args == ["tests/runtests.py", "--parallel=1", "--verbosity=2", "utils_tests.test_autoreload"]
    assert digest.scope == "selected"
    assert digest.passed == 12 and digest.failed == 0 and digest.errors == 0

    # Large non-Django repo also defers full collection.
    big_py = tmp_path / "big_pytest"
    big_py.mkdir()
    for i in range(LARGE_REPO_PY_THRESHOLD + 10):
        (big_py / f"m_{i:03d}.py").write_text(f"X = {i}\n", encoding="utf-8")
    run_dir2 = tmp_path / "run_big"
    tools2 = TestTools(big_py, run_dir2, BlobStore(run_dir2 / "blobs.db"))
    with patch.object(tools2, "_command", side_effect=AssertionError("collect must not spawn pytest")):
        assert tools2.collect() == 0
    assert tools2.last_collection_deferred is True
    assert tools2.detected_runner == "pytest"


def test_runner_detection_verification_state_and_large_compileall_scoping(tmp_path: Path) -> None:
    assert is_test_runner(["{python}", "tests/runtests.py", "--parallel=1", "utils_tests"]) is True
    assert is_test_runner(["python3", "-W", "default", "-m", "unittest", "discover"]) is True
    assert is_test_runner(["{python}", "-m", "compileall", "-q", "."]) is False
    assert is_test_runner(["python", "check.py"]) is False

    state = VerificationState(collected=0, allow_scoped=True, collection_deferred=True, detected_runner="django_runtests")
    blocker = state.finish_blocker("rev1")
    assert blocker is not None and "runtests.py" in blocker
    assert state.record_repl_runner_pass("rev1", "Ran 3 tests in 0.1s\n\nFAILED (failures=1)\n") is None
    digest = state.record_repl_runner_pass("rev1", "Ran 8 tests in 0.2s\n\nOK\n", runner="django_runtests")
    assert digest is not None and digest.passed == 8
    assert state.finish_blocker("rev1") is None

    # Large repo compileall ignores untouched broken doc fixtures and validates changed .py files.
    repo = tmp_path / "pylint_like"
    (repo / "doc").mkdir(parents=True)
    (repo / "pkg").mkdir()
    for i in range(210):
        (repo / "pkg" / f"m_{i:03d}.py").write_text(f"X = {i}\n", encoding="utf-8")
    (repo / "doc" / "bad_fixture.py").write_text("await x\n", encoding="utf-8")

    project = validate_project(
        {"name": "PylintLike", "root": str(repo), "goal": "Edit m_000.py", "commands": "{python} -m compileall -q ."},
        tmp_path / "data",
    )
    ws = Workspace(repo, tmp_path / "ws_run")
    ws.apply([{"type": "write", "path": "pkg/m_000.py", "content": "X = 42\n"}])
    seen: list[list[list[str]]] = []

    def fake_check(_root, commands, *_args):
        seen.append(commands)
        return True, "ok"

    ver = Verification(ws, project, threading.Event(), lambda _m: None, checker=fake_check)
    item = ver.run("fast", final=True)
    assert item["ok"] is True
    assert seen[-1] == [["{python}", "-m", "compileall", "-q", "pkg/m_000.py"]]


def test_navigation_hooks_for_unviable_suite_and_repeated_offload(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs.db")
    sess = object.__new__(Session)
    sess.workspace = tmp_path
    sess.phase = 0
    sess.progress = Progress(20, 5)
    sess.verification = VerificationState(collected=500, allow_scoped=True)
    sess.blobs = blobs
    sess.obs_archive_dir = None
    sess.behavioral_smoke_revision = None
    sess._phase_offload_count = 0

    # 1. Full suite network/env failure immediately emits targeted pytest hook.
    digest_payload = {
        "workspace_rev": "rev1",
        "scope": "all",
        "passed": 10,
        "failed": 2,
        "errors": 0,
        "skipped": 0,
        "duration_sec": 4.5,
        "filtered_log": "ConnectionError: httpbin unreachable",
        "full_log_blob_id": "b1",
        "failure_groups": [],
    }
    sess.container = SimpleNamespace(
        request=lambda op, **kw: {
            "status": "ok",
            "stdout": "",
            "stderr": "",
            "error": None,
            "blobs_created": [],
            "test_digests": [dict(digest_payload)],
        }
    )
    out = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run())"}}, "rev1")
    assert sess.verification.full_suite_unviable is True
    assert "Do NOT re-run the full suite" in out

    # 2. Second non-test offloaded stdout triggers read_files redirect.
    blobs.put("x" * 6000, kind="stdout", turn_id="t1")
    blobs.put("y" * 6000, kind="stdout", turn_id="t2")
    all_blobs = blobs.list()
    b1 = all_blobs[0]["blob_id"]
    b2 = all_blobs[1]["blob_id"]
    call_idx = {"n": 0}

    def fake_req(op, **kw):
        call_idx["n"] += 1
        bid = b1 if call_idx["n"] == 1 else b2
        return {"status": "ok", "stdout": "[Output stored]", "stderr": "", "error": None, "blobs_created": [bid]}

    sess.container = SimpleNamespace(request=fake_req)
    out1 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print('a')"}}, "rev1")
    out2 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print('b')"}}, "rev1")
    assert "Use read_files(paths=[...]" not in out1
    assert "Use read_files(paths=[...]" in out2
