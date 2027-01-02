"""Single-threaded copy-on-write zygote server for isolated REPL and pytest execution."""
from __future__ import annotations

import os

# Enforce single-threaded BLAS/numerical pools before importing heavy libraries.
for _env_key in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ.setdefault(_env_key, "1")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import _thread
import argparse
import ast
import contextlib
import ctypes
import errno
import gc
import importlib
import io
import json
import selectors
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import traceback
import xml.etree.ElementTree
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

try:
    import pytest as _preimported_pytest  # noqa: F401
except ImportError:
    _preimported_pytest = None

from .ast_tools import AstTools
from .blob_store import BlobStore
from .ingress import admit
from .lsp_tools import LspTools, Rpc
from .mcp_tools import McpTools
from .skills import Skills
from .test_tools import TestTools

_CODE_ROOT = str(Path(__file__).resolve().parents[2])

sys.dont_write_bytecode = True

MAX_FRAME_BYTES = 16 * 1024 * 1024
_PR_SET_CHILD_SUBREAPER = 36
STOP_GRACE = 1.5  # seconds for code at its time limit to hand over its output; the daemon waits 3 s longer than the limit


class ExecutionTimeout(BaseException):
    """The active REPL job exceeded its execution deadline."""


def _enable_child_subreaper(enabled: bool = True) -> None:
    if sys.platform != "linux":
        return
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(_PR_SET_CHILD_SUBREAPER, 1 if enabled else 0, 0, 0, 0)
    except OSError:
        pass


def send_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    """Send one 4-byte big-endian length-prefixed UTF-8 JSON frame."""
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_FRAME_BYTES:
        raise ValueError(f"Frame exceeds {MAX_FRAME_BYTES} byte limit ({len(data)} bytes)")
    sock.sendall(struct.pack(">I", len(data)) + data)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            if not chunks:
                return b""
            raise EOFError("Truncated frame on socket")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def recv_frame(sock: socket.socket) -> dict[str, Any] | None:
    """Receive one 4-byte big-endian length-prefixed UTF-8 JSON frame; None on clean EOF."""
    header = _recv_exact(sock, 4)
    if not header:
        return None
    (length,) = struct.unpack(">I", header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Invalid frame length: {length}")
    body = _recv_exact(sock, length)
    if len(body) != length:
        raise EOFError("Truncated frame body")
    value = json.loads(body.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Expected JSON object frame")
    return value


def _resolve_cgroup_v2_dir() -> Path | None:
    cg_root = Path("/sys/fs/cgroup")
    if not cg_root.is_dir():
        return None
    proc_cg = Path("/proc/self/cgroup")
    if proc_cg.is_file():
        try:
            for line in proc_cg.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("0::"):
                    rel = line.split("::", 1)[1].lstrip("/")
                    candidate = cg_root / rel if rel else cg_root
                    while True:
                        if (candidate / "pids.max").is_file() and (candidate / "pids.current").is_file():
                            return candidate
                        if candidate == cg_root or candidate.parent == candidate:
                            break
                        candidate = candidate.parent
        except OSError:
            pass
    if (cg_root / "pids.max").is_file() and (cg_root / "pids.current").is_file():
        return cg_root
    return None


def read_pids_headroom(cgroup_dir: Path | None = None) -> int | None:
    """Return remaining PIDs before cgroup pids.max (v2 or v1), or None if unlimited/unavailable."""
    candidates: list[Path] = []
    if cgroup_dir is not None:
        candidates.append(Path(cgroup_dir))
    else:
        v2 = _resolve_cgroup_v2_dir()
        if v2 is not None:
            candidates.append(v2)
        v1 = Path("/sys/fs/cgroup/pids")
        if v1.is_dir():
            candidates.append(v1)

    for cg in candidates:
        max_file = cg / "pids.max"
        cur_file = cg / "pids.current"
        if not (max_file.is_file() and cur_file.is_file()):
            continue
        try:
            raw_max = max_file.read_text(encoding="utf-8").strip()
            if raw_max == "max":
                return None
            max_pids = int(raw_max)
            cur_pids = int(cur_file.read_text(encoding="utf-8").strip())
            return max(0, max_pids - cur_pids)
        except (OSError, ValueError):
            continue
    return None


def _close_unrelated_fds(keep: set[int]) -> None:
    """Close all open file descriptors above stderr except those in keep."""
    try:
        fd_entries = [int(name) for name in os.listdir("/proc/self/fd")]
    except OSError:
        fd_entries = list(range(3, 256))
    for fd in fd_entries:
        if fd > 2 and fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass


class _Capture:
    """What the code and the programs it starts write to stdout or stderr.

    One pipe for the whole life of the worker, always read by a thread: a program that keeps running after its call can go on
    writing, and nobody can erase or overwrite what was written before, as in a file."""

    KEEP = 8_000_000  # bytes at each end; what is written between them is only counted

    def __init__(self, number: int, name: str) -> None:
        self.number, self.name = number, name
        reader, self.writer = os.pipe()
        with contextlib.suppress(ImportError, AttributeError, OSError):
            import fcntl

            fcntl.fcntl(self.writer, fcntl.F_SETPIPE_SZ, 1 << 20)  # for native code that writes without releasing the GIL
        self.mark, self.reached = os.urandom(16), threading.Event()  # the mark ends the output of a call
        self.data, self.dropped = bytearray(), 0
        _thread.start_new_thread(self._read, (reader,))  # not listed among the threads that the code sees

    def _read(self, reader: int) -> None:
        while chunk := os.read(reader, 1 << 20):
            if self.mark not in chunk:
                time.sleep(0.003)  # many small prints are read together: every read takes the GIL from the code
            self.data += chunk
            if self.mark in self.data[-len(chunk) - len(self.mark):]:
                written, _, later = self.data.partition(self.mark)
                self.finished = bytes(written), self.dropped
                self.data, self.dropped = later, 0
                self.reached.set()
            elif len(self.data) > 3 * self.KEEP:
                self.dropped += len(self.data) - 2 * self.KEEP
                del self.data[self.KEEP:-self.KEEP]

    def start(self) -> io.TextIOWrapper:
        os.dup2(self.writer, self.number)  # again for every call: the code may have closed it
        raw = io.FileIO(self.number, "w", closefd=False)
        raw.name = self.name
        # Without a buffer, as with python -u: the output of programs then appears in the right order.
        self.stream = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", write_through=True)
        return self.stream

    def text(self) -> str:
        with contextlib.suppress(ValueError, OSError):
            self.stream.flush()
        os.write(self.writer, self.mark)
        self.reached.wait()
        self.reached.clear()
        written, dropped = self.finished
        if dropped:
            written = written[:self.KEEP] + f"\n[... {dropped} bytes left out ...]\n".encode() + written[self.KEEP:]
        return written.decode("utf-8", "replace")


def _hide_own_package() -> None:
    """Code of the project must get its own package `router`, or an ImportError, never the one of LowForge.

    LowForge's modules stay alive through the names that this module imported, so nothing below may import them late.
    """
    for name in [name for name in sys.modules if name == "router" or name.startswith("router.")]:
        del sys.modules[name]
    if Path(_CODE_ROOT).name not in ("site-packages", "dist-packages"):
        sys.path[:] = [path for path in sys.path if path != _CODE_ROOT]
    importlib.invalidate_caches()


def _run_repl_child(
    sock: socket.socket,
    workspace: Path,
    skills: Path,
    run_dir: Path,
    host_socket: Path,
    initial_rev: str,
) -> None:
    """Persistent REPL child worker for one workspace_rev (Option A)."""
    blobs = BlobStore(run_dir / "blobs.db")
    ast_tools = AstTools(workspace)
    obs_dir = run_dir / "obs_archive"
    tests = TestTools(workspace, run_dir, blobs, obs_archive_dir=obs_dir)
    rpc = Rpc(host_socket)
    sdk = ModuleType("lf", "LowForge REPL SDK")
    sdk.__dict__.update(
        ast=ast_tools,
        test=tests,
        blobs=blobs,
        skills=Skills(skills),
        lsp=LspTools(rpc),
        mcp=McpTools(rpc),
    )
    sys.modules["lf"] = sdk
    # A real module: dataclasses, pickle and typing look up the module of a class that the code defines.
    own = sys.modules["__lf_repl__"] = ModuleType("__lf_repl__")
    namespace: dict[str, Any] = own.__dict__
    namespace["lf"] = sdk
    importlib.invalidate_caches()

    stdout, stderr = _Capture(1, "<stdout>"), _Capture(2, "<stderr>")
    own_pid = os.getpid()
    executing = False

    def time_is_up(_number: int, _frame: Any) -> None:
        if executing and os.getpid() == own_pid:
            raise ExecutionTimeout(f"Execution exceeded {req.get('timeout_sec', 30)}s timeout")

    while True:
        req = recv_frame(sock)
        if req is None or req.get("op") == "shutdown":
            break
        if req.get("op") in ("poll", "cancel"):
            job_id = str(req.get("job_id", ""))
            wait = int(req.get("wait_sec", 15))
            if tests.has_job(job_id):
                digest = tests.poll(job_id, wait, cancel=req.get("op") == "cancel")
                if digest is None:
                    send_frame(sock, {
                        "status": "running", "job_id": job_id, "stdout": "", "stderr": "",
                        "error": None, "blobs_created": [], "duration_ms": 0, "repl_restarted": False,
                    })
                else:
                    send_frame(sock, {
                        "status": "ok", "job_id": job_id, "test_digests": [asdict(digest)],
                        "blobs_created": [digest.full_log_blob_id], "stdout": "", "stderr": "",
                        "error": None, "duration_ms": 0, "repl_restarted": False,
                    })
            else:
                known = tests.jobs()  # models also poll the id of the call that started the tests
                send_frame(sock, {
                    "status": "error", "job_id": job_id, "stdout": "", "stderr": "",
                    "error": {"type": "ValueError", "tb": "", "message": "Unknown background job" + (
                        f". Started by lf.test.start() and not collected yet: {', '.join(known)}" if known else "")},
                    "blobs_created": [], "duration_ms": 0, "repl_restarted": False,
                })
            continue
        started = time.monotonic()
        turn = str(req.get("req_id") or req.get("job_id") or "fork")
        revision = str(req.get("workspace_rev", initial_rev))
        rpc.turn_id = turn
        tests.turn_id = turn
        tests.revision = revision
        ast_tools.set_revision(revision)
        tests.completed.clear()
        shown = stdout.start(), stderr.start()
        resp: dict[str, Any] = {
            "status": "ok",
            "job_id": req.get("job_id"),
            "stdout": "",
            "stderr": "",
            "error": None,
            "blobs_created": [],
            "duration_ms": 0,
            "repl_restarted": False,
        }
        signal.signal(signal.SIGUSR2, time_is_up)  # again for every call: the code may have replaced it
        try:
            executing = True
            sys.modules["lf"] = sdk
            namespace["lf"] = sdk
            with contextlib.redirect_stdout(shown[0]), contextlib.redirect_stderr(shown[1]):
                code = str(req.get("code", ""))
                tree = ast.parse(code, filename="<py_repl>")
                expression = tree.body[-1] if tree.body else None
                if isinstance(expression, ast.Expr):
                    tree.body.pop()
                    exec(compile(tree, "<py_repl>", "exec", dont_inherit=True), namespace)
                    value = eval(compile(ast.Expression(expression.value), "<py_repl>", "eval", dont_inherit=True), namespace)
                    if value is not None and not any(value is item for item in tests.completed):
                        print(repr(value))
                else:
                    exec(compile(tree, "<py_repl>", "exec", dont_inherit=True), namespace)
            executing = False
        except BaseException as error:
            executing = False
            if os.getpid() != own_pid:  # the code called os.fork, and this is the new process
                if not isinstance(error, SystemExit):
                    traceback.print_exc()
                os._exit(error.code or 0 if isinstance(error, SystemExit) and isinstance(error.code, int | None) else 1)
            resp["status"] = "timeout" if isinstance(error, ExecutionTimeout) else "error"
            trace = admit(traceback.format_exc(), blobs, kind="traceback", turn_id=turn)
            resp["error"] = {"type": type(error).__name__, "message": str(error)[:400], "tb": trace.text}
            if trace.blob_id:
                resp["blobs_created"].append(trace.blob_id)

        if os.getpid() != own_pid:
            os._exit(0)
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            admitted = admit(stream.text(), blobs, kind=name, turn_id=turn)
            resp[name] = admitted.text
            if admitted.blob_id:
                resp["blobs_created"].append(admitted.blob_id)
        if tests.completed:
            resp["test_digests"] = [asdict(digest) for digest in tests.completed]
            resp["blobs_created"].extend(digest.full_log_blob_id for digest in tests.completed)
        resp["blobs_created"] = list(dict.fromkeys([*blobs.ids_for_turn(turn), *resp["blobs_created"]]))
        resp["duration_ms"] = round((time.monotonic() - started) * 1000)
        send_frame(sock, resp)


def _run_pytest_child(
    sock: socket.socket,
    workspace: Path,
    run_dir: Path,
    req: dict[str, Any],
) -> None:
    """Fresh ephemeral child worker for one pytest run."""
    started = time.monotonic()
    turn = str(req.get("req_id") or req.get("job_id") or "pytest")
    revision = str(req.get("workspace_rev", ""))
    blobs = BlobStore(run_dir / "blobs.db")
    obs_dir = run_dir / "obs_archive"
    tests = TestTools(workspace, run_dir, blobs, obs_archive_dir=obs_dir)
    tests.revision = revision
    tests.turn_id = turn
    resp: dict[str, Any] = {
        "status": "ok",
        "job_id": req.get("job_id"),
        "stdout": "",
        "stderr": "",
        "error": None,
        "blobs_created": [],
        "duration_ms": 0,
        "repl_restarted": False,
    }
    try:
        digest = tests.run(
            targets=req.get("targets"),
            k=req.get("k"),
            maxfail=int(req.get("maxfail", 50)),
            timeout=int(req.get("timeout", 45)),
            scope=str(req.get("scope", "all")),
            modified=req.get("modified"),
        )
        resp["test_digests"] = [asdict(digest)]
        if digest.full_log_blob_id:
            resp["blobs_created"].append(digest.full_log_blob_id)
    except BaseException as error:
        resp["status"] = "error"
        trace = admit(traceback.format_exc(), blobs, kind="traceback", turn_id=turn)
        resp["error"] = {"type": type(error).__name__, "message": str(error)[:400], "tb": trace.text}
        if trace.blob_id:
            resp["blobs_created"].append(trace.blob_id)
    resp["duration_ms"] = round((time.monotonic() - started) * 1000)
    send_frame(sock, resp)


@dataclass
class _ChildSlot:
    pid: int
    pgid: int
    sock: socket.socket
    rev: str
    busy: bool = False


class ForkServer:
    """Single-threaded zygote parent orchestrating Option A repl_slot and ephemeral pytest_slot."""

    def __init__(
        self,
        ctrl_sock: socket.socket,
        cancel_sock: socket.socket | None,
        workspace: Path,
        skills: Path,
        run_dir: Path,
        host_socket: Path,
        *,
        cgroup_dir: Path | None = None,
    ) -> None:
        self.ctrl_sock = ctrl_sock
        self.cancel_sock = cancel_sock
        self.workspace = workspace.resolve()
        self.skills = skills.resolve()
        self.run_dir = run_dir.resolve()
        self.host_socket = host_socket
        self.cgroup_dir = cgroup_dir

        self.repl_slot: _ChildSlot | None = None
        self.pytest_slot: _ChildSlot | None = None
        self.cancelled_job = ""  # a cancel can arrive before the job that it names
        self.sigchld_r, self.sigchld_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self._prev_wakeup_fd = signal.set_wakeup_fd(self.sigchld_w, warn_on_full_buffer=False)
        self._prev_sigchld = signal.signal(signal.SIGCHLD, lambda _s, _f: None)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.ctrl_sock, selectors.EVENT_READ, data="ctrl")
        self.selector.register(self.sigchld_r, selectors.EVENT_READ, data="sigchld")
        if self.cancel_sock is not None:
            self.selector.register(self.cancel_sock, selectors.EVENT_READ, data="cancel")

    def _workspace_in_sys_modules(self) -> bool:
        for mod in tuple(sys.modules.values()):
            if not isinstance(mod, ModuleType):
                continue
            attrs = getattr(mod, "__dict__", {})
            mfile = attrs.get("__file__")
            if mfile:
                try:
                    if Path(mfile).resolve().is_relative_to(self.workspace):
                        return True
                except (OSError, ValueError):
                    pass
            for p in attrs.get("__path__") or ():
                try:
                    if Path(p).resolve().is_relative_to(self.workspace):
                        return True
                except (OSError, ValueError):
                    pass
        return False

    def _drain_sigchld(self) -> set[int]:
        while True:
            try:
                if not os.read(self.sigchld_r, 4096):
                    break
            except BlockingIOError:
                break
            except OSError:
                break
        reaped: set[int] = set()
        while True:
            try:
                pid, _status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            except OSError:
                break
            if pid <= 0:
                break
            reaped.add(pid)
        for attr in ("repl_slot", "pytest_slot"):
            slot = getattr(self, attr)
            if slot is not None and slot.pid in reaped:
                try:
                    slot.sock.close()
                except OSError:
                    pass
                setattr(self, attr, None)
        return reaped

    def _reap_slot(self, attr: str) -> None:
        slot: _ChildSlot | None = getattr(self, attr)
        if slot is None:
            return
        setattr(self, attr, None)
        try:
            os.killpg(slot.pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.kill(slot.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            os.waitpid(slot.pid, 0)
        except ChildProcessError:
            pass
        except OSError:
            pass
        try:
            slot.sock.close()
        except OSError:
            pass

    def _preflight_pid_headroom(self) -> dict[str, Any] | None:
        headroom = read_pids_headroom(self.cgroup_dir)
        if headroom is None:
            return None
        if headroom < 8 and self.repl_slot is not None and not self.repl_slot.busy:
            self._reap_slot("repl_slot")
            headroom = read_pids_headroom(self.cgroup_dir)
        if headroom is not None and headroom < 4:
            return {
                "status": "pid_pressure",
                "job_id": None,
                "stdout": "",
                "stderr": "",
                "error": {
                    "type": "PidPressure",
                    "message": f"PID headroom ({headroom}) below fork threshold (4)",
                    "tb": "",
                },
                "blobs_created": [],
                "duration_ms": 0,
                "repl_restarted": False,
            }
        return None

    def _fork_worker(self, kind: str, revision: str, init_req: dict[str, Any] | None = None) -> _ChildSlot:
        assert threading.active_count() == 1, f"ForkServer must be single-threaded (got {threading.active_count()})"
        assert not self._workspace_in_sys_modules(), "Workspace module leaked into parent sys.modules"

        sys.stdout.flush()
        sys.stderr.flush()

        parent_end, child_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        sibling = self.pytest_slot if kind == "repl" else self.repl_slot
        keep_fds = {child_end.fileno()}

        pid = os.fork()
        if pid == 0:
            try:
                os.setpgid(0, 0)
                signal.set_wakeup_fd(-1)
                for sig in (signal.SIGCHLD, signal.SIGALRM, signal.SIGTERM, signal.SIGINT):
                    signal.signal(sig, signal.SIG_DFL)
                parent_end.close()
                if sibling is not None:
                    sibling.sock.close()
                try:
                    self.ctrl_sock.close()
                except OSError:
                    pass
                if self.cancel_sock is not None:
                    try:
                        self.cancel_sock.close()
                    except OSError:
                        pass
                try:
                    self.selector.close()
                except OSError:
                    pass
                _close_unrelated_fds(keep_fds)

                os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
                sys.dont_write_bytecode = True
                src = self.workspace / "src"
                for p in (self.workspace, src):
                    if p.is_dir():
                        sp = str(p)
                        if sp in sys.path:
                            sys.path.remove(sp)
                        sys.path.insert(0, sp)
                _hide_own_package()

                if kind == "repl":
                    _run_repl_child(child_end, self.workspace, self.skills, self.run_dir, self.host_socket, revision)
                else:
                    assert init_req is not None
                    _run_pytest_child(child_end, self.workspace, self.run_dir, init_req)
            except BaseException:
                try:
                    traceback.print_exc(file=sys.stderr)
                    sys.stderr.flush()
                except BaseException:
                    pass
            finally:
                try:
                    child_end.close()
                except OSError:
                    pass
                os._exit(0)

        child_end.close()
        try:
            os.setpgid(pid, pid)
        except OSError:
            pass
        return _ChildSlot(pid=pid, pgid=pid, sock=parent_end, rev=revision, busy=False)

    @staticmethod
    def _cancelled_response(job_id: str | None) -> dict[str, Any]:
        return {
            "status": "error", "job_id": job_id, "stdout": "", "stderr": "",
            "error": {"type": "ExecutionCancelled", "message": "Execution cancelled", "tb": ""},
            "blobs_created": [], "duration_ms": 0, "repl_restarted": False,
        }

    def _await_slot_response(
        self,
        slot_attr: str,
        slot: _ChildSlot,
        timeout_sec: float,
        job_id: str | None,
    ) -> dict[str, Any]:
        slot.busy = True
        self.selector.register(slot.sock, selectors.EVENT_READ, data="slot")
        deadline = time.monotonic() + max(0.2, float(timeout_sec))
        asked = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 and slot_attr == "repl_slot" and not asked:
                    asked = True  # its output and finished test runs are worth a moment
                    deadline += STOP_GRACE
                    with contextlib.suppress(OSError):
                        os.kill(slot.pid, signal.SIGUSR2)
                    continue
                if remaining <= 0:
                    self._reap_slot(slot_attr)
                    return {
                        "status": "timeout",
                        "job_id": job_id,
                        "stdout": "",
                        "stderr": "",
                        "error": {
                            "type": "ExecutionTimeout",
                            "message": f"Execution exceeded {timeout_sec}s timeout",
                            "tb": "",
                        },
                        "blobs_created": [],
                        "duration_ms": round(float(timeout_sec) * 1000),
                        "repl_restarted": False,
                    }
                events = self.selector.select(timeout=remaining)
                for key, _mask in events:
                    if key.data == "sigchld":
                        reaped = self._drain_sigchld()
                        if slot.pid in reaped:
                            if asked:
                                deadline = 0.0
                                break
                            return {
                                "status": "error",
                                "job_id": job_id,
                                "stdout": "",
                                "stderr": "",
                                "error": {
                                    "type": "ChildCrashed",
                                    "message": "Worker child exited unexpectedly",
                                    "tb": "",
                                },
                                "blobs_created": [],
                                "duration_ms": 0,
                                "repl_restarted": False,
                            }
                    elif key.data == "cancel":
                        assert self.cancel_sock is not None
                        cmsg = recv_frame(self.cancel_sock)
                        if cmsg is not None and cmsg.get("op") == "cancel":
                            send_frame(self.cancel_sock, {"status": "ok"})
                            self.cancelled_job = str(cmsg.get("job_id") or "")
                            if slot_attr == "repl_slot" and self.cancelled_job and job_id and self.cancelled_job != job_id:
                                continue  # meant for another job, which is over or has not started yet
                            self._reap_slot(slot_attr)
                            return self._cancelled_response(job_id)
                    elif key.data == "slot":
                        try:
                            resp = recv_frame(slot.sock)
                        except (OSError, EOFError, ValueError):
                            resp = None
                        if resp is None and asked:
                            deadline = 0.0
                            break
                        if resp is None:
                            self._reap_slot(slot_attr)
                            return {
                                "status": "error",
                                "job_id": job_id,
                                "stdout": "",
                                "stderr": "",
                                "error": {
                                    "type": "ChildCrashed",
                                    "message": "Worker child closed IPC socket",
                                    "tb": "",
                                },
                                "blobs_created": [],
                                "duration_ms": 0,
                                "repl_restarted": False,
                            }
                        if resp.get("status") == "timeout":
                            self._reap_slot(slot_attr)
                        return resp
        finally:
            slot.busy = False
            try:
                self.selector.unregister(slot.sock)
            except (KeyError, ValueError):
                pass

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        self._drain_sigchld()
        op = req.get("op")
        if op == "ping":
            return {
                "status": "ok",
                "fork_worker": True,
                "active_threads": threading.active_count(),
                "repl_pid": self.repl_slot.pid if self.repl_slot else None,
            }
        if op in ("reset", "reset_rev"):
            self._reap_slot("repl_slot")
            return {"status": "ok", "job_id": req.get("job_id"), "stdout": "", "stderr": "", "error": None, "blobs_created": [], "duration_ms": 0, "repl_restarted": False}
        if op == "poll" or (op == "cancel" and req.get("job_id") and self.repl_slot is not None and not self.repl_slot.busy):
            if self.repl_slot is None:
                return {
                    "status": "error", "job_id": req.get("job_id"), "stdout": "", "stderr": "",
                    "error": {"type": "ValueError", "message": "Unknown background job", "tb": ""},
                    "blobs_created": [], "duration_ms": 0, "repl_restarted": False,
                }
            send_frame(self.repl_slot.sock, req)
            return self._await_slot_response("repl_slot", self.repl_slot, float(req.get("wait_sec", 15)) + 5.0, req.get("job_id"))
        if op == "cancel":
            self._reap_slot("repl_slot")
            self._reap_slot("pytest_slot")
            return {"status": "ok"}

        revision = str(req.get("workspace_rev", ""))
        timeout_sec = float(req.get("timeout_sec", 30))

        if op == "exec":
            if self.cancelled_job and req.get("job_id") == self.cancelled_job:
                return self._cancelled_response(self.cancelled_job)
            if self.repl_slot is not None and self.repl_slot.rev != revision:
                self._reap_slot("repl_slot")
            if self.repl_slot is None:
                pressure = self._preflight_pid_headroom()
                if pressure is not None:
                    return pressure
                self.repl_slot = self._fork_worker("repl", revision)
            assert self.repl_slot is not None
            try:
                send_frame(self.repl_slot.sock, req)
            except OSError:
                self._reap_slot("repl_slot")
                pressure = self._preflight_pid_headroom()
                if pressure is not None:
                    return pressure
                self.repl_slot = self._fork_worker("repl", revision)
                send_frame(self.repl_slot.sock, req)
            return self._await_slot_response("repl_slot", self.repl_slot, timeout_sec, req.get("job_id"))

        if op == "pytest":
            self._reap_slot("pytest_slot")
            pressure = self._preflight_pid_headroom()
            if pressure is not None:
                return pressure
            self.pytest_slot = self._fork_worker("pytest", revision, init_req=req)
            resp = self._await_slot_response("pytest_slot", self.pytest_slot, float(req.get("timeout", 45)) + 5.0, req.get("job_id"))
            self._reap_slot("pytest_slot")
            return resp

        return {
            "status": "error",
            "job_id": req.get("job_id"),
            "stdout": "",
            "stderr": "",
            "error": {"type": "ValueError", "message": f"Unsupported fork_server op: {op!r}", "tb": ""},
            "blobs_created": [],
            "duration_ms": 0,
            "repl_restarted": False,
        }

    def serve(self) -> None:
        while True:
            events = self.selector.select()
            for key, _mask in events:
                if key.data == "sigchld":
                    self._drain_sigchld()
                elif key.data == "cancel":
                    assert self.cancel_sock is not None
                    msg = recv_frame(self.cancel_sock)
                    if msg is not None and msg.get("op") == "cancel":
                        self.cancelled_job = str(msg.get("job_id") or "")
                        if not self.cancelled_job:  # a named job is over or has not started: keep the variables
                            self._reap_slot("repl_slot")
                            self._reap_slot("pytest_slot")
                        send_frame(self.cancel_sock, {"status": "ok"})
                elif key.data == "ctrl":
                    req = recv_frame(self.ctrl_sock)
                    if req is None or req.get("op") == "shutdown":
                        if req is not None:
                            send_frame(self.ctrl_sock, {"status": "ok"})
                        return
                    resp = self.handle_request(req)
                    send_frame(self.ctrl_sock, resp)
                    break  # it may have read the other events of this list; reading one twice would block forever

    def close(self) -> None:
        self._reap_slot("repl_slot")
        self._reap_slot("pytest_slot")
        try:
            self.selector.close()
        except OSError:
            pass
        try:
            signal.set_wakeup_fd(self._prev_wakeup_fd)
        except (ValueError, OSError):
            pass
        try:
            signal.signal(signal.SIGCHLD, self._prev_sigchld)
        except (ValueError, OSError):
            pass
        for fd in (self.sigchld_r, self.sigchld_w):
            try:
                os.close(fd)
            except OSError:
                pass


class ForkServerClient:
    """Host/daemon-side IPC client managing the dedicated single-threaded ForkServer subprocess."""

    def __init__(self, workspace: Path, skills: Path, run_dir: Path, host_socket: Path) -> None:
        self.ctrl_parent, ctrl_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.cancel_parent, cancel_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self._lock = threading.Lock()
        # Started from the folder of LowForge: from the project's folder, a package `router` of the project would be loaded instead.
        cmd = [
            sys.executable,
            "-m",
            "router.repl.fork_server",
            "--cwd",
            os.getcwd(),
            "--ctrl-fd",
            str(ctrl_child.fileno()),
            "--cancel-fd",
            str(cancel_child.fileno()),
            "--workspace",
            os.path.abspath(workspace),
            "--skills",
            os.path.abspath(skills),
            "--run-dir",
            os.path.abspath(run_dir),
            "--host-socket",
            os.path.abspath(host_socket),
        ]
        self.proc = subprocess.Popen(
            cmd,
            pass_fds=(ctrl_child.fileno(), cancel_child.fileno()),
            close_fds=True,
            cwd=_CODE_ROOT,
        )
        ctrl_child.close()
        cancel_child.close()

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            send_frame(self.ctrl_parent, payload)
            resp = recv_frame(self.ctrl_parent)
            if resp is None:
                raise EOFError("ForkServer exited unexpectedly")
            return resp

    def cancel(self, job_id: str = "") -> None:
        try:
            send_frame(self.cancel_parent, {"op": "cancel", "job_id": job_id})
            recv_frame(self.cancel_parent)
        except OSError:
            pass

    def close(self) -> None:
        try:
            send_frame(self.ctrl_parent, {"op": "shutdown"})
            recv_frame(self.ctrl_parent)
        except OSError:
            pass
        finally:
            for s in (self.ctrl_parent, self.cancel_parent):
                try:
                    s.close()
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ctrl-fd", type=int, required=True)
    parser.add_argument("--cancel-fd", type=int, default=-1)
    parser.add_argument("--cwd", type=Path)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--skills", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--host-socket", type=Path, required=True)
    args = parser.parse_args()
    if args.cwd is not None:
        os.chdir(args.cwd)

    _enable_child_subreaper()
    gc.collect()
    if hasattr(gc, "freeze"):
        gc.freeze()

    ctrl_sock = socket.socket(fileno=args.ctrl_fd)
    cancel_sock = socket.socket(fileno=args.cancel_fd) if args.cancel_fd >= 0 else None
    server = ForkServer(
        ctrl_sock,
        cancel_sock,
        args.workspace,
        args.skills,
        args.run_dir,
        args.host_socket,
    )
    try:
        server.serve()
    finally:
        server.close()
        ctrl_sock.close()
        if cancel_sock is not None:
            cancel_sock.close()


if __name__ == "__main__":
    main()
