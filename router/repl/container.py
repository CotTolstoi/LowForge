"""Own the lifecycle of a network-isolated REPL container."""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import build_folders
from .client import ReplClient

DEFAULT_REPL_IMAGE = "lowforge-repl:1.6-wsl"


# PYTHONPYCACHEPREFIX hides the bytecode shipped with the interpreter and site-packages, and workers do not
# write any: link the shipped files into the prefix, then compile the workspace. Hash-checked files are
# ignored as soon as their source changes, whatever its timestamp, so an edit can never load old code.
_WARM_PYCACHE = """
import compileall, os, py_compile, sys, sysconfig
for root in {sysconfig.get_path(name) for name in ("stdlib", "purelib", "platlib")}:
    for folder, _dirs, names in os.walk(root):
        if os.path.basename(folder) == "__pycache__":
            target = sys.pycache_prefix + os.path.dirname(folder)
            os.makedirs(target, exist_ok=True)
            for name in names:
                try:
                    os.symlink(os.path.join(folder, name), os.path.join(target, name))
                except OSError:
                    pass
compileall.compile_dir("/workspace", quiet=2, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
"""


def _docker(*args: str, timeout: int, check: bool = False) -> subprocess.CompletedProcess[str]:
    """Run docker out of reach of the terminal: its Ctrl-C would also interrupt the cleanup of the sandbox."""
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=check,
                          start_new_session=os.name == "posix",
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


class ReplContainer:
    def __init__(self, workspace: Path, skills: Path, session: Path, image: str = DEFAULT_REPL_IMAGE,
                 overlays: dict[str, Path] | None = None):
        self.overlays = overlays or {}  # project files shown to the sandbox with other contents
        self.project_root: Path | None = None  # the original project; its build folders are copied for the sandbox
        self.workspace = workspace.resolve(strict=True)
        self.skills = skills.resolve(strict=True)
        self.session = session.resolve()
        self.image = image
        self.name = "lowforge-repl-" + uuid4().hex
        self._socket_dir = tempfile.TemporaryDirectory(prefix="lf-repl-", dir=os.environ.get("XDG_RUNTIME_DIR"))
        self.sockets = Path(self._socket_dir.name)
        self.artifacts = self.session / "artifacts"
        owner = (os.getuid(), os.getgid()) if os.name == "posix" else (1000, 1000)
        self.sandbox_ids = owner if owner[0] else (1000, 1000)
        for directory in (self.sockets, self.artifacts):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.artifacts / "tmp").mkdir(exist_ok=True, mode=0o700)
        (self.artifacts / "pycache").mkdir(exist_ok=True, mode=0o700)
        (self.artifacts / "obs_archive").mkdir(exist_ok=True, mode=0o700)
        if owner[0] == 0:
            for directory in (
                self.sockets,
                self.artifacts,
                self.artifacts / "tmp",
                self.artifacts / "pycache",
                self.artifacts / "obs_archive",
            ):
                os.chown(directory, *self.sandbox_ids)
        self.client = ReplClient(self.sockets / "repl.sock")
        self.started = False
        self._close_lock = threading.Lock()

    @staticmethod
    def _mount(source: Path, target: str, readonly: bool = False) -> str:
        if any(char in f"{source}{target}" for char in ',\r\n"'):
            raise ValueError("Unsupported Docker bind mount path")
        return f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")

    def _check_stop(self) -> None:
        if self.client.check_stop is not None:
            self.client.check_stop()

    def start(self) -> None:
        self._check_stop()
        uid, gid = self.sandbox_ids
        builds = build_folders.copy(self.project_root, self.workspace, self.session / "builds",
                                    self.sandbox_ids if os.name == "posix" and os.getuid() == 0 else None)
        args = ["run", "--detach", "--init", "--pull=never",
                "--name", self.name, "--network=none", "--pids-limit=256", "--memory=1g",  # a browser needs about 100 threads
                "--cpus=2", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--user", f"{uid}:{gid}",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
                "--env", "PYTHONPYCACHEPREFIX=/tmp/lf_run/pycache",
                "--env", "COVERAGE_FILE=/tmp/lf_run/tmp/.coverage",
                # Hypothesis warns when it cannot write into the project, and some projects turn warnings into errors.
                "--env", "HYPOTHESIS_STORAGE_DIRECTORY=/tmp/lf_run/tmp/.hypothesis",
                # uid 1000 often has no passwd entry in the image, and then getpass.getuser() and GitPython fail.
                "--env", "USER=lowforge", "--env", "LOGNAME=lowforge",
                # Projects that read their version from git cannot be imported here, because the sandbox has no .git folder.
                "--env", "SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0",
                "--mount", self._mount(self.workspace, "/workspace", True),
                *(part for name, source in builds.items() for part in ("--mount", self._mount(source, f"/workspace/{name}"))),
                *(part for name, source in self.overlays.items()
                  for part in ("--mount", self._mount(source, f"/workspace/{name}", True))),
                "--mount", self._mount(self.skills, "/skills", True),
                "--mount", self._mount(self.sockets, "/run/lf"),
                "--mount", self._mount(self.artifacts, "/tmp/lf_run"),
                self.image]
        self._check_stop()
        try:
            launch = _docker(*args, timeout=30)
        except subprocess.TimeoutExpired:
            _docker("rm", "--force", self.name, timeout=20)
            raise
        if launch.returncode:
            _docker("rm", "--force", self.name, timeout=10)
            raise RuntimeError("Could not start REPL container: " + launch.stderr.strip()[-1500:])
        with self._close_lock:
            self.started = True
        try:
            self._ready()
            self._precompile()
        except BaseException:
            self.close()
            raise

    def _precompile(self) -> None:
        """Warm the pycache in the background; without it every new Python process compiles from source."""
        with contextlib.suppress(OSError, subprocess.SubprocessError):  # only an optimisation
            _docker("exec", "--detach", "--env", "PYTHONDONTWRITEBYTECODE=", self.name,
                    "timeout", "120", "nice", "python", "-W", "ignore", "-c", _WARM_PYCACHE, timeout=10)

    def _ready(self) -> None:
        deadline = time.monotonic() + 10
        failure: Exception | None = None
        while time.monotonic() < deadline:
            self._check_stop()
            try:
                if self.client.request("ping").get("status") == "ok":
                    return
            except (OSError, ValueError) as error:
                failure = error
            time.sleep(0.1)
        raise RuntimeError("REPL Unix socket is not reachable through the shared volume") from failure

    def request(self, op: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return self.client.request(op, **kwargs)
        except (OSError, ValueError) as error:  # ValueError: a cut-off or oversized reply
            inspect = _docker("inspect", "--format={{.State.Running}}", self.name, timeout=10, check=True)
            if inspect.stdout.strip() != "false":
                # The sandbox is alive but busy: tell the model instead of losing the whole run.
                return {"status": "timeout", "job_id": None, "stdout": "", "stderr": "",
                        "error": {"type": "ReplBusy", "tb": "", "message":
                                  "The sandbox's answer was cut off or too large. Print less, or run fewer tests at once."
                                  if isinstance(error, ValueError) else
                                  f"The sandbox did not answer in time ({type(error).__name__}). Another job is "
                                  "probably still running; poll or cancel it, then retry."},
                        "blobs_created": [], "duration_ms": 0, "repl_restarted": False}
            self._check_stop()
            _docker("start", self.name, timeout=30, check=True)
            self._ready()
            return {"status": "error", "job_id": None, "stdout": "", "stderr": "",
                    "error": {"type": "ReplRestarted", "message": "Daemon restarted. Retry the inspection if needed.",
                              "tb": ""}, "blobs_created": [], "duration_ms": 0, "repl_restarted": True}

    def close(self) -> None:
        with self._close_lock:
            if self.started:
                _docker("rm", "--force", self.name, timeout=20, check=True)
                self.started = False

    def release_sockets(self) -> None:
        self._socket_dir.cleanup()
        shutil.rmtree(self.session / "builds", ignore_errors=True)


class LazyReplProxy(ReplContainer):
    """Defer Docker container creation/startup until first py_repl call or escalation."""

    def start(self) -> None:
        return

    def ensure_started(self) -> None:
        if not self.started:
            super().start()

    def request(self, op: str, **kwargs: Any) -> dict[str, Any]:
        self.ensure_started()
        return super().request(op, **kwargs)
