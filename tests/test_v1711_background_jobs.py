"""Less waiting: stopped background jobs, long test runs and the check of the project's old tests."""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from router.repl import regression
from router.repl.blob_store import BlobStore
from router.repl.session import _test_run_seconds
from router.repl.test_tools import TestTools

from tests.test_v174_own_check_evidence import OK, _session
from tests.test_v179_regression_check import Sandbox, digest

JOB = "a" * 32


def test_polling_a_stopped_job_says_that_the_job_is_over(tmp_path) -> None:
    # The model once asked for the same dead job six times, because the answer looked like a slow poll.
    stopped = {"status": "timeout", "stdout": "", "stderr": "", "blobs_created": [], "duration_ms": 60000,
               "error": {"type": "ExecutionTimeout", "message": "Execution exceeded 60.0s timeout", "tb": ""}}
    sess = _session(tmp_path, lambda code: stopped)
    for cancel in (False, True):
        text = sess.action({"_repl_tool": "py_poll", "_repl_args": {"job_id": JOB, "wait_sec": 5, "cancel": cancel}}, "r")
        assert "stopped at its time limit (60s) and is over" in text and "same answer" in text
    text = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "while True: pass"}}, "r")
    assert "Execution exceeded 60.0s timeout" in text and "is over" not in text


def test_only_a_running_job_shows_an_id_to_poll(tmp_path) -> None:
    # Two recorded runs polled the ID of the finished call that had printed the ID of lf.test.start().
    printed = {"stdout": "b" * 32, "stderr": "", "blobs_created": [], "error": None, "req_id": "c" * 32, "job_id": JOB}
    for status in ("ok", "running"):
        sess = _session(tmp_path, lambda code: {**printed, "status": status})
        text = sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": "print(lf.test.start())"}}, "r")
        assert "b" * 32 in text and "c" * 32 not in text and (JOB in text) == (status == "running")


@pytest.mark.parametrize("code, seconds", [
    ("print(lf.test.run())", 60),
    ("print(lf.test.run(targets=['t'], timeout=20))", 60),
    ("print(lf.test.run(timeout = 90))", 105),
    ("lf.test.run(timeout=30); lf.test.run(timeout=120)", 120),
    ("print(lf.test.run(timeout=300))", 120),
])
def test_a_long_test_run_is_not_stopped_before_its_own_limit(code, seconds, tmp_path) -> None:
    assert _test_run_seconds(code) == seconds
    sess, sent = _session(tmp_path, lambda code: OK), []
    ask = sess.container.request
    sess.container.request = lambda op, **options: sent.append(options["timeout_sec"]) or ask(op, **options)
    sess.action({"_repl_tool": "py_repl", "_repl_args": {"code": code, "timeout_sec": 30}}, "r")
    assert sent == [seconds]


def _project(tmp_path, monkeypatch, answers):
    limits = []

    class Recorder(Sandbox):
        def request(self, op, code="", **options):
            limits.append(int(re.search(r"timeout=(\d+)\)", code)[1]))
            return super().request(op, code, **options)

    monkeypatch.setattr(Sandbox, "answers", answers)
    for name, text in {"app.py": "x = 1\n", "tests/test_a.py": "import app\n"}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before={"app.py": "h", "tests/test_a.py": "h"}, changes=lambda: ["app.py"])
    return SimpleNamespace(run_window=None, container=Recorder(session=tmp_path)), workspace, limits


def test_the_check_of_old_tests_is_short_and_repeats_failures_with_more_time(tmp_path, monkeypatch) -> None:
    broken, fine = ["tests/test_a.py::x"], ["tests/test_a.py::y"]
    session, workspace, limits = _project(tmp_path, monkeypatch, [
        digest(fine, broken), digest(), digest(broken + fine), digest(fine, broken)])
    assert regression.broken_tests(session, workspace, "r") == broken
    assert limits[0] == 20 and limits[1] <= 20 and limits[2:] == [30, 30]


def test_no_time_is_spent_on_a_django_project_without_related_tests(tmp_path, monkeypatch) -> None:
    session, workspace, limits = _project(tmp_path, monkeypatch, [])
    (tmp_path / "tests" / "runtests.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(regression, "_related_tests", lambda workspace: [])
    assert regression.broken_tests(session, workspace, "r") is None and limits == []


def test_only_the_nearest_test_files_are_loaded_first(tmp_path, monkeypatch) -> None:
    names = {"app.py": "", "user.py": "import app\n", "tests/test_0_far.py": "import user\n",
             **{f"tests/test_{i:02}.py": "import app\n" for i in range(1, 31)}}
    (tmp_path / "tests").mkdir()
    for name, text in names.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, before=names, changes=lambda: ["app.py"])
    assert regression._related_tests(workspace) == [f"tests/test_{i:02}.py" for i in range(1, 31)]


@pytest.mark.parametrize("asked, used", [(45, 45), (105, 105), (120, 105), (300, 105)])
def test_a_test_run_ends_before_the_sandbox_call_that_started_it(tmp_path, monkeypatch, asked, used) -> None:
    limits = []
    monkeypatch.setattr(TestTools, "_command", lambda self, args, timeout, **_: limits.append(timeout) or (124, "log", 1.0))
    digest = TestTools(tmp_path, tmp_path, BlobStore(tmp_path / "blobs.db")).run(timeout=asked)
    assert limits == [used] and f"stopped after its {used}s time limit" in digest.filtered_log
    assert _test_run_seconds(f"lf.test.run(timeout={asked})") >= used + 15
