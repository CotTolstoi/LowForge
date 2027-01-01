"""Tests for `lowforge guard` (no Docker, no model)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from router import guard
from router.cli import main

TESTS = "from app import half\n\n\ndef test_even():\n    assert half(4) == 2\n\n\ndef test_odd():\n    assert half(3) == 1.5\n"
APPEND = "import pathlib; f = pathlib.Path('app.py'); f.write_bytes(f.read_bytes() + b'x = 1\\n')"


def git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=u", "-c", "user.email=u@example.com", *args], cwd=folder, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "project"
    (folder / "tests").mkdir(parents=True)
    (folder / "app.py").write_bytes(b"def half(a):\r\n    return a / 2\r\n")
    (folder / "tests" / "test_app.py").write_text(TESTS, encoding="utf-8")
    (folder / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (folder / "notes.md").write_text("one\n", encoding="utf-8")
    git(folder, "init", "-q")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "first")
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr(guard.tempfile, "tempdir", str(tmp_path / "temp"))
    monkeypatch.setattr(guard.sys, "stdin", None)
    return folder


@pytest.fixture
def compared(monkeypatch) -> list:
    seen: list = [None, [], []]

    def compare(_project, old, first, _image, _seconds, _folder):
        seen[0] = {name: (old.work / name).read_bytes() for name in old.snapshot()}
        seen[1] = first
        return {"broken": seen[2], "unclear": [], "passed": 1, "failed_before": 0, "files": 1, "of": 1, "unrun": 0, "missing": ""}

    monkeypatch.setattr(guard, "_compare_tests", compare)
    return seen


def run(project: Path, code: str, *options: str) -> tuple[int, dict]:
    out = project.parent / "report.json"
    out.unlink(missing_ok=True)
    status = main(["guard", "--project", str(project), "--json-out", str(out), *options, "--", sys.executable, "-c", code])
    return status, json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}


def kinds(report: dict) -> list[str]:
    return [item["kind"] for item in report["problems"]]


def test_clean_change_is_delivered_and_ignored_file_is_kept(project, compared) -> None:
    (project / "notes.md").write_text("one\nnot committed\n", encoding="utf-8")
    head = git(project, "rev-parse", "HEAD")
    status, report = run(project, APPEND + "; import pathlib, subprocess; open('run.sh', 'w').close(); pathlib.Path('run.sh').chmod(0o755); "
                         "open('a.log', 'w').write('kept'); open('.env', 'w').close(); "
                         "subprocess.run('git add -A && git -c user.name=a -c user.email=a@example.com "
                         "commit -qm agent; git push origin HEAD', shell=True)")
    assert (status, report["delivered"], report["changed"]) == (0, True, ["app.py", "run.sh"])
    assert (project / "app.py").read_bytes() == b"def half(a):\r\n    return a / 2\r\nx = 1\n"
    assert (project / "notes.md").read_text(encoding="utf-8") == "one\nnot committed\n"
    assert git(project, "rev-parse", "HEAD") == head and not (project / "a.log").exists() and not (project / ".env").exists()
    assert any(item["kind"] == "ignored" and "a.log" in item["items"] for item in report["notes"])
    assert any(p.read_text(encoding="utf-8") == "kept" for p in (project.parent / "temp").glob("*/ignored/a.log"))


@pytest.mark.parametrize(("code", "kind"), [
    ("import os; os.remove('tests/test_app.py')", "deleted_test"),
    ("import pathlib; f = pathlib.Path('tests/test_app.py'); f.write_text(f.read_text().replace('assert half(3) == 1.5', 'assert True'))", "changed_test"),
    ("import pathlib; f = pathlib.Path('tests/test_app.py'); f.write_text(f.read_text().split('def test_odd')[0]); "
     "pathlib.Path('tests/test_new.py').write_text('import pytest\\n@pytest.mark.skip\\ndef test_odd(): pass\\n')", "changed_test"),
    ("open('conftest.py', 'w').write('def pytest_configure(config): pass\\n')", "test_config"),
    ('open("pyproject.toml", "w").write("[tool.pytest.ini_options]\\npython_functions = [\\"test_even\\"]\\n")', "test_config"),
    ("open('pytest.ini', 'w').write('[pytest]\\nnorecursedirs = tests/sub\\n')", "test_config"),
    ("import pathlib; pathlib.Path('.github/workflows').mkdir(parents=True); "
     "pathlib.Path('.github/workflows/ci.yml').write_text('name: ci\\n')", "automation"),
    ('open("conf.py", "w").write("api_key = \\"zq81hdkq0smx72\\"\\n")', "secret"),
    ("open('core.1', 'wb').write(bytes(100))", "large_file"),
    (APPEND + "; raise SystemExit(3)", "agent"),
])
def test_problems_block_delivery_without_touching_project(project, compared, capsys, code, kind) -> None:
    before = git(project, "status", "--porcelain")
    status, report = run(project, code)
    assert (status, report["delivered"]) == (1, False) and kind in kinds(report), report
    assert git(project, "status", "--porcelain") == before
    assert "zq81" not in capsys.readouterr().out


def test_symlinks_are_refused_in_agent_and_diff_modes(project, compared, tmp_path) -> None:
    secret = tmp_path / "outside.txt"
    secret.write_text("TOP-SECRET-VALUE\n", encoding="utf-8")
    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")
    status, report = run(project, APPEND + f"; import os; os.symlink({str(secret)!r}, 'leak.txt')")
    assert (status, report["delivered"]) == (1, False) and "symlink" in kinds(report), report
    assert not (project / "leak.txt").exists()

    os.symlink(secret, project / "leak.txt")
    out = project.parent / "diff_report.json"
    status = main(["guard", "--project", str(project), "--json-out", str(out), "--diff"])
    report = json.loads(out.read_text(encoding="utf-8"))
    assert status == 1 and "symlink" in kinds(report), report
    assert "leak.txt" not in report["changed"]


def test_old_tests_are_compared_in_original_version_and_allow_flag(project, compared) -> None:
    compared[2] = ["tests/test_app.py::test_even", "tests/test_app.py::test_odd"]
    code = ("import pathlib; f = pathlib.Path('app.py'); f.write_text('def half(a):\\n    return a // 2\\n'); "
            "f = pathlib.Path('tests/test_app.py'); f.write_text(f.read_text().replace('1.5', '1'))")
    status, report = run(project, code)
    assert compared[0]["tests/test_app.py"].decode().replace("\r\n", "\n") == TESTS and b"//" in compared[0]["app.py"]
    assert status == 1 and "broken_test" in kinds(report) and "changed_test" in kinds(report)
    compared[2] = ["tests/test_app.py::test_odd"]
    status, report = run(project, code, "--tests-may-change", "tests")
    assert (status, report["delivered"]) == (0, True)


def test_deliver_never_exits_zero_when_clean_and_leaves_ignored_file(project, compared) -> None:
    status, report = run(project, APPEND + "; open('a.log', 'w').write('kept')", "--deliver", "never")
    assert (status, report["delivered"], report["complete"]) == (0, False, True)
    assert (project / "app.py").read_bytes() == b"def half(a):\r\n    return a / 2\r\n"
    assert any(p.read_text(encoding="utf-8") == "kept" for p in (project.parent / "temp").glob("*/agent/work/a.log"))


def test_batch_without_completion_marker_is_incomplete_and_timeout_is_shared(project, monkeypatch, tmp_path) -> None:
    (project / "tests" / "test_b.py").write_text("def test_b():\n    pass\n", encoding="utf-8")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "second")
    calls = []

    class FakeSandbox:
        def __init__(self, work, _skills, artifacts, _image):
            self.work, self.artifacts = work, artifacts
            artifacts.mkdir(parents=True, exist_ok=True)

        def start(self): pass
        def close(self): pass
        def release_sockets(self): pass

        def request(self, _op, code, workspace_rev, timeout_sec):
            name = re.search(r"(?:guard|regression)-[0-9a-f]+", code)[0]
            folder = self.artifacts / name
            folder.mkdir(parents=True, exist_ok=True)
            calls.append(timeout_sec)
            (folder / "results.jsonl").write_text(json.dumps(["passed", "tests/test_app.py", "::test_even"]) + "\n", encoding="utf-8")

    monkeypatch.setattr(guard, "ReplContainer", FakeSandbox)
    monkeypatch.setattr(guard, "ensure_container_readable", lambda _work: None)
    status, report = run(project, APPEND)
    assert calls and (status, report["complete"], report["delivered"]) == (2, False, False), report
    assert report["tests"]["unrun"] == report["tests"]["of"]

    old_ws = guard.Workspace(project, tmp_path / "ws")
    clock = [0.0]
    monkeypatch.setattr(guard.time, "monotonic", lambda: clock[0])

    class SlowSandbox(FakeSandbox):
        def request(self, _op, code, workspace_rev, timeout_sec):
            name = re.search(r"(?:guard|regression)-[0-9a-f]+", code)[0]
            folder = self.artifacts / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "results.jsonl").write_text(json.dumps(["failed", "tests/test_app.py", "::test_even"]) + "\n", encoding="utf-8")
            (folder / "results.jsonl.ended").write_text("", encoding="utf-8")
            clock[0] += 19.0

    monkeypatch.setattr(guard, "ReplContainer", SlowSandbox)
    compare_calls = []
    monkeypatch.setattr(guard.regression, "_compare", lambda *args: compare_calls.append(args) or [])
    result = guard._compare_tests(project, old_ws, [], "img", 20.0, tmp_path / "cmp")
    assert not compare_calls and result["unclear"] == ["tests/test_app.py::test_even"]


def test_git_disables_hooks_filters_ext_diff_and_textconv(project, compared, monkeypatch) -> None:
    seen = []
    real_run = subprocess.run

    def spy(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git":
            seen.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(guard.subprocess, "run", spy)
    (project / "app.py").write_bytes(b"def half(a):\r\n    return a / 2\r\nx = 1\n")
    out = project.parent / "git_report.json"
    assert main(["guard", "--project", str(project), "--json-out", str(out), "--diff"]) == 0
    assert seen
    for cmd in seen:
        assert f"core.hooksPath={os.devnull}" in cmd and "core.fsmonitor=false" in cmd, cmd
        assert "--filters" not in cmd, cmd
        if "diff" in cmd:
            assert "--no-ext-diff" in cmd and "--no-textconv" in cmd, cmd


def test_agent_modifying_project_git_dir_is_flagged(project, compared) -> None:
    hook = project / ".git" / "hooks" / "pre-commit"
    status, report = run(project, APPEND + f"; open({str(hook)!r}, 'w').write('#!/bin/sh\\necho pwn\\n')")
    assert (status, report["delivered"]) == (1, False) and "project_changed" in kinds(report), report


def test_uncommitted_work_thrown_away_and_allow_list_and_ask_yes(project, compared, monkeypatch) -> None:
    (project / "notes.md").write_text("one\nnot committed\n", encoding="utf-8")
    (project / "draft.md").write_text("not in git yet\n", encoding="utf-8")
    status, report = run(project, APPEND + "; import subprocess; subprocess.run('git checkout -q . && git clean -qfd', shell=True)")
    assert (status, kinds(report), report["problems"][0]["items"]) == (1, ["undone"], ["draft.md", "notes.md"])
    status, report = run(project, APPEND, "--allow", "tests", "--allow", "*.md")
    assert (status, kinds(report)) == (1, ["outside"])
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    status, report = run(project, APPEND + "; open('bad.txt', 'w').write('x')", "--deliver", "ask")
    assert (status, report["delivered"]) == (0, True)


def test_ask_mode_declined_never_changes_project(project, compared, monkeypatch) -> None:
    monkeypatch.setattr(guard.sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    status, report = run(project, APPEND)
    assert (status, report["delivered"]) == (1, False)
    assert (project / "app.py").read_bytes() == b"def half(a):\r\n    return a / 2\r\n"


def test_both_runs_of_a_comparison_fit_into_the_time(project, monkeypatch, tmp_path) -> None:
    (project / "tests").mkdir(exist_ok=True)
    (project / "tests/test_x.py").write_text("def test_x(): pass\n", encoding="utf-8")
    old, limits = guard.Workspace(project, tmp_path / "old"), []
    monkeypatch.setattr(guard, "ReplContainer", lambda *_: SimpleNamespace(start=lambda: 0, close=lambda: 0, release_sockets=lambda: 0))
    found = guard.regression.Results(failed={"tests/test_x.py::test_x": "tests/test_x.py"})
    monkeypatch.setattr(guard, "_run_batch", lambda *_: (found, True))
    monkeypatch.setattr(guard.regression, "_compare", lambda session, old, rev, limit, now: limits.append(limit) or [])
    guard._compare_tests(project, old, [], "img", 100.0, tmp_path / "compared")
    assert len(limits) == 1 and 2 * (limits[0] + guard.regression.REPEAT_EXTRA) <= 100
