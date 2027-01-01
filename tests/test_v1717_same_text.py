"""An edit whose new text is the same as the old one is not reported as an applied change."""
import json

from router.repl.edit_apply import apply_batch
from test_batch_apply import _make_workspace
from test_v174_run_lifecycle import FINISH, PATCH, SUITE, drive, edit, submit  # noqa: F401

SAME = edit("def value():", "def value():")


def test_an_edit_that_changes_nothing_says_so_and_keeps_the_tests_that_passed(drive):  # noqa: F811
    result = drive([PATCH, SUITE, submit(SAME), FINISH])
    answer = json.loads(result.requests[3])[-1]["content"]
    assert '"code":"E_NO_CHANGE"' in answer and "Nothing was changed" in answer and "1|def value():" in answer
    assert "Intermediate checks PASSED" not in answer
    assert result.run["status"] == "done" and result.run["verification_status"] == "verified"
    assert result.run["calls"] == 4 and result.app == "def value():\n    return 2\n"


def test_an_edit_that_changes_nothing_does_not_hold_back_the_others(drive):  # noqa: F811
    result = drive([submit(SAME, edit("return 1", "return 2")), SUITE, FINISH])
    assert result.run["status"] == "done" and result.run["calls"] == 3
    assert "E_NO_CHANGE" not in "".join(result.requests) and result.app == "def value():\n    return 2\n"


def test_writing_the_same_text_again_is_not_a_change(tmp_path):
    workspace = _make_workspace(tmp_path, {"app.py": "a = 1\n"})
    result = apply_batch(workspace, [{"type": "write", "path": "app.py", "content": "a = 1\n"}])
    assert result.committed == [] and result.workspace_seq == 0 and result.outcomes[0].code == "E_NO_CHANGE"
