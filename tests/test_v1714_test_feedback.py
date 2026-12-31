"""What the model learns from a test run that hits its time limit, misses a package, or only shows failures older than its change."""
from __future__ import annotations

import json
import py_compile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.repl.blob_store import BlobStore
from router.repl.pytest_digest import TestDigest
from router.repl.session import Session
from router.repl.test_tools import TestTools, _progress, _use_progress
from router.repl.tool_registry import validate
from test_v174_run_lifecycle import FINISH, GOOD, SUITE, drive, edit, py, submit  # noqa: F401
from test_v179_regression_check import FILES


@pytest.fixture
def tools(tmp_path: Path):
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (tmp_path / "run").mkdir()
    made = TestTools(project, tmp_path / "run", BlobStore(tmp_path / "blobs.db"))
    made.revision = "r1"

    def write(**files: str) -> None:
        for name, text in files.items():
            (project / "tests" / f"{name}.py").write_text(text, encoding="utf-8")
    made.write = write
    return made


ALL = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]


def test_a_slow_file_does_not_hide_the_results_of_the_others(tools) -> None:
    tools.write(test_a="def test_one(): pass\ndef test_two(): pass\n", test_c="def test_c(): pass\n",
                test_b="import time, pytest\n@pytest.mark.parametrize('n', range(999))\ndef test_b(n): time.sleep(.3)\n")
    digest = tools.run(ALL, timeout=15)
    assert digest.passed >= 2 and not digest.failed and not digest.errors
    assert digest.unfinished == ALL[1:] and digest.targets == ALL[:1]
    assert "It was in tests/test_b.py" in digest.filtered_log and "Not run: tests/test_c.py" in digest.filtered_log


def test_a_hanging_test_and_a_stopped_whole_suite_do_not_count_as_passed(tmp_path) -> None:
    def stopped(silent: float, scope: str = "selected"):
        now, log = time.time(), tmp_path / "progress.jsonl"
        rows = [[now - 90, "files", ALL], [now - 90, "start", f"{ALL[0]}::test_one"], [now - 90, "passed", f"{ALL[0]}::test_one"],
                [now - silent, "start", f"{ALL[1]}::test_b"]]
        log.write_text("".join(json.dumps(row) + "\n" for row in rows) + '[1, "pas', encoding="utf-8")
        digest = TestDigest("r1", scope, 0, 0, 1, 0, 90.0)
        return digest, _use_progress(digest, _progress(log))

    slow, note = stopped(3)
    assert (slow.passed, slow.errors, slow.unfinished) == (1, 0, ALL[1:]) and "It was in tests/test_b.py" in note
    hanging, note = stopped(60)
    assert (hanging.passed, hanging.errors) == (1, 1) and "test_b gave no result for 60s" in note
    assert hanging.failure_groups[0].sample_nodeid == "tests/test_b.py::test_b"
    assert stopped(3, "all")[0].errors == 1


def test_failures_before_the_time_limit_are_kept(tools) -> None:
    tools.write(test_a="def test_one(): assert 0\n", test_b="import time\ndef test_b(): time.sleep(60)\n")
    digest = tools.run(ALL[:2], timeout=15)
    assert digest.failed == 1 and digest.failure_groups[0].sample_nodeid == "tests/test_a.py::test_one"
    assert digest.targets == ALL[:2]


def test_a_missing_package_in_one_file_does_not_stop_the_other_files(tools) -> None:
    tools.write(test_a="import package_that_is_missing\n", test_b="def test_b(): pass\n")
    digest = tools.run(ALL[:2])
    assert (digest.passed, digest.errors) == (1, 1) and "package_that_is_missing" in digest.filtered_log


def test_too_large_limits_of_a_run_are_reduced(tools) -> None:
    tools.write(test_a="def test_one(): pass\n")
    assert tools.run(ALL[:1], maxfail=500, timeout=600).passed == 1
    with pytest.raises(ValueError):
        tools.run(ALL[:1], maxfail=0)


def test_a_long_log_keeps_the_names_of_the_failed_tests(tools) -> None:
    fixtures = "import pytest\n" + "".join(f"@pytest.fixture\ndef a_long_fixture_name_{i}(): pass\n" for i in range(60))
    tools.write(conftest=fixtures, test_a="".join(f"def test_{i}(mocker): pass\n" for i in range(9)),
                test_b="def test_b():\n    assert " + " == ".join(["'" + "x" * 200 + "'"] * 9) + " == 1\n" + "def test_c(): assert 0\n")
    log = tools.run(ALL[:2], maxfail=50).filtered_log
    assert "available fixtures" not in log and "fixture 'mocker' not found" in log
    assert all(f"ERROR tests/test_a.py::test_{i}" in log for i in range(9))
    assert "FAILED tests/test_b.py::test_b" in log and "FAILED tests/test_b.py::test_c" in log and len(log) <= 3500


@pytest.mark.parametrize("size, accepted", [(1, True), (900, True), (0, False), (2001, False)])
def test_a_long_search_pattern_is_accepted(size, accepted) -> None:
    if accepted:
        assert validate("read_files", {"grep_pattern": "a" * size})["grep_pattern"] == "a" * size
    else:
        with pytest.raises(ValueError):
            validate("read_files", {"paths": ["a.py"], "grep_pattern": "a" * size})


OLD = {**FILES, "tests/test_old.py": "import package_that_is_missing\n"}


BOTH = py("print(lf.test.run(targets=['tests/test_a.py', 'tests/test_old.py']))")
CHANGE = submit(edit("return 1", "return 2"))


def test_failures_that_are_older_than_the_change_do_not_block_the_finish(drive) -> None:  # noqa: F811
    result = drive([CHANGE, BOTH, GOOD, FINISH], OLD)
    assert "They do not keep you from finishing" in result.requests[2]
    assert result.run["verification_status"] == "verified" and result.left == []
    assert result.run["verification_evidence"]["tests_failing_before_change"] == ["tests/test_old.py"]


def test_they_still_block_it_when_the_task_is_about_them(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(Session, "_task_names_tests", lambda *_: True)
    result = drive([CHANGE, BOTH, FINISH, FINISH, FINISH], OLD)
    assert "Phase Done Guard: Targeted pytest run has failures" in result.requests[3]
    assert "do not keep you" not in result.requests[2]


@pytest.mark.parametrize("old", ["def test_old():\n    assert 0\n", "from app import not_there_yet\n", "import app_part\n"])
def test_an_older_failure_that_the_task_may_be_about_still_blocks_it(drive, old) -> None:  # noqa: F811
    files = {**FILES, "tests/test_old.py": old, "app_part.py": "import app_part.missing\n"}
    result = drive([CHANGE, BOTH, GOOD, FINISH, FINISH, FINISH], files)
    assert "older than your change" in result.requests[2] and "do not keep you" not in result.requests[2]
    assert "run the same files with k='not ...'" in result.requests[2]
    assert "Phase Done Guard: Targeted pytest run has failures" in result.requests[4]


def test_a_passing_run_that_left_failures_out_is_explained(drive) -> None:  # noqa: F811
    files = {**FILES, **{f"m{i}.py": "x = 1\n" for i in range(80)}, "tests/test_old.py": "def test_old():\n    assert 0\n"}
    left_out = py("print(lf.test.run(targets=['tests/test_a.py', 'tests/test_old.py'], k='not test_old'))")
    result = drive([CHANGE, SUITE, BOTH, left_out, FINISH, GOOD, FINISH], files)
    assert "run one concise py_repl behavioral assert" in result.requests[5]
    assert result.run["status"] == "done" and result.left == []


def test_a_new_failure_next_to_an_older_one_still_blocks_it(drive) -> None:  # noqa: F811
    result = drive([submit(edit("return 1\nhelper = 1", "return 2\nhelper = 0")),
                    py("print(lf.test.run(targets=['tests/test_b.py', 'tests/test_old.py']))"), FINISH, FINISH, FINISH], OLD)
    assert "Phase Done Guard" in result.requests[3] and "do not keep you" not in result.requests[2]
    assert result.run.get("verification_status") != "verified"


@pytest.mark.parametrize("goal, about", [
    ("Fix the failing test in the parser", True), ("Two tests are broken after the update", True), ("Make all tests pass", True),
    ("Repair the flaky tests", True), ("See test_old for the format", True), ("Add tests for the new option", False),
    ("The function must fail for negative numbers. Add tests.", False)])
def test_a_task_about_tests_is_recognised(goal, about) -> None:
    session = SimpleNamespace(goal=goal)
    assert Session._task_names_tests(session, ["tests/test_old.py::test_x[1]"]) is about


def test_old_bytecode_of_the_project_is_never_loaded(tools) -> None:
    tools.write(helper="VALUE = 1\n", test_a="from helper import VALUE\ndef test_a(): assert VALUE == 2\n")
    helper = tools.workspace / "tests" / "helper.py"
    py_compile.compile(str(helper), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    helper.write_text("VALUE = 2\n", encoding="utf-8")
    assert tools.run(ALL[:1]).passed == 1
