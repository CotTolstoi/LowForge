"""Files that cannot be copied must not stop a run or lose its change."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import sys

import pytest

from router import workspace as workspace_mod
from router.workspace import LAZY_HASH_THRESHOLD, Workspace, files

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such files")


def make(project: Path, kind: str) -> None:
    if kind == "socket":
        with socket.socket(socket.AF_UNIX) as server:
            here = os.getcwd()
            os.chdir(project)  # the address of a socket has to be short
            try:
                server.bind("app.sock")
            finally:
                os.chdir(here)
    elif kind == "pipe":
        os.mkfifo(project / "pipe")
    elif kind == "name that is no UTF-8":
        with open(os.fsencode(project) + b"/caf\xe9.txt", "w"):
            pass
    else:
        (project / "ibdata1").write_text("rows")
        (project / "ibdata1").chmod(0o600)


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n")
    access = os.access  # the tests may run as root, who can read everything
    monkeypatch.setattr(workspace_mod.os, "access", lambda path, mode: not str(path).endswith("ibdata1") and access(path, mode))
    return root


@pytest.mark.parametrize("size", [1, LAZY_HASH_THRESHOLD + 1])
@pytest.mark.parametrize("during", [False, True])
@pytest.mark.parametrize("kind", ["socket", "pipe", "name that is no UTF-8", "file of another user"])
def test_a_file_that_cannot_be_copied_does_not_stop_the_run(project: Path, tmp_path: Path, kind, during, size) -> None:
    for number in range(size - 1):
        (project / f"m{number}.py").write_text("x = 1\n")
    if not during:
        make(project, kind)
    workspace = Workspace(project, tmp_path / "run")
    assert len(workspace.before) == size
    workspace.checkpoint()
    workspace.apply([{"type": "write", "path": "app.py", "content": "x = 2\n"}])
    if during:
        make(project, kind)
    assert workspace.publish() == ["app.py"] and not workspace.source_drift
    assert (project / "app.py").read_text() == "x = 2\n"


@pytest.mark.parametrize("size", [1, LAZY_HASH_THRESHOLD + 1])
def test_a_temporary_file_that_disappears_does_not_stop_the_run(project: Path, tmp_path: Path, monkeypatch, size) -> None:
    for number in range(size - 1):
        (project / f"m{number}.py").write_text("x = 1\n")
    journal = project / "db.sqlite3-journal"
    journal.write_text("x")
    copy, digest = shutil.copy2, workspace_mod._hash_file

    def gone(real):
        def call(path, *rest):
            if Path(path) == journal:
                journal.unlink(missing_ok=True)
            return real(path, *rest)
        return call

    monkeypatch.setattr(workspace_mod.shutil, "copy2", gone(copy))
    workspace = Workspace(project, tmp_path / "run")
    assert "db.sqlite3-journal" not in workspace.before and workspace.changes() == []
    journal.write_text("x")
    monkeypatch.setattr(workspace_mod, "_hash_file", gone(digest))
    assert "db.sqlite3-journal" not in files(project)


def test_world_readable_bit_does_not_bypass_access_check(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n")
    blocked = project / "blocked.txt"
    blocked.write_text("secret\n")
    blocked.chmod(0o644)
    access = os.access
    monkeypatch.setattr(workspace_mod.os, "access", lambda path, mode: Path(path) != blocked and access(path, mode))
    workspace = Workspace(project, tmp_path / "run")
    assert list(workspace.before) == ["app.py"]
    assert workspace.unreadable_skipped == ["blocked.txt"]
    assert any("blocked.txt" in note for note in workspace.publication_warnings())


def test_file_disappearing_during_lazy_drift_and_oversized_copy(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    for number in range(LAZY_HASH_THRESHOLD + 1):
        (project / f"m{number}.py").write_text("x = 1\n")
    vanish = project / "tmp.txt"
    vanish.write_text("old\n")
    workspace = Workspace(project, tmp_path / "run")
    vanish.write_text("changed\n")
    digest = workspace_mod._hash_file

    def vanish_then_hash(path, size):
        if Path(path) == vanish:
            vanish.unlink()
        return digest(path, size)

    monkeypatch.setattr(workspace_mod, "_hash_file", vanish_then_hash)
    assert "tmp.txt" in workspace._source_drift()

    big_project = tmp_path / "big"
    big_project.mkdir()
    (big_project / "app.py").write_text("x = 1\n")
    big = big_project / "data.json"
    big.write_bytes(b" " * (600 * 1024))
    copy = shutil.copy2

    def vanish_big(src, dst):
        if Path(src) == big:
            big.unlink()
        return copy(src, dst)

    monkeypatch.setattr(workspace_mod.shutil, "copy2", vanish_big)
    big_ws = Workspace(big_project, tmp_path / "run_big")
    assert list(big_ws.before) == ["app.py"]


def test_a_skipped_unreadable_file_is_still_named_after_a_restart(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n")
    (project / "blocked.txt").write_text("secret\n")
    access = os.access
    monkeypatch.setattr(workspace_mod.os, "access", lambda path, mode: Path(path).name != "blocked.txt" and access(path, mode))
    Workspace(project, tmp_path / "run")
    resumed = Workspace.resume(project, tmp_path / "run")
    assert any("blocked.txt" in note for note in resumed.publication_warnings())
