"""Unreliable servers and weak models: recoverable replies are recovered, broken ones give a clear retryable error."""
from __future__ import annotations

import contextlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from router.config import load_config
from router.engine import retry_delay
from router.providers import ProviderError, Router, request, validate_model
from router.redaction import redact
from router.repl.tool_registry import ToolHistory

READ = json.dumps({"paths": ["a.py"]})


def reply(status: str = "200 OK", body: object = None) -> bytes:
    data = json.dumps(body).encode()
    return f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data


def message(finish: str = "tool_calls", **fields) -> dict:
    return {"model": "m", "usage": {"prompt_tokens": 10, "completion_tokens": 1}, "choices": [
        {"message": {"role": "assistant", "content": None, **fields}, "finish_reason": finish}]}


def call(name: str = "read_files", arguments: object = READ, call_id: str = "c1") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def stream(*deltas: dict) -> bytes:
    events = [{"choices": [{"index": 0, "delta": delta}]} for delta in deltas]
    events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    return (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
            + b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events) + b"data: [DONE]\n\n")


@pytest.fixture
def ask():
    servers, threads = [], []

    def run(raw: bytes, **profile) -> dict:
        server = socket.create_server(("127.0.0.1", 0))
        servers.append(server)

        def serve() -> None:
            while True:
                try:
                    client, _ = server.accept()
                except OSError:
                    return
                with client, client.makefile("rb") as reader:
                    length = 0
                    while (line := reader.readline()) not in (b"\r\n", b""):
                        if line.lower().startswith(b"content-length:"):
                            length = int(line.split(b":")[1])
                    reader.read(length)
                    client.sendall(raw)

        threads.append(threading.Thread(target=serve, daemon=True))
        threads[-1].start()
        router = Router([validate_model({
            "id": "p", "name": "p", "model": "m", "base": f"http://127.0.0.1:{server.getsockname()[1]}/v1",
            "roles": ["code"], "timeout": 5, "code_protocol": "native", **profile})], threading.Event(), lambda line: None)
        try:
            return router.complete("code", "system", lambda model: "user", tool_history=ToolHistory())[0]
        finally:
            router.close()

    yield run
    for server in servers:
        with contextlib.suppress(OSError):  # closing alone does not wake accept()
            server.shutdown(socket.SHUT_RDWR)
        server.close()
    for thread in threads:  # other tests in this process need it to be single-threaded
        thread.join(5)


@pytest.mark.parametrize("raw", [
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n{\"choices\"",
    b"<html>bad</html>\r\n\r\n",
    reply(body=[1, 2]),
    reply(body={"choices": [None]}),
])
def test_broken_replies_are_retryable_provider_errors(ask, raw) -> None:
    with pytest.raises(ProviderError) as error:
        ask(raw)
    assert error.value.retryable


def test_error_body_with_http_200_is_reported(ask) -> None:
    with pytest.raises(ProviderError, match="Unexpected endpoint"):
        ask(reply(body={"error": "Unexpected endpoint or method"}))


def test_gemini_retry_delay_is_respected(ask) -> None:
    body = [{"error": {"code": 429, "message": "quota " * 500, "status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7.5s"}]}}]
    with pytest.raises(ProviderError) as error:
        ask(reply("429 Too Many Requests", body))
    assert error.value.retry_after == 8


def test_overloaded_server_gets_time_to_recover() -> None:
    assert retry_delay(1, 0, overloaded=True) >= 7.5 and retry_delay(2, 0, overloaded=True) >= 15
    assert retry_delay(1, 3, overloaded=True) == 3
    assert retry_delay(1) < 1


@pytest.mark.parametrize("fields", [
    {"tool_calls": [call(arguments='{"paths": ["a.py"],\n "grep_pattern": "x\ty"}')]},
    {"tool_calls": [call(arguments={"paths": ["a.py"]})]},
    {"finish": "stop", "content": '<tool_call>\n{"name": "read_files", "arguments": {"paths": ["a.py"]}}\n</tool_call>'},
])
def test_unusual_but_complete_tool_calls_are_accepted(ask, fields) -> None:
    answer = ask(reply(body=message(**fields)))
    assert answer["_repl_tool"] == "read_files" and answer["_repl_args"]["paths"] == ["a.py"]


def test_null_optional_arguments_use_the_defaults(ask) -> None:
    answer = ask(reply(body=message(tool_calls=[call("py_repl", '{"code": "1", "timeout_sec": null}')])))
    assert answer["_repl_args"] == {"code": "1", "timeout_sec": 30, "background": False}


@pytest.mark.parametrize("text", [
    "<function=read_files><parameter=paths>a.py</parameter></function>",
    "[TOOL_CALLS][{}] [TOOL_CALLS][{}]",
])
def test_unparsed_tool_markup_is_not_taken_for_a_finished_answer(ask, text) -> None:
    with pytest.raises(ProviderError):
        ask(reply(body=message("stop", content=text)))


def test_parallel_calls_with_one_id_stay_separate(ask) -> None:
    body = message(tool_calls=[call(), call(arguments=json.dumps({"paths": ["b.py"]}))])
    calls = ask(reply(body=body), parallel_tool_calls=True)["_repl_calls"]
    assert len({item["id"] for item in calls}) == 2


@pytest.mark.parametrize("index", [{}, {"index": 0}])
def test_streamed_parallel_calls_without_distinct_indexes_stay_separate(ask, index) -> None:
    raw = stream({"tool_calls": [{**call(), **index}]},
                 {"tool_calls": [{**call(arguments=json.dumps({"paths": ["b.py"]}), call_id="c2"), **index}]})
    calls = ask(raw, stream=True, parallel_tool_calls=True)["_repl_calls"]
    assert [item["args"]["paths"] for item in calls] == [["a.py"], ["b.py"]]


def test_streamed_arguments_in_fragments_are_joined(ask) -> None:
    raw = stream({"tool_calls": [{**call(arguments=READ[:5]), "index": 0}]},
                 {"tool_calls": [{"index": 0, "function": {"name": "read_files", "arguments": READ[5:]}}]})
    assert ask(raw, stream=True)["_repl_args"]["paths"] == ["a.py"]


def test_redaction_masks_keys_and_keeps_code() -> None:
    key = "sk-" + "a1B2" * 8
    for text in (f"DEEPSEEK_API_KEY={key}", json.dumps({"api_key": key}), f"using {key} now", "AIza" + "x" * 35):
        assert key not in redact(text) and "x" * 35 not in redact(text)
    for code in ("password = get_password(request)", "sk-learn is installed", "task-force-alpha-bravo-charlie-delta"):
        assert redact(code) == code


def test_config_saved_with_a_byte_order_mark_loads(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('schema_version = 1\n[providers.p]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "m"\n'
                    'allow_insecure_http = true\n', encoding="utf-8-sig")
    assert load_config(path)["providers"]["p"]["max_input_tokens"] == 128_000


def test_a_key_from_a_file_with_windows_line_ends_works() -> None:
    seen = []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            seen.append(self.headers["Authorization"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data": []}')

    server = HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.handle_request, daemon=True).start()
    assert request(f"http://127.0.0.1:{server.server_port}/v1", "/models", key="invented-key\r") == {"data": []}
    server.server_close()
    assert seen == ["Bearer invented-key"]
