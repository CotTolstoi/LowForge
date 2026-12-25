"""Host API for the persistent inspection runtime."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from .wire import exchange


class ReplClient:
    def __init__(self, path: Path):
        self.path = path
        self.check_stop: Callable[[], None] | None = None

    def request(self, op: str, *, workspace_rev: str = "", code: str = "",
                timeout_sec: int = 30, background: bool = False, job_id: str = "",
                wait_sec: int = 15) -> dict[str, Any]:
        if type(timeout_sec) is not int or not 1 <= timeout_sec <= 120:
            raise ValueError("timeout_sec must be an integer between 1 and 120")
        if type(wait_sec) is not int or not 0 <= wait_sec <= 60:
            raise ValueError("wait_sec must be an integer between 0 and 60")
        return exchange(self.path, {"req_id": uuid4().hex, "op": op, "code": code,
                                    "timeout_sec": timeout_sec, "background": background,
                                    "workspace_rev": workspace_rev,
                                    "job_id": job_id, "wait_sec": wait_sec},
                        timeout=(timeout_sec if op == "exec" and not background
                                 else wait_sec if op in {"poll", "cancel"} else 3) + 5,
                        check_stop=self.check_stop)
