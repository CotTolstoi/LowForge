from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from router.repl import lf_repl_daemon as daemon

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
