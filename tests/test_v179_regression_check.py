"""Before a run is reported as verified, LowForge compares the project's tests with the original project."""
from __future__ import annotations

import os
import signal
import time
from types import SimpleNamespace

import pytest

from router.repl import regression, test_tools
from router.repl.blob_store import BlobStore
from router.repl.test_tools import TestTools
from test_v174_run_lifecycle import FINISH, GOOD, PATCH, SUITE, drive, edit, py, submit  # noqa: F401

HELPER = "def value():\n    return 1\nhelper = 1\n"
FILES = {"app.py": HELPER, **{f"m{i}.py": "x = 1\n" for i in range(80)},
         "tests/test_b.py": "from app import helper\ndef test_b():\n    assert helper == 1\ndef test_c():\n    pass\n"}
BREAK = submit(edit("return 1\nhelper = 1", "return 2\nhelper = 0"))
SELECTED = py("print(lf.test.run(targets=['tests/test_a.py']))")


def checks(result) -> list:
    return [event["broken"] for event in result.run["repl_completion_events"] if event["event"] == "regression_check"]


def test_a_change_that_breaks_an_existing_test_is_not_verified(drive) -> None:  # noqa: F811
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], FILES)
    assert "tests.test_b::test_b" in result.requests[4] and "Regression check" in result.requests[4]
    assert result.run["status"] == "done" and result.left == []
    assert result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"]["broken_tests"] == ["tests.test_b::test_b"]


def test_a_repaired_change_is_verified(drive) -> None:  # noqa: F811
    result = drive([BREAK, SELECTED, GOOD, FINISH, submit(edit("helper = 0", "helper = 1")), SELECTED, GOOD, FINISH], FILES)
    assert checks(result) == [["tests.test_b::test_b"], []]
    assert result.run["verification_status"] == "verified" and result.left == []
    assert "broken_tests" not in result.run["verification_evidence"]


def test_a_test_file_that_cannot_be_imported_any_more_counts(drive) -> None:  # noqa: F811
    result = drive([submit(edit("return 1\nhelper = 1", "return 2")), SELECTED, GOOD, FINISH, FINISH], FILES)
    assert checks(result) == [["tests.test_b"]]
    assert result.run["verification_status"] == "unverified"


def test_older_failures_and_new_failing_tests_do_not_count(drive) -> None:  # noqa: F811
    files = {**FILES, "tests/test_old.py": "def test_old():\n    assert 0\n"}
    new = {"type": "write", "path": "tests/test_new.py", "content": "def test_new():\n    assert 0\n"}
    result = drive([submit(edit("return 1", "return 2"), new), SELECTED, GOOD, FINISH], files)
    assert checks(result) == [[]]
    assert result.run["verification_status"] == "verified" and result.left == []


def test_the_check_can_be_switched_off(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("LOWFORGE_REGRESSION_CHECK", "0")
    result = drive([BREAK, SELECTED, GOOD, FINISH], FILES)
    assert checks(result) == [] and result.run["verification_status"] == "verified"


def test_a_failure_of_the_check_itself_does_not_cost_the_run(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "_overlays", lambda *_: 1 / 0)
    result = drive([BREAK, SELECTED, GOOD, FINISH], FILES)
    assert checks(result) == [None]
    assert result.run["status"] == "done" and result.run["verification_status"] == "verified"


def test_a_project_with_an_unimportable_test_file_is_compared_too(drive) -> None:  # noqa: F811
    files = {**FILES, "tests/test_env.py": "import a_package_that_is_not_installed\n"}
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], files)
    assert checks(result) == [["tests.test_b::test_b"]]


def test_the_list_of_failed_tests_is_not_sent_to_the_model(drive) -> None:  # noqa: F811
    result = drive([BREAK, py("print(lf.test.run(targets=['tests/test_b.py']))"), GOOD, FINISH, FINISH, FINISH], FILES)
    assert not any("failed_nodeids" in request for request in result.requests)


def test_the_file_of_a_test_in_a_folder_with_the_same_name() -> None:
    known = {"tests/test_x/test_x.py", "tests/test_y.py"}
    assert regression._file_of("tests.test_x.test_x.TestCase::test_a", known) == "tests/test_x/test_x.py"
    assert regression._file_of("tests.test_y", known) == "tests/test_y.py"
    assert regression._file_of("tests.test_new::test_a", known) == ""


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_a_run_that_is_out_of_time_names_the_finished_tests_but_proves_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(test_tools, "STOP_GRACE", 30)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)  # a test run started with "&" ignores it
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "test_slow.py").write_text(
        "import time\ndef test_a():\n    pass\ndef test_b():\n    assert 0\ndef test_c():\n    time.sleep(90)\n", encoding="utf-8")
    tools = TestTools(tmp_path / "w", tmp_path / "run", BlobStore(tmp_path / "blobs.db"))
    try:
        for limit in (4, 40):  # a busy machine may need much longer to start pytest
            result = tools.run(timeout=limit)
            if result.failed_nodeids:
                break
    finally:
        signal.signal(signal.SIGINT, previous)
    assert (result.passed, result.failed, result.errors) == (0, 0, 1)
    assert result.passed_nodeids == ["test_slow::test_a"] and result.failed_nodeids == ["test_slow::test_b"]
    assert "time limit" in result.filtered_log


class Sandbox:
    """Answers with prepared digests: the sandbox of the run first, then the one with the original project."""

    answers: list = []

    def __init__(self, workspace="w", skills="s", session=None, image="i", overlays=None):
        self.workspace, self.skills, self.session, self.image = workspace, skills, session, image

    def request(self, op, **options):
        answer = self.answers.pop(0)
        return {"test_digests": [answer] if answer is not None else []}

    start = close = release_sockets = lambda self: None


def digest(passed=(), failed=(), errors=0):
    return {"passed": len(passed), "errors": errors, "passed_nodeids": list(passed), "failed_nodeids": list(failed)}


@pytest.mark.parametrize("answers, expected", [
    ([digest(["tests.test_a::x"])], []),
    ([digest(failed=["tests.test_a::x"]), digest(["tests.test_a::x"]), digest(["tests.test_a::x"])], []),  # flaky
    ([digest(failed=["tests.test_a::x"]), digest(["tests.test_a::x"]), digest(failed=["tests.test_a::x"])], ["tests.test_a::x"]),
    ([digest(errors=1)], None),                                      # the suite did not run
    ([None], None),
    ([digest(failed=["tests.test_a::x"]), digest(failed=["tests.test_a::x"])], None),  # no test works here at all
    ([digest(["tests.test_a::y"], ["tests.test_a::x"]), digest(["tests.test_a::y"], ["tests.test_a::x"])], []),
    ([{"passed": 1, "errors": 0, "passed_nodeids": []}], None),      # an older image does not name failing tests
    ([digest(failed=["tests.test_a::x"]), None], None),
])
def test_only_repeatable_differences_count(tmp_path, monkeypatch, answers, expected) -> None:
    monkeypatch.setattr(Sandbox, "answers", list(answers))
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before={"app.py": "h", "tests/test_a.py": "h"}, changes=lambda: ["app.py"])
    session = SimpleNamespace(run_window=None, container=Sandbox(session=tmp_path))
    assert regression.broken_tests(session, workspace, "r") == expected
    session.run_window = (time.monotonic(), 30)
    assert regression.broken_tests(session, workspace, "r") is None  # too little time is left


def test_changed_files_are_shown_with_their_original_contents(tmp_path) -> None:
    for folder, text in (("root", "old"), ("work", "new")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.py").write_text(text, encoding="utf-8")
    (tmp_path / "work" / "added.py").write_text("new", encoding="utf-8")
    (tmp_path / "copies").mkdir()
    names = ["a.py", "added.py"]
    workspace = SimpleNamespace(work=tmp_path / "work", root=tmp_path / "root", before={"a.py": "h"}, changes=lambda: names)
    overlays = regression._overlays(workspace, tmp_path / "copies")
    assert {name: path.read_text(encoding="utf-8") for name, path in overlays.items()} == {"a.py": "old", "added.py": ""}
    names.append("deleted.py")
    assert regression._overlays(workspace, tmp_path / "copies") is None
