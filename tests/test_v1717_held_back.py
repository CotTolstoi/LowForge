"""A finished change is not lost when a full test run or the import check is what fails in the sandbox."""
import pytest

from test_v174_run_lifecycle import FINISH, PATCH, drive, edit, py, submit  # noqa: F401

APP = "import os\n\n\ndef value():\n    return 1\n"
NEEDS_KEY = submit(edit("return 1", "return 2"), edit("import os\n", "import os\n\nKEY = os.environ['LF_TEST_SERVICE_KEY']\n"))
NO_TESTS = {"tests/test_a.py": "", "app.py": APP}
OFFLINE = {"tests/test_net.py": "def test_net():\n    raise ConnectionError('Network is unreachable')\n"}
RUN = py("print(lf.test.run())")
BLOCKED = ("submit_actions", {"summary": "Changed value()", "actions": [], "finish": False, "verify": False,
                              "blocked": "a service is missing here"})


@pytest.mark.parametrize("files, first, refusal", [
    (NO_TESTS, [NEEDS_KEY], "Smoke imports failed"),
    (OFFLINE, [PATCH, RUN], "Full pytest suite failed"),
])
@pytest.mark.parametrize("last", [[FINISH] * 5, [FINISH, BLOCKED, BLOCKED]])
def test_a_finished_change_is_delivered_as_unverified(drive, files, first, refusal, last):  # noqa: F811
    result = drive(first + last, files)
    assert refusal in result.requests[len(first) + 1]
    assert result.run["status"] == "done" and result.run["verification_status"] == "unverified"
    assert "return 2" in result.app and refusal in result.run["verification_evidence"]["finish_refusal"]


@pytest.mark.parametrize("files, first", [(NO_TESTS, [NEEDS_KEY]), (OFFLINE, [PATCH, RUN])])
@pytest.mark.parametrize("last", [
    [BLOCKED, BLOCKED],  # never called finished
    [FINISH, submit(edit("return 2", "return 3")), BLOCKED, BLOCKED],  # changed since
])
def test_other_changes_are_not_delivered(drive, files, first, last):  # noqa: F811
    result = drive(first + last, files)
    assert result.run["status"] == "failed" and "return 1" in result.app
