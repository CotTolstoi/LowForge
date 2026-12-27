"""Tests whose fixture comes from a pytest plugin that is not installed prove nothing about a change."""
from __future__ import annotations

from router.repl.blob_store import BlobStore
from router.repl.pytest_digest import MISSING_FIXTURE, FailureGroup, TestDigest, only_missing_fixtures
from router.repl.test_tools import TestTools
from router.repl.verification_state import VerificationState


def digest(passed=0, failed=0, errors=0, kinds=(), rev="r1") -> TestDigest:
    groups = [FailureGroup(kind, "tests/test_snap.py", "", f"tests.test_snap::test_{i}") for i, kind in enumerate(kinds)]
    return TestDigest(rev, "selected", passed, failed, errors, 0, 0.1, failure_groups=groups)


def state() -> VerificationState:
    result = VerificationState()
    result.collected, result.allow_scoped = 200, True
    return result


GOOD, SNAP = ["tests/test_log.py"], ["tests/test_snap.py"]


def missing(**rest) -> TestDigest:
    return digest(errors=2, kinds=(MISSING_FIXTURE,) * 2, **rest)


def test_real_pytest_output_is_recognised(tmp_path):
    root, run = tmp_path / "project", tmp_path / "run"
    root.mkdir()
    run.mkdir()
    (root / "test_snap.py").write_text("def test_a(snap_compare):\n    pass\ndef test_b(snap_compare):\n    pass\n", encoding="utf-8")
    result = TestTools(root, run, BlobStore(run / "blobs"))._run(["test_snap.py"], None, 5, 60, "r1", "t1")
    assert (result.errors, result.failed) == (2, 0) and only_missing_fixtures(result)
    assert result.failure_groups[0].traceback == "fixture 'snap_compare' not found"
    assert "run other tests" in result.filtered_log


def test_earlier_and_later_passing_tests_still_count():
    before, after = state(), state()
    before.record_digest(digest(passed=3), targets=GOOD)
    before.record_digest(missing(), targets=SNAP)
    after.record_digest(missing(), targets=SNAP)
    assert after.finish_blocker("r1")
    after.record_digest(digest(passed=3), targets=GOOD)
    for verification in (before, after):
        assert verification.passing_digest("r1").passed == 3 and verification.finish_blocker("r1") is None


def test_they_are_not_evidence_by_themselves():
    verification = state()
    verification.record_digest(missing(passed=1), targets=SNAP)
    assert verification.passing_digest("r1") is None and verification.finish_blocker("r1")


def test_a_real_failure_is_not_excused():
    for order in ((missing(), digest(failed=1, kinds=("AssertionError",))), (digest(failed=1, kinds=("AssertionError",)), missing())):
        verification = state()
        for item in order:
            verification.record_digest(item, targets=SNAP)
        verification.record_digest(digest(passed=3), targets=GOOD)
        assert verification.passing_digest("r1") is None
    assert not only_missing_fixtures(digest(errors=2, kinds=(MISSING_FIXTURE, "ImportError")))
    assert not only_missing_fixtures(digest(errors=1, failed=1, kinds=(MISSING_FIXTURE, "AssertionError")))


def test_the_excuse_ends_with_the_revision():
    verification = state()
    verification.record_digest(missing(), targets=SNAP)
    verification.record_digest(digest(failed=1, kinds=("AssertionError",), rev="r2"), targets=SNAP)
    verification.record_digest(digest(passed=3, rev="r2"), targets=GOOD)
    assert verification.passing_digest("r2") is None
