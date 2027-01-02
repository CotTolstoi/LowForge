"""Search results must not hide matches silently; a stopped run must not wait for, or leak, its sandbox."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest

from router.repl.blob_store import BlobStore
from router.repl.repo_index import LAZY_PY_FILE_THRESHOLD, RepoGraph
from router.repl.session import Session
from router.repl.source_reader import read_files


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def big_repo(root, **extra):
    write(root, {f"pkg/a{i // 100}/m{i}.py": f"def f{i}():\n    pass\n" for i in range(700)})
    write(root, extra.get("files", {}))
    graph = RepoGraph(root)
    assert graph.lazy and LAZY_PY_FILE_THRESHOLD < 700
    return graph


def test_directory_grep_reaches_files_beyond_the_first_six_hundred(tmp_path):
    graph = big_repo(tmp_path, files={"pkg/z/last.py": "needle = 1\n"})
    assert [hit["path"] for hit in graph.grep("needle", paths=["pkg"])] == ["pkg/z/last.py"]


def test_capped_grep_shows_every_file_and_says_what_is_missing(tmp_path):
    write(tmp_path, {"a.py": "x = 1\n" * 80, "b.py": "x = 2\n"})
    text = read_files(tmp_path, paths=["a.py", "b.py"], grep_pattern="x = ")
    assert "b.py:1|x = 2" in text
    assert "31 more matches not shown" in text and "a.py (+31)" in text


def test_partial_matches_of_one_symbol_do_not_displace_exact_matches_of_another(tmp_path):
    write(tmp_path, {"a.py": "".join(f"def get_{i}():\n    pass\n" for i in range(40)),
                     "b.py": "class Box:\n    def clear(self):\n        pass\n"})
    found = RepoGraph(tmp_path).query_symbols(["get", "class Box", "Box.clear()"])
    assert {"Box", "Box.clear"} <= {item["qualname"] for item in found}
    assert found.omitted == {"get": 22}


def test_large_repository_reports_real_callers(tmp_path):
    graph = big_repo(tmp_path, files={"pkg/z/user.py": "from pkg.a0.m5 import f5\nf5()\n"})
    assert graph.query_symbols(["f5"])[0]["callers"] == ["pkg/z/user.py"]


@pytest.mark.skipif(os.name != "posix", reason="Unix sockets")
def test_stop_interrupts_a_running_repl_request(tmp_path):
    from router.providers import Cancelled
    from router.repl.client import ReplClient

    path = tmp_path / "s.sock"
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen()
    stop = threading.Event()

    def check_stop():
        if stop.is_set():
            raise Cancelled()

    client = ReplClient(path)
    client.check_stop = check_stop
    threading.Timer(0.3, stop.set).start()
    started = time.monotonic()
    with pytest.raises(Cancelled):
        client.request("exec", code="wait", timeout_sec=60)
    assert time.monotonic() - started < 3
    server.close()


class FakeContainer:
    def __init__(self, result):
        self.result, self.seen = result, []

    def request(self, op, **kwargs):
        self.seen.append(kwargs)
        return {"stdout": "", "stderr": "", "blobs_created": [], **self.result}


def act(tmp_path, result, code, revisions=("r1",)):
    session = Session.__new__(Session)
    session.container = FakeContainer(result)
    session.blobs = BlobStore(tmp_path / "blobs.db")
    session.phase = 0
    session.behavioral_smoke_revision = session.failed_check = None
    from router.repl.hooks import Progress
    from router.repl.verification_state import VerificationState
    session.progress, session.verification = Progress(20, 5), VerificationState()
    for revision in revisions:
        text = session.action({"_repl_tool": "py_repl", "_repl_args": {"code": code, "timeout_sec": 30}}, revision)
    return session.container.seen, text


def test_lf_test_run_may_reach_its_own_timeout(tmp_path):
    seen, _ = act(tmp_path, {"status": "ok", "error": None}, "print(lf.test.run())")
    assert seen[0]["timeout_sec"] == 60
    seen, _ = act(tmp_path, {"status": "ok", "error": None}, "print(1)")
    assert seen[0]["timeout_sec"] == 30


def test_model_is_told_when_its_interpreter_was_reset(tmp_path):
    name_error = {"status": "error", "error": {"type": "NameError", "message": "name 'q' is not defined", "tb": ""}}
    assert "HARNESS HOOK" not in act(tmp_path, name_error, "q")[1]
    assert "fresh py_repl interpreter" in act(tmp_path, name_error, "q", ("r1", "r2"))[1]
    timeout = {"status": "timeout", "error": {"type": "ExecutionTimeout", "message": "late", "tb": ""}}
    assert "interpreter was reset" in act(tmp_path, timeout, "q")[1]
    busy = {"status": "timeout", "error": {"type": "ReplBusy", "message": "another job is still running", "tb": ""}}
    assert "HARNESS HOOK" not in act(tmp_path, busy, "q")[1]


def test_a_timed_out_test_run_says_so(tmp_path):
    from router.repl.test_tools import TestTools

    write(tmp_path / "w", {"test_loop.py": "import time\ndef test_a():\n    time.sleep(30)\n"})
    tools = TestTools(tmp_path / "w", tmp_path / "run", BlobStore(tmp_path / "blobs.db"))
    digest = tools.run(timeout=2)
    assert digest.errors == 1 and "stopped after its 2s time limit" in digest.filtered_log


DAEMON = """
import pathlib, sys
from router.repl import lf_repl_daemon as daemon
watch = daemon.watch_host
daemon.watch_host = lambda path: watch(path, interval=0.05)
base = pathlib.Path(sys.argv[1])
daemon.Daemon(base, base, base, base / "host_rpc.sock").serve(base / "repl.sock")
"""


@pytest.mark.skipif(os.name != "posix", reason="Unix sockets")
def test_sandbox_ends_after_its_host_died_but_not_while_the_host_is_only_silent(tmp_path):
    from router.repl.host_rpc import HostRpcServer

    asked = threading.Event()

    def started(base, with_host):
        base.mkdir()
        host = HostRpcServer(base / "host_rpc.sock", base, [], {}, BlobStore(base / "host.db"))
        host.dispatch = lambda *_: asked.set()
        if with_host:
            host.start()
        return host, subprocess.Popen([sys.executable, "-c", DAEMON, str(base)], cwd=Path(__file__).parents[1])

    host, sandbox = started(tmp_path / "a", True)
    _, other = started(tmp_path / "b", False)  # a sandbox that cannot reach any host proves nothing
    try:
        assert asked.wait(30)
        with pytest.raises(subprocess.TimeoutExpired):
            sandbox.wait(1)
        host.server.shutdown()  # suspended host: it accepts nothing, but its socket is still open
        with pytest.raises(subprocess.TimeoutExpired):
            sandbox.wait(1)
        host.server.server_close()  # SIGKILL: the socket file stays, nobody listens
        assert sandbox.wait(30) == 0
        assert other.poll() is None
    finally:
        for process in (sandbox, other):
            process.kill()
            process.wait()


def test_a_search_in_a_missing_file_says_so(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    alone = read_files(tmp_path, paths=["cases/a.yml"], grep_pattern="x = ")
    assert "(not searched, no such file or directory: cases/a.yml)" in alone
    mixed = read_files(tmp_path, paths=["a.py", "cases/a.yml"], grep_pattern="x = ")
    assert "a.py:1|x = 1" in mixed and "no such file or directory: cases/a.yml)" in mixed
    assert "not searched" not in read_files(tmp_path, paths=["a.py"], grep_pattern="y = ")


def test_invalid_regex_falls_back_to_literal_and_says_so(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("class Ref(Base):\n    pass\n\nT_ref = Ref(1)\nother = 2\n(foo\nbar)\n", encoding="utf-8")
    assert RepoGraph(tmp_path).grep("a || b(") == []
    assert RepoGraph(tmp_path).grep("(foo|bar)|baz[") == []
    assert [hit["line"] for hit in RepoGraph(tmp_path).grep("Ref(")] == [1, 4]
    out = read_files(tmp_path, grep_pattern=r"class Ref|T_\w+|Ref(")
    assert "(no grep matches)" in out and "(invalid regex; searched as literal text)" in out
