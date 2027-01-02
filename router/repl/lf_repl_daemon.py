"""Serve one persistent Python namespace over a local Unix socket."""
from __future__ import annotations

import argparse
import ast
import contextlib
import importlib
import io
import os
import queue
import signal
import socketserver
import sys
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

from ..schemas import flag_enabled
from .ast_tools import AstTools
from .blob_store import BlobStore
from .fork_server import ExecutionTimeout, ForkServerClient
from .ingress import admit
from .lsp_tools import LspTools, Rpc
from .mcp_tools import McpTools
from .skills import Skills
from .test_tools import TestTools
from .wire import encode, exchange, read_frame


def watch_host(host_socket: Path, *, interval: float = 20, strikes: int = 3) -> None:
    """Return once the LowForge process that owns this sandbox is gone for good.

    The kernel refuses connections to a Unix socket whose listener has died, and only then: a host that is idle,
    busy, stopped or suspended still accepts them. A socket that never answered proves nothing, because some
    platforms cannot reach the host from inside a container.
    """
    seen, missing = False, 0
    while missing < strikes:
        try:
            exchange(host_socket, {"op": "ping", "args": {}}, 20)
            seen, missing = True, 0
        except (ConnectionRefusedError, FileNotFoundError):
            missing += seen
        except (OSError, ValueError):
            missing = 0
        time.sleep(interval)


class ExecutionCancelled(BaseException):
    """The active REPL job was cancelled."""


def owns_container() -> bool:
    """Whether this container was started for this daemon: only then is every other process in it ours.

    LowForge can also run inside a container that somebody uses for other things, for example when its own tests run there.
    """
    if not Path("/.dockerenv").exists() or 1 not in (os.getpid(), os.getppid()):
        return False
    try:
        return b"router.repl.lf_repl_daemon" in Path("/proc/1/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False


@dataclass
class Job:
    request: dict[str, Any]
    id: str = field(default_factory=lambda: uuid4().hex)
    done: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    result: dict[str, Any] = field(default_factory=dict)


class Daemon:
    def __init__(self, workspace: Path, skills: Path, run_dir: Path, host_socket: Path,
                 *, fork_client: ForkServerClient | None = None):
        self.workspace = workspace.resolve()
        self.blobs = BlobStore(run_dir / "blobs.db")
        self.ast_tools = AstTools(workspace)
        self.tests = TestTools(workspace, run_dir, self.blobs)
        self.rpc = Rpc(host_socket)
        self.sdk = ModuleType("lf", "LowForge REPL SDK")
        self.sdk.__dict__.update(ast=self.ast_tools, test=self.tests, blobs=self.blobs, skills=Skills(skills),
                                 lsp=LspTools(self.rpc), mcp=McpTools(self.rpc))
        self.namespace: dict[str, Any] = {"lf": self.sdk, "__name__": "__lf_repl__"}
        self.workspace_revision: str | None = None
        self.fork_client = fork_client
        self.queue: queue.Queue[Job] = queue.Queue(maxsize=16)
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.active: Job | None = None

    @staticmethod
    def response(status: str, **values: Any) -> dict[str, Any]:
        return {"status": status, "job_id": None, "stdout": "", "stderr": "", "error": None,
                "blobs_created": [], "duration_ms": 0, "repl_restarted": False, **values}

    def _in_workspace(self, path: Any) -> bool:
        if not isinstance(path, (str, os.PathLike)) or not path:
            return False
        try:
            return Path(path).resolve().is_relative_to(self.workspace)
        except (OSError, RuntimeError, ValueError):
            return False

    def _reset_workspace_imports(self, revision: str) -> None:
        importlib.invalidate_caches()
        stale = []
        for name, module in tuple(sys.modules.items()):
            if not isinstance(module, ModuleType) or module is self.sdk:
                continue
            attributes = vars(module)
            if (self._in_workspace(attributes.get("__file__"))
                    or any(self._in_workspace(path) for path in attributes.get("__path__") or ())):
                stale.append(name)
        # Resolve namespace package paths while their parent modules are still registered.
        for name in stale:
            sys.modules.pop(name, None)
        self.namespace = {"lf": self.sdk, "__name__": "__lf_repl__"}
        self.workspace_revision = revision

    def _kill_strays(self) -> None:
        """Kill what a dead worker left behind: pytest runs in its own session, so killpg does not reach it."""
        assert self.fork_client is not None
        keep = {1, os.getpid(), self.fork_client.proc.pid}
        if not owns_container():
            return
        for name in os.listdir("/proc"):
            if name.isdigit() and int(name) not in keep:
                try:
                    os.kill(int(name), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

    def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        if op == "ping":
            return self.response("ok", fork_worker=self.fork_client is not None)
        if op in {"poll", "cancel"}:
            wait = request.get("wait_sec", 15)
            if type(wait) is not int or not 0 <= wait <= 60:
                raise ValueError("Invalid poll wait")
            job_id = request.get("job_id", "")
            if isinstance(job_id, str) and self.tests.has_job(job_id):
                digest = self.tests.poll(job_id, wait, cancel=op == "cancel")
                if digest is None:
                    return self.response("running", job_id=job_id)
                return self.response("ok", job_id=job_id, test_digests=[asdict(digest)],
                                     blobs_created=[digest.full_log_blob_id])
            cancel_fork = False
            with self.lock:
                job = self.jobs.get(job_id)
                if job is not None and op == "cancel":
                    job.cancelled = True
                    cancel_fork = self.fork_client is not None and self.active is job
            if job is None:
                if self.fork_client is not None and isinstance(job_id, str) and job_id:
                    return self.fork_client.request({"op": op, "job_id": job_id, "wait_sec": wait})
                raise ValueError("Unknown background job")
            if cancel_fork and self.fork_client is not None:
                self.fork_client.cancel(job.id)
            if op == "poll":
                job.done.wait(wait)
            if job.done.is_set():
                return job.result
            return self.response("running", job_id=job.id)
        if op not in {"exec", "reset"}:
            raise ValueError("Unsupported REPL operation")
        timeout = request.get("timeout_sec", 30)
        code = request.get("code", "")
        background = request.get("background", False)
        if type(timeout) is not int or not 1 <= timeout <= 120 or type(background) is not bool:
            raise ValueError("Invalid execution parameters")
        if not isinstance(code, str) or len(code) > 100_000:
            raise ValueError("Invalid REPL code")
        job = Job(request)
        with self.lock:
            if background:
                for key, item in list(self.jobs.items()):
                    if len(self.jobs) < 64:
                        break
                    if item.done.is_set():
                        del self.jobs[key]
                if len(self.jobs) >= 64:
                    raise ValueError("Too many outstanding jobs")
                self.jobs[job.id] = job
            try:
                self.queue.put_nowait(job)
            except queue.Full:
                self.jobs.pop(job.id, None)
                raise ValueError("REPL queue is full") from None
        if background:
            return self.response("running", job_id=job.id)
        if not job.done.wait(timeout + 3):
            with self.lock:
                job.cancelled, waiting = True, self.active is not job
            return self.response("timeout", job_id=job.id, error={
                "type": "ReplBusy", "message": "This code did not run: another job is still running. Poll or cancel that job, then retry.",
                "tb": ""} if waiting else {"type": "ExecutionTimeout", "message": "REPL queue deadline exceeded", "tb": ""})
        return job.result

    def run_job(self, job: Job) -> dict[str, Any]:
        request = job.request
        if self.fork_client is not None:
            if job.cancelled:
                return self.response(
                    "error",
                    job_id=job.id,
                    error={"type": "ExecutionCancelled", "message": "Execution cancelled", "tb": ""},
                )
            revision = str(request.get("workspace_rev", ""))
            if self.workspace_revision not in (None, revision):
                self._kill_strays()  # lf.test jobs of the previous revision
            self.workspace_revision = revision
            result = self.fork_client.request({**request, "job_id": job.id})
            if result.get("status") == "timeout" or (result.get("error") or {}).get("type") in (
                    "ChildCrashed", "ExecutionCancelled"):
                self._kill_strays()
            return result
        started = time.monotonic()
        stdout, stderr = io.StringIO(), io.StringIO()
        turn = str(request.get("req_id") or job.id)
        self.rpc.turn_id = turn
        revision = str(request.get("workspace_rev", ""))
        self.tests.turn_id = turn
        self.tests.revision = revision
        self.ast_tools.set_revision(revision)
        result = self.response("ok", job_id=job.id)
        self.tests.completed.clear()
        interval = min(0.1, request.get("timeout_sec", 30))
        deadline = started + request.get("timeout_sec", 30)

        def alarm(signum: int, frame: Any) -> None:
            if job.cancelled:
                raise ExecutionCancelled("Execution cancelled")
            if time.monotonic() >= deadline:
                raise ExecutionTimeout("Execution timed out")

        previous = signal.signal(signal.SIGALRM, alarm)
        try:
            signal.setitimer(signal.ITIMER_REAL, interval, interval)
            if job.cancelled:
                raise ExecutionCancelled("Execution cancelled")
            sys.modules["lf"] = self.sdk
            src = self.workspace / "src"
            for path in (src, self.workspace):
                if path.is_dir() and str(path) not in sys.path:
                    sys.path.insert(0, str(path))
            if self.workspace_revision != revision:
                self._reset_workspace_imports(revision)
            self.namespace["lf"] = self.sdk
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                if request["op"] == "reset":
                    self.namespace = {"lf": self.sdk, "__name__": "__lf_repl__"}
                else:
                    tree = ast.parse(request["code"], filename="<py_repl>")
                    expression = tree.body[-1] if tree.body else None
                    if isinstance(expression, ast.Expr):
                        tree.body.pop()
                        exec(compile(tree, "<py_repl>", "exec", dont_inherit=True), self.namespace)
                        value = eval(compile(ast.Expression(expression.value), "<py_repl>", "eval", dont_inherit=True), self.namespace)
                        if value is not None and not any(value is item for item in self.tests.completed):
                            print(repr(value))
                    else:
                        exec(compile(tree, "<py_repl>", "exec", dont_inherit=True), self.namespace)
        except BaseException as error:
            signal.setitimer(signal.ITIMER_REAL, 0)
            result["status"] = "timeout" if isinstance(error, ExecutionTimeout) else "error"
            trace = admit(traceback.format_exc(), self.blobs, kind="traceback", turn_id=turn)
            result["error"] = {"type": type(error).__name__, "message": str(error)[:400], "tb": trace.text}
            if trace.blob_id:
                result["blobs_created"].append(trace.blob_id)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            admitted = admit(stream.getvalue(), self.blobs, kind=name, turn_id=turn)
            result[name] = admitted.text
            if admitted.blob_id:
                result["blobs_created"].append(admitted.blob_id)
        if self.tests.completed:
            result["test_digests"] = [asdict(digest) for digest in self.tests.completed]
            result["blobs_created"].extend(digest.full_log_blob_id for digest in self.tests.completed)
        result["blobs_created"] = list(dict.fromkeys([*self.blobs.ids_for_turn(turn), *result["blobs_created"]]))
        result["duration_ms"] = round((time.monotonic() - started) * 1000)
        return result

    def _exit_without_host(self) -> None:
        watch_host(self.rpc.path)
        os._exit(0)  # This is the main process of the container, so the container ends with it.

    def serve(self, path: Path) -> None:
        path.unlink(missing_ok=True)
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(5)
                request: dict[str, Any] = {}
                try:
                    request = read_frame(self.rfile)
                    response = daemon.dispatch(request)
                except (ValueError, OSError, TypeError, KeyError) as error:
                    response = daemon.response("error", error={"type": type(error).__name__,
                                                               "message": str(error), "tb": ""})
                try:
                    self.wfile.write(encode({"req_id": request.get("req_id"), **response}))
                except (BrokenPipeError, ConnectionResetError):
                    return

        with socketserver.ThreadingUnixStreamServer(str(path), Handler) as server:
            path.chmod(0o600)
            threading.Thread(target=server.serve_forever, daemon=True, name="lf-repl-ipc").start()
            threading.Thread(target=self._exit_without_host, daemon=True, name="lf-host-watch").start()
            while True:
                job = self.queue.get()
                self.active = job
                try:
                    job.result = self.run_job(job)
                finally:
                    self.active = None
                    job.done.set()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path("/workspace"))
    parser.add_argument("--skills", type=Path, default=Path("/skills"))
    parser.add_argument("--run-dir", type=Path, default=Path("/tmp/lf_run"))
    parser.add_argument("--socket", type=Path, default=Path("/run/lf/repl.sock"))
    args = parser.parse_args()
    os.chdir(args.workspace)
    host_socket = args.socket.with_name("host_rpc.sock")
    # Spawn the single-threaded fork_server zygote BEFORE Daemon creates any threads.
    fork_client: ForkServerClient | None = None
    if os.name == "posix" and flag_enabled("LOWFORGE_FORK_WORKER"):
        fork_client = ForkServerClient(args.workspace, args.skills, args.run_dir, host_socket)
    try:
        Daemon(args.workspace, args.skills, args.run_dir, host_socket, fork_client=fork_client).serve(args.socket)
    finally:
        if fork_client is not None:
            fork_client.close()


if __name__ == "__main__":
    main()
