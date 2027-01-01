"""The comparison with the original project covers unittest and Django; clear slips in tool calls
are accepted; a failed edit shows the place it was meant for."""
from __future__ import annotations

import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from router.protocol import MAX_ACTIONS, normalize_code
from router.repl import regression, test_tools
from router.repl.edit_apply import apply_batch
from router.repl.pytest_digest import filter_pytest_log
from router.repl.tool_registry import validate
from router.workspace import Workspace
from test_v174_run_lifecycle import FINISH, GOOD, drive, edit, py, submit  # noqa: F401
from test_v179_regression_check import BREAK, FILES, Sandbox, checks

UNIT = ("import unittest\nfrom app import helper\nclass B(unittest.TestCase):\n    def test_b(self):\n        \"\"\"Has a description.\"\"\"\n"
        "        self.assertEqual(helper, 1)\n    def test_c(self):\n        pass\n")


def test_unittest_projects_are_compared_too(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(test_tools, "_pytest_installed", lambda: False)
    files = {**FILES, "tests/__init__.py": "", "tests/test_b.py": UNIT,
             "tests/test_a.py": "import unittest\nclass A(unittest.TestCase):\n    def test_a(self):\n        pass\n"}
    result = drive([BREAK, py("print(lf.test.run(targets=['tests/test_a.py']))"), GOOD, FINISH, FINISH], files)
    assert checks(result) == [["tests/test_b.py::B::test_b"]]
    assert result.run["verification_status"] == "unverified"


def test_results_are_read_from_a_real_unittest_log(tmp_path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app.py").write_text("helper = 0\n", encoding="utf-8")
    (tmp_path / "tests/test_b.py").write_text(UNIT, encoding="utf-8")
    (tmp_path / "tests/test_load.py").write_text("import no_such_module_here\n", encoding="utf-8")
    log = subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", "tests.test_b", "tests.test_load"],
                         cwd=tmp_path, capture_output=True, text=True, timeout=60).stderr
    found = regression.Results()
    found.add(regression._unittest_results(log, tmp_path))
    assert found.passed == {"tests/test_b.py::B::test_c"}
    assert found.failed == {"tests/test_b.py::B::test_b": "tests/test_b.py", "tests/test_load.py": "tests/test_load.py"}


def test_older_python_and_django_labels_are_understood(tmp_path) -> None:
    (tmp_path / "tests/admin").mkdir(parents=True)
    (tmp_path / "tests/admin/tests.py").write_text("", encoding="utf-8")
    log = ("test_x (admin.tests.T) ... ok\ntest_y (admin.tests.T)\nSome words ... FAIL\ntest_z (admin.tests.T) ... skipped 'no'\n"
           "test_q (other.place.T) ... FAIL\nFAIL: test_w (admin.tests.T) (n=1)\n")
    found = regression.Results()
    found.add(regression._unittest_results(log, tmp_path))
    assert found.passed == {"tests/admin/tests.py::T::test_x"}
    assert set(found.failed) == {"tests/admin/tests.py::T::test_y", "tests/admin/tests.py::T::test_w"}


def test_a_django_folder_that_stops_the_whole_run_is_left_out(tmp_path, monkeypatch) -> None:
    names = ["app.py", "tests/runtests.py", *(f"tests/m{i}/tests.py" for i in range(4))]
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("import app\n" if name.endswith("tests.py") and "m" in name else "", encoding="utf-8")
    ran = []

    def run(container, revision, files, limit, results):
        ran.append(files)
        if "tests/m3/tests.py" not in files:
            results.passed.add(files[0] + "::T::x")
        return 1

    monkeypatch.setattr(regression, "_run", run)
    monkeypatch.setattr(regression, "_related_tests", lambda workspace: names[2:])
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before=dict.fromkeys(names, "h"), changes=lambda: ["app.py"])
    session = SimpleNamespace(run_window=None, container=Sandbox(session=tmp_path))
    assert regression.broken_tests(session, workspace, "r") == []
    assert ran == [names[2:], names[2:4], names[4:], names[4:5], names[5:]]  # and never the whole suite, which Django would refuse
    monkeypatch.setattr(regression, "_related_tests", lambda workspace: [])
    assert regression.broken_tests(session, workspace, "r") is None and len(ran) == 5


def test_the_result_says_when_old_tests_were_not_compared(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "broken_tests", lambda *_: None)
    result = drive([submit(edit("return 1", "return 2")), py("print(lf.test.run(targets=['tests/test_a.py']))"), GOOD, FINISH], FILES)
    assert result.run["verification_status"] == "verified"
    assert result.run["verification_evidence"]["old_tests_not_compared"] is True


def test_clear_slips_in_calls_are_accepted() -> None:
    assert validate("py_repl", {"code": "1", "timeout_sec": 180})["timeout_sec"] == 120
    with pytest.raises(ValueError):
        validate("py_repl", {"code": "1", "timeout_sec": 0})
    change = {"path": "a.py", "old": "1", "new": "2"}
    assert normalize_code({"actions": [change, {"path": "b.py", "content": "x"}]})["actions"] == [
        {**change, "type": "edit"}, {"path": "b.py", "content": "x", "type": "write"}]
    for unclear in ({"old": "1", "new": "2"}, {"path": "a.py"}, {"path": "a.py", "content": "x", "offset_bytes": 0},
                    {**change, "command": "ls"}, {**change, "type": "shell"}):
        with pytest.raises(ValueError):
            normalize_code({"actions": [unclear]})
    assert len(normalize_code({"actions": [{**change, "type": "edit"}] * 15})["actions"]) == 15
    with pytest.raises(ValueError):
        normalize_code({"actions": [change] * (MAX_ACTIONS + 1)})


def test_a_long_batch_without_types_reaches_the_project(drive) -> None:  # noqa: F811
    files = {**FILES, **{f"n{i}.py": "x = 1\n" for i in range(14)}}
    batch = [{"path": f"n{i}.py", "old": "x = 1", "new": "x = 2"} for i in range(14)]
    batch.append({"path": "app.py", "old": "return 1", "new": "return 2"})  # what tests/test_a.py asks for
    turn = ("submit_actions", {"summary": "s", "actions": batch, "finish": False, "verify": False})
    result = drive([turn, py("print(lf.test.run(targets=['tests/test_a.py']))"), GOOD, FINISH], files)
    assert all((result.root / f"n{i}.py").read_text(encoding="utf-8") == "x = 2\n" for i in range(14))
    assert result.run["status"] == "done"


BIG = "".join(f"def f{i}():\n    value = {i}\n    return value\n\n\n" for i in range(100))


@pytest.mark.parametrize("old, new, expected, line", [
    ("def f80():\n    value = 81\n    return value", "x", "first differs at line 402, where edit.old has 'value = 81'", 402),
    ("return value", "return 0", "matched 100 times at level=exact in big.py (lines 3, 8, 13, 18, 23, 28, 33, 38, ...)", 3),
    ("def f70(a):", "def f70(b):", "is the most similar to 'def f70(a):'", 351),
    ("value = 500", "def f60():\n    value = 60", "edit.new is already there at line 301", 301),
    ("def f99():\n    value = 99\n    return value\n\n\nmore = 1", "x", "the file ends before edit.old does", 500),
    ("class Something: pass", "y", "nothing similar was found", 1),
])
def test_a_failed_edit_shows_the_right_place(tmp_path, old, new, expected, line) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "big.py").write_text(BIG, encoding="utf-8")
    workspace, counts = Workspace(tmp_path / "repo", tmp_path / "run"), {}
    for _ in range(2):
        outcome = apply_batch(workspace, [{"type": "edit", "path": "big.py", "old": old, "new": new}], failure_counts=counts).outcomes[0]
        first, last = map(int, re.search(r"lines (\d+)-(\d+):", outcome.fresh_window).groups())
        assert outcome.code == "E_NO_MATCH" and expected in outcome.suggestion and first <= line <= last
        assert "complete file" not in outcome.suggestion  # 500 lines are too many to write again


def test_a_failed_edit_names_its_place_in_the_batch(tmp_path) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "big.py").write_text(BIG, encoding="utf-8")
    workspace = Workspace(tmp_path / "repo", tmp_path / "run")
    batch = [{"type": "edit", "path": "big.py", "old": "value = 50\n", "new": "value = -50\n"},
             {"type": "edit", "path": "big.py", "old": "value = 50\n", "new": "value = 51\n"}]
    outcome = apply_batch(workspace, batch).outcomes[0]
    assert "Change 2 of 2 to this file failed" in outcome.suggestion and "An earlier edit in this batch" in outcome.suggestion
    assert "252|    value = 50" in outcome.fresh_window


def test_failures_older_than_the_change_are_named(drive, monkeypatch) -> None:  # noqa: F811
    runs = []
    before = regression._run_before
    monkeypatch.setattr(regression, "_run_before", lambda *args: runs.append(args[3]) or before(*args))
    files = {**FILES, "tests/test_old.py": "from app import value\ndef test_old():\n    assert value() == 3\ndef test_ok():\n    pass\n"}
    both = py("print(lf.test.run(targets=['tests/test_old.py', 'tests/test_b.py']))")
    result = drive([submit(edit("return 1\nhelper = 1", "return 2\nhelper = 0")), both, both,
                    submit(edit("helper = 0", "helper = 1")), both, py("print(lf.test.run(targets=['tests/test_a.py']))"),
                    GOOD, FINISH, FINISH], files)
    mixed, repaired = result.requests[2], result.requests[5]
    assert "These tests also fail on the original project: tests/test_old.py::test_old. Do not change" in mixed
    assert "All of these failures are older than your change" in repaired and "All of these failures" not in mixed
    assert runs[:1] == [["tests/test_old.py", "tests/test_b.py"]] or runs[:1] == [["tests/test_b.py", "tests/test_old.py"]]
    assert len([files for files in runs if len(files) == 2]) == 1  # the original project is asked once


def test_older_failures_cost_nothing_before_the_first_change(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "_run_before", lambda *_: pytest.fail("nothing has changed yet"))
    result = drive([py("print(lf.test.run(targets=['tests/test_a.py']))"), submit({"type": "write", "path": "x.txt", "content": "x"}),
                    FINISH, FINISH, FINISH], FILES)
    assert "older than your change" not in result.requests[1]


def test_a_failure_of_the_extra_comparison_does_not_cost_the_run(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "failed_before", lambda *_: 1 / 0)
    result = drive([BREAK, py("print(lf.test.run(targets=['tests/test_b.py']))"), submit(edit("helper = 0", "helper = 1")),
                    py("print(lf.test.run(targets=['tests/test_a.py']))"), GOOD, FINISH], FILES)
    assert result.run["status"] == "done" and result.run["verification_status"] == "verified"


def test_a_run_that_ends_before_any_test_says_why(drive) -> None:  # noqa: F811
    files = {**FILES, "tests/conftest.py": "raise LookupError('no version of this project')\n"}
    result = drive([submit(edit("return 1", "return 2")), py("print(lf.test.run(targets=['tests/test_a.py']))"), FINISH, FINISH, FINISH], files)
    assert "no version of this project" in result.requests[2]


def test_a_log_with_results_is_not_repeated() -> None:
    log = "collected 1 item\n\ntests/test_a.py .\n\n===== 1 passed in 0.01s =====\n"
    assert filter_pytest_log(log).splitlines() == ["===== 1 passed in 0.01s ====="]
    long = filter_pytest_log("\n".join(f"line {i}" for i in range(100)))
    assert "line 0\n" in long and "line 99" in long and "line 50" not in long


def test_older_failures_with_spaces_in_their_parameters_are_recognised() -> None:
    names = ["test_a.py::test_x[m-m2-meter ** 3]", "test_a.py::test_x[a [b] c]", "test_a.py::T::test_y[1]", "test_a.py::test_z"]
    log = (f"FAILED {names[0]}\nFAILED {names[1]} - assert [1] == [2]\nERROR {names[2]} - KeyError: 'a - b'\nFAILED {names[3]} - assert [1]\n")
    known = {"test_a.py": regression.Results(failed=dict.fromkeys(names, "test_a.py"))}
    workspace = SimpleNamespace(changes=lambda: ["app.py"], before={"test_a.py": ""})
    assert regression.failed_before(SimpleNamespace(), workspace, "r", log, known) == (names, True)


def test_the_original_project_is_asked_three_times_at_most(monkeypatch) -> None:
    asked, known = [], {}
    monkeypatch.setattr(regression, "_run_before", lambda session, workspace, revision, files, limit, results: asked.append(files))
    workspace = SimpleNamespace(changes=lambda: ["app.py"], before={f"test_{i}.py": "" for i in range(9)})
    for i in range(9):
        assert regression.failed_before(SimpleNamespace(), workspace, "r", f"FAILED test_{i}.py::test_x - boom", known) == ([], False)
    assert asked == [["test_0.py"], ["test_1.py"], ["test_2.py"]]
