from pathlib import Path

import pytest

from router.repl.pytest_digest import TestDigest
from router.repl.verification_state import (
    RequirementsMatrix,
    VerificationState,
    validate_spec_smoke_file,
)


def _sample_entries(count: int = 2) -> list[dict]:
    return [
        {
            "id": f"R{i}",
            "clause": f"clause {i}",
            "symbol": f"Service.op_{i}",
            "edge_case": f"edge {i}",
            "expected_outcome": f"returns {i}",
        }
        for i in range(1, count + 1)
    ]


def test_matrix_locks_and_is_immutable() -> None:
    matrix = RequirementsMatrix()
    assert matrix.lock(_sample_entries(2), turn=1) is None
    assert matrix.is_locked
    assert matrix.locked_turn == 1
    assert [r.id for r in matrix.requirements] == ["R1", "R2"]

    # Identical re-submission is a no-op.
    assert matrix.lock(_sample_entries(2), turn=2) is None

    # Modified re-submission returns immutability notice without overwriting.
    modified = _sample_entries(2)
    modified[0]["expected_outcome"] = "changed"
    notice = matrix.lock(modified, turn=2)
    assert notice is not None and "immutable" in notice
    assert matrix.requirements[0].expected_outcome == "returns 1"


def test_matrix_enforces_max_12_entries() -> None:
    matrix = RequirementsMatrix()
    with pytest.raises(ValueError):
        matrix.lock(_sample_entries(13), turn=1)
    with pytest.raises(ValueError):
        matrix.lock([], turn=1)


def test_finish_blocker_requires_linked_passing_tests_on_latest_rev(tmp_path: Path) -> None:
    (tmp_path / "service.py").write_text("def op_1(): return 1\ndef op_2(): return 2\n", encoding="utf-8")
    smoke_dir = tmp_path / ".lowforge"
    smoke_dir.mkdir()
    smoke_file = smoke_dir / "spec_smoke_test.py"
    smoke_file.write_text(
        "from service import op_1, op_2\n\n"
        "def test_r1_basic():\n    assert op_1() == 1\n\n"
        "# R2\n"
        "def test_second_case():\n    assert op_2() == 2\n",
        encoding="utf-8",
    )

    matrix = RequirementsMatrix()
    matrix.lock(_sample_entries(2), turn=1)
    state = VerificationState(
        collected=2,
        digest=TestDigest(
            workspace_rev="rev1",
            scope="all",
            passed=1,
            failed=0,
            errors=0,
            skipped=0,
            duration_sec=0.1,
            passed_nodeids=["spec_smoke_test::test_r1_basic"],
        ),
        matrix=matrix,
    )
    blocker = state.finish_blocker("rev1", workspace_root=tmp_path)
    assert blocker is not None and "R2" in blocker

    state.digest = TestDigest(
        workspace_rev="rev1",
        scope="all",
        passed=2,
        failed=0,
        errors=0,
        skipped=0,
        duration_sec=0.1,
        passed_nodeids=["spec_smoke_test::test_r1_basic", "spec_smoke_test::test_second_case"],
    )
    assert state.finish_blocker("rev1", workspace_root=tmp_path) is None
    # Stale revision still blocks.
    assert state.finish_blocker("rev2", workspace_root=tmp_path) is not None


def test_validate_spec_smoke_rejects_trivial_assert_and_missing_import(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    smoke = tmp_path / "spec_smoke_test.py"
    matrix = RequirementsMatrix()
    matrix.lock(_sample_entries(2), turn=1)

    # Trivial assert True + no workspace import must fail.
    smoke.write_text(
        "def test_r1_fake():\n    assert True\n\ndef test_r2_fake():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    res_bad = validate_spec_smoke_file(smoke, tmp_path, matrix.requirements)
    assert res_bad["ok"] is False
    assert any("import at least one workspace module" in e for e in res_bad["errors"])
    assert any("non-trivial assert" in e for e in res_bad["errors"])

    # Real workspace import + docstring marker R2 + function name R1 must pass.
    smoke.write_text(
        "import app\n\n"
        "def test_r1_calc():\n    assert app.calc(1) == 2\n\n"
        "def test_edge():\n    \"\"\"Covers R2.\"\"\"\n    assert app.calc(0) == 1\n",
        encoding="utf-8",
    )
    res_ok = validate_spec_smoke_file(smoke, tmp_path, matrix.requirements)
    assert res_ok["ok"] is True
    assert res_ok["linked"]["R1"] == ["test_r1_calc"]
    assert res_ok["linked"]["R2"] == ["test_edge"]
