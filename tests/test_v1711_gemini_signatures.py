"""Gemini 3 signs its tool calls and answers 400 when a signature does not come back with the next request."""
from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from router.providers import Router, validate_model
from router.repl.tool_registry import ToolHistory
from router.streaming import ChatStream


def signed(call_id: str, path: str, signature: str | None) -> dict:
    call = {"id": call_id, "type": "function",
            "function": {"name": "read_files", "arguments": json.dumps({"paths": [path]})}}
    return call if signature is None else {**call, "extra_content": {"google": {"thought_signature": signature}}}


def stream(*deltas: dict) -> dict:
    parser = ChatStream({}, time.monotonic(), 1000)
    for delta in deltas:
        parser.event(json.dumps({"choices": [{"delta": {"tool_calls": [delta]}}]}).encode())
    parser.event(b'{"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}')
    return parser.result()["choices"][0]["message"]


def test_a_stream_keeps_the_signature_of_each_call() -> None:
    calls = [signed("a", "a.py", "SIGNATURE"), signed("b", "b.py", None)]  # only the first parallel call is signed
    assert stream(*calls)["tool_calls"] == calls


def test_a_signature_may_come_in_a_later_chunk_and_junk_is_ignored() -> None:
    first = {**signed("a", "a.py", None), "index": 0, "extra_content": "junk"}
    late = {"index": 0, "extra_content": {"google": {"thought_signature": "SIGNATURE"}}}
    assert stream(first, late)["tool_calls"] == [signed("a", "a.py", "SIGNATURE")]
    assert "extra_content" not in stream(first)["tool_calls"][0]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_server_that_checks_signatures_accepts_the_next_request(streaming, monkeypatch) -> None:
    calls = [signed("a", "a.py", "SIGNATURE"), signed("b", "b.py", None)]
    returned = []

    class Gemini(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert bool(body.get("stream")) is streaming
            sent = [call for message in body["messages"] for call in message.get("tool_calls") or []]
            returned.append(sent)
            choice = {"index": 0, "finish_reason": "tool_calls"}
            if streaming:
                kind, data = "text/event-stream", "".join("data: " + json.dumps(part) + "\n\n" for part in [
                    {"choices": [{"index": 0, "delta": {"tool_calls": calls}}]}, {"choices": [{**choice, "delta": {}}]}]) + "data: [DONE]\n\n"
            else:
                kind, data = "application/json", json.dumps({"choices": [{**choice, "message": {"role": "assistant", "tool_calls": calls}}]})
            self.send_response(400 if sent and sent != calls else 200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data.encode())

    monkeypatch.setenv("TEST_GEMINI_KEY", "test-key")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gemini)
    Thread(target=server.serve_forever, daemon=True).start()
    profile = validate_model({"id": "g", "name": "g", "model": "gemini-3.5-flash-lite", "base": f"http://127.0.0.1:{server.server_port}/v1",
                              "roles": ["code"], "api_protocol": "chat_completions", "response_protocol": "native",
                              "key_env": "TEST_GEMINI_KEY", "stream": streaming})
    router, history = Router([profile], Event(), lambda _: None), ToolHistory()
    try:
        for _ in range(2):
            answer, _model = router.complete("code", "SYSTEM", lambda _: "TASK", tool_history=history)
            messages, assistant, native, responses = answer["_tool_exchange"]
            history.commit(messages, assistant, [("a", "text a"), ("b", "text b")], native=native, responses=responses)
    finally:
        server.shutdown()
        server.server_close()
    assert returned == [[], calls]
