"""Folders such as dist, venv or coverage are left out only when they hold generated files."""
import subprocess

import pytest

from router.repl.lite import _workspace_py_files
from router.repl.edit_apply import apply_batch
from router.repl.repo_index import RepoGraph
from router.repl.test_tools import _not_copied
from router import workspace
from router.workspace import MAX_DATA_FILE, Workspace, files, safe
from test_v174_run_lifecycle import FINISH, PATCH, SUITE, drive, submit  # noqa: F401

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
    ws.apply([{"type": "delete", "path": "tests/coverage/test_phase.py"}])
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
    (ws.folder / "output_files.json").unlink()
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


def test_only_the_one_file_in_git_of_a_generated_folder_belongs_to_the_project(project, tmp_path):
    (project / "dist/.gitkeep").write_text("", encoding="utf-8")
    commit(project, "dist/.gitkeep")
    assert set(Workspace(project, tmp_path / "run").before) == {*PROJECT, "dist/.gitkeep"}


def test_output_in_git_never_makes_a_project_too_large(project, tmp_path, monkeypatch):
    commit(project, "dist")
    small = {name for name in PROJECT if not {"venv", "coverage", "build"} & set(name.split("/"))}
    for limit, expected in ((len(PROJECT), {*small, "dist/index.js", "dist/index.d.ts"}), (len(small), small)):
        monkeypatch.setattr(workspace, "MAX_FILES", limit)
        assert set(Workspace(project, tmp_path / f"run{limit}").before) == expected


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


def test_a_build_beside_a_script_stays_out(project, tmp_path):
    for name in ("build/release.py", "build/lib/app/core.py", "build/assets/logo.txt", "dist/run.py", "dist/app/_internal/x.py"):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("x = 1\n", encoding="utf-8")
    expected = {*PROJECT, "build/release.py", "build/assets/logo.txt", "dist/run.py", "dist/index.js", "dist/index.d.ts"}
    ws = Workspace(project, tmp_path / "run")
    assert set(ws.before) == expected
    (project / "build/lib/app/later.py").write_text("x = 1\n", encoding="utf-8")  # built again during the run
    assert not ws._source_drift()
    commit(project, "app", "build/release.py", "pkg", "tests")
    assert not {name for name in Workspace(project, tmp_path / "git").before if name.startswith("build/lib/")}


def test_only_the_files_in_git_count_when_git_ignores_the_rest(project, tmp_path):
    (project / ".gitignore").write_text("dist/*\n", encoding="utf-8")
    (project / "dist/tool.py").write_text("x = 1\n", encoding="utf-8")
    (project / "dist/new.py").write_text("x = 1\n", encoding="utf-8")
    commit(project, "dist/tool.py")
    before = Workspace(project, tmp_path / "run").before
    assert "dist/tool.py" in before and "dist/new.py" not in before and "dist/index.js" not in before
    assert "app/commands/venv/create.py" in before  # not in git yet, but not ignored either


def test_data_files_keep_their_limit_when_they_grow(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "data.json").write_text('"a"\n', encoding="utf-8")
    ws = Workspace(root, tmp_path / "run")
    long = {"type": "write", "path": "data.json", "content": '"' + "x" * MAX_DATA_FILE + '"\n'}
    assert apply_batch(ws, [long]).failed
    with pytest.raises(ValueError):
        ws.apply([long])


def test_a_long_file_with_many_equal_lines_is_compared_quickly():
    import time
    from router.repl.edit_apply import _compact_diff, _diff_line_ranges
    old = "TABLE = [\n" + "    (0, 0, 0, 0),\n" * 100_000 + "]\n"
    new = old[:900_010] + "    (1, 0, 0, 0),\n" + old[900_010:]
    began = time.monotonic()
    line = new[:new.index("(1, 0")].count("\n") + 1
    assert _diff_line_ranges(old, new) == [(line - 3, line + 3)]
    diff = _compact_diff("t.py", old, new)
    assert f"@@ -{line - 3},6 +{line - 3},7 @@" in diff and "+    (1, 0, 0, 0)," in diff
    assert time.monotonic() - began < 5


EDIT = submit(edit("app/commands/venv/create.py", "return 1", "return 2"), edit("app.py", "return 1", "return 2"))
VENV = {"app/commands/venv/create.py": PROJECT["app/commands/venv/create.py"], "dist/index.js": "1\n", "dist/gone.js": "1\n"}


def test_a_whole_run_edits_and_rolls_back_files_in_such_folders(drive):  # noqa: F811
    result = drive([EDIT, SUITE, FINISH], VENV)
    assert result.run["status"] == "done", result.run["error"]
    assert "Заборонений" not in "".join(result.requests)
    assert result.run["changed"] == ["app.py", "app/commands/venv/create.py"]
    assert "return 2" in (result.root / "app/commands/venv/create.py").read_text(encoding="utf-8")


def test_a_step_with_such_files_can_be_taken_back(project, tmp_path):
    commit(project, "dist", "app")
    ws = Workspace(project, tmp_path / "run")
    actions = [edit("dist/index.js", "1", "2"), edit("app/commands/venv/create.py", "return 1", "return 2"), {"type": "delete", "path": "dist/index.d.ts"}]
    ws.capture_step(actions, 1)
    ws.apply(actions)
    assert len(ws.changes()) == 3
    ws.rollback_last()
    assert ws.changes() == []


def test_a_project_with_a_large_build_and_a_script_in_it_starts(drive, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workspace, "MAX_FILES", 6)
    files = {"build/release.py": "x = 1\n", **{f"build/part{i}.py": "x = 1\n" for i in range(9)}}
    result = drive([PATCH, SUITE, FINISH], files)
    assert result.run["status"] == "done" and result.run["changed"] == ["app.py"]


def test_the_result_can_be_committed_after_a_restart(project, tmp_path):
    from router.gitops import create_user_commit
    commit(project, "app", "dist")
    git = ["git", "-C", str(project), "-c", "user.name=a", "-c", "user.email=a@a"]
    subprocess.run([*git, "commit", "-qm", "start"], check=True, capture_output=True)
    ws = Workspace(project, tmp_path / "run")
    ws.apply([edit("dist/index.js", "1", "2"), {"type": "write", "path": "app/commands/venv/new.py", "content": "x = 1\n"}])
    names = ws.publish()
    workspace._CODE_FOLDERS.clear()  # as in a new process
    for key, value in (("GIT_AUTHOR_NAME", "a"), ("GIT_AUTHOR_EMAIL", "a@a"), ("GIT_COMMITTER_NAME", "a"), ("GIT_COMMITTER_EMAIL", "a@a")):
        import os
        os.environ.setdefault(key, value)
    create_user_commit(ws.root, ws.work, ws.backup, names, "change")
    shown = subprocess.run([*git, "show", "--stat", "--format=%s"], check=True, capture_output=True, text=True).stdout
    assert "dist/index.js" in shown and "venv/new.py" in shown


def test_what_a_check_builds_beside_a_script_is_not_delivered(drive, tmp_path):  # noqa: F811
    files = {"build/release.py": "x = 1\n", ".gitignore": "build/lib\n", "make.py":
             "import pathlib, shutil\np = pathlib.Path('build/lib/pkg')\np.mkdir(parents=True, exist_ok=True)\nshutil.copy('app.py', p / 'app.py')\n"}
    new = {"type": "write", "path": "build/new.py", "content": "x = 1\n"}
    result = drive([submit(edit("app.py", "return 1", "return 2"), new), SUITE, FINISH], files, commands="{python} make.py")
    assert result.run["status"] == "done" and result.run["changed"] == ["app.py", "build/new.py"]
    assert not (result.root / "build/lib").exists()


def test_an_interrupted_run_goes_on_with_large_and_new_files_in_such_folders(project, tmp_path):
    (project / "dist/data.json").write_text('"' + "x" * 600_000 + '"', encoding="utf-8")
    commit(project, "app", "dist")
    ws = Workspace(project, tmp_path / "run")
    ws.apply([edit("dist/index.js", "1", "2"), {"type": "write", "path": "dist/new.js", "content": "x\n"}])
    workspace._CODE_FOLDERS.clear()  # as in a new process
    again = Workspace.resume(project, tmp_path / "run")
    assert again.changes() == ["dist/index.js", "dist/new.js"]
    assert again.publish() == ["dist/index.js", "dist/new.js"]


def test_git_is_asked_even_when_somebody_else_owns_the_project(project, tmp_path, monkeypatch):
    commit(project, "app", "dist", "pkg", "tests")
    (project / ".git/info/exclude").write_text("*.o\n", encoding="utf-8")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    real = subprocess.run
    seen = []

    def run(command, **options):
        seen.append(command)
        return real(command, **{**options, "env": {**(options.get("env") or {}), "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}})
    monkeypatch.setattr(workspace.subprocess, "run", run)
    assert "dist/index.js" in Workspace(project, tmp_path / "run").before
    assert any("ls-files" in command for command in seen)


def test_a_rebuild_by_a_check_is_left_out_as_a_whole(drive):  # noqa: F811
    files = {"dist/index.txt": "load('old.txt')\n", "dist/old.txt": "1\n", "dist/kept.txt": "1\n", "dist/tool.py": "x = 1\n", "make.py":
             "import pathlib\np = pathlib.Path('dist')\n(p / 'old.txt').unlink(missing_ok=True)\n(p / 'new.txt').write_text('2')\n"
             "(p / 'index.txt').write_text('new')\n"}
    result = drive([submit(edit("app.py", "return 1", "return 2"), edit("dist/kept.txt", "1", "3")), SUITE, FINISH], files,
                   commands="{python} make.py")
    assert result.run["status"] == "done" and result.run["changed"] == ["app.py", "dist/kept.txt"], result.run["error"]
    assert sorted(p.name for p in (result.root / "dist").iterdir()) == ["index.txt", "kept.txt", "old.txt", "tool.py"]
    assert (result.root / "dist/index.txt").read_text(encoding="utf-8") == "load('old.txt')\n"
    assert any("dist/index.txt" in warning for warning in result.run["publication_warnings"])


def test_what_an_edit_wrote_is_delivered_although_a_check_changes_or_removes_it(drive):  # noqa: F811
    files = {"dist/index.txt": "old\n", "dist/gone.txt": "1\n", "dist/part.txt": "1\n", "dist/tool.py": "x = 1\n", "make.py":
             "import pathlib\np = pathlib.Path('dist')\n(p / 'index.txt').write_text('built')\n(p / 'gone.txt').write_text('back')\n"
             "(p / 'part.txt').unlink(missing_ok=True)\n"}
    result = drive([submit(edit("app.py", "return 1", "return 2"), edit("dist/index.txt", "old", "new"), edit("dist/part.txt", "1", "2"),
                           {"type": "delete", "path": "dist/gone.txt"}), SUITE, FINISH, SUITE, FINISH], files, commands="{python} make.py")
    assert result.run["status"] == "done", result.run["error"]
    assert result.run["changed"] == ["app.py", "dist/gone.txt", "dist/index.txt", "dist/part.txt"]
    assert (result.root / "dist/index.txt").read_text(encoding="utf-8") == "new\n" and not (result.root / "dist/gone.txt").exists()
    assert (result.root / "dist/part.txt").read_text(encoding="utf-8") == "2\n"
    assert any("dist/index.txt" in warning for warning in result.run["publication_warnings"])


def test_edits_in_such_a_folder_can_delete_and_be_taken_back(project, tmp_path):
    commit(project, "app", "dist")
    (project / ".git/info/exclude").write_text("dist/ignored.js\n", encoding="utf-8")
    (project / "dist/ignored.js").write_text("x\n", encoding="utf-8")
    ws = Workspace(project, tmp_path / "run")
    with pytest.raises(ValueError, match="ignored"):
        ws.apply([{"type": "write", "path": "app/new.py", "content": "x = 1\n"}, {"type": "write", "path": "dist/ignored.js", "content": "y\n"}])
    assert ws.changes() == []
    for step, action in enumerate([{"type": "delete", "path": "dist/index.js"}, {"type": "write", "path": "dist/new.js", "content": "x\n"}], 1):
        ws.capture_step([action], step)
        ws.apply([action])
    assert ws.changes() == ["dist/index.js", "dist/new.js"]
    (ws.folder / "output_files.json").unlink()
    ws = Workspace.resume(project, tmp_path / "run")
    assert ws.changes() == ["dist/index.js", "dist/new.js"]
    ws.rollback_to_step(2)
    (ws.work / "dist/new.js").write_text("built by a check\n", encoding="utf-8")
    assert ws.changes() == ["dist/index.js"] and ws.publish() == ["dist/index.js"]
    assert not (project / "dist/index.js").exists() and not (project / "dist/new.js").exists()


def test_a_roll_back_and_a_commit_see_the_edit_and_not_the_build(project, tmp_path):
    commit(project, "app", "dist")
    (project / ".gitignore").write_text("other\n", encoding="utf-8")
    ws, results = Workspace(project, tmp_path / "run"), []
    for step, (old, new) in enumerate((("1", "2"), ("built", "3")), 1):
        ws.capture_step([edit("dist/index.js", old, new)], step)
        ws.apply([edit("dist/index.js", old, new)])
        results.append((ws.work / "dist/index.js").read_text(encoding="utf-8"))
        (ws.work / "dist/index.js").write_text("built\n", encoding="utf-8")  # by a check
    ws.rollback_to_step(2)
    assert ws.delivered("dist/index.js").read_text(encoding="utf-8") == results[0]
    (ws.work / "dist/index.js").write_text("built\n", encoding="utf-8")
    assert ws.publish() == ["dist/index.js"]
    assert (project / "dist/index.js").read_text(encoding="utf-8") == results[0] == (ws.work / "dist/index.js").read_text(encoding="utf-8")
