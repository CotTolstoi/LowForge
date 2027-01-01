"""Test protection must not be switched off by the text of an issue template."""
import pytest

from router.verification import change_requests_for_tests, task_editable_tests

FILES = ["src/app.py", "tests/test_a.py", "tests/test_b.py"]
TESTS = FILES[1:]


@pytest.mark.parametrize("goal, expected", [
    ("- [ ] Include new tests or update existing tests when applicable.", []),  # pytest's pull request template
    ("* [x] I have updated the existing tests\n1. [ ] Change existing tests", []),
    ("<!-- Please update existing tests\nand change `tests/test_a.py` -->\nFix value()", []),
    ("<!-- never closed: update existing tests", []),
    ("- [ ] Update `tests/test_a.py`", ["tests/test_a.py"]),
    ("- Update the existing tests", TESTS),
    ("Fix value() and update existing tests. <!-- note -->", TESTS),
    ("Update `tests/test_a.py`, tests/test_b.py.", TESTS),
    ("Онови наявні тести.", TESTS),
    ("Онови тести у `tests/test_a.py`.", ["tests/test_a.py"]),
])
def test_templates_do_not_unlock_existing_tests(goal, expected):
    assert task_editable_tests(goal, FILES) == expected


@pytest.mark.parametrize("goal", [
    "Change value() to return 2. All existing tests must pass.",
    "Update the parser and make sure the existing tests still pass.",
    "The change must not break existing tests.",
    "Rename `parse` to `parse_text`; existing tests should keep working.",
    "tests/test_a.py fails. Change value() so that tests/test_a.py passes.",
    "Зміни value(), щоб наявні тести проходили.",
    "Онови залежності, наявні тести не чіпай.",
])
def test_a_task_that_only_mentions_tests_does_not_unlock_them(goal):
    assert task_editable_tests(goal, FILES) == []
    assert change_requests_for_tests(goal) == {}


@pytest.mark.parametrize("goal", [
    "Change value() so that all existing tests pass.",
    "Make sure the existing tests still pass.",
    "Update value() to keep existing tests passing.",
    "Зміни value(), щоб наявні тести проходили.",
])
def test_pass_only_sentences_cannot_be_quoted_to_unlock_tests(goal):
    assert change_requests_for_tests(goal) == {}


@pytest.mark.parametrize("goal", [
    "Update the tests that check the old keep-alive behavior.",
    "Update the existing tests so they still pass.",
    "Update the tests that break after this rename.",
])
def test_direct_test_update_requests_stay_direct(goal):
    assert list(change_requests_for_tests(goal).values()) == [True]
