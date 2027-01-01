"""Python environments inside a project, under any name."""
from __future__ import annotations

from pathlib import Path
import sys
import venv

import pytest

from router.repl.repo_index import RepoGraph
from router.workspace import Workspace


@pytest.mark.parametrize("name", ["env", ".venv312", "tools/py", ".tox/py312"])
def test_an_environment_is_not_part_of_the_project(tmp_path: Path, name) -> None:
    project = tmp_path / "project"
    (project / "shop").mkdir(parents=True)
    (project / "shop/cart.py").write_text("def total():\n    return 1\n")
    venv.create(project / name, with_pip=False)
    lib = "Lib" if sys.platform == "win32" else f"lib/python3.{sys.version_info[1]}"
    package = project / name / lib / "site-packages/foreign.py"
    package.write_text("def total():\n    return 2\n")
    workspace = Workspace(project, tmp_path / "run")
    assert list(workspace.before) == ["shop/cart.py"]
    assert "foreign" not in RepoGraph(workspace.work).render_outline()
    package.write_text("installed during the run\n")
    assert workspace.publish() == [] and workspace.source_drift == []


def test_a_conda_environment_is_not_part_of_the_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    for name in ("app.py", "env/conda-meta/history", "env/lib/python3.12/site-packages/foreign.py"):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("x = 1\n")
    assert list(Workspace(project, tmp_path / "run").before) == ["app.py"]


def test_a_package_that_is_only_named_env_stays(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "env/lib").mkdir(parents=True)
    (project / "env/lib/a.py").write_text("x = 1\n")
    (project / "fixtures").mkdir()
    (project / "fixtures/pyvenv.cfg").write_text("home = /usr\n")
    assert list(Workspace(project, tmp_path / "run").before) == ["env/lib/a.py", "fixtures/pyvenv.cfg"]


def test_a_virtualenv_without_pyvenv_cfg_is_not_part_of_the_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    for name in ("app.py", "env/bin/activate", "env/lib/python3.12/site-packages/foreign.py"):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("x = 1\n")
    assert list(Workspace(project, tmp_path / "run").before) == ["app.py"]


def test_a_regular_file_named_lib_does_not_hide_a_folder(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "fixtures").mkdir()
    (project / "fixtures/pyvenv.cfg").write_text("home = /usr\n")
    (project / "fixtures/lib").write_text("not a dir\n")
    assert sorted(Workspace(project, tmp_path / "run").before) == ["fixtures/lib", "fixtures/pyvenv.cfg"]


def test_agent_written_env_fixture_stays_in_changes(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n")
    workspace = Workspace(project, tmp_path / "run")
    workspace.apply([
        {"type": "write", "path": "tests/fake_venv/pyvenv.cfg", "content": "home = /usr\n"},
        {"type": "write", "path": "tests/fake_venv/lib/x.py", "content": "x = 1\n"},
    ])
    assert workspace.changes() == ["tests/fake_venv/lib/x.py", "tests/fake_venv/pyvenv.cfg"]
    assert workspace.publish() == ["tests/fake_venv/lib/x.py", "tests/fake_venv/pyvenv.cfg"]
