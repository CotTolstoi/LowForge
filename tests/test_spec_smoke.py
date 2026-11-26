from pathlib import Path

import pytest

from router.repl.blob_store import BlobStore
from router.repl.edit_apply import apply_batch
from router.repl.session import repl_revision
from router.repl.test_tools import TestTools
from router.workspace import SPEC_SMOKE_PATH, Workspace, safe, safe_spec_smoke


def test_safe_spec_smoke_allowlist_and_workspace_exclusion(tmp_path: Path) -> None:
    src = tmp_path / "repo"
    src.mkdir()
    (src / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    ws = Workspace(src, tmp_path / "run")

    # Normal safe() still rejects .lowforge/*
    with pytest.raises(ValueError):
        safe(ws.work, SPEC_SMOKE_PATH)

    # safe_spec_smoke permits only the exact file.
    target = safe_spec_smoke(ws.work)
    assert target == (ws.work / SPEC_SMOKE_PATH).resolve()

    rev_before = repl_revision(ws.work)
    res = apply_batch(
        ws,
        [
            {
                "type": "write",
                "path": SPEC_SMOKE_PATH,
                "content": "from calc import add\n\ndef test_r1_add():\n    assert add(2, 3) == 5\n",
            },
            {
                "type": "write",
                "path": ".lowforge/other.py",
                "content": "x = 1\n",
            },
        ],
        allow_spec_smoke=True,
    )
    assert res.committed == [SPEC_SMOKE_PATH]
    assert res.failed == [".lowforge/other.py"]
    assert (ws.work / SPEC_SMOKE_PATH).is_file()
    assert not (ws.work / ".lowforge" / "other.py").exists()

    # repl_revision changes when spec_smoke_test.py changes, while changes() and publish() exclude it.
    rev_after = repl_revision(ws.work)
    assert rev_after != rev_before
    assert ws.changes() == []
    assert ws.publish() == []
    assert not (ws.root / SPEC_SMOKE_PATH).exists()


def test_real_test_tools_runs_spec_smoke_with_scope_all(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    (work / "test_calc.py").write_text("from calc import mul\n\ndef test_pub():\n    assert mul(2, 3) == 6\n", encoding="utf-8")
    (work / ".lowforge").mkdir()
    (work / SPEC_SMOKE_PATH).write_text(
        "from calc import mul\n\ndef test_r1_zero():\n    assert mul(0, 5) == 0\n",
        encoding="utf-8",
    )

    run_dir = tmp_path / "run"
    blobs = BlobStore(run_dir / "blobs.db")
    tools = TestTools(work, run_dir, blobs)
    tools.revision = "rev1"
    digest = tools.run()

    assert digest.scope == "all"
    assert digest.passed == 2
    assert digest.failed == 0
    assert digest.errors == 0
    assert any(nid.endswith("test_r1_zero") for nid in digest.passed_nodeids)
    assert any(nid.endswith("test_pub") for nid in digest.passed_nodeids)
