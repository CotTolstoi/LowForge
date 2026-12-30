"""Problems found by rehearsing DeepSWE tasks: templates with server URLs and projects that measure coverage by default."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from router.checks import run_checks, sandbox_command
from router.repl import test_tools
from router.repl.blob_store import BlobStore
from router.repl.container import ReplContainer
from router.verification import Verification, changed_tests_evidence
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
    assert seen[0][1:] == ["-m", "pytest", "-p", "lf_progress_writer", *(["--no-cov"] if installed else []), "--color=no", "-rfE", "-q", "--", "test_a.py"]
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
    assert "USER=lowforge" in calls[0] and "LOGNAME=lowforge" in calls[0]
    assert "SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0" in calls[0]


@pytest.mark.skipif(os.name != "posix", reason="POSIX user ids")
def test_final_checks_keep_coverage_data_out_of_the_workspace(tmp_path: Path) -> None:
    command = sandbox_command(tmp_path, ['{python}', '-m', 'pytest'], 'image', strict=True)
    assert "COVERAGE_FILE=/tmp/lf_run/.coverage" in command
    assert "USER=lowforge" in command and "LOGNAME=lowforge" in command
    assert "SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0" in command


def guard(tmp_path: Path, files: dict[str, str], name: str) -> tuple[bool, dict]:
    """Try to edit `name`; tell whether both guards allowed it, and what the evidence says."""
    root = tmp_path / "root"
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    workspace = Workspace(root, tmp_path / "run")
    try:
        project = {"goal": "g", "commands": "", "check_timeout": 5, "command_sandbox": "none"}
        verification = Verification(workspace, project, SimpleNamespace(is_set=lambda: False), lambda *_: None)
        allowed = []
        for check in (lambda: verification.guard_tests(),
                      lambda: verification.guard_actions([{"type": "edit", "path": name}])):
            (workspace.work / name).write_text("x = 2\n", encoding="utf-8")
            try:
                check()
                allowed.append(True)
            except ValueError:
                allowed.append(False)
        assert len(set(allowed)) == 1
        return allowed[0], changed_tests_evidence(workspace, [name])
    finally:
        getattr(workspace, "close", lambda: None)()


LIBRARY = "class BaseTestClass:\n    def run(self):\n        return 1\n"


@pytest.mark.parametrize("importer", ["from pkg import base_test\n", "from pkg import (\n    other,\n    base_test,\n)\n"])
def test_a_library_module_named_like_a_test_can_be_edited(tmp_path: Path, importer: str) -> None:
    allowed, evidence = guard(tmp_path, {"pkg/base_test.py": LIBRARY, "pkg/runner.py": importer}, "pkg/base_test.py")
    assert allowed and "existing_tests_changed" not in evidence


@pytest.mark.parametrize("name, text, importer", [
    ("pkg/base_test.py", LIBRARY + "def test_a():\n    pass\n", "pkg/runner.py"),          # has a test
    ("pkg/base_test.py", "import unittest\n" + LIBRARY, "pkg/runner.py"),                  # uses a test framework
    ("pkg/base_test.py", "class TestA(Shared):\n    value = 1\n", "pkg/runner.py"),        # inherits its tests
    ("pkg/base_test.py", LIBRARY, "tests/runner.py"),                                      # only tests import it
    ("pkg/base_test.py", LIBRARY, "pkg/conftest.py"),
    ("tests/base_test.py", LIBRARY, "pkg/runner.py"),                                      # lies in a test folder
])
def test_real_tests_and_their_helpers_stay_protected(tmp_path: Path, name: str, text: str, importer: str) -> None:
    allowed, evidence = guard(tmp_path, {name: text, importer: "from pkg import base_test\n"}, name)
    assert not allowed and evidence["existing_tests_changed"] == [name]


@pytest.mark.parametrize("name, text", [
    ("setup.cfg", "[tool:pytest]\nmissing_plugin_setting = 1\naddopts =\n  --strict-config\n  --doctest-modules\n"
                  "  # reports\n  --lf-missing=pkg\n  --lf-other pkg\n  -m 'not slow'\n"),
    ("pytest.ini", "[pytest]\naddopts = --lf-missing=pkg --doctest-modules -m 'not slow'\n"),
    ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = ['--lf-missing=pkg', '--doctest-modules', '-m', 'not slow']\n"),
])
def test_default_options_of_a_missing_plugin_do_not_stop_every_test(tmp_path: Path, name: str, text: str) -> None:
    tools = object.__new__(next(v for v in vars(test_tools).values() if isinstance(v, type) and "_command" in vars(v)))
    tools.run_dir, tools.workspace = tmp_path / "run", tmp_path / "work"
    (tmp_path / "work" / "pkg").mkdir(parents=True)
    (tools.workspace / name).write_text(text, encoding="utf-8")
    (tools.workspace / "pkg" / "other.py").write_text("raise RuntimeError\n", encoding="utf-8")
    (tools.workspace / "test_a.py").write_text(
        '"""\n>>> 1 + 1\n2\n"""\nimport pytest\n\ndef test_a():\n    pass\n\n@pytest.mark.slow\ndef test_b():\n    assert 0\n',
        encoding="utf-8")
    status, output, _ = tools._command(["-q", "-p", "no:cacheprovider", "test_a.py"], 60)
    assert status == 0 and "2 passed, 1 deselected" in output, output  # doctest and marker options still apply
    status, output, _ = tools._command(["--lf-missing=pkg", "-q", "test_a.py"], 60)
    assert status == 4 and "unrecognized arguments" in output  # the caller's own mistake is still shown


@pytest.mark.parametrize("maxfail, told", [(2, True), (50, False)])
def test_a_run_cut_short_by_failures_says_that_the_rest_did_not_run(tmp_path: Path, maxfail: int, told: bool) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_a.py").write_text(
        "import pytest\n\n@pytest.mark.parametrize('n', range(3))\ndef test_a(n):\n    assert 0\n\ndef test_z():\n    pass\n",
        encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    tools = test_tools.TestTools(work, run_dir, BlobStore(run_dir / "blobs.sqlite"))
    digest = tools.run(maxfail=maxfail)
    assert (digest.failed, digest.passed) == ((2, 0) if told else (3, 1))
    assert ("the remaining tests did NOT run" in repr(digest)) is told


PACKAGE = {"pkg/__init__.py": "", "pkg/test/__init__.py": "", "pkg/test/client.py": "class Client:\n    pass\n"}


@pytest.mark.parametrize("importer", ["from pkg.test import client\n", "import pkg.test.client\n", "from pkg import other, test\n"])
def test_a_library_package_called_test_can_be_edited(tmp_path: Path, importer: str) -> None:
    allowed, evidence = guard(tmp_path, {**PACKAGE, "pkg/commands.py": importer}, "pkg/test/client.py")
    assert allowed and "existing_tests_changed" not in evidence


@pytest.mark.parametrize("files, name", [
    ({"pkg/commands.py": "from pkg import other\n"}, "pkg/test/client.py"),                             # nobody imports it
    ({"pkg/commands.py": "from other.test import client\n"}, "pkg/test/client.py"),                    # another package
    ({"tests/runner.py": "from pkg.test import client\n"}, "pkg/test/client.py"),                      # only tests import it
    ({"pkg/commands.py": "import pkg.test\n", "pkg/test/test_a.py": "x = 1\n"}, "pkg/test/test_a.py"),
    ({"pkg/commands.py": "import pkg.test\n", "pkg/test/conftest.py": "x = 1\n"}, "pkg/test/conftest.py"),
    ({"pkg/commands.py": "import pkg.test\n", "pkg/test/shared.py": "def test_a():\n    pass\n"}, "pkg/test/shared.py"),
    ({"commands.py": "from test import client\n", "test/__init__.py": "", "test/client.py": "x = 1\n"}, "test/client.py"),
])
def test_files_in_real_test_folders_stay_protected(tmp_path: Path, files: dict[str, str], name: str) -> None:
    allowed, evidence = guard(tmp_path, {**PACKAGE, **files}, name)
    assert not allowed and (name.endswith("conftest.py") or evidence["existing_tests_changed"] == [name])


@pytest.mark.parametrize("body, options, good, retried", [
    ("pass", [], True, True),
    ("assert 0", [], False, True),
    ("pass", ["--lf-missing"], False, False),  # the command's own mistake
])
def test_final_checks_run_without_the_options_of_a_missing_plugin(
        tmp_path: Path, body: str, options: list[str], good: bool, retried: bool) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --lf-missing -m 'not slow'\n", encoding="utf-8")
    (tmp_path / "test_a.py").write_text(
        f"import pytest\n\ndef test_a():\n    {body}\n\n@pytest.mark.slow\ndef test_b():\n    assert 0\n", encoding="utf-8")
    command = ["{python}", "-m", "pytest", "-q", "-p", "no:cacheprovider", *options]
    ok, report = run_checks(tmp_path, [command, ["{python}", "-c", "print('next command')"]], 60, Event(), lambda _: None)
    assert ok is good and ('"addopts=-m ' in report) is retried, report
    assert ("next command" in report.split("$ ")[-1]) is good
