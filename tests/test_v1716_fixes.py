"""Defects that the recorded runs of v1.7.15 showed: endless refusals, excluded tests, results sent twice."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from router.repl import regression
from router.repl.verification_state import LowCoverageGuard, left_out
from test_v1710_retries_and_imports import tools
from test_v1710_writable_copy import make
from test_v1711_failed_targets import digest, state
from test_v173_stall_and_verification import _make_session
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
    ("test_a", []), ("test_a and not test_b", ["test_b"]), ("not slow", []), ("not part_of_b", ["part_of_b"]), ("not (test_a or part_of_b)", ["test_a", "part_of_b"]), ("", []), (None, []),
])
def test_names_of_excluded_tests(k_expr, names) -> None:
    assert left_out(k_expr) == names


@pytest.mark.parametrize("name", ["test_b", "st_b"])  # pytest's -k also takes a part of the name
@pytest.mark.parametrize("change, broken", [(BREAK, ["tests/test_b.py::test_b"]), (PATCH, [])])
def test_an_excluded_test_is_compared_when_the_time_was_too_short_for_it(drive, monkeypatch, change, broken, name) -> None:  # noqa: F811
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
    excluding = py(f"lf.test.run(targets=['tests/test_b.py'], k='not {name}')")
    result = drive([change, excluding, SELECTED, GOOD, FINISH, FINISH][:6 if broken else 5], FILES)
    assert checks(result) == [broken]
    assert alone == [(["tests/test_b.py"], name)] * (3 if broken else 1)  # now, on the original project, and once more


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


@pytest.mark.parametrize("changes, imported", [([], []), (["setup.py"], []), (["module.py", "setup.py"], ["module"])])
def test_setup_py_is_not_run_as_an_import(tmp_path, changes, imported) -> None:
    lf = tools(tmp_path, "X = 1\n")
    (lf.workspace / "setup.py").write_text("import sys\nsys.exit(2 if len(sys.argv) < 9 else 0)\n", encoding="utf-8")
    session, seen = _make_session(lf.workspace), []

    def request(op, *, code, workspace_rev):
        try:
            seen.append(eval(code, {"lf": SimpleNamespace(test=lf)}))
        except RuntimeError as error:
            return {"status": "error", "error": {"type": "RuntimeError", "message": str(error)}}
        return {"status": "ok"}

    session.container = SimpleNamespace(request=request)
    session.verification.collected = 0
    assert "Smoke imports failed" not in (session.finish_blocker("rev1", changes) or "")
    assert seen == [imported] and session.verification.smoke_revision == "rev1"


def test_a_copy_that_ran_out_of_time_is_used_at_once_next_time(tmp_path, monkeypatch) -> None:
    lf, root, _ = make(tmp_path)
    folders, real = [], lf._start

    def start(args, timeout, folder, **rest):
        folders.append(folder)
        return (124, "", 1.0) if len(folders) == 2 else real(args, timeout, folder, **rest)

    monkeypatch.setattr(lf, "_start", start)
    digest = lf._run(["test_pkg.py"], None, 5, 60, "rev", "t1")
    assert digest.errors == 1 and "the next run starts in one" in digest.filtered_log
    assert lf._run(["test_pkg.py"], None, 5, 60, "rev", "t2").passed == 1
    assert [folder == root for folder in folders] == [True, False, False]


@pytest.mark.parametrize("runs, covered", [
    ([("t/a.py", "not test_x"), ("t/b.py", "not test_y")], True),
    ([("t/a.py", ""), ("t/b.py", "not test_y")], True),
    ([("t/a.py", "not test_x")], False),
    ([("t/a.py", "not test_x"), ("t/b.py", "test_y")], False),  # only one chosen test of the second file
    ([("t/a.py", "not test_x"), ("t/b.py", "fails"), ("t/b.py", "not test_y")], False),  # the first may be broken by now
])
def test_files_that_pass_one_by_one_with_excluded_tests_add_up(runs, covered) -> None:
    result = state("t/a.py", "t/b.py")
    for target, k in runs:
        result.record_digest(digest(1, int(k == "fails")), targets=[target], k_expr="" if k == "fails" else k)
    assert (result.narrowed_passing_rev == "r") is covered
    result = state("t/a.py", "t/b.py")
    for target, k in runs:  # with an own check of the change the failure is settled
        result.record_digest(digest(1, int(k == "fails")), targets=[target], k_expr="" if k == "fails" else k, behavioral_smoke_rev="r")
    assert (result.failed_selected_rev is None) is covered
