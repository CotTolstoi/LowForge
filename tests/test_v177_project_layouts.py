"""Problems found by rehearsing DeepSWE tasks: templates with server URLs and projects that measure coverage by default."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.checks import sandbox_command
from router.repl import test_tools
from router.repl.container import ReplContainer
from router.verification import Verification
from router.workspace import Workspace


def static(tmp_path: Path, files: dict[str, str], change: dict[str, str | None]) -> tuple[bool, str]:
    root = tmp_path / "root"
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    workspace = Workspace(root, tmp_path / "run")
    try:
        for name, text in change.items():
            target = workspace.work / name
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        project = {"goal": "g", "commands": "", "check_timeout": 5, "command_sandbox": "none"}
        return Verification(workspace, project, SimpleNamespace(is_set=lambda: False), lambda *_: None).static(final=True)
    finally:
        getattr(workspace, "close", lambda: None)()


PAGE = '<script src="/static/lib.txt"></script><link rel="stylesheet" href="{url}"><p>{text}</p>'


@pytest.mark.parametrize("change", [
    {"note.txt": "new"},
    {"web/templates/page.html": PAGE.format(url="/assets/a.css", text="edited")},
])
def test_urls_that_never_matched_a_file_do_not_fail_the_run(tmp_path: Path, change: dict[str, str | None]) -> None:
    files = {"web/templates/page.html": PAGE.format(url="/assets/a.css", text="old"), "web/static/lib.txt": "x"}
    ok, report = static(tmp_path, files, change)
    assert ok, report


def test_a_new_url_is_found_under_the_served_folder(tmp_path: Path) -> None:
    files = {"web/static/lib.txt": "x", "web/static/b.css": "p{}"}
    ok, report = static(tmp_path, files, {"web/templates/new.html": PAGE.format(url="/static/b.css", text="new")})
    assert ok, report


def test_a_new_broken_link_and_a_deleted_file_are_still_reported(tmp_path: Path) -> None:
    ok, report = static(tmp_path / "a", {"index.html": "<p></p>"}, {"index.html": '<link rel="stylesheet" href="gone.css">'})
    assert not ok and "gone.css" in report
    ok, report = static(tmp_path / "c", {"index.html": '<script src="/app.js"></script>', "app.js": ""}, {"app.js": None})
    assert not ok and "/app.js" in report
    files = {"index.html": '<link rel="stylesheet" href="a.css">', "a.css": "p{}"}
    ok, report = static(tmp_path / "b", files, {"a.css": None})
    assert not ok and "a.css" in report


@pytest.mark.parametrize("installed", [True, False])
def test_coverage_is_switched_off_only_when_its_plugin_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    seen: list[list[str]] = []
    real = subprocess.Popen

    def popen(command: list[str], **options: object) -> object:
        seen.append(command)
        return real([sys.executable, "-c", "pass"], **options)  # type: ignore[call-overload]

    monkeypatch.setattr(test_tools.importlib.util, "find_spec", lambda name: object() if installed else None)
    monkeypatch.setattr(test_tools.subprocess, "Popen", popen)
    tools = object.__new__(next(v for v in vars(test_tools).values() if isinstance(v, type) and "_command" in vars(v)))
    tools.run_dir, tools.workspace = tmp_path, tmp_path
    tools._command(["-q", "--", "test_a.py"], 20)
    tools._command(["tests/runtests.py"], 20, pytest=False)
    assert seen[0][1:] == ["-m", "pytest", *(["--no-cov"] if installed else []), "-q", "--", "test_a.py"]
    assert seen[1][1:] == ["tests/runtests.py"]


@pytest.mark.skipif(os.name != "posix", reason="Unix sockets")
def test_container_keeps_coverage_data_out_of_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def docker(*args: str, **_options: object) -> SimpleNamespace:
        calls.append(args)
        return SimpleNamespace(returncode=1, stderr="stop here", stdout="")

    monkeypatch.setattr("router.repl.container._docker", docker)
    for name in ("work", "skills"):
        (tmp_path / name).mkdir()
    container = ReplContainer(tmp_path / "work", tmp_path / "skills", tmp_path / "session", "image")
    with pytest.raises(RuntimeError):
        container.start()
    assert "COVERAGE_FILE=/tmp/lf_run/tmp/.coverage" in calls[0]


@pytest.mark.skipif(os.name != "posix", reason="POSIX user ids")
def test_final_checks_keep_coverage_data_out_of_the_workspace(tmp_path: Path) -> None:
    command = sandbox_command(tmp_path, ['{python}', '-m', 'pytest'], 'image', strict=True)
    assert "COVERAGE_FILE=/tmp/lf_run/.coverage" in command
