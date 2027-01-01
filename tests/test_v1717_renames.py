"""A change that puts a new file in the place of a deleted one."""
from __future__ import annotations

from pathlib import Path

import pytest

from router import workspace as workspace_mod
from router.workspace import Workspace


def write(path: str, content: str = "new\n") -> dict:
    return {"type": "write", "path": path, "content": content}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "deploy").write_text("old\n")
    (root / "Readme.md").write_text("old\n")
    return root


def test_a_folder_can_replace_a_file(project: Path, tmp_path: Path) -> None:
    workspace = Workspace(project, tmp_path / "run")
    workspace.apply([{"type": "delete", "path": "deploy"}])
    workspace.apply([write("deploy/start.py")])
    assert workspace.publish() == ["deploy", "deploy/start.py"]
    assert (project / "deploy/start.py").read_text() == "new\n"


@pytest.fixture
def case_insensitive(project: Path, monkeypatch) -> None:
    """Let the project folder behave like one on a Windows drive, whatever the file system of the tests is."""
    real = workspace_mod.safe

    def safe(root, name, copy=False):
        path = real(root, name, copy=copy)
        if Path(root) == project and path.parent.is_dir():
            return next((other for other in path.parent.iterdir() if other.name.casefold() == path.name.casefold()), path)
        return path

    monkeypatch.setattr(workspace_mod, "safe", safe)


@pytest.mark.parametrize("new", ["README.md", "readme.md"])  # sorted before and after the old name
def test_a_new_letter_case_of_a_name_is_delivered(project: Path, tmp_path: Path, case_insensitive, new) -> None:
    workspace = Workspace(project, tmp_path / "run")
    workspace.apply([{"type": "delete", "path": "Readme.md"}, write(new)])
    assert workspace.publish() == sorted([new, "Readme.md"])
    assert [(path.name, path.read_text()) for path in project.iterdir() if path.is_file() and path.name != "deploy"] == [(new, "new\n")]


def test_a_failed_delivery_restores_the_renamed_file(project: Path, tmp_path: Path, case_insensitive, monkeypatch) -> None:
    workspace = Workspace(project, tmp_path / "run")
    workspace.apply([{"type": "delete", "path": "Readme.md"}, write("README.md"), write("z.py")])
    atomic = workspace_mod.atomic

    def failing(path, data):
        if Path(path) == project / "z.py":
            raise OSError("disk full")
        atomic(path, data)

    monkeypatch.setattr(workspace_mod, "atomic", failing)
    with pytest.raises(OSError, match="disk full"):
        workspace.publish()
    assert sorted((path.name, path.read_text()) for path in project.iterdir()) == [("Readme.md", "old\n"), ("deploy", "old\n")]


def test_a_second_file_that_differs_only_in_letter_case_is_still_a_conflict(project: Path, tmp_path: Path, case_insensitive) -> None:
    workspace = Workspace(project, tmp_path / "run")
    workspace.apply([write("README.md")])
    with pytest.raises(ValueError, match="README.md"):
        workspace.publish()
    assert (project / "Readme.md").read_text() == "old\n"


def test_a_failed_folder_replacement_restores_the_original_file(project: Path, tmp_path: Path, monkeypatch) -> None:
    workspace = Workspace(project, tmp_path / "run")
    workspace.apply([{"type": "delete", "path": "deploy"}, write("deploy/start.py"), write("z.py")])
    atomic = workspace_mod.atomic

    def failing(path, data):
        if Path(path) == project / "z.py":
            raise OSError("disk full")
        atomic(path, data)

    monkeypatch.setattr(workspace_mod, "atomic", failing)
    with pytest.raises(OSError, match="disk full"):
        workspace.publish()
    assert (project / "deploy").is_file() and (project / "deploy").read_text() == "old\n"


def test_a_file_can_replace_a_folder_and_rolls_back(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    (project / "pkg/sub").mkdir(parents=True)
    (project / "pkg/sub/a.py").write_text("old\n")
    workspace = Workspace(project, tmp_path / "run")
    workspace.apply([{"type": "delete", "path": "pkg/sub/a.py"}, write("pkg"), write("z.py")])
    atomic = workspace_mod.atomic

    def failing(path, data):
        if Path(path) == project / "z.py":
            raise OSError("disk full")
        atomic(path, data)

    monkeypatch.setattr(workspace_mod, "atomic", failing)
    with pytest.raises(OSError, match="disk full"):
        workspace.publish()
    assert (project / "pkg/sub/a.py").read_text() == "old\n"
    monkeypatch.setattr(workspace_mod, "atomic", atomic)
    assert workspace.publish() == ["pkg", "pkg/sub/a.py", "z.py"]
    assert (project / "pkg").is_file() and (project / "pkg").read_text() == "new\n"
