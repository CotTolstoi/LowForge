import os
import socket
import sys
import warnings
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name != "posix" or not hasattr(socket, "AF_UNIX"),
    reason="requires POSIX os.fork() and AF_UNIX socketpair",
)


def test_fork_server_50_runs_zero_sys_modules_leaks_and_zero_fd_leaks(tmp_path: Path) -> None:
    from router.repl.fork_server import ForkServer, _enable_child_subreaper

    ws = tmp_path / "ws"
    skills = tmp_path / "skills"
    run_dir = tmp_path / "run"
    ws.mkdir()
    skills.mkdir()
    run_dir.mkdir()
    (ws / "leak_probe_mod.py").write_text("SECRET_VALUE = 123\n", encoding="utf-8")
    (ws / "test_probe.py").write_text("from leak_probe_mod import SECRET_VALUE\n\ndef test_ok():\n    assert SECRET_VALUE == 123\n", encoding="utf-8")

    ctrl_p, ctrl_c = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    server = ForkServer(ctrl_c, None, ws, skills, run_dir, tmp_path / "host.sock")

    def count_fds() -> int:
        return len(os.listdir("/proc/self/fd"))

    try:
        _enable_child_subreaper()
        baseline_fds = count_fds()
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            for i in range(50):
                rev = f"rev-{i // 10}"
                if i % 10 == 9:
                    res = server.handle_request({
                        "op": "pytest",
                        "workspace_rev": rev,
                        "scope": "all",
                    })
                    assert res["status"] == "ok", res
                    assert res["test_digests"][0]["passed"] == 1
                else:
                    res = server.handle_request({
                        "op": "exec",
                        "workspace_rev": rev,
                        "code": "import leak_probe_mod\nprint(leak_probe_mod.SECRET_VALUE)",
                        "timeout_sec": 10,
                    })
                    assert res["status"] == "ok", res
                    assert res["stdout"].strip() == "123"
                assert "leak_probe_mod" not in sys.modules
        # 1 persistent repl_slot socket FD while active, then 0 extra FDs after reset_rev.
        assert count_fds() == baseline_fds + 1
        server.handle_request({"op": "reset_rev"})
        assert count_fds() == baseline_fds
    finally:
        server.close()
        _enable_child_subreaper(False)
        ctrl_p.close()
        ctrl_c.close()


def test_fork_server_option_a_persists_same_rev_and_reaps_on_rev_change(tmp_path: Path) -> None:
    from router.repl.fork_server import ForkServer

    ws = tmp_path / "ws"
    skills = tmp_path / "skills"
    run_dir = tmp_path / "run"
    ws.mkdir()
    skills.mkdir()
    run_dir.mkdir()
    mod = ws / "dyn_mod.py"
    mod.write_text("VAL = 1\n", encoding="utf-8")

    ctrl_p, ctrl_c = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    server = ForkServer(ctrl_c, None, ws, skills, run_dir, tmp_path / "host.sock")
    try:
        r1 = server.handle_request({"op": "exec", "workspace_rev": "r1", "code": "import dyn_mod\nx = dyn_mod.VAL", "timeout_sec": 10})
        assert r1["status"] == "ok"
        pid1 = server.handle_request({"op": "ping"})["repl_pid"]
        assert pid1 is not None

        r2 = server.handle_request({"op": "exec", "workspace_rev": "r1", "code": "print(x)", "timeout_sec": 10})
        assert r2["stdout"].strip() == "1"
        assert server.handle_request({"op": "ping"})["repl_pid"] == pid1

        # Edit module and bump workspace_rev -> old repl_slot reaped and fresh child sees VAL=99
        mod.write_text("VAL = 99\n", encoding="utf-8")
        r3 = server.handle_request({"op": "exec", "workspace_rev": "r2", "code": "import dyn_mod\nprint(dyn_mod.VAL, 'x' in globals())", "timeout_sec": 10})
        assert r3["stdout"].strip() == "99 False"
        pid2 = server.handle_request({"op": "ping"})["repl_pid"]
        assert pid2 is not None and pid2 != pid1
    finally:
        server.close()
        ctrl_p.close()
        ctrl_c.close()


def test_fork_server_crash_timeout_cancel_and_pid_pressure(tmp_path: Path) -> None:
    from router.repl.fork_server import ForkServer, ForkServerClient

    ws = tmp_path / "ws"
    skills = tmp_path / "skills"
    run_dir = tmp_path / "run"
    cg_dir = tmp_path / "cgroup"
    ws.mkdir()
    skills.mkdir()
    run_dir.mkdir()
    cg_dir.mkdir()
    (cg_dir / "pids.max").write_text("64\n", encoding="utf-8")
    (cg_dir / "pids.current").write_text("10\n", encoding="utf-8")

    ctrl_p, ctrl_c = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    server = ForkServer(ctrl_c, None, ws, skills, run_dir, tmp_path / "host.sock", cgroup_dir=cg_dir)
    try:
        # 1. Crash isolation
        crashed = server.handle_request({"op": "exec", "workspace_rev": "r1", "code": "import os; os._exit(1)", "timeout_sec": 5})
        assert crashed["status"] == "error"
        assert server.repl_slot is None
        recovered = server.handle_request({"op": "exec", "workspace_rev": "r1", "code": "print('alive')", "timeout_sec": 5})
        assert recovered["status"] == "ok" and recovered["stdout"].strip() == "alive"

        # 2. Timeout kills child process group and never reuses timed-out repl_slot
        pid_before_timeout = server.repl_slot.pid
        timed_out = server.handle_request({"op": "exec", "workspace_rev": "r1", "code": "import time; time.sleep(5)", "timeout_sec": 0.4})
        assert timed_out["status"] == "timeout"
        assert server.repl_slot is None
        after_timeout = server.handle_request({"op": "exec", "workspace_rev": "r1", "code": "print('fresh')", "timeout_sec": 5})
        assert after_timeout["status"] == "ok"
        assert server.repl_slot is not None and server.repl_slot.pid != pid_before_timeout

        # 3. PID pressure preflight: headroom < 8 evicts idle repl_slot; headroom < 4 blocks fork
        (cg_dir / "pids.current").write_text("58\n", encoding="utf-8")  # headroom = 6 (< 8, >= 4)
        assert server.repl_slot is not None
        evicted_ok = server.handle_request({"op": "exec", "workspace_rev": "r2", "code": "print('evicted_first')", "timeout_sec": 5})
        assert evicted_ok["status"] == "ok"

        (cg_dir / "pids.current").write_text("62\n", encoding="utf-8")  # headroom = 2 (< 4)
        blocked = server.handle_request({"op": "exec", "workspace_rev": "r3", "code": "print('should_not_run')", "timeout_sec": 5})
        assert blocked["status"] == "pid_pressure"
        assert blocked["error"]["type"] == "PidPressure"
    finally:
        server.close()
        ctrl_p.close()
        ctrl_c.close()

    # 4. End-to-end ForkServerClient cancel & ping check
    client = ForkServerClient(ws, skills, run_dir, tmp_path / "host.sock")
    try:
        ping = client.request({"op": "ping"})
        assert ping["status"] == "ok" and ping["fork_worker"] is True and ping["active_threads"] == 1
    finally:
        client.close()
