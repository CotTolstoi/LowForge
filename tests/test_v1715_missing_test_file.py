"""A test file that does not exist is a wrong path, not a failing test."""
import pytest

from router.repl.blob_store import BlobStore
from router.repl.session import Session
from router.repl.test_tools import TestTools
from test_v174_run_lifecycle import FINISH, PATCH, drive, py  # noqa: F401


@pytest.fixture
def tools(tmp_path):
    work, run = tmp_path / "work", tmp_path / "run"
    (work / "tests").mkdir(parents=True)
    run.mkdir()
    (work / "tests/test_rules.py").write_text("def test_one():\n    assert True\n\ndef test_bad():\n    assert False\n", encoding="utf-8")
    tools = TestTools(work, run, BlobStore(run / "blobs.db"))
    tools.revision = "r1"
    return tools


def test_a_wrong_path_is_an_error_that_names_similar_files(tools):
    digest = tools.run(targets=["tests/test_rule.py::test_one"])
    assert (digest.passed, digest.failed, digest.errors) == (0, 0, 1) and digest.only_missing_files
    assert "No such test file: tests/test_rule.py" in digest.filtered_log and "tests/test_rules.py" in digest.filtered_log


def test_the_other_targets_still_run(tools):
    digest = tools.run(targets=["tests/test_missing.py", "tests/test_rules.py"])
    assert (digest.passed, digest.failed, digest.errors) == (1, 1, 0) and not digest.only_missing_files
    assert digest.targets == ["tests/test_rules.py"]
    assert "Only the other targets ran" in digest.filtered_log


def test_paths_outside_the_project_are_still_refused(tools):
    with pytest.raises(ValueError):
        tools.run(targets=["../outside/test_x.py"])


def ran(name):
    return py(f"print(lf.test.run(targets=['tests/{name}']))")


@pytest.mark.parametrize("steps", [
    [ran("test_ap.py"), ran("test_a.py")],
    [ran("test_a.py"), ran("test_ap.py")],  # and it does not wipe an earlier pass
])
def test_a_run_with_a_wrong_path_can_be_finished(drive, steps):  # noqa: F811
    result = drive([PATCH, *steps, FINISH, FINISH])
    assert result.run["status"] == "done" and len(result.left) == 1  # the first finish is accepted


def test_a_wrong_path_is_no_evidence(drive):  # noqa: F811
    result = drive([PATCH, ran("test_ap.py"), FINISH, FINISH])
    assert "to record verification" in result.requests[-1] and "test_ap.py" not in result.requests[-1].rpartition("Phase Done Guard")[2]


def test_a_wrong_path_does_not_hide_a_real_failure(drive, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Session, "_older_failures", lambda *_: ("", False))
    result = drive([PATCH, ran("test_b.py"), ran("test_missing.py"), FINISH, FINISH], {"tests/test_b.py": "def test_b():\n    assert False\n"})
    assert result.run["status"] == "failed" and result.left == []


def test_a_wrong_path_does_not_hide_a_test_file_that_cannot_be_imported(drive):  # noqa: F811
    files = {"tests/test_new.py": "from app import helper\ndef test_new():\n    assert helper()\n"}
    both = py("print(lf.test.run(targets=['tests/test_nwe.py', 'tests/test_new.py']))")
    result = drive([PATCH, py("print(lf.test.run(targets=['tests/test_a.py']))"), both, FINISH, *[FINISH] * 6], files)
    assert "Phase Done Guard" in result.requests[4]
    assert result.run.get("verification_status") != "verified"
