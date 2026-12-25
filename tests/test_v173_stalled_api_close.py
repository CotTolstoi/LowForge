"""Regression from v1.7.3 Block A: a stalled API response blocked shutdown and lost the run result."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from router.providers import Cancelled, Router
from tests.test_router import model


@pytest.fixture
def stalled_api():
    state = {"requests": 0, "stall_from": 1}
    release, stalled = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            state["requests"] += 1
            if state["requests"] >= state["stall_from"]:
                stalled.set()
                release.wait(20)
                self.close_connection = True
                return
            body = json.dumps({"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1", state, stalled
    release.set()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("stall_from", [1, 2])  # a new connection and a reused keep-alive connection
def test_close_returns_promptly_and_does_not_resend(stalled_api, stall_from):
    base, state, stalled = stalled_api
    state["stall_from"] = stall_from
    stop = threading.Event()
    config = {**model(), "base": base, "timeout": 30, "allow_insecure_http": True}
    router = Router([config], stop, lambda message: None)
    payload = {"model": "x", "messages": [{"role": "user", "content": "hi"}], "stream": False}
    for _ in range(stall_from - 1):
        router._dispatch(router.models[0], "k", payload, {}, "code")
    outcome = []

    def call():
        try:
            router._dispatch(router.models[0], "k", payload, {}, "code")
        except Exception as error:
            outcome.append(type(error))

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    assert stalled.wait(5)
    stop.set()
    started = time.monotonic()
    worker.join(5)
    router.close()
    assert outcome == [Cancelled]
    assert time.monotonic() - started < 2.5
    time.sleep(0.2)
    assert state["requests"] == stall_from
    assert not router._http_pool._lock.locked()
