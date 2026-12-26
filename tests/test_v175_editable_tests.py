"""Test protection must not be switched off by the text of an issue template."""
import pytest

from router.verification import task_editable_tests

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
])
def test_templates_do_not_unlock_existing_tests(goal, expected):
    assert task_editable_tests(goal, FILES) == expected
