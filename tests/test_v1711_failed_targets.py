"""Tests that failed once: passing them in several runs counts, and hopeless ones do not hold the finish forever."""
from __future__ import annotations

import pytest

from router.repl.hooks import Progress
from router.repl.pytest_digest import TestDigest
from router.repl.session import Session
from router.repl.verification_state import VerificationState
from test_v174_run_lifecycle import FINISH, GOOD, PATCH, drive, edit, py, submit  # noqa: F401

FILES = {"tests/test_b.py": "import app\ndef test_b():\n    pass\n",
         "tests/test_env.py": "import a_package_that_is_not_installed\n"}


def run(*names: str, k: str = "") -> tuple:
    return py(f"print(lf.test.run(targets={[f'tests/{name}' if name else 'tests' for name in names]!r}, k={k!r}))")


def digest(passed: int = 1, failed: int = 0) -> TestDigest:
    return TestDigest("r", "selected", passed, failed, 0, 0, 0.1)


def state(*failed: str) -> VerificationState:
    result = VerificationState(collected=200)
    result.record_digest(digest(3, 1), targets=list(failed))
    assert result.failed_selected_rev == "r"
    return result


@pytest.mark.parametrize("runs, left", [
    ([(["t/a.py"], ""), (["t/b.py"], "")], []),
    ([(["t"], "")], []),
    ([(["t/a.py"], "")], ["t/b.py"]),
    ([(["t/a.py"], "not x"), (["t/b.py"], "")], ["t/a.py"]),  # a filtered run may leave out the failing test
    ([(["t/a.py::test_x"], ""), (["t/b.py"], "")], ["t/a.py"]),  # so may a single test
    ([(["t/other.py"], "")], ["t/a.py", "t/b.py"]),
])
def test_passes_of_several_runs_add_up(runs, left) -> None:
    checks = state("t/a.py", "t/b.py")
    for targets, k in runs:
        checks.record_digest(digest(), targets=targets, k_expr=k)
    assert sorted(checks.failed_selected_targets) == left
    assert (checks.passing_digest("r") is not None) == (not left)


def test_the_finish_is_let_through_only_after_two_refusals_and_a_pass() -> None:
    checks = state("t/a.py")
    checks.failure_refusals = 2
    assert checks.unresolved_failures("r") is None  # nothing passed since the failure
    checks.record_digest(digest(), targets=["t/b.py"])
    assert checks.unresolved_failures("r") == ["t/a.py"] and checks.unresolved_failures("other") is None
    checks.record_digest(digest(0, 1), targets=["t/a.py"])
    assert checks.unresolved_failures("r") is None


def test_a_folder_that_can_never_pass_does_not_use_up_the_run(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(Session, "_older_failures", lambda *_: ("", False))  # else the first run would already do
    result = drive([PATCH, run(""), run("test_a.py", "test_b.py"), GOOD, FINISH, run("test_a.py"), FINISH, run("test_b.py"), *[FINISH] * 3], FILES)
    assert result.run["status"] == "done" and result.left == []
    assert result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"]["unresolved_tests"] == ["tests", "tests/test_env.py"]
    assert "return 2" in result.app


def test_the_model_is_told_when_the_run_is_nearly_over() -> None:
    now = [0.0]
    progress = Progress(max_turns=100, clock=lambda: now[0], calls_left=lambda: calls, run_window=(0.0, 1000.0))
    progress.patches_applied = 1

    def told() -> bool:
        return any("is not delivered" in notice for notice in progress.notices())

    calls = 6
    assert not told()
    calls = 5
    assert told()
    calls, now[0] = 50, 840.0
    assert not told()
    now[0] = 860.0
    assert told()
    progress.patches_applied = 0
    assert not told()


@pytest.mark.parametrize("limit, status", [(4, "done"), (5, "failed")])
def test_a_refused_finish_on_the_last_calls_still_delivers_the_change(drive, monkeypatch, limit, status) -> None:  # noqa: F811
    monkeypatch.setattr(Session, "_older_failures", lambda *_: ("", False))
    result = drive([PATCH, run("test_a.py", "test_env.py"), FINISH, py("print(1)"), py("print(2)")], FILES, max_calls=limit)
    assert result.run["status"] == status  # with two calls left the model still gets the chance to fix it
    if status == "done":
        assert result.run["verification_status"] == "unverified" and "return 2" in result.app
        assert "test_env.py" in result.run["verification_evidence"]["finish_refusal"]


def test_a_finish_repeated_against_failing_tests_delivers_the_change(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(Session, "_older_failures", lambda *_: ("", False))
    result = drive([PATCH, run("test_env.py"), py("print(1)"), *[FINISH] * 5], FILES)
    assert result.run["status"] == "done" and result.left == []  # five refusals of the same finish, not 30 calls
    assert result.run["verification_status"] == "unverified" and "return 2" in result.app
    assert "test_env.py" in result.run["verification_evidence"]["finish_refusal"]
