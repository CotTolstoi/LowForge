"""Results that said more than was true, and files that were left out or delivered without a word."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import venv

import pytest

from router import engine as engine_mod
from router.providers import Router
from router.repl.edit_apply import apply_batch, render_envelope
from router.store import Store
from router.cli import result_notes
from router.workspace import Workspace
from test_v174_run_lifecycle import GOOD, drive, edit, py, submit  # noqa: F401
from test_v1715_second_pass import BLOCKED, FIRST, READ, TWICE
from test_v1717_unfinished_work import CHECKED, DONE, PARTIAL
from test_v1718_guard import compared, kinds, project, run  # noqa: F401
from test_v179_regression_check import BREAK, FILES, checks


# --- unfinished work -------------------------------------------------------------------------------------------------

def test_a_second_pass_that_admits_a_gap_has_to_close_it(drive) -> None:  # noqa: F811
    result = drive([*FIRST, READ, PARTIAL, TWICE, py("print(lf.test.run())"), GOOD, DONE], second_pass=True)
    assert "implement the missing part now" in result.requests[5]
    assert result.run["verification_status"] == "verified" and "return 1 + 1" in result.app


@pytest.mark.parametrize("rest", [[PARTIAL], [DONE], [BLOCKED, BLOCKED]])
def test_a_gap_that_the_second_pass_leaves_open_counts_for_the_first_result(drive, rest) -> None:  # noqa: F811
    result = drive([*FIRST, READ, PARTIAL, *rest], second_pass=True)
    assert result.run["status"] == "done" and "return 2" in result.app
    assert result.run["verification_status"] == "unverified"
    assert "the request remains incomplete" in json.dumps(result.run["verification_evidence"]).lower()


def test_an_admitted_gap_is_not_forgotten_when_the_run_is_resumed(drive, tmp_path) -> None:  # noqa: F811
    first = drive([*CHECKED, PARTIAL, BLOCKED, BLOCKED], FILES)
    assert first.run["status"] != "done"
    assert first.run["unfinished_work"][1].lower().startswith("the request remains incomplete")
    script, store = iter([*CHECKED, DONE, DONE]), Store(tmp_path / "data")

    def transport(base, route, key, body, timeout):
        name, arguments = next(script)
        return {"choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}}]}

    engine = engine_mod.Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        engine.start(first.run["project"], resume_id=first.run["id"])
        engine.thread.join(60)
        resumed = store.get("run", first.run["id"])
        assert resumed["status"] == "done", resumed.get("error")
        assert resumed["verification_status"] == "unverified"
    finally:
        engine.close()
        store.close()


# --- an excluded test whose name is a part of another one ---------------------------------------------------------------

def test_an_excluded_broken_test_is_found_although_a_longer_name_passed(drive) -> None:  # noqa: F811
    files = {**FILES, "tests/test_b.py": "def test_foo_bar_ok():\n    pass\n",
             "tests/test_z.py": "def test_foo_bar():\n    assert open('app.py').read().count('helper = 1')\n"}
    left_out = py("print(lf.test.run(targets=['tests/test_a.py', 'tests/test_z.py'], k='not foo_bar'))")
    from router.repl import regression
    related, real = regression._related_tests, regression._run

    def short(container, revision, names, limit, results, copied=False):  # the time was up before tests/test_z.py
        if names is None or "tests/test_z.py" in names and not results.only and limit > 15:
            names = ["tests/test_a.py", "tests/test_b.py"]
        return real(container, revision, names, limit, results, copied)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(regression, "_related_tests", lambda ws: related(ws) or ["tests/test_a.py"])
        patch.setattr(regression, "_run", short)
        result = drive([BREAK, left_out, GOOD, DONE, DONE], files)
    assert checks(result)[0] == ["tests/test_z.py::test_foo_bar"]
    assert result.run["verification_status"] == "unverified"


# --- Python environments ------------------------------------------------------------------------------------------------

def made(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (tmp_path / "root" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "root" / name).write_text(text, encoding="utf-8")
    return tmp_path / "root"


def test_an_edit_inside_the_environment_of_the_user_is_refused(tmp_path) -> None:
    root = made(tmp_path, {"app.py": "x = 1\n"})
    venv.create(root / "env", with_pip=False)
    workspace = Workspace(root, tmp_path / "run")
    lib = "Lib" if sys.platform == "win32" else f"lib/python3.{sys.version_info[1]}"
    name = f"env/{lib}/site-packages/sitecustomize.py"
    with pytest.raises(ValueError, match="Python environment env/"):
        workspace.apply([{"type": "write", "path": name, "content": "x = 1\n"}])
    batch = apply_batch(workspace, [{"type": "write", "path": name, "content": "x = 1\n"}])
    assert batch.failed == [name] and "Python environment" in render_envelope(batch)
    assert workspace.changes() == [] and not (workspace.work / name).exists()


def test_an_environment_made_by_a_check_is_not_delivered(tmp_path) -> None:
    workspace = Workspace(made(tmp_path, {"app.py": "x = 1\n"}), tmp_path / "run")
    venv.create(workspace.work / "env", with_pip=False, symlinks=sys.platform != "win32")
    workspace.apply([{"type": "write", "path": "app.py", "content": "x = 2\n"}])
    assert workspace.publish() == ["app.py"] and not (tmp_path / "root/env").exists()


def test_a_fixture_that_looks_like_an_environment_is_part_of_the_project(tmp_path) -> None:
    files = {"app.py": "x = 1\n", "tests/fake_venv/pyvenv.cfg": "home = /usr\n", "tests/fake_venv/lib/x.py": "x = 1\n"}
    workspace = Workspace(made(tmp_path, files), tmp_path / "run")
    assert sorted(workspace.before) == sorted(files)
    workspace.apply([{"type": "write", "path": "tests/fake_venv/lib/x.py", "content": "x = 2\n"}])
    assert workspace.publish() == ["tests/fake_venv/lib/x.py"]


# --- delivery -------------------------------------------------------------------------------------------------------------

def test_a_check_that_spoils_the_working_copy_does_not_fail_a_finished_delivery(tmp_path) -> None:
    workspace = Workspace(made(tmp_path, {"app.py": "x = 1\n", "build/tool.py": "y = 1\n"}), tmp_path / "run")
    workspace.apply([{"type": "write", "path": "build/new.py", "content": "y = 2\n"}])
    (workspace.work / "build/new.py").unlink()
    (workspace.work / "build/new.py").mkdir()
    assert workspace.publish() == ["build/new.py"]
    assert (tmp_path / "root/build/new.py").read_text() == "y = 2\n"


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX permissions")
def test_a_folder_that_cannot_be_read_is_named(tmp_path, monkeypatch) -> None:
    root, real = made(tmp_path, {"app.py": "x = 1\n", "private/notes.txt": "n\n"}), os.scandir

    def scandir(path):
        if str(path) == str(root / "private"):
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr("router.workspace.os.scandir", scandir)
    workspace = Workspace(root, tmp_path / "run")
    assert workspace.unreadable_skipped == ["private/"]
    assert "Unreadable project file skipped: private/" in workspace.publication_warnings()


def test_guard_refuses_a_hard_link_to_another_file(project, compared) -> None:  # noqa: F811
    outside = project.parent / "outside.txt"
    outside.write_text("another project\n", encoding="utf-8")
    status, report = run(project, f"import os; os.unlink('notes.md'); os.link({str(outside)!r}, 'notes.md')", "--deliver", "clean")
    assert status == 1 and "hard_link" in kinds(report) and report["delivered"] is False
    assert (project / "notes.md").read_text(encoding="utf-8") != "another project\n"


# --- messages ---------------------------------------------------------------------------------------------------------------

def test_every_line_edit_that_did_nothing_is_named(tmp_path) -> None:
    workspace = Workspace(made(tmp_path, {"a.py": "x = 1\ny = 2\nz = 3\n"}), tmp_path / "run")
    same = [{"type": "edit_lines", "path": "a.py", "edits": [{"start_line": n, "end_line": n, "new_lines": text}]} for n, text in ((2, "y = 2"), (3, "z = 3"))]
    batch = apply_batch(workspace, [{"type": "edit", "path": "a.py", "old": "x = 1", "new": "x = 10"}, *same])
    assert json.loads(render_envelope(batch))["files"][0]["note"].startswith("Change 2, 3 of 3 to this file did nothing")


def test_requested_test_changes_are_called_so_whatever_the_status(tmp_path) -> None:
    facts = {"tests_changed_by_request": {"tests/test_a.py": "Update it.", "tests/test_b.py": "Be reliable."},
             "tests_changed_without_direct_request": ["tests/test_b.py"], "broken_tests": ["tests/test_c.py::test_c"]}
    notes = result_notes({"changed": ["a.py"], "verification_status": "unverified", "verification_evidence": facts})
    assert [n for n in notes if "task asks for it" in n] == ["Existing tests were changed because the task asks for it: tests/test_a.py."]
    assert [n for n in notes if "did not directly" in n] == ["Existing tests were changed (the task did not directly ask for it): tests/test_b.py."]
