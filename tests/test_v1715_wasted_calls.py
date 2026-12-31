"""Places where the program itself cost the model calls: lost output, blinded checks and misleading messages."""
import json
import sys

import pytest

from router.repl import regression
from router.repl.blob_store import BlobStore
from router.repl.hooks import Progress
from router.repl.pytest_digest import FailureGroup, TestDigest
from router.repl.test_tools import TestTools
from router.repl.verification_state import VerificationState
from test_v1713_fork_server import client, run  # noqa: F401
from test_v174_run_lifecycle import FINISH, drive, edit, py, submit  # noqa: F401

LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the sandbox worker runs on Linux")


@LINUX
@pytest.mark.parametrize("code, expected", [
    ("import subprocess\nsubprocess.run(['echo', 'from a program'])\nprint('after')", "from a program\nafter\n"),
    ("import os\nprint('before')\nos.system('echo from the shell')", "before\nfrom the shell\n0"),
    ("import sys\nsys.stdout.buffer.write(b'raw')\nprint(sys.stdout.name, sys.stdout.fileno(), sys.stdout.isatty())", "raw<stdout> 1 False"),
    ("print('\\u0456\\ud800')", "\u0456?"),
])
def test_stdout_is_a_real_file(client, code, expected):  # noqa: F811
    result = run(client, code)
    assert result["error"] is None and result["stdout"].strip() == expected.strip()


@LINUX
def test_errors_of_a_started_program_are_shown_and_a_closed_stdout_is_no_crash(client):  # noqa: F811
    failed = run(client, "value = 7\nimport subprocess, sys\nsubprocess.run([sys.executable, '-c', 'raise SystemExit(\"why it failed\")'], check=True)")
    assert "why it failed" in failed["stderr"] and failed["error"]["type"] == "CalledProcessError"
    closed = run(client, "import sys\nprint('a')\nsys.stdout.close()")
    assert closed["error"] is None and closed["stdout"].strip() == "a"
    assert run(client, "value")["stdout"].strip() == "7" and run(client, "print(1)")["stderr"] == ""


@pytest.fixture
def tools(tmp_path):
    work, folder = tmp_path / "work", tmp_path / "run"
    (work / "tests").mkdir(parents=True)
    folder.mkdir()
    (work / "tests/test_rules.py").write_text("def test_bad():\n    value = 3\n    assert value == 4\n", encoding="utf-8")
    tools = TestTools(work, folder, BlobStore(folder / "blobs.db"))
    tools.revision = "a" * 64
    return tools


@pytest.mark.parametrize("options", ["--color=yes", "-rs", "-rN", "--color=yes -rN"])
def test_options_of_the_project_do_not_hide_which_tests_failed(tools, options):
    (tools.workspace / "pytest.ini").write_text(f"[pytest]\naddopts = {options}\n", encoding="utf-8")
    digest = tools.run(targets=["tests/test_rules.py"])
    log = tools.blobs.slice(digest.full_log_blob_id, 1, 1000)
    assert "\x1b" not in log and regression.FAILED_LINE.findall(log) == [("tests/test_rules.py", "::test_bad")]
    assert "test_rules.py:3" in digest.failure_groups[0].location


def test_a_read_only_failure_near_the_time_limit_is_remembered(tools, monkeypatch):
    started = []

    def start(args, timeout, folder, *, pytest, cancelled):
        started.append(folder)
        return (1, "OSError: [Errno 30] Read-only file system", 58.0) if folder == tools.workspace else (0, "1 passed in 0.1s", 1.0)

    monkeypatch.setattr(tools, "_start", start)
    status, output, _ = tools._execute(["tests/test_rules.py"], 60, pytest=True, cancelled=None)
    assert status == 1 and "the next test run will use one" in output and started == [tools.workspace]
    status, output, _ = tools._execute(["tests/test_rules.py"], 60, pytest=True, cancelled=None)
    assert status == 0 and len(started) == 2 and started[1] != tools.workspace


def test_all_older_failures_are_recognised_in_a_shortened_log(drive):  # noqa: F811
    text = "import pytest\nfrom app import value\ndef test_ok():\n    assert value()\n" \
           "@pytest.mark.parametrize('n', range(60))\ndef test_old(n):\n    assert n < 0, 'x' * 300\n"
    result = drive([submit(edit("return 1", "return 2")),
                    py("print(lf.test.run(targets=['tests/test_old.py'], maxfail=100))"), FINISH, *[FINISH] * 6], {"tests/test_old.py": text})
    shown = json.loads(result.requests[2])[-1]["content"]
    assert "All of these failures are older than your change" in shown, shown[-1500:]


def test_no_call_for_a_patch_after_the_tests_have_passed():
    progress = Progress(max_turns=100)
    progress.patches_applied = 1
    progress.repl_turns_since_patch = progress.exploration_limit
    assert "exploration turns without a patch" in str(progress.notices())
    progress.passing_test_since_patch = True
    assert "exploration turns without a patch" not in str(progress.notices())


def digest(scope, passed, *failed):
    groups = [FailureGroup("AssertionError", name, "", name) for name in failed]
    return TestDigest("r", scope, passed, len(failed), 0, 0, 1.0, groups)


def test_a_refusal_names_the_failed_file_and_not_the_full_run():
    state = VerificationState(collected=500)
    state.record_digest(digest("all", 490, "tests/test_a.py::t1"))
    assert "Full pytest suite failed" in state.finish_blocker("r")
    state.record_digest(digest("selected", 30, "tests/test_a.py::t1"), targets=["tests/test_a.py", "tests/test_b.py"])
    blocker = state.finish_blocker("r")
    assert "tests/test_a.py" in blocker and "Full pytest suite" not in blocker


@LINUX
def test_a_program_that_opens_dev_stdout_does_not_erase_earlier_output(client):  # noqa: F811
    code = "import os\nfor i in range(3):\n    print('line', i)\nos.system('echo first > /dev/stdout; echo more >> /dev/stdout; echo last')"
    shown = run(client, code)["stdout"]
    assert shown.startswith("line 0\nline 1\nline 2\n") and "more\nlast\n" in shown and "\0" not in shown


def test_a_wrong_path_is_answered_quickly_among_many_test_files(tools):
    import time
    folder = tools.workspace / "tests"
    for i in range(6000):
        (folder / f"test_part_{i}.py").touch()
    (folder / "test_billing_rules.py").touch()
    began = time.monotonic()
    note = tools._missing_note([f"tests/test_biling_rules{i}.py" for i in range(20)], False)
    assert time.monotonic() - began < 8 and "tests/test_billing_rules.py" in note


def test_lines_of_a_tested_program_are_not_failed_tests(drive):  # noqa: F811
    text = "from app import value\ndef test_ok():\n    print('ERROR other.py')\n    assert value() == 3\n"
    result = drive([submit(edit("return 1", "return 2")),
                    py("print(lf.test.run(targets=['tests/test_old.py']))"), FINISH, *[FINISH] * 6], {"tests/test_old.py": text})
    assert "All of these failures are older than your change" in json.loads(result.requests[2])[-1]["content"]
