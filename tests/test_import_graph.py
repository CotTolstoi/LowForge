import os
from pathlib import Path

from router.repl.blob_store import BlobStore
from router.repl.repo_index import ImportGraph
from router.repl.test_tools import TestTools as PytestTools
from router.repl.verification_state import VerificationState
from router.workspace import SPEC_SMOKE_PATH


def test_import_graph_transitive_and_src_layout(tmp_path: Path) -> None:
    (tmp_path / "src" / "mypkg").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "mypkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "mypkg" / "core.py").write_text("def base(x):\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "src" / "mypkg" / "service.py").write_text(
        "from .core import base\n\ndef compute(x):\n    return base(x) * 2\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "mypkg" / "unrelated.py").write_text("VAL = 9\n", encoding="utf-8")
    (tmp_path / "tests" / "test_service.py").write_text(
        "from mypkg.service import compute\n\ndef test_compute():\n    assert compute(2) == 6\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_unrelated.py").write_text(
        "from mypkg.unrelated import VAL\n\ndef test_val():\n    assert VAL == 9\n",
        encoding="utf-8",
    )
    (tmp_path / ".lowforge").mkdir()
    (tmp_path / SPEC_SMOKE_PATH).write_text(
        "from mypkg.core import base\n\ndef test_r1_base():\n    assert base(0) == 1\n",
        encoding="utf-8",
    )

    graph = ImportGraph(tmp_path)
    affected = graph.dependent_tests(["src/mypkg/core.py"])
    assert affected == [".lowforge/spec_smoke_test.py", "tests/test_service.py"]
    assert graph.dependent_tests(["src/mypkg/unrelated.py"]) == ["tests/test_unrelated.py"]


def test_affected_scope_does_not_satisfy_final_verification_gate(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("def other():\n    return 2\n", encoding="utf-8")
    (tmp_path / "test_app.py").write_text("from app import fn\n\ndef test_fn():\n    assert fn() == 1\n", encoding="utf-8")
    (tmp_path / "test_other.py").write_text("from other import other\n\ndef test_other():\n    assert other() == 2\n", encoding="utf-8")

    run_dir = tmp_path / "run"
    tools = PytestTools(tmp_path, run_dir, BlobStore(run_dir / "blobs.db"))
    tools.revision = "rev1"
    state = VerificationState(collected=2)

    aff = tools.run(scope="affected", modified=["app.py"])
    assert aff.scope == "affected"
    assert aff.passed == 1 and aff.failed == 0
    state.digest = aff
    assert state.finish_blocker("rev1") is not None

    full = tools.run(scope="all")
    assert full.scope == "all"
    assert full.passed == 2 and full.failed == 0
    state.digest = full
    assert state.finish_blocker("rev1") is None


def test_ro_workspace_collects_spec_smoke_without_manual_flags(tmp_path: Path) -> None:
    ws = tmp_path / "ro_ws"
    (ws / ".lowforge").mkdir(parents=True)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (ws / "test_calc.py").write_text("from calc import add\n\ndef test_pub():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    (ws / SPEC_SMOKE_PATH).write_text("from calc import add\n\ndef test_r1_zero():\n    assert add(0, 0) == 0\n", encoding="utf-8")

    run_dir = tmp_path / "run"
    tools = PytestTools(ws, run_dir, BlobStore(run_dir / "blobs.db"))
    tools.revision = "ro1"

    changed_modes: list[tuple[Path, int]] = []
    try:
        if os.name == "posix":
            for p in [ws / SPEC_SMOKE_PATH, ws / "test_calc.py", ws / "calc.py"]:
                changed_modes.append((p, p.stat().st_mode))
                p.chmod(0o444)
            for d in [ws / ".lowforge", ws]:
                changed_modes.append((d, d.stat().st_mode))
                d.chmod(0o555)
        digest = tools.run()
    finally:
        for p, mode in reversed(changed_modes):
            p.chmod(mode)

    assert digest.scope == "all"
    assert digest.passed == 2 and digest.failed == 0 and digest.errors == 0
    assert not (ws / ".pytest_cache").exists()
    assert not (ws / "__pycache__").exists()
