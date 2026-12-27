"""Offline unit tests for LowForge v1.7.1 execution efficiency optimizations."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from router import VERSION
import router.repl.compaction as compaction_mod
import router.repl.container as container_mod
from router.repl.blob_store import BlobStore
from router.repl.compaction import archive_observation
from router.repl.container import ReplContainer
from router.repl.hooks import Progress
from router.repl.pytest_digest import TestDigest, filter_pytest_log
from router.repl.session import Session
from router.repl.test_tools import (
    LARGE_REPO_PY_THRESHOLD,
    TestTools,
    _parse_unittest_output,
    suggest_candidate_tests,
)
from router.repl.tool_registry import validate
from router.repl.verification_state import RequirementsMatrix, VerificationState
from router.schemas import tool_surface_digest


def _make_stub_session(tmp_path: Path, *, collection_deferred: bool = False, detected_runner: str = "pytest") -> Session:
    blobs = BlobStore(tmp_path / "blobs.db")
    sess = object.__new__(Session)
    sess.workspace = tmp_path
    sess.blobs = blobs
    sess.obs_archive_dir = None
    sess.phase = 0
    sess.progress = Progress(max_turns=20, exploration_limit=5)
    sess.verification = VerificationState(
        collected=0 if collection_deferred else 100,
        allow_scoped=True,
        collection_deferred=collection_deferred,
        detected_runner=detected_runner,
    )
    sess.behavioral_smoke_revision = None
    sess.patch_notice = ""
    sess.batch_reads = ""
    sess.collection_notice = ""
    sess._phase_offload_count = 0
    sess.repo_graph = None
    return sess


def test_compact_test_digest_repr_and_session_context_dedup(tmp_path: Path) -> None:
    nodeids = [f"tests/test_big.py::TestSuite::test_case_{i}" for i in range(220)]
    long_filtered = "220 passed in 0.4s\n" + ("E   AssertionError: sample\n" * 200)
    digest = TestDigest(
        workspace_rev="a" * 64,
        scope="selected",
        passed=220,
        failed=0,
        errors=0,
        skipped=0,
        duration_sec=0.4,
        full_log_blob_id="b01",
        passed_nodeids=nodeids,
        filtered_log=long_filtered,
    )
    rendered = repr(digest)
    assert len(rendered) < 4000
    assert "passed_nodeids_count=220" in rendered
    assert "test_case_0" not in rendered
    assert "test_case_219" not in rendered
    assert len(digest.passed_nodeids) == 220

    # Session.action drops passed_nodeids from serialized JSON while keeping VerificationState intact
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    lowforge_dir = tmp_path / ".lowforge"
    lowforge_dir.mkdir()
    (lowforge_dir / "spec_smoke_test.py").write_text(
        "from app import add\n\n"
        "def test_r1_add():\n    assert add(1, 2) == 3\n\n"
        "def test_r2_zero():\n    assert add(0, 0) == 0\n",
        encoding="utf-8",
    )
    matrix = RequirementsMatrix()
    assert matrix.lock(
        [
            {"id": "R1", "clause": "add ints", "symbol": "add", "edge_case": "pos", "expected_outcome": "sum"},
            {"id": "R2", "clause": "add zeros", "symbol": "add", "edge_case": "zero", "expected_outcome": "0"},
        ],
        turn=1,
    ) is None

    sess = _make_stub_session(tmp_path)
    sess.verification.matrix = matrix
    smoke_nodeids = ["spec_smoke_test::test_r1_add", "spec_smoke_test::test_r2_zero", *nodeids]
    sess.container = SimpleNamespace(
        request=lambda op, **kw: {
            "status": "ok",
            "stdout": "",
            "stderr": "",
            "error": None,
            "blobs_created": [],
            "test_digests": [{
                "workspace_rev": "rev1",
                "scope": "selected",
                "passed": 222,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "duration_sec": 0.5,
                "failure_groups": [],
                "full_log_blob_id": "b02",
                "passed_nodeids": smoke_nodeids,
                "filtered_log": "222 passed in 0.5s",
            }],
        }
    )
    obs = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/test_big.py']))"}}, "rev1")
    assert '"passed_nodeids"' not in obs
    assert '"passed_nodeids_count":222' in obs
    assert len(sess.verification.selected_digest.passed_nodeids) == 222
    assert sess.verification.finish_blocker("rev1", workspace_root=tmp_path) is None


def test_unittest_log_parsing_k_filtering_and_candidate_suggestions(tmp_path: Path) -> None:
    raw_unittest = """Testing against Django installed in '/workspace/django'
test_basic (dbshell.test_postgresql.PostgreSqlDbshellCommandTestCase) ... ok

======================================================================
FAIL: test_parameters (dbshell.test_postgresql.PostgreSqlDbshellCommandTestCase)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/workspace/tests/dbshell/test_postgresql.py", line 142, in test_parameters
    self.assertEqual(args, ["psql", "some_db", "--help"])
AssertionError: Lists differ: ['psql', '--help', 'some_db'] != ['psql', 'some_db', '--help']

======================================================================
ERROR: test_bad_env (dbshell.test_postgresql.PostgreSqlDbshellCommandTestCase)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/workspace/tests/dbshell/test_postgresql.py", line 160, in test_bad_env
    raise RuntimeError("env failure")
RuntimeError: env failure

----------------------------------------------------------------------
Ran 3 tests in 0.015s

FAILED (failures=1, errors=1)
"""
    filtered = filter_pytest_log(raw_unittest)
    assert "Ran 3 tests in 0.015s — FAILED (failures=1, errors=1)" in filtered
    assert "FAIL: test_parameters" in filtered
    assert "AssertionError: Lists differ" in filtered
    assert "ERROR: test_bad_env" in filtered
    assert "RuntimeError: env failure" in filtered

    digest = _parse_unittest_output(raw_unittest, 1, "rev1", "selected", 0.015, "b01", workspace=tmp_path)
    assert digest.passed == 1 and digest.failed == 1 and digest.errors == 1
    assert len(digest.failure_groups) == 2
    assert {g.exception_type for g in digest.failure_groups} == {"AssertionError", "RuntimeError"}

    # TestTools._run on tests/runtests.py handles positive k, negated k via AST, and unresolvable k
    dj_ws = tmp_path / "django_ws"
    (dj_ws / "django" / "db" / "backends" / "postgresql").mkdir(parents=True)
    (dj_ws / "django" / "db" / "backends" / "postgresql" / "client.py").write_text("class Client: pass\n", encoding="utf-8")
    (dj_ws / "tests" / "dbshell").mkdir(parents=True)
    (dj_ws / "tests" / "runtests.py").write_text("# runner\n", encoding="utf-8")
    (dj_ws / "tests" / "dbshell" / "test_postgresql.py").write_text(
        "class PostgreSqlDbshellCommandTestCase:\n"
        "    def test_basic(self):\n        pass\n"
        "    def test_parameters(self):\n        pass\n",
        encoding="utf-8",
    )
    (dj_ws / "tests" / "dbshell" / "test_sqlite.py").write_text(
        "class SqliteTestCase:\n    def test_ok(self):\n        pass\n",
        encoding="utf-8",
    )
    tools = TestTools(dj_ws, tmp_path / "run_dj", BlobStore(tmp_path / "run_dj" / "blobs.db"))

    with patch.object(tools, "_command", return_value=(0, "Ran 1 test in 0.01s\n\nOK\n", 0.01)) as mocked:
        tools.run(targets=["tests/dbshell/test_postgresql.py"], k="test_basic")
        assert mocked.call_args.args[0] == [
            "tests/runtests.py", "--parallel=1", "--verbosity=2", "-k", "test_basic", "dbshell.test_postgresql",
        ]

    with patch.object(tools, "_command", return_value=(0, "Ran 1 test in 0.01s\n\nOK\n", 0.01)) as mocked:
        tools.run(targets=["tests/dbshell/test_postgresql.py"], k="not test_parameters")
        assert mocked.call_args.args[0] == [
            "tests/runtests.py",
            "--parallel=1",
            "--verbosity=2",
            "dbshell.test_postgresql.PostgreSqlDbshellCommandTestCase.test_basic",
        ]

    # Complex unresolvable boolean k returns structured error instead of silently ignoring k
    bad_k_digest = tools.run(targets=["tests/dbshell/test_postgresql.py"], k="test_basic or test_parameters")
    assert bad_k_digest.errors == 1
    assert "does not support pytest boolean" in bad_k_digest.filtered_log
    assert "PostgreSqlDbshellCommandTestCase.test_basic" in bad_k_digest.filtered_log

    # Missing targets with modified suggests candidate test files
    no_targ = tools.run(targets=None, modified=["django/db/backends/postgresql/client.py"])
    assert no_targ.errors == 1
    assert "Suggested targeted test files:" in no_targ.filtered_log
    assert "tests/dbshell/test_postgresql.py" in no_targ.filtered_log

    # Runner-aware finish_blocker
    dj_state = VerificationState(
        collected=0,
        allow_scoped=True,
        collection_deferred=True,
        detected_runner="django_runtests",
        selected_digest=TestDigest("rev1", "selected", 1, 1, 0, 0, 0.1),
    )
    dj_blocker = dj_state.finish_blocker("rev1")
    assert dj_blocker is not None
    assert "k='not <conflicting_test>'" not in dj_blocker
    assert "ClassName::test_method" in dj_blocker

    pt_state = VerificationState(
        collected=0,
        allow_scoped=True,
        collection_deferred=True,
        detected_runner="pytest",
        selected_digest=TestDigest("rev1", "selected", 1, 1, 0, 0, 0.1),
    )
    pt_blocker = pt_state.finish_blocker("rev1")
    assert pt_blocker is not None
    assert "k='not <conflicting_test>'" in pt_blocker

    # Large repo candidate suggestion avoids AST parse and runs quickly
    big = tmp_path / "big_dj"
    (big / "django" / "db" / "models").mkdir(parents=True)
    (big / "django" / "db" / "models" / "expressions.py").write_text("class When: pass\n", encoding="utf-8")
    for i in range(LARGE_REPO_PY_THRESHOLD + 20):
        pkg = big / "pkg" / f"m_{i // 50:02d}"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / f"f_{i:03d}.py").write_text("X = 1\n", encoding="utf-8")
    (big / "tests" / "expressions_case").mkdir(parents=True)
    (big / "tests" / "expressions_case" / "tests.py").write_text("def test_case(): pass\n", encoding="utf-8")
    t0 = time.perf_counter()
    cands = suggest_candidate_tests(big, ["django/db/models/expressions.py"], limit=5)
    assert (time.perf_counter() - t0) < 1.0
    assert "tests/expressions_case/tests.py" in cands

    # Session.after_patch appends candidate suggestion when collection_deferred=True
    sess = _make_stub_session(dj_ws, collection_deferred=True, detected_runner="django_runtests")
    sess.after_patch(["django/db/backends/postgresql/client.py"], "rev2", batch_report={"ok": True})
    assert "Suggested targeted test files:" in sess.patch_notice
    assert "tests/dbshell/test_postgresql.py" in sess.patch_notice


def test_verified_revision_hook_validate_errors_and_read_batching_notice(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("B = 2\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("C = 3\n", encoding="utf-8")
    (tmp_path / "d.py").write_text("D = 4\n", encoding="utf-8")

    # 1. Verified-revision hook fires once on first passing run and does NOT mask later failure
    sess = _make_stub_session(tmp_path)
    responses = [
        {
            "status": "ok", "stdout": "", "stderr": "", "error": None, "blobs_created": [],
            "test_digests": [{
                "workspace_rev": "rev1", "scope": "selected", "passed": 12, "failed": 0,
                "errors": 0, "skipped": 1, "duration_sec": 0.2, "failure_groups": [],
                "full_log_blob_id": "b1", "passed_nodeids": ["t::a"], "filtered_log": "12 passed",
            }],
        },
        {
            "status": "ok", "stdout": "", "stderr": "", "error": None, "blobs_created": [],
            "test_digests": [{
                "workspace_rev": "rev1", "scope": "selected", "passed": 12, "failed": 0,
                "errors": 0, "skipped": 1, "duration_sec": 0.2, "failure_groups": [],
                "full_log_blob_id": "b2", "passed_nodeids": ["t::a"], "filtered_log": "12 passed",
            }],
        },
        {
            "status": "ok", "stdout": "", "stderr": "", "error": None, "blobs_created": [],
            "test_digests": [{
                "workspace_rev": "rev1", "scope": "selected", "passed": 1, "failed": 1,
                "errors": 0, "skipped": 0, "duration_sec": 0.1, "failure_groups": [],
                "full_log_blob_id": "b3", "passed_nodeids": [], "filtered_log": "1 failed",
            }],
        },
    ]
    idx = {"i": 0}

    def fake_req(op, **kw):
        res = responses[idx["i"]]
        idx["i"] += 1
        return res

    sess.container = SimpleNamespace(request=fake_req)
    out1 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev1")
    assert "[HARNESS HOOK] Verification passed on current revision (passed=12, skipped=1)" in out1
    assert sess.verification.passing_digest("rev1") is not None

    out2 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev1")
    assert "[HARNESS HOOK] Verification passed on current revision" not in out2

    out3 = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev1")
    assert "[HARNESS HOOK] Verification passed" not in out3
    assert sess.verification.passing_digest("rev1") is None
    assert sess.verification.finish_blocker("rev1") is not None

    # 2. validate() normalizes string paths and gives actionable field-level errors
    assert validate("read_files", {"paths": "a.py"})["paths"] == ["a.py"]
    with pytest.raises(ValueError, match="start_line"):
        validate("read_files", {"paths": ["a.py"], "start_line": 0})
    with pytest.raises(ValueError, match="unexpected argument"):
        validate("py_repl", {"code": "1", "unknown_flag": True})
    with pytest.raises(ValueError, match="job_id"):
        validate("py_poll", {"job_id": "not-hex"})
    with pytest.raises(ValueError, match="Invalid REPL tool 'bash'"):
        validate("bash", {"cmd": "ls"})

    # 3. Progress emits batching notice after 3 consecutive single-file read_files calls
    prog = Progress(max_turns=20)
    for name in ("a.py", "b.py"):
        prog.turn(repl=False)
        sess.progress = prog
        sess.action({"_repl_tool": "read_files", "_repl_args": {"paths": [name]}}, "rev1")
        assert not any("consecutive single-file read_files" in n for n in prog.notices())

    prog.turn(repl=False)
    sess.action({"_repl_tool": "read_files", "_repl_args": {"paths": ["c.py"]}}, "rev1")
    assert any("3 consecutive single-file read_files calls" in n for n in prog.notices())

    # Batch read or patch resets counter
    sess.action({"_repl_tool": "read_files", "_repl_args": {"paths": ["c.py", "d.py"]}}, "rev1")
    assert prog.consecutive_single_reads == 0
    assert not any("consecutive single-file read_files" in n for n in prog.notices())

    prog.record_read_files(1)
    prog.record_read_files(1)
    prog.record_read_files(1)
    assert prog.consecutive_single_reads == 3
    prog.patch_applied()
    assert prog.consecutive_single_reads == 0


def test_v171_zero_test_digest_does_not_overwrite_passing_digest(tmp_path: Path) -> None:
    sess = _make_stub_session(tmp_path, collection_deferred=False)
    sess.verification.collected = 0
    sess.verification.fast_revision = "rev1"
    sess.verification.smoke_revision = "rev1"

    def _make_res(scope: str, rev: str, passed: int, failed: int = 0, errors: int = 0) -> dict:
        return {
            "status": "ok",
            "stdout": f"passed={passed}",
            "stderr": "",
            "error": None,
            "blobs_created": [],
            "test_digests": [{
                "workspace_rev": rev,
                "scope": scope,
                "passed": passed,
                "failed": failed,
                "errors": errors,
                "skipped": 0,
                "duration_sec": 0.1,
                "failure_groups": [],
                "full_log_blob_id": "b1",
                "passed_nodeids": [f"tests/test_mod.py::test_{i}" for i in range(passed)],
                "filtered_log": f"{passed} passed",
            }],
        }

    # 1. Passing selected_digest on rev1 is NOT overwritten by empty 0-test run on rev1
    responses = [
        _make_res("selected", "rev1", passed=4),
        _make_res("selected", "rev1", passed=0, failed=0, errors=0),
        # 2. Same protection applies to scope="all"
        _make_res("all", "rev1", passed=5),
        _make_res("all", "rev1", passed=0, failed=0, errors=0),
        # 3. Regression protection: failed=1 on rev1 overwrites selected_digest
        _make_res("selected", "rev1", passed=0, failed=1),
        # 4. Restore passing on rev1, then errors=1 on rev1 overwrites it
        _make_res("selected", "rev1", passed=4),
        _make_res("selected", "rev1", passed=0, failed=0, errors=1),
        # 5. Restore passing on rev1, then empty 0-test on rev2 overwrites it
        _make_res("selected", "rev1", passed=4),
        _make_res("selected", "rev2", passed=0, failed=0, errors=0),
    ]
    idx = {"i": 0}
    sess.container = SimpleNamespace(request=lambda op, **kw: responses[idx.__setitem__("i", idx["i"] + 1) or (idx["i"] - 1)])

    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/test_mod.py']))"}}, "rev1")
    assert sess.verification.selected_digest is not None
    assert sess.verification.selected_digest.passed == 4
    assert sess.verification.passing_digest("rev1") is not None
    assert sess.verification.finish_blocker("rev1") is None

    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['tests/empty.py']))"}}, "rev1")
    assert sess.verification.selected_digest.passed == 4
    assert sess.verification.passing_digest("rev1") is not None
    assert sess.verification.finish_blocker("rev1") is None

    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run())"}}, "rev1")
    assert sess.verification.digest is not None and sess.verification.digest.passed == 5
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run())"}}, "rev1")
    assert sess.verification.digest.passed == 5

    # Regression: failed=1 overwrites selected_digest (with collected > 0, finish_blocker rejects it)
    sess.verification.digest = None
    sess.verification.collected = 10
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev1")
    assert sess.verification.selected_digest.failed == 1
    assert sess.verification.passing_digest("rev1") is None
    assert sess.verification.finish_blocker("rev1") is not None

    # Regression: errors=1 overwrites selected_digest
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev1")
    assert sess.verification.passing_digest("rev1") is not None
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev1")
    assert sess.verification.selected_digest.errors == 1
    assert sess.verification.passing_digest("rev1") is None

    # Regression: new workspace_rev overwrites selected_digest even with 0 tests
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev1")
    assert sess.verification.passing_digest("rev1") is not None
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.run(targets=['t.py']))"}}, "rev2")
    assert sess.verification.selected_digest.workspace_rev == "rev2"
    assert sess.verification.passing_digest("rev2") is None


def test_v171_container_and_compaction_obs_archive_chown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    skills = tmp_path / "skills"
    sess_dir = tmp_path / "sess"
    ws.mkdir()
    skills.mkdir()
    sess_dir.mkdir()

    chown_calls: list[tuple[Path, int, int]] = []
    fake_os = SimpleNamespace(
        environ=os.environ,
        name="posix",
        getuid=lambda: 0,
        getgid=lambda: 0,
        chown=lambda p, u, g: chown_calls.append((Path(p), u, g)),
    )
    monkeypatch.setattr(container_mod, "os", fake_os)
    monkeypatch.setattr(compaction_mod, "os", fake_os)

    container = ReplContainer(ws, skills, sess_dir)
    try:
        obs_dir = sess_dir / "artifacts" / "obs_archive"
        assert obs_dir.is_dir()
        assert (obs_dir, 1000, 1000) in chown_calls

        chown_calls.clear()
        expected_stat = obs_dir.stat()
        vpath = archive_observation(obs_dir, "pytest_1.log", "log body")
        assert vpath == ".lowforge/obs_archive/pytest_1.log"
        assert (obs_dir / "pytest_1.log", expected_stat.st_uid, expected_stat.st_gid) in chown_calls
    finally:
        container._socket_dir.cleanup()


def test_v171_invariants_tool_surface_digest() -> None:
    assert VERSION == "1.7.10"
    assert tool_surface_digest() == "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"
