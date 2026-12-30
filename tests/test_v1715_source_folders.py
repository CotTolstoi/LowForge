"""Folders such as dist, venv or coverage are left out only when they hold generated files."""
import subprocess

import pytest

from router.repl.lite import _workspace_py_files
from router.repl.edit_apply import apply_batch
from router.repl.repo_index import RepoGraph
from router.repl.test_tools import _not_copied
from router import workspace
from router.workspace import MAX_DATA_FILE, Workspace, files, safe

PROJECT = {
    "app/__init__.py": "",
    "app/commands/venv/__init__.py": "from app.commands.venv.create import run\n",
    "app/commands/venv/create.py": "def run():\n    return 1\n",
    "app/commands/venv/data/template.txt": "x\n",
    "tests/coverage/test_phase.py": "def test_phase():\n    assert True\n",
    "tests/coverage/expected.raw": "1\n",
    "pkg/build/main.go": "package build\n",
}
OUTPUT = {
    "dist/index.js": "1",
    "dist/index.d.ts": "export {}",
    "build/lib/app/__init__.py": "",
    "coverage/index.html": "<p>",
    "target/classes/App.class": "x",
    "venv/pyvenv.cfg": "home = /usr/bin\n",
    "venv/helper.py": "x = 1\n",
    "venv/lib/python3/site-packages/dep.py": "x = 1\n",
}


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    for name, text in {**PROJECT, **OUTPUT}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8", newline="\n")
    return root


def edit(path, old, new):
    return {"type": "edit", "path": path, "old": old, "new": new}


def test_code_in_a_folder_named_like_output_belongs_to_the_project(project, tmp_path):
    ws = Workspace(project, tmp_path / "run")
    assert set(ws.before) == set(PROJECT) == set(files(project))
    ws.apply([edit("app/commands/venv/create.py", "return 1", "return 2"),
              {"type": "write", "path": "app/commands/venv/remove.py", "content": "def gone():\n    return 3\n"}])
    assert ws.changes() == ["app/commands/venv/create.py", "app/commands/venv/remove.py"]
    ws.publish()
    assert "return 2" in (project / "app/commands/venv/create.py").read_text(encoding="utf-8")
    assert (project / "app/commands/venv/remove.py").is_file()


@pytest.mark.parametrize("name", ["dist/index.js", "venv/helper.py", "build/new.py", "coverage/index.html"])
def test_generated_folders_stay_closed(project, tmp_path, name):
    ws = Workspace(project, tmp_path / "run")
    for root in (ws.work, ws.root):
        with pytest.raises(ValueError):
            safe(root, name)


def test_the_last_source_file_of_such_a_folder_can_be_deleted(project, tmp_path):
    ws = Workspace(project, tmp_path / "run")
    (ws.work / "tests/coverage/test_phase.py").unlink()
    assert ws.changes() == ["tests/coverage/test_phase.py"]  # and not the data file beside it
    ws.publish()
    assert not (project / "tests/coverage/test_phase.py").exists()
    assert (project / "tests/coverage/expected.raw").is_file()


def test_output_that_appears_during_a_run_is_not_part_of_the_change(project, tmp_path):
    ws = Workspace(project, tmp_path / "run")
    (ws.work / "build").mkdir()
    (ws.work / "build/generated.py").write_text("x = 1\n", encoding="utf-8")
    assert ws.changes() == []


def test_an_interrupted_run_of_an_older_version_can_go_on(project, tmp_path):
    import json
    ws = Workspace(project, tmp_path / "run")
    saved = {name: digest for name, digest in ws.before.items() if "/venv/" not in name}  # as v1.7.14 saved it
    (ws.folder / "snapshot.json").write_text(json.dumps(saved), encoding="utf-8")
    assert "app/commands/venv/create.py" not in Workspace.resume(project, tmp_path / "run").before


def test_the_sandbox_finds_the_same_code(project, tmp_path):
    ws = Workspace(project, tmp_path / "run")
    assert "app/commands/venv/create.py" in _workspace_py_files(ws.work)
    assert "venv/helper.py" not in _workspace_py_files(project)
    assert "create.py" in RepoGraph(ws.work).render_outline(target_tokens=2000)
    assert _not_copied(str(project), ["venv", "app", ".git"]) == {"venv", ".git"}
    assert _not_copied(str(project / "app/commands"), ["venv"]) == set()


def commit(root, *names):
    git = ["git", "-c", "core.autocrlf=false", "-C", str(root)]
    subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
    subprocess.run([*git, "add", "-f", *names], check=True, capture_output=True)


def test_output_kept_in_git_belongs_to_the_project(project, tmp_path):
    commit(project, "dist", "app")
    ws = Workspace(project, tmp_path / "run")
    assert {"dist/index.js", "dist/index.d.ts"} <= set(ws.before)
    assert not any(name.startswith(("venv/", "target/", "build/", "coverage/")) for name in ws.before)
    ws.apply([edit("dist/index.js", "1", "2")])
    ws.publish()
    assert (project / "dist/index.js").read_text(encoding="utf-8") == "2"


def test_a_generated_folder_with_one_file_in_git_stays_closed(project, tmp_path):
    (project / "dist/.gitkeep").write_text("", encoding="utf-8")
    commit(project, "dist/.gitkeep")
    assert set(Workspace(project, tmp_path / "run").before) == set(PROJECT)


def test_output_in_git_never_makes_a_project_too_large(project, tmp_path, monkeypatch):
    commit(project, "dist")
    monkeypatch.setattr(workspace, "MAX_FILES", len(PROJECT))
    assert set(Workspace(project, tmp_path / "run").before) == set(PROJECT)


def test_a_script_beside_a_large_build_never_makes_a_project_too_large(project, tmp_path, monkeypatch):
    (project / "build/release.py").write_text("x = 1\n", encoding="utf-8")
    assert "build/release.py" in Workspace(project, tmp_path / "all").before
    monkeypatch.setattr(workspace, "MAX_FILES", 1)  # app/__init__.py is the only file outside such folders
    small = {name for name in PROJECT if not {"venv", "coverage", "build"} & set(name.split("/"))}
    assert set(Workspace(project, tmp_path / "run").before) == small


def test_a_long_source_file_can_be_edited(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    text = "".join(f"def f{i}():\n    return {i}\n" for i in range(24000))
    assert len(text) > 600_000
    (root / "frame.py").write_text(text, encoding="utf-8", newline="\n")
    (root / "data.json").write_text('"' + "x" * MAX_DATA_FILE + '"', encoding="utf-8")
    ws = Workspace(root, tmp_path / "run")
    assert ws.oversized_skipped == ["data.json"]
    batch = apply_batch(ws, [edit("frame.py", "def f17():\n    return 17\n", "def f17():\n    return 18\n")])
    assert not batch.failed and ws.changes() == ["frame.py"]
    assert "f17" in RepoGraph(ws.work).render_outline(target_tokens=200_000)
