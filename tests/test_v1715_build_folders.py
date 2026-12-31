"""Projects that are installed "editable": their build folder reaches the sandbox, and the checks see the changed code."""
from __future__ import annotations

import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from router import build_folders, checks
from router.repl import regression, test_tools
from router.repl.blob_store import BlobStore
from router.repl.container import ReplContainer
from router.verification import Verification
from router.workspace import Workspace, safe

BUILD = {
    "build/cp313/meson-python-native-file.ini": "[binaries]\n",
    "build/cp313/meson-info/intro-install_plan.json": "{}",
    "build/cp313/pkg/_fast.so": "compiled",
}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    for name, text in {"pkg/__init__.py": "x = 1\n", "meson.build": "project('pkg')\n", **BUILD}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
        os.utime(root / name, ns=(10**18 + 7, 10**18 + 7))
    return root


def contents(root: Path) -> dict[str, tuple[bytes, int]]:
    return {path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in root.rglob("*") if path.is_file()}


def test_only_finished_meson_python_builds_of_a_bearable_size_count(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("other/meson-info/intro-install_plan.json", "half/meson-python-native-file.ini", "build/lib/pkg/__init__.py",
                 "with,comma/meson-python-native-file.ini", "with,comma/meson-info/intro-install_plan.json"):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("", encoding="utf-8")
    assert build_folders.find(project) == ["build/cp313"]
    monkeypatch.setattr(build_folders, "MAX_BYTES", 10)
    assert build_folders.find(project) == []


@pytest.mark.skipif(os.name != "posix", reason="Unix sockets")
def test_every_sandbox_gets_a_writable_copy_of_its_own(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def docker(*args: str, **_options: object) -> SimpleNamespace:
        calls.append(args)
        return SimpleNamespace(returncode=1, stderr="stop here", stdout="")

    monkeypatch.setattr("router.repl.container._docker", docker)
    before = contents(project)
    workspace = Workspace(project, tmp_path / "run")
    assert not any(name.startswith("build") for name in workspace.before)
    (tmp_path / "skills").mkdir()
    container = ReplContainer(workspace.work, tmp_path / "skills", tmp_path / "session", "image")
    container.project_root = workspace.root
    with pytest.raises(RuntimeError):
        container.start()
    copy = tmp_path / "session" / "builds" / "0"
    assert f"type=bind,source={copy},target=/workspace/build/cp313" in calls[0]  # and not read-only
    assert "--pids-limit=256" in calls[0] and "HYPOTHESIS_STORAGE_DIRECTORY=/tmp/lf_run/tmp/.hypothesis" in calls[0]
    assert contents(copy) == {name.removeprefix("build/cp313/"): value for name, value in before.items() if name.startswith("build")}
    assert (workspace.work / "build/cp313").is_dir()  # where Docker puts the mount
    (copy / "pkg/_fast.so").write_text("rebuilt", encoding="utf-8")
    assert contents(project) == before and workspace.changes() == []
    container.release_sockets()
    assert not copy.exists()


def test_a_project_without_such_a_folder_changes_nothing(tmp_path: Path) -> None:
    for name in ("project/build/lib", "work"):
        (tmp_path / name).mkdir(parents=True)
    assert build_folders.copy(tmp_path / "project", tmp_path / "work", tmp_path / "copies") == {}
    assert build_folders.copy(None, tmp_path / "work", tmp_path / "copies") == {}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["project", "work"] and not list((tmp_path / "work").iterdir())


def test_the_final_checks_start_from_the_original_build_folder(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def command(root: Path, args: list[str], image: str, *_args: object, builds: dict[str, Path], **_options: object) -> list[str]:
        seen.append({name: contents(source) for name, source in builds.items()})
        for source in builds.values():
            (source / "pkg/_fast.so").write_text("rebuilt", encoding="utf-8")
        raise ValueError("stop here")

    monkeypatch.setattr(checks, "sandbox_command", command)
    before = contents(project)
    workspace = Workspace(project, tmp_path / "run")
    settings = {"goal": "g", "commands": "", "check_timeout": 5, "command_sandbox": "docker", "sandbox_image": "image", "repl_strict": True}
    verification = Verification(workspace, settings, threading.Event(), lambda *_: None)
    for _ in range(2):
        assert verification.check(workspace.work, [["{python}", "-m", "pytest"]]) == (False, "stop here")
    assert list(seen[0]) == ["build/cp313"] and seen[0] == seen[1] and contents(project) == before
    assert not list(workspace.folder.glob("builds-*")) and workspace.changes() == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX user ids")
def test_the_check_command_mounts_the_copy_after_the_project(tmp_path: Path) -> None:
    command = checks.sandbox_command(tmp_path, ["{python}"], "image", strict=True, builds={"build/cp313": tmp_path / "copy"})
    mounts = [value for value in command if value.startswith("type=bind")]
    assert "--pids-limit=256" in command and "HYPOTHESIS_STORAGE_DIRECTORY=/tmp/lf_run/.hypothesis" in command
    assert mounts == [f"type=bind,source={tmp_path.resolve()},target=/workspace,readonly",
                      f"type=bind,source={tmp_path / 'copy'},target=/workspace/build/cp313"]


def test_the_original_project_is_tested_with_its_build_folder_too(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = []

    class Container:
        def __init__(self, workspace: Path, skills: Path, session: Path, image: str, overlays: object = None) -> None:
            self.workspace, self.skills, self.session, self.image, self.artifacts = workspace, skills, session, image, tmp_path
            self.session.mkdir(exist_ok=True)

        def start(self) -> None:
            roots.append(self.project_root)

        close = release_sockets = lambda self: None

    monkeypatch.setattr(regression, "_run", lambda *_: 0.0)
    workspace = Workspace(project, tmp_path / "run")
    (workspace.work / "pkg/__init__.py").write_text("x = 2\n", encoding="utf-8")
    session = SimpleNamespace(container=Container(workspace.work, tmp_path, tmp_path / "session", "image"))
    regression._run_before(session, workspace, "r", ["tests/test_a.py"], 10, regression.Results())
    assert roots == [workspace.root]


def test_checks_without_a_sandbox_see_the_change_in_an_editable_src_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "project"
    for name, text in {"src/lf_editable_demo/__init__.py": "def f():\n    return 1\n",
                       "tests/test_a.py": "import unittest\nfrom lf_editable_demo import f\n\nclass T(unittest.TestCase):\n"
                                          "    def test_f(self):\n        self.assertEqual(f(), 1)\n"}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(root / "src"))  # an editable install finds the original project in the same way
    command = ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"]
    workspace = Workspace(root, tmp_path / "run")
    settings = {"goal": "g", "commands": "", "check_timeout": 60, "command_sandbox": "none"}
    verification = Verification(workspace, settings, threading.Event(), lambda *_: None)
    assert verification.check(workspace.work, [command])[0]
    (workspace.work / "src/lf_editable_demo/__init__.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    ok, report = verification.check(workspace.work, [command])
    assert not ok and "2 != 1" in report


def test_a_writable_copy_leaves_the_build_folder_out(project: Path, tmp_path: Path) -> None:
    (tmp_path / "run").mkdir()
    tools = test_tools.TestTools(project, tmp_path / "run", BlobStore(tmp_path / "run" / "blobs"))
    assert tools._copy_workspace(tmp_path / "copy")
    assert sorted(contents(tmp_path / "copy")) == ["meson.build", "pkg/__init__.py"]


WRITES = """import os, unittest
class T(unittest.TestCase):
    def test_write(self):
        if os.path.realpath(os.getcwd()) == {root!r}:  # stands for the read-only mount of the sandbox
            raise OSError(30, "Read-only file system", "work")
        os.mkdir("work")
    def test_broken(self):
        self.assertEqual(1, 2)
"""


def test_unittest_suites_that_write_into_the_project_run_in_a_copy_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_tools, "_pytest_installed", lambda: False)
    root, run = tmp_path / "project", tmp_path / "run"
    root.mkdir()
    run.mkdir()
    (root / "test_a.py").write_text(WRITES.format(root=os.path.realpath(root)), encoding="utf-8")
    tools = test_tools.TestTools(root, run, BlobStore(run / "blobs"))
    for turn in ("t1", "t2"):
        digest = tools._run(["test_a.py"], None, 5, 60, "rev", turn)
        assert (digest.passed, digest.failed, digest.errors) == (1, 1, 0)
    assert [path.name for path in root.iterdir()] == ["test_a.py"] and not list(run.glob("project-*"))
    monkeypatch.setattr(tools, "_copy_workspace", lambda target: pytest.fail("the import check needs no copy"))
    (root / "good.py").write_text("x = 1\n", encoding="utf-8")
    assert tools.smoke_imports(["good.py"]) == ["good"]


@pytest.mark.skipif(os.name != "posix", reason="needs permission to create links")
def test_links_inside_the_project_reach_the_sandbox_and_no_others(tmp_path: Path) -> None:
    root = tmp_path / "project"
    for name, text in {"pkg/linux/syscalls.py": "N = 1\n", "pkg/__init__.py": "", "pkg/big.json": " " * 600_000 + "{}",
                       ".env": "KEY=1", "node_modules/a.js": ""}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    (tmp_path / "outside.py").write_text("SECRET = 1\n", encoding="utf-8")
    good = {"pkg/android": "linux", "pkg/alias.py": "linux/syscalls.py", "pkg/again.py": "alias.py", "data.json": "pkg/big.json"}
    bad = {"pkg/out.py": "../../outside.py", "pkg/absolute.py": str(root / "pkg/linux/syscalls.py"), "pkg/secret.py": "../.env",
           "pkg/through.py": "out.py", "pkg/nowhere.py": "missing.py", "pkg/circle.py": "circle.py", "node": "node_modules",
           ".venv": "pkg", "pkg/project.py": "../../project/pkg/__init__.py"}
    for name, target in {**good, **bad}.items():
        (root / name).symlink_to(target)
    workspace = Workspace(root, tmp_path / "run")
    assert {path.relative_to(workspace.work).as_posix(): os.readlink(path) for path in workspace.work.rglob("*") if path.is_symlink()} == good
    assert not good.keys() & workspace.before.keys() and workspace.changes() == []
    (workspace.work / "pkg/linux/syscalls.py").write_text("N = 2\n", encoding="utf-8")
    assert (workspace.work / "pkg/android/syscalls.py").read_text(encoding="utf-8") == "N = 2\n"  # never the old file
    assert workspace.changes() == ["pkg/linux/syscalls.py"]
    with pytest.raises(ValueError):
        safe(workspace.work, "pkg/android/syscalls.py")
    workspace.publish()
    assert (root / "pkg/android").is_symlink() and (root / "pkg/alias.py").read_text(encoding="utf-8") == "N = 2\n"


CONFTEST = """import os, pytest
@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session):
    folder = os.path.join(os.path.realpath(os.getcwd()), ".results")
    if os.path.dirname(folder) != {root!r}:  # stands for the read-only mount of the sandbox
        os.mkdir(folder)
    open(os.path.join(folder, "0001.json"), "w").close()
"""


@pytest.mark.skipif(os.name != "posix", reason="the sandbox is Linux")
def test_a_plugin_that_cannot_save_its_file_does_not_cost_the_results(tmp_path: Path) -> None:
    root, run = Path(os.path.realpath(tmp_path)) / "project", tmp_path / "run"
    root.mkdir()
    run.mkdir()
    (root / "conftest.py").write_text(CONFTEST.format(root=str(root)), encoding="utf-8")
    (root / "test_a.py").write_text("def test_good(): pass\ndef test_bad(): assert 1 == 2\n", encoding="utf-8")
    digest = test_tools.TestTools(root, run, BlobStore(run / "blobs"))._run(["test_a.py"], None, 5, 60, "rev", "t1")
    assert (digest.passed, digest.failed, digest.errors) == (1, 1, 0)
    assert sorted(path.name for path in root.iterdir()) == ["conftest.py", "test_a.py"] and not list(run.glob("project-*"))
    # An ordinary failure about a missing file has a summary, and is not repeated.
    (root / "conftest.py").unlink()
    (root / "test_a.py").write_text(f"def test_bad(): open({str(root / 'none.txt')!r})\n", encoding="utf-8")
    tools = test_tools.TestTools(root, tmp_path / "run2", BlobStore(run / "blobs"))
    (tmp_path / "run2").mkdir()
    tools._copy_workspace = lambda target: pytest.fail("not a crash")
    assert tools._run(["test_a.py"], None, 5, 60, "rev", "t1").failed == 1


def test_a_folder_left_by_a_crash_is_replaced(tmp_path):
    from router import build_folders
    project, work, target = tmp_path / "project", tmp_path / "work", tmp_path / "builds"
    (project / "build/cp313/meson-info").mkdir(parents=True)
    work.mkdir()
    for mark in build_folders._MARKS:
        (project / "build/cp313" / mark).write_text("x", encoding="utf-8")
    first = build_folders.copy(project, work, target)
    (first["build/cp313"] / "left.txt").write_text("x", encoding="utf-8")
    second = build_folders.copy(project, work, target)
    assert second == first and not (second["build/cp313"] / "left.txt").exists()
