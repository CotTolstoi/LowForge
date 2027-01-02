"""Bounded, single-frame NDJSON exchanges over Unix domain sockets."""
from __future__ import annotations

import io
import json
import socket
import time
from pathlib import Path
from typing import Any, Callable, Protocol

MAX_FRAME = 16 * 1024 * 1024  # a test run names every test that passed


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


def _receive(connection: socket.socket, timeout: float, check_stop: Callable[[], None]) -> bytes:
    deadline = time.monotonic() + timeout
    connection.settimeout(0.25)
    frame = bytearray()
    while not frame.endswith(b"\n") and len(frame) <= MAX_FRAME:
        check_stop()
        try:
            chunk = connection.recv(65536)
        except TimeoutError:
            if time.monotonic() >= deadline:
                raise
            continue
        if not chunk:
            break
        frame += chunk
    return bytes(frame)


def exchange(path: Path, request: dict[str, Any], timeout: float,
             check_stop: Callable[[], None] | None = None) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall(encode(request))
        if check_stop is None:
            with connection.makefile("rb") as incoming:
                response = read_frame(incoming)
        else:
            response = read_frame(io.BytesIO(_receive(connection, timeout, check_stop)))
    if response.get("req_id") != request.get("req_id"):
        raise ValueError("NDJSON response ID does not match")
    return response
