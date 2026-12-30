"""A finished change is not lost when only tests that cannot run in the sandbox are in the way."""
import pytest

from router.repl.session import Session
from test_v174_run_lifecycle import FINISH, PATCH, drive, edit, py, submit  # noqa: F401

FILES = {"tests/test_env.py": "import a_package_that_is_not_installed\n"}
RUN = py("print(lf.test.run(targets=['tests/test_env.py']))")
BLOCKED = ("submit_actions", {"summary": "Changed value()", "actions": [], "finish": False, "verify": False, "blocked": "a package is missing here"})


@pytest.fixture(autouse=True)
def no_comparison(monkeypatch):
    monkeypatch.setattr(Session, "_older_failures", lambda *_: ("", False))


def test_a_change_that_was_called_finished_is_delivered(drive):  # noqa: F811
    result = drive([PATCH, RUN, FINISH, BLOCKED, BLOCKED, FINISH], FILES)
    assert "is then delivered as unverified" in result.requests[4]
    assert result.run["status"] == "done" and len(result.left) == 1
    assert "return 2" in result.app and result.run["verification_status"] == "unverified"
    assert "test_env.py" in result.run["verification_evidence"]["finish_refusal"]


@pytest.mark.parametrize("steps", [
    [PATCH, RUN, BLOCKED, BLOCKED],  # never called finished
    [PATCH, RUN, FINISH, submit(edit("return 2", "return 3")), BLOCKED, BLOCKED],  # changed since
    [BLOCKED, BLOCKED],
    [PATCH, FINISH, py("print(lf.test.run(targets=['tests/test_a.py']))"), BLOCKED, BLOCKED],  # the tests are not what is in the way
    [PATCH, FINISH, BLOCKED, BLOCKED],  # nothing was ever tested
])
def test_other_blockers_still_end_the_run_without_a_delivery(drive, steps):  # noqa: F811
    result = drive(steps, FILES)
    assert result.run["status"] == "failed" and result.run["termination_kind"] == "model_blocker"
    assert "return 1" in result.app and "Do not abort with a blocker" in result.requests[-1]


def test_the_change_can_still_be_repaired_after_the_first_blocker(drive):  # noqa: F811
    result = drive([PATCH, RUN, FINISH, BLOCKED, py("print(lf.test.run(targets=['tests/test_a.py']))"),
                    submit(edit("return 2", "return 2  # two")), py("print(lf.test.run(targets=['tests/test_a.py']))"), FINISH], FILES)
    assert result.run["status"] == "done" and result.run["verification_status"] == "verified"


def test_an_earlier_unrelated_blocker_does_not_count(drive):  # noqa: F811
    result = drive([BLOCKED, PATCH, RUN, FINISH, BLOCKED, BLOCKED, FINISH], FILES)
    assert result.run["status"] == "done" and len(result.left) == 1
    assert "is then delivered as unverified" in result.requests[5]
    assert result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"]["reported_blocker"] == "a package is missing here"
