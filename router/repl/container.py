"""Own the lifecycle of a network-isolated REPL container."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from .client import ReplClient

DEFAULT_REPL_IMAGE = "lowforge-repl:1.6-wsl"


class ReplContainer:
    def __init__(self, workspace: Path, skills: Path, session: Path, image: str = DEFAULT_REPL_IMAGE):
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

    @staticmethod
    def _mount(source: Path, target: str, readonly: bool = False) -> str:
        if any(char in str(source) for char in ',\r\n"'):
            raise ValueError("Unsupported Docker bind mount path")
        return f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")

    def start(self) -> None:
        uid, gid = self.sandbox_ids
        args = ["docker", "run", "--detach", "--init", "--pull=never",
                "--name", self.name, "--network=none", "--pids-limit=64", "--memory=1g",
                "--cpus=2", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--user", f"{uid}:{gid}",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
                "--env", "PYTHONPYCACHEPREFIX=/tmp/lf_run/pycache",
                "--mount", self._mount(self.workspace, "/workspace", True),
                "--mount", self._mount(self.skills, "/skills", True),
                "--mount", self._mount(self.sockets, "/run/lf"),
                "--mount", self._mount(self.artifacts, "/tmp/lf_run"),
                self.image]
        launch = subprocess.run(args, capture_output=True, text=True, timeout=30)
        if launch.returncode:
            subprocess.run(["docker", "rm", "--force", self.name], capture_output=True, timeout=10)
            raise RuntimeError("Could not start REPL container: " + launch.stderr.strip()[-1500:])
        self.started = True
        try:
            self._ready()
        except BaseException:
            self.close()
            raise

    def _ready(self) -> None:
        deadline = time.monotonic() + 10
        failure: Exception | None = None
        while time.monotonic() < deadline:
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
        except OSError:
            inspect = subprocess.run(["docker", "inspect", "--format={{.State.Running}}", self.name],
                                     capture_output=True, text=True, timeout=10, check=True)
            if inspect.stdout.strip() != "false":
                raise
            subprocess.run(["docker", "start", self.name], capture_output=True, check=True, timeout=30)
            self._ready()
            return {"status": "error", "job_id": None, "stdout": "", "stderr": "",
                    "error": {"type": "ReplRestarted", "message": "Daemon restarted. Retry the inspection if needed.",
                              "tb": ""}, "blobs_created": [], "duration_ms": 0, "repl_restarted": True}

    def close(self) -> None:
        if self.started:
            subprocess.run(["docker", "rm", "--force", self.name], capture_output=True, check=True, timeout=20)
            self.started = False

    def release_sockets(self) -> None:
        self._socket_dir.cleanup()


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
