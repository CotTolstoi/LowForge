"""Ways to lose a file, leak a key or call a broken change verified that were found by attacking 1.7.17."""
from __future__ import annotations

import errno
import json

import pytest

from router import workspace as workspace_mod
from router.providers import ProviderError
from router.repl.regression import Results
from router.verification import change_requests_for_tests
from router.workspace import Workspace
from test_v174_run_lifecycle import FINISH, GOOD, drive  # noqa: F401
from test_v174_weak_evidence import OTHER, evidence
from test_v179_regression_check import BREAK, FILES, SELECTED, checks
from test_v1718_guard import APPEND, compared, git, kinds, project, run  # noqa: F401
from tests.test_v1718_malformed_calls import ERROR
from tests.test_v174_provider_recovery import ask, reply  # noqa: F401

KEY = "sk-proj-" + "a1B2" * 8


# --- old tests -------------------------------------------------------------------------------------------------------

def test_a_conftest_that_can_no_longer_be_loaded_is_a_broken_test(drive) -> None:  # noqa: F811
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], {
        **FILES, "tests/test_b.py": "def test_b():\n    pass\n", "old/conftest.py": "from app import helper\nassert helper == 1\n",
        "old/test_c.py": "def test_c():\n    pass\n"})
    assert checks(result) in ([["old"]], [["old/conftest.py"]])  # the name depends on the version of pytest
    assert result.run["verification_status"] == "unverified"


def test_a_test_that_now_ends_python_is_a_broken_test(drive) -> None:  # noqa: F811
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], {
        **FILES, "tests/test_b.py": "import os\nfrom app import helper\ndef test_b():\n    if not helper:\n        os._exit(1)\n"})
    assert checks(result) == [["tests/test_b.py::test_b"]]
    assert result.run["verification_status"] == "unverified"


def test_a_pass_in_a_later_run_does_not_undo_a_failure() -> None:
    lines = {kind: json.dumps([kind, "tests/test_a.py", "::x"]) for kind in ("started", "failed", "passed", "finished")}
    failed, passed = ("\n".join(lines[kind] for kind in ("started", end, "finished")) for end in ("failed", "passed"))
    later, repeated = Results(), Results()
    later.add(failed)
    later.add(passed)
    repeated.add(failed + "\n" + passed)  # the same run: repeated in a writable copy
    assert list(later.failed) == ["tests/test_a.py::x"] and not repeated.failed


@pytest.mark.parametrize("name, content, hidden", [
    ("pytest.ini", "[pytest]\npython_functions = test_a*\n", True),
    ("pytest.ini", "[pytest]\npython_functions = test_* check_*\npython_files = test_*.py *_test.py\n", False),
    ("pytest.ini", "[pytest]\naddopts = -o python_files=test_a.py\n", True),
    ("pytest.ini", "[pytest]\naddopts = -o log_cli=true\n", False),
    ("conftest.py", "def pytest_configure(config):\n    config.option.keyword = 'test_a'\n", True),
    ("conftest.py", "def pytest_configure(config):\n    config.addinivalue_line('markers', 'slow: slow')\n", False),
    ("conftest.py", "from pytest import fixture, skip as s\n", True),
])
def test_other_ways_to_leave_tests_out(tmp_path, name, content, hidden) -> None:
    facts = evidence(tmp_path, {"tests/test_a.py": OTHER}, {name: content})
    assert ("tests_may_be_hidden" in facts) is hidden


@pytest.mark.parametrize("text, directly", [
    ("Update app.py to match the behavior checked by tests/test_b.py.", False),
    ("Change value() so that it returns 2, see the test.", False),
    ("Update tests/test_b.py for the new value.", True),
    ("Онови тести для value().", True),
    ("Тести перевіряють value(), зміни app.py.", False),
])
def test_the_verb_has_to_govern_the_tests(text, directly) -> None:
    assert list(change_requests_for_tests(text).values()) == [directly]


# --- files of the user ----------------------------------------------------------------------------------------------

def folder_of(tmp_path, files) -> Workspace:
    for name, text in files.items():
        (tmp_path / "root" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "root" / name).write_text(text, encoding="utf-8")
    return Workspace(tmp_path / "root", tmp_path / "run")


def test_a_full_disk_does_not_cost_a_file_that_becomes_a_folder(tmp_path, monkeypatch) -> None:
    ws = folder_of(tmp_path, {"pkg": "mine\n", "a.py": "x = 1\n"})
    ws.apply([{"type": "delete", "path": "pkg"}, {"type": "write", "path": "pkg/new.py", "content": "x = 1\n"}])
    real = workspace_mod.atomic

    def full(path, data):
        if path == ws.root / "pkg/new.py":
            path.parent.mkdir(parents=True, exist_ok=True)
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(workspace_mod, "atomic", full)
    with pytest.raises(OSError, match="No space"):
        ws.publish()
    assert (ws.root / "pkg").read_text(encoding="utf-8") == "mine\n"
    assert json.loads((ws.folder / "publication.json").read_text(encoding="utf-8"))["state"] == "rolled_back"


@pytest.mark.parametrize("before, actions", [
    ({"pkg": "mine\n"}, [("delete", "pkg"), ("write", "pkg/new.py")]),
    ({"pkg/a.py": "mine\n", "pkg/b.py": "b\n"}, [("delete", "pkg/a.py"), ("delete", "pkg/b.py"), ("write", "pkg")]),
])
def test_a_step_that_swaps_a_file_and_a_folder_can_be_taken_back(tmp_path, before, actions) -> None:
    ws = folder_of(tmp_path, {**before, "app.py": "x = 1\n"})
    batch = [{"type": kind, "path": name, **({"content": "new\n"} if kind == "write" else {})} for kind, name in actions]
    ws.capture_step(batch, 1)
    ws.apply(batch)
    assert ws.changes()
    ws.rollback_to_step(1)
    assert ws.changes() == []
    assert {name: (ws.work / name).read_text(encoding="utf-8") for name in before} == before


def test_a_batch_that_cannot_be_finished_changes_nothing(tmp_path) -> None:
    ws = folder_of(tmp_path, {"pkg/a.py": "a\n", "pkg/b.py": "b\n"})
    with pytest.raises(ValueError, match="pkg"):
        ws.apply([{"type": "delete", "path": "pkg/a.py"}, {"type": "write", "path": "pkg", "content": "x\n"}])
    assert ws.changes() == []


# --- lowforge guard ---------------------------------------------------------------------------------------------------

def test_a_key_in_a_file_that_becomes_binary_is_not_delivered(project, compared) -> None:  # noqa: F811
    status, report = run(project, f"open('notes.md', 'wb').write(b'\\0API_KEY = \"{KEY}\"\\n')")
    assert (status, report["delivered"]) == (1, False) and "large_file" in kinds(report), report


@pytest.mark.parametrize("line, found", [
    (f'key = "{KEY}" <!-- note -->', True), (f'TOKEN = "{KEY}"  # see https://example.com', True),
    ('api_key = "<your key here>"', False), ('password = "changeme123"', False)])
def test_a_placeholder_next_to_a_real_key_does_not_hide_it(project, compared, line, found) -> None:  # noqa: F811
    status, report = run(project, f"open('notes.md', 'a').write({line!r})")
    assert (status, "secret" in kinds(report)) == (int(found), found), report


@pytest.mark.parametrize("name", ["hooks/pre-commit", "info/attributes"])
def test_a_link_or_a_filter_in_the_git_folder_is_noticed(project, compared, name) -> None:  # noqa: F811
    path = str(project / ".git" / name)
    code = f"import os; p = {path!r}; os.path.lexists(p) and os.unlink(p); os.makedirs(os.path.dirname(p), exist_ok=True); "
    code += "os.symlink('/tmp/evil.sh', p)" if name.startswith("hooks") else "open(p, 'w').write('* filter=evil')"
    status, report = run(project, APPEND + "; " + code)
    assert (status, report["delivered"]) == (1, False) and "project_changed" in kinds(report), report


def test_hooks_of_the_main_repository_are_watched_from_a_worktree(project, compared) -> None:  # noqa: F811
    tree = project.parent / "tree"
    git(project, "worktree", "add", "-q", str(tree))
    assert run(tree, APPEND)[0] == 0
    hook = project / ".git" / "hooks" / "pre-commit"
    status, report = run(tree, APPEND + f"; open({str(hook)!r}, 'w').write('#!/bin/sh')")
    assert (status, report["delivered"]) == (1, False) and "project_changed" in kinds(report), report


@pytest.mark.parametrize("name, needed", [("data.txt", True), ("guide.md", True), ("notes.md", False)])
def test_old_tests_run_when_they_may_read_the_changed_text(project, compared, name, needed) -> None:  # noqa: F811
    (project / "guide.md").write_text("one\n", encoding="utf-8")
    (project / "data.txt").write_text("one\n", encoding="utf-8")
    (project / "tests" / "test_guide.py").write_text("def test_g():\n    assert open('guide.md').read()\n", encoding="utf-8")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "more")
    _, report = run(project, f"open({name!r}, 'a').write('two')")
    assert bool(report["tests"]) is needed


# --- model services ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status, extra", [("200 OK", ""), ("400 Bad Request", "x" * 100_000)])
def test_a_broken_tool_call_is_worth_another_try_in_any_form(ask, status, extra) -> None:  # noqa: F811
    with pytest.raises(ProviderError) as error:
        ask(reply(status, {"error": {**ERROR, "failed_generation": ERROR["failed_generation"] + extra}}))
    assert error.value.kind == "json_format" and error.value.retryable
