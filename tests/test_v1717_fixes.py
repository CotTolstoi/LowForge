from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from router.repl import lf_repl_daemon as daemon
from router.repl import test_tools
from router.repl.blob_store import BlobStore
from tests.test_v174_run_lifecycle import FINISH, GOOD, SUITE, submit
from tests.test_v174_web_server import APP, edit, web  # noqa: F401

SANDBOX = b"/sbin/docker-init\0--\0python\0-m\0router.repl.lf_repl_daemon\0"


@pytest.mark.parametrize("in_docker, pid, parent, first, expected", [
    (True, 7, 1, SANDBOX, True),
    (True, 1, 0, b"python\0-m\0router.repl.lf_repl_daemon\0", True),
    (True, 7, 1, b"bash\0-c\0python -m pytest\0", False),
    (True, 90, 40, SANDBOX, False),  # LowForge's own tests inside its own sandbox
    (False, 7, 1, SANDBOX, False),
])
def test_leftover_processes_are_ended_only_in_the_daemons_own_container(monkeypatch, in_docker, pid, parent, first, expected):
    monkeypatch.setattr(daemon.os, "getpid", lambda: pid)
    monkeypatch.setattr(daemon.os, "getppid", lambda: parent)
    monkeypatch.setattr(daemon.Path, "exists", lambda self: in_docker)
    monkeypatch.setattr(daemon.Path, "read_bytes", lambda self: first)
    assert daemon.owns_container() is expected


@pytest.mark.skipif(os.name != "posix", reason="processes of a container")
def test_a_foreign_process_survives_the_cleanup(monkeypatch):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    listed = os.listdir
    monkeypatch.setattr(daemon.os, "listdir", lambda path=".": [str(other.pid)] if str(path) == "/proc" else listed(path))
    real = Path.exists
    monkeypatch.setattr(daemon.Path, "exists", lambda self: True if str(self) == "/.dockerenv" else real(self))
    instance = object.__new__(daemon.Daemon)
    instance.fork_client = type("Client", (), {"proc": type("P", (), {"pid": 0})()})()
    try:
        instance._kill_strays()
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


@pytest.fixture
def sandbox(tmp_path):
    from router.repl.fork_server import ForkServerClient

    project = tmp_path / "ws"
    for name in ("ws", "skills", "run"):
        (tmp_path / name).mkdir()
    worker = ForkServerClient(project, tmp_path / "skills", tmp_path / "run", tmp_path / "host.sock")

    def run(code):
        return worker.request({"op": "exec", "code": code, "workspace_rev": "r1", "req_id": "t1", "timeout": 60})
    yield project, run
    worker.close()


@pytest.mark.skipif(os.name != "posix", reason="the sandbox worker forks")
def test_a_project_with_its_own_package_router_gets_its_own_code(sandbox):
    project, run = sandbox
    (project / "router").mkdir()
    (project / "router/__init__.py").write_text("NAME = 'of the project'\n")
    (project / "test_own.py").write_text("import router\n\n\ndef test_name():\n    assert router.NAME == 'of the project'\n")
    first = run("import router\nprint(router.NAME)")
    assert first["error"] is None, first
    assert first["stdout"].strip() == "of the project"
    tests = run("lf.test.run()")
    assert tests["error"] is None, tests
    assert [(d["passed"], d["failed"], d["errors"]) for d in tests["test_digests"]] == [(1, 0, 0)]


@pytest.mark.skipif(os.name != "posix", reason="the sandbox worker forks")
def test_the_project_does_not_see_the_package_of_lowforge(sandbox):
    project, run = sandbox
    code = "import subprocess, sys\nprint(subprocess.run([sys.executable, '-c', 'import router'], cwd='/', capture_output=True, text=True).stderr)\nimport router"
    result = run(code)
    assert result["error"]["type"] == "ModuleNotFoundError", result


WRITES_AT_IMPORT = '''import os
if os.path.realpath(os.getcwd()) == {root!r}:
    raise OSError(30, "Read-only file system", "work")
os.mkdir("work")
{more}
'''


def import_check(tmp_path, more: str = "") -> test_tools.TestTools:
    root, run = tmp_path / "project", tmp_path / "run"
    root.mkdir()
    run.mkdir()
    (root / "test_a.py").write_text(WRITES_AT_IMPORT.format(root=os.path.realpath(root), more=more), encoding="utf-8")
    return test_tools.TestTools(root, run, BlobStore(run / "blobs"))


def test_a_file_that_writes_into_the_project_at_import_is_checked_in_a_copy(tmp_path):
    tools = import_check(tmp_path)
    assert tools.smoke_imports(["test_a.py"]) == ["test_a"]
    assert not list((tmp_path / "run").glob("project-*")) and not (tmp_path / "project/work").exists()
    assert not (tmp_path / "run/tests-write-into-project").exists()


def test_the_copy_does_not_hide_a_real_import_error(tmp_path):
    with pytest.raises(RuntimeError, match="bad table"):
        import_check(tmp_path, "raise ValueError('bad table')").smoke_imports(["test_a.py"])


def test_a_read_only_project_that_is_too_large_to_copy_does_not_refuse_the_change(tmp_path, monkeypatch):
    tools = import_check(tmp_path)
    monkeypatch.setattr(tools, "_copy_workspace", lambda target: False)
    assert tools.smoke_imports(["test_a.py"]) == ["test_a"]
    (tmp_path / "project/bad.py").write_text("raise ValueError('bad table')\n", encoding="utf-8")
    for names in (["bad.py", "test_a.py"], ["test_a.py", "bad.py"]):
        with pytest.raises(RuntimeError, match="Smoke imports failed"):
            tools.smoke_imports(names)


READ_ONLY_TEST = "def test_a():\n    raise OSError(30, 'Read-only file system', 'work')\n"


@pytest.mark.parametrize("more, nothing", [
    ("", True), ("def test_b():\n    pass\n", True), ("def test_b():\n    assert 1 == 2\n", False),
])
def test_a_run_that_only_the_read_only_project_stopped_says_nothing(tmp_path, monkeypatch, more, nothing):
    tools = import_check(tmp_path)
    (tmp_path / "project/test_b.py").write_text(READ_ONLY_TEST + more, encoding="utf-8")
    real, folders = tools._start, []

    def start(args, timeout, folder, **options):
        folders.append(folder)
        status, output, seconds = real(args, 60, folder, **options)
        return status, output, seconds + 60 * (len(folders) == 1)  # no time is left for the copy

    monkeypatch.setattr(tools, "_start", start)
    first = tools.run(targets=["test_b.py"], scope="selected")
    assert first.only_missing_files is nothing and first.failed == 1 + (not nothing)  # the model still sees the failures
    assert "The time was too short to repeat them" in first.filtered_log
    second = tools.run(targets=["test_b.py"], scope="selected")  # in the copy: now the result counts, whatever it is
    assert second.failed == first.failed and not second.only_missing_files
    assert folders[0] == tools.workspace and folders[1] != tools.workspace


@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize("approve", [True, False])
def test_the_user_decides_about_a_change_whose_final_checks_fail(web, monkeypatch, sandbox, approve):  # noqa: F811
    asked, real = [], web.engine._publication_allowed

    def allowed(run, workspace, stop, log):
        def user():
            while web.store.get("run", run["id"])["status"] != "awaiting_approval":
                time.sleep(0.02)
            asked.append(web.get("/api/run?id=" + run["id"])["run"]["verification_status"])
            web.post("/api/publication", {"id": run["id"], "approve": approve})
        threading.Thread(target=user, daemon=True).start()
        return real(run, workspace, stop, log)

    monkeypatch.setattr(web.engine, "_publication_allowed", allowed)
    options = {}
    if not sandbox:
        monkeypatch.delenv("LOWFORGE_REPL_IMAGE")
        options["model_options"] = {"code_protocol": "json", "response_protocol": "native"}
    web.project(commands="{python} no_such_script.py", publish_approval=True, **options)
    run = web.run(submit(edit("return 1", "return 2")), *([SUITE, GOOD] if sandbox else []), *[FINISH] * 5)
    assert asked == ["unverified"], run.get("error")
    assert run["status"] == ("done" if approve else "stopped") and run["verification_status"] == "unverified"
    assert (web.app() != APP) is approve
