"""Defects that the recorded runs of v1.7.15 showed: endless refusals, excluded tests, results sent twice."""
from __future__ import annotations

import pytest

from router.repl import regression
from router.repl.verification_state import LowCoverageGuard, left_out
from test_v174_run_lifecycle import FINISH, GOOD, PATCH, drive, edit, py, submit  # noqa: F401
from test_v179_regression_check import BREAK, FILES, SELECTED, checks

THIN = dict(changed_files=1, changed_lines=30, total_tests_run=24, added_test_functions=0, tests_passed=True,
            repo_prod_files=20, task_prompt_chars=200)


def test_the_same_code_is_refused_twice_at_most() -> None:
    guard = LowCoverageGuard()
    answers = [guard.finish_message(workspace_rev="r", behavioral_smoke_passed=False, **THIN) for _ in range(5)]
    assert all(answers[:2]) and answers[2:] == [None] * 3
    assert guard.released_revisions == {"r"} and not guard.pending_revisions
    assert guard.finish_message(workspace_rev="r", behavioral_smoke_passed=True, **THIN) is None
    assert not guard.released_revisions  # the check came after all


def test_a_finish_without_the_check_is_delivered_as_unverified(drive) -> None:  # noqa: F811
    result = drive([PATCH, SELECTED, FINISH, FINISH, FINISH], FILES)
    assert result.run["status"] == "done" and result.left == []
    assert result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"]["own_check_missing"] is True


def test_a_check_after_a_refusal_still_counts(drive) -> None:  # noqa: F811
    result = drive([PATCH, SELECTED, FINISH, GOOD, FINISH], FILES)
    assert result.run["verification_status"] == "verified" and result.left == []
    assert "own_check_missing" not in result.run["verification_evidence"]


def test_a_third_version_without_the_check_does_not_lose_the_change(drive) -> None:  # noqa: F811
    more = [submit(edit(f"helper = {n}", f"helper = {n}  # {n}\nother{n} = {n}\nhelper = {n + 1}")) for n in (1, 2)]
    files = {name: text for name, text in FILES.items() if name != "tests/test_b.py"}
    result = drive([PATCH, SELECTED, FINISH, more[0], SELECTED, FINISH, more[1], SELECTED, FINISH], files)
    assert result.run["status"] == "done" and result.left == []
    assert result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"]["own_check_missing"] is True


@pytest.mark.parametrize("k_expr, names", [
    ("not test_a", ["test_a"]), ("not (test_a or test_b)", ["test_a", "test_b"]), ("not test_a and not test_b", ["test_a", "test_b"]),
    ("test_a", []), ("test_a and not test_b", ["test_b"]), ("not slow", []), ("", []), (None, []),
])
def test_names_of_excluded_tests(k_expr, names) -> None:
    assert left_out(k_expr) == names


@pytest.mark.parametrize("change, broken", [(BREAK, ["tests/test_b.py::test_b"]), (PATCH, [])])
def test_an_excluded_test_is_compared_when_the_time_was_too_short_for_it(drive, monkeypatch, change, broken) -> None:  # noqa: F811
    real, alone = regression._run, []

    def run(container, revision, files, limit, results, copied=False):
        seconds = real(container, revision, files, limit, results, copied)
        if results.only:
            alone.append((files, results.only))
        else:  # as if the time had been up before this file
            results.passed = {test for test in results.passed if "test_b.py" not in test}
            results.failed = {test: name for test, name in results.failed.items() if "test_b.py" not in test}
        return seconds

    monkeypatch.setattr(regression, "_run", run)
    excluding = py("lf.test.run(targets=['tests/test_b.py'], k='not test_b')")
    result = drive([change, excluding, SELECTED, GOOD, FINISH, FINISH][:6 if broken else 5], FILES)
    assert checks(result) == [broken]
    assert alone == [(["tests/test_b.py"], "test_b")] * (3 if broken else 1)  # now, on the original project, and once more


def test_excluded_tests_cost_nothing_when_the_comparison_reached_them(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "_compare", lambda *_: [])
    monkeypatch.setattr(regression, "_run", lambda *a, real=regression._run: (_ for _ in ()).throw(AssertionError("ran alone")) if a[4].only else real(*a))
    result = drive([PATCH, py("lf.test.run(targets=['tests/test_b.py'], k='not test_b')"), SELECTED, GOOD, FINISH], FILES)
    assert checks(result) == [[]] and result.run["verification_status"] == "verified"


def test_printed_results_are_sent_once(drive) -> None:  # noqa: F811
    failing = {**FILES, "tests/test_a.py": "def test_a():\n    assert 'a-text-that-names-the-failure' == 1\n"}
    result = drive([PATCH, py("print('before', lf.test.run(targets=['tests/test_a.py']), 'after')"), GOOD], failing)
    answer = result.requests[2][len(result.requests[1]):]
    assert "before [see test_digests] after" in answer and "TestDigest(" not in answer
    assert "test_digests" in answer.replace("[see test_digests]", "")
    assert "a-text-that-names-the-failure" in answer
