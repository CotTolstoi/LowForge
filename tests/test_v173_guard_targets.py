"""Regression from v1.7.3 Block A: the completion guard demanded targets that no test run can cover."""
from __future__ import annotations

import pytest

from router.repl.pytest_digest import FailureGroup, TestDigest
from router.repl.verification_state import VerificationState

REV = "rev1"


def _state() -> VerificationState:
    return VerificationState(collected=0, allow_scoped=True, collection_deferred=True)


def _failed(location: str, nodeid: str = "tests.test_a.TestA::test_old") -> TestDigest:
    return TestDigest(REV, "selected", 5, 1, 0, 0, 0.1,
                      failure_groups=[FailureGroup("AttributeError", location, "tb", nodeid)])


def _passed() -> TestDigest:
    return TestDigest(REV, "selected", 5, 0, 0, 0, 0.1, passed_nodeids=["tests.test_a.TestA::test_ok"])


@pytest.mark.parametrize("location", ["pkg/utils.py:12", "tests/conftest.py:3", "tests/helpers.py:7"])
def test_failure_raised_outside_a_test_file_can_be_excluded_explicitly(location):
    state = _state()
    state.record_digest(_failed(location), targets=["tests/test_a.py"])
    assert state.failed_selected_targets == {"tests/test_a.py"}
    assert state.finish_blocker(REV) is not None
    assert state.record_digest(_passed(), targets=["tests/test_a.py"], k_expr="not test_old", behavioral_smoke_rev=REV)
    assert state.finish_blocker(REV, behavioral_smoke_rev=REV) is None


@pytest.mark.parametrize("targets,k_expr,smoke", [
    (["tests/test_b.py"], "not test_old", REV),   # another file
    (["tests/test_a.py"], "test_ok", REV),        # positive narrowing hides the failure
    (["tests/test_a.py"], "not test_old", None),  # no behavioral check on this revision
])
def test_guard_stays_strict(targets, k_expr, smoke):
    state = _state()
    state.record_digest(_failed("pkg/utils.py:12"), targets=["tests/test_a.py"])
    state.record_digest(_passed(), targets=targets, k_expr=k_expr, behavioral_smoke_rev=smoke)
    assert state.finish_blocker(REV, behavioral_smoke_rev=smoke) is not None


def test_failure_without_explicit_targets_keeps_its_test_file():
    state = _state()
    state.record_digest(_failed("pkg/utils.py:12"), k_expr="old")
    assert state.failed_selected_targets == {"tests/test_a.py"}
    state.record_digest(_passed(), targets=["tests/test_b.py"], k_expr="not test_old", behavioral_smoke_rev=REV)
    assert state.finish_blocker(REV, behavioral_smoke_rev=REV) is not None


@pytest.mark.parametrize("rerun", ["pkg/tests/", "pkg/tests", "pkg"])
def test_rerunning_the_directory_covers_the_failing_file_inside_it(rerun):
    state = _state()
    state.record_digest(_failed("pkg/tests/test_a.py:9"), targets=["pkg/tests/"])
    assert "pkg/tests/test_a.py" in state.finish_blocker(REV)
    assert state.record_digest(_passed(), targets=[rerun], k_expr="not test_old", behavioral_smoke_rev=REV)
    assert state.finish_blocker(REV, behavioral_smoke_rev=REV) is None


@pytest.mark.parametrize("rerun", ["pkg/tests/test_a.py", "pkg/tests_extra", "pkg/test"])
def test_a_narrower_or_sibling_path_does_not_cover_the_directory(rerun):
    state = _state()
    state.record_digest(_failed("pkg/tests/test_a.py:9"), targets=["pkg/tests/"])
    state.record_digest(_passed(), targets=[rerun], k_expr="not test_old", behavioral_smoke_rev=REV)
    assert state.finish_blocker(REV, behavioral_smoke_rev=REV) is not None
