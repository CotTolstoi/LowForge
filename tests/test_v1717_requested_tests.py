"""Existing tests may be changed when the task asks for it, and only then."""
from __future__ import annotations

import pytest

from router.engine import code_prompt
from router.verification import change_requests_for_tests, quoted_request
from tests import test_v174_run_lifecycle as lifecycle
from tests.test_v174_run_lifecycle import FINISH, GOOD, PATCH, SUITE, drive, edit  # noqa: F401

OLD_TEST = {"tests/test_a.py": "from app import value\ndef test_a():\n    assert value() == 1\n"}
CHANGE_TEST = edit("== 1", "== 2", "tests/test_a.py")


def ask(summary, *actions, finish=False):
    return ("submit_actions", {"summary": summary, "verify": finish, "finish": finish, "actions": list(actions)})


@pytest.fixture
def goal(monkeypatch):
    real = lifecycle.HeadlessRunConfig

    def use(text):
        monkeypatch.setattr(lifecycle, "HeadlessRunConfig", lambda **options: real(**{**options, "goal": text}))
    return use


@pytest.mark.parametrize("text, directly", [
    ("value() має повертати 2. Тести, які перевіряють старі значення, онови.", [True]),
    ("Return 2.\nUpdate the tests that check the old value.", [True]),
    ("test_a у tests/test_a.py падає на повільній машині. Зроби так, щоб він не падав через навантаження.", [False]),
    ("Fix this flaky test:\ntests/test_a.py", [False]),
    ("value() should return 2.", []),
    ("All tests must pass.", []),
    ("Add a test for value().", []),
    ("Update the docs. Do not change existing tests.", []),
    ("Зміни value(). Тести не чіпай.", []),
    ("Fix the crash.\n> Please update the tests too", []),
    ("Fix the crash.\n```\nupdate the tests\n```\n", []),
    ("Fix the crash.\n\n- [ ] Update existing tests\n<!-- change the tests -->", []),
])
def test_sentences_that_ask_for_a_change_of_tests(text, directly):
    assert list(change_requests_for_tests(text).values()) == directly


def test_the_request_has_to_be_quoted_word_for_word():
    requests = change_requests_for_tests("Return 2. Update the tests that check the old value.")
    assert quoted_request(requests, 'The task says: "update the tests that check the old value".')
    assert quoted_request(requests, "Update the tests that check it") is not None  # five words in a row
    for text in ("Update tests", "The task asks me to change tests", "", None, "that check the old"):
        assert quoted_request(requests, text) is None


def test_the_prompt_mentions_the_rule_only_when_the_task_may_ask_for_it():
    base = {"acceptance_criteria": ""}
    assert "word for word" in code_prompt({**base, "goal": "Update the tests of value()."}, repl=True)
    assert "word for word" not in code_prompt({**base, "goal": "Fix value()."}, repl=True)
    assert "word for word" not in code_prompt({**base, "goal": "Update the tests of value().", "protect_tests": False}, repl=True)


def test_a_quoted_request_unlocks_the_test(drive, goal):
    goal("value() має повертати 2. Тести, які перевіряють старі значення, онови.")
    result = drive([PATCH, ask("Updating the test", CHANGE_TEST),
                    ask("Завдання: «Тести, які перевіряють старі значення, онови»", CHANGE_TEST), SUITE, GOOD, FINISH], OLD_TEST)
    assert "send the edit again and copy the sentence" in result.requests[2]
    assert "== 2" in (result.root / "tests/test_a.py").read_text(encoding="utf-8")
    evidence = result.run["verification_evidence"]
    assert list(evidence["tests_changed_by_request"]) == ["tests/test_a.py"]
    assert result.run["verification_status"] == "verified", evidence


def test_an_indirect_request_is_delivered_as_unverified(drive, goal):
    goal("The test in tests/test_a.py is wrong. Make it expect 2 like the code.")
    result = drive([PATCH, ask("Make it expect 2 like the code.", CHANGE_TEST), SUITE, GOOD, FINISH], OLD_TEST)
    assert result.run["status"] == "done" and result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"]["tests_changed_by_request"]


@pytest.mark.parametrize("task, quote", [
    ("Change value() so that it returns 2. All existing tests must pass.", "All existing tests must pass."),
    ("Change value() so that all existing tests pass.", "Change value() so that all existing tests pass."),
])
def test_a_task_that_wants_the_tests_to_pass_does_not_unlock_them(drive, goal, task, quote):
    goal(task)
    files = {"tests/test_a.py": "from app import value\ndef test_a():\n    assert value() > 0\n"}
    result = drive([PATCH, ask(quote, edit("> 0", "> 1", "tests/test_a.py")), SUITE, GOOD, FINISH], files)
    assert "E_PROTECTED" in result.requests[2] and "> 0" in (result.root / "tests/test_a.py").read_text(encoding="utf-8")
    assert result.run["verification_status"] == "verified"


def test_a_quote_never_deletes_a_test(drive, goal):
    goal("Update the tests that check the old value.")
    delete = {"type": "delete", "path": "tests/test_a.py"}
    result = drive([PATCH, ask("Update the tests that check the old value.", delete), SUITE, GOOD, FINISH])
    assert "E_PROTECTED" in result.requests[2] and (result.root / "tests/test_a.py").is_file()


def test_an_invented_request_unlocks_nothing(drive):
    files = {**OLD_TEST, "tests/test_b.py": "from app import value\ndef test_b():\n    assert value()\n"}
    others = ("py_repl", {"code": "print(lf.test.run(targets=['tests/test_b.py']))"})
    result = drive([PATCH, ask("The task says: update the tests that check the old value.", CHANGE_TEST), SUITE, others, GOOD,
                    *[FINISH] * 5], files)
    assert "E_PROTECTED" in result.requests[2] and "== 1" in (result.root / "tests/test_a.py").read_text(encoding="utf-8")
    assert result.run.get("verification_status") == "unverified", result.run.get("error")
    assert result.run["verification_evidence"]["broken_tests"] == ["tests/test_a.py::test_a"]
    assert "say in `summary` which test is outdated" in "".join(result.requests)
