"""Bounded, single-frame NDJSON exchanges over Unix domain sockets."""
from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any, Protocol

MAX_FRAME = 4 * 1024 * 1024


class FrameReader(Protocol):
    def readline(self, size: int = -1, /) -> bytes: ...


def read_frame(stream: FrameReader) -> dict[str, Any]:
    frame = stream.readline(MAX_FRAME + 1)
    if not frame.endswith(b"\n") or len(frame) > MAX_FRAME:
        raise ValueError("Expected one bounded NDJSON frame")
    value = json.loads(frame)
    if not isinstance(value, dict):
        raise ValueError("Expected an NDJSON object")
    return value


def encode(value: dict[str, Any]) -> bytes:
    frame = (json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n").encode()
    if len(frame) > MAX_FRAME:
        raise ValueError("NDJSON frame exceeds limit")
    return frame


def exchange(path: Path, request: dict[str, Any], timeout: float) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall(encode(request))
        with connection.makefile("rb") as incoming:
            response = read_frame(incoming)
    if response.get("req_id") != request.get("req_id"):
        raise ValueError("NDJSON response ID does not match")
    return response
