"""Defects found by a review of v1.7.14 before its release. Every test failed on the code before the fix."""

import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from router import cli
from router.checks import run_checks
from router.protocol import MAX_ACTIONS, decode_answer
from router.providers import json_object
from router.repl import regression
from test_v174_run_lifecycle import FINISH, GOOD, PATCH, SUITE, drive, edit, py, submit  # noqa: F401
from test_v179_regression_check import FILES, checks


@pytest.mark.parametrize("count", [12, 13, MAX_ACTIONS])
def test_a_long_bare_array_is_read_like_an_object(count) -> None:
    actions = [{"type": "edit", "path": f"a{i}.py", "old": "1", "new": "2"} for i in range(count)]
    assert decode_answer(json.dumps(actions), json_object) == decode_answer(json.dumps({"actions": actions}), json_object)


RULES = """from pathlib import Path
def test_every_rule_has_a_name():
    for path in Path("rules").glob("*.py"):
        assert "NAME = " in path.read_text(), path
def test_rules_are_known():
    assert Path("rules/one.py").exists()
"""
PROJECT = {**FILES, "rules/one.py": "NAME = 'one'\n", "tests/test_rules.py": RULES}
RUN_RULES = py("print(lf.test.run(targets=['tests/test_rules.py']))")
RUN_A = py("print(lf.test.run(targets=['tests/test_a.py']))")
ADDED = {"type": "write", "path": "rules/two.py", "content": "TITLE = 'two'\n"}
DELETED = {"type": "delete", "path": "rules/one.py"}


@pytest.mark.parametrize("action,test", [(ADDED, "test_every_rule_has_a_name"), (DELETED, "test_rules_are_known")])
def test_a_test_broken_by_an_added_or_deleted_file_is_not_called_older(drive, action, test) -> None:  # noqa: F811
    result = drive([submit(edit("return 1", "return 2"), action), RUN_RULES, RUN_A, GOOD, FINISH, FINISH, FINISH], PROJECT)
    assert test in result.requests[2]
    assert "older than your change" not in result.requests[2]


@pytest.mark.parametrize("action,test", [(ADDED, "test_every_rule_has_a_name"), (DELETED, "test_rules_are_known")])
def test_such_a_broken_test_is_reported(drive, action, test) -> None:  # noqa: F811
    result = drive([submit(edit("return 1", "return 2"), action), RUN_A, GOOD, FINISH, FINISH, FINISH, FINISH], PROJECT)
    assert result.run["verification_status"] != "verified"
    assert f"tests/test_rules.py::{test}" in checks(result)[0]


def test_the_second_sandbox_listens_to_the_same_stop(tmp_path, monkeypatch) -> None:
    seen = []

    class Sandbox:
        def __init__(self, workspace="w", skills="s", session=tmp_path, image="i", overlays=None):
            self.workspace, self.skills, self.session, self.image = workspace, skills, session, image
            self.client, self.artifacts = SimpleNamespace(check_stop=None), Path(session)
        start = close = release_sockets = lambda self: None

    main = Sandbox()
    main.client.check_stop = lambda: None
    monkeypatch.setattr(regression, "_overlays", lambda *_: {})
    monkeypatch.setattr(regression, "_run", lambda container, *_: seen.append(container.client.check_stop))
    regression._run_before(SimpleNamespace(container=main), None, "r", [], 10, regression.Results())
    assert seen == [main.client.check_stop]


@pytest.mark.parametrize("output,good", [
    ("  0 passing (1ms)\n\n  12 passing (30ms)\n", True),
    ("No test is available in Core.dll.\nPassed!  - Failed: 0, Passed: 12, Skipped: 0, Total: 12\n", True),
    ("  0 passing (1ms)\n", False),
    ("No test is available in Core.dll.\n", False),
])
def test_other_projects_count(tmp_path, output, good) -> None:
    (tmp_path / "run.py").write_text(f"print({output!r})", encoding="utf-8")
    assert run_checks(tmp_path, [["{python}", "run.py"]], 30, threading.Event(), lambda _: None)[0] is good


@pytest.mark.parametrize("raw,shown", [("Fix it".encode("utf-16"), "Config error"), ("Виправ".encode("cp1251"), "not UTF-8")])
def test_the_goal_file_is_read_or_refused_without_a_traceback(tmp_path, capsys, raw, shown) -> None:
    (tmp_path / "goal.txt").write_bytes(raw)
    assert cli.main(["run", str(tmp_path), "--goal-file", str(tmp_path / "goal.txt"), "--config", str(tmp_path / "none.toml")]) == 2
    assert shown in capsys.readouterr().err


WAITS = "import time\nfrom app import helper\ndef test_b():\n    while helper == 0:\n        time.sleep(.1)\n"


def test_a_test_that_hangs_only_with_the_change_is_reported(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "TIME_LIMIT", 12)
    monkeypatch.setattr(regression, "REPEAT_EXTRA", 1)
    result = drive([submit(edit("return 1\nhelper = 1", "return 2\nhelper = 0")),
                    py("print(lf.test.run(targets=['tests/test_a.py']))"), GOOD, FINISH, FINISH, FINISH, FINISH],
                   {**FILES, "tests/test_b.py": WAITS})
    assert checks(result)[0] == ["tests/test_b.py::test_b"]
    assert result.run["verification_status"] != "verified"


def test_failed_files_that_the_comparison_did_not_reach_are_run_as_well(tmp_path) -> None:
    def digest(revision, *nodes):
        return SimpleNamespace(workspace_rev=revision, failure_groups=[SimpleNamespace(sample_nodeid=node) for node in nodes])

    state = SimpleNamespace(digest=digest("r2", "tests/test_late.py::test_x", "tests.test_junit::test_y", "tests/test_new.py::test_n",
                                          "tests/test_seen.py::test_s", "tests/test_begun.py::test_g", "tests/test_old.py::test_o"),
                            failed_selected_digest=digest("r1", "tests/test_earlier_revision.py::test_z"))
    names = ("late", "junit", "seen", "begun", "old", "earlier_revision")
    workspace = SimpleNamespace(before={f"tests/test_{name}.py": b"" for name in names})
    session = SimpleNamespace(verification=state, _results_before={"tests/test_old.py": SimpleNamespace(failed={"tests/test_old.py::test_o": ""})})
    now = regression.Results()
    now.passed.update({"tests/test_seen.py::test_other", "tests/test_begun.py::test_f"})
    now.running["tests/test_begun.py::test_g"] = "tests/test_begun.py"
    assert regression._not_reached(session, workspace, "r2", now) == ["tests/test_late.py", "tests/test_junit.py", "tests/test_begun.py"]


def test_a_page_the_run_did_not_touch_does_not_lose_the_change(drive, tmp_path) -> None:  # noqa: F811
    (tmp_path / "repo").mkdir(exist_ok=True)
    (tmp_path / "repo" / "page.html").write_bytes("<p>Привіт</p>".encode("cp1251"))
    result = drive([PATCH, SUITE, GOOD, FINISH])
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_status"] == "verified"
    assert "return 2" in result.app


def test_a_page_that_loads_a_bundle_built_later_is_no_failure(drive) -> None:  # noqa: F811
    result = drive([PATCH, SUITE, GOOD, FINISH, FINISH, FINISH], {"index.html": '<script src="dist/app.js"></script>'})
    assert result.run["verification_status"] == "verified", result.run.get("report")
    assert len(result.left) == 2


OLD = "".join(f"def test_old_{i}():\n    assert 0, {'a' * 675!r}\n" for i in range(4))


def test_a_failure_cut_from_a_long_log_is_not_called_older(drive) -> None:  # noqa: F811
    result = drive([submit(edit("return 1\nhelper = 1", "return 2\nhelper = 0")),
                    py("print(lf.test.run(targets=['tests/test_aa.py', 'tests/test_b.py']))"), GOOD, FINISH, FINISH, FINISH],
                   {**FILES, "tests/test_aa.py": OLD})
    assert "also fail on the original project" in result.requests[2]
    assert "All of these failures" not in result.requests[2]


TEMPLATE = "NAME = {{ cookiecutter.name }}\n{% if x %}\nDEBUG = 1\n{% endif %}\n"


def test_a_template_with_a_python_name_can_be_edited(drive) -> None:  # noqa: F811
    change = submit(edit("return 1", "return 2"), edit("DEBUG = 1", "DEBUG = 0", "tpl/settings.py"))
    result = drive([change, SUITE, GOOD, FINISH, FINISH, FINISH, FINISH], {"tpl/settings.py": TEMPLATE})
    assert "E_SYNTAX" not in result.requests[-1]
    assert "DEBUG = 0" in (result.root / "tpl/settings.py").read_text(encoding="utf-8")


def test_an_edit_that_breaks_a_file_is_still_refused(drive) -> None:  # noqa: F811
    result = drive([submit(edit("return 1", "return (")), submit(edit("return 1", "return 2"), finish=True)])
    assert "E_SYNTAX" in result.requests[1]


TESTS = """import logging, unittest
class T(unittest.TestCase):
    def test_logs(self):
        logging.warning("slow query")
        print("Warning (code)", file=__import__("sys").stderr)
    def test_plain(self): pass
    @unittest.skip("later")
    def test_skipped(self): pass
    def test_wrong(self):
        logging.warning("x")
        self.fail()
"""


def test_results_after_other_output_are_read(tmp_path) -> None:
    (tmp_path / "test_a.py").write_text(TESTS, encoding="utf-8")
    log = subprocess.run([sys.executable, "-m", "unittest", "-v", "test_a"], cwd=tmp_path, capture_output=True, text=True).stderr
    results = regression.Results()
    results.add(regression._unittest_results(log, tmp_path))
    assert results.passed == {"test_a.py::T::test_logs", "test_a.py::T::test_plain"}
    assert set(results.failed) == {"test_a.py::T::test_wrong"}
    assert json.loads(regression._unittest_results(log, tmp_path).splitlines()[0])[0] == "passed"


BEFORE = "test_one (tests.test_a.T.test_one) ... ok\n"
CLASS = "setUpClass (tests.test_a.T) ... ERROR\n\nERROR: setUpClass (tests.test_a.T)\n"
MODULE = "setUpModule (tests.test_a) ... ERROR\n\nERROR: setUpModule (tests.test_a)\n"


@pytest.mark.parametrize("log,name", [(CLASS, "tests/test_a.py::T"), (MODULE, "tests/test_a.py")])
def test_a_class_that_can_no_longer_be_set_up_is_reported(tmp_path, monkeypatch, log, name) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")

    def run(container, revision, files, limit, results):
        results.add(regression._unittest_results(log, tmp_path))
        return 1

    def before(session, workspace, revision, files, limit, results, original=True):
        results.add(regression._unittest_results(BEFORE if original else log, tmp_path))
        return True

    monkeypatch.setattr(regression, "_run", run)
    monkeypatch.setattr(regression, "_run_before", before)
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before={"tests/test_a.py": "h"}, changes=lambda: ["app.py"])
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    assert regression.broken_tests(SimpleNamespace(container=None), workspace, "r") == [name]
