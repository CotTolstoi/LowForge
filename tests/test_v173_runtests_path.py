"""Regression from v1.7.3 Block A: tests/runtests.py could not import the package under test."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from router.repl.blob_store import BlobStore
from router.repl.test_tools import TestTools


@pytest.mark.parametrize("inherited", [None, "/opt/elsewhere"])
def test_runtests_script_can_import_the_workspace_package(tmp_path: Path, monkeypatch, inherited):
    if inherited is None:
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", inherited)
    ws = tmp_path / "ws"
    (ws / "tests/app").mkdir(parents=True)
    (ws / "rootpkg_v173").mkdir()
    (ws / "rootpkg_v173/__init__.py").write_text("VALUE = 7\n", encoding="utf-8")
    (ws / "tests/app/test_x.py").write_text("", encoding="utf-8")
    (ws / "tests/runtests.py").write_text(
        "import os, sys\nimport rootpkg_v173\nassert rootpkg_v173.VALUE == 7\n"
        "print('PP=' + os.environ['PYTHONPATH'])\n"
        "print('test_a (app.test_x.T) ... ok\\n\\n' + '-' * 70 + '\\nRan 1 test in 0.001s\\n\\nOK')\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    tools = TestTools(ws, run_dir, BlobStore(tmp_path / "blobs.db"))
    digest = tools.run(targets=["tests/app/test_x.py"])
    assert (digest.passed, digest.failed, digest.errors) == (1, 0, 0), digest.filtered_log
    expected = os.pathsep.join(filter(None, [str(ws.resolve()), inherited]))
    assert "PP=" + expected in tools.blobs.slice(digest.full_log_blob_id)
