"""The user keeps working in the project during a run."""
from __future__ import annotations

from pathlib import Path
import shutil

import pytest

from router import workspace as workspace_mod
from router.workspace import LAZY_HASH_THRESHOLD, Workspace


@pytest.mark.parametrize("later", ["saved while the project is copied\n", "and saved once more\n"])
@pytest.mark.parametrize("files", [3, LAZY_HASH_THRESHOLD + 1])
def test_a_file_saved_while_the_project_is_copied_stays_and_does_not_stop_the_change(tmp_path: Path, monkeypatch, files, later) -> None:
    project = tmp_path / "project"
    project.mkdir()
    for number in range(files):
        (project / f"m{number}.py").write_text("x = 1\n")
    notes = project / "notes.txt"
    notes.write_text("old\n")
    copy = shutil.copy2

    def copy_then_save(source, target):
        copy(source, target)
        if Path(source) == notes:
            notes.write_text("saved while the project is copied\n")

    monkeypatch.setattr(workspace_mod.shutil, "copy2", copy_then_save)
    workspace = Workspace(project, tmp_path / "run")
    monkeypatch.undo()
    assert workspace.changes() == []
    workspace.apply([{"type": "write", "path": "m0.py", "content": "x = 2\n"}])
    notes.write_text(later)
    assert workspace.publish() == ["m0.py"] and workspace.source_drift == ["notes.txt"]
    assert notes.read_text() == later and (project / "m0.py").read_text() == "x = 2\n"
