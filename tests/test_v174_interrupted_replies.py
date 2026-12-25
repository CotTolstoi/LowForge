"""A reply that breaks off is retried within the call budget, never applied in part, and its known usage is counted."""
from __future__ import annotations

import json
import socket
import struct
import threading
import time
from contextlib import contextmanager, suppress

import pytest

from router import providers
from router.engine import Engine, validate_project
from router.providers import Cancelled, ProviderError, Router, validate_model
from router.store import Store
from router.telemetry import compute_run_kpis

SSE = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
USAGE = {"prompt_tokens": 100, "completion_tokens": 7}
PRICES = {"input_per_1m_usd": 1.0, "output_per_1m_usd": 1.0}


def event(delta: dict | None = None, finish: str | None = None, **fields) -> bytes:
    choice = {"index": 0, "delta": delta or {}, "finish_reason": finish}
    return b"data: " + json.dumps({"choices": [choice], **fields}).encode() + b"\n\n"


def chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


def body(value: object) -> bytes:
    data = json.dumps(value).encode()
    return f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data


def native(text: str = "{}", **fields) -> bytes:
    return body({"status": "completed", "error": None, "incomplete_details": None, "output": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 100, "output_tokens": 7}, **fields})


ANSWER = {"summary": "s", "actions": [{"type": "edit", "path": "a.py", "old": "return 1", "new": "return 2"}], "finish": True}
PART = event({"content": json.dumps(ANSWER)[:40]})
CLOSE = SSE + b"Connection: close\r\n\r\n"
DONE = CLOSE + event({"content": json.dumps(ANSWER)}) + event(finish="stop", usage=USAGE) + b"data: [DONE]\n\n"
RESET, STALL = object(), object()


@contextmanager
def serve(*replies):
    """Send each scripted reply to one request (the last one repeats); RESET and STALL end a reply abnormally."""
    server = socket.create_server(("127.0.0.1", 0))
    seen: list[dict] = []
    over = threading.Event()
    clients: list[socket.socket] = []
    threads: list[threading.Thread] = []

    def handle(client: socket.socket) -> None:
        with client, client.makefile("rb") as reader:
            length = 0
            while (line := reader.readline()) not in (b"\r\n", b""):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            if not length:
                return
            seen.append(json.loads(reader.read(length)))
            reply = replies[min(len(seen), len(replies)) - 1]
            for part in reply if isinstance(reply, tuple) else (reply,):
                if part is RESET:
                    time.sleep(0.1)
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                elif part is STALL:
                    over.wait(10)
                else:
                    client.sendall(part)

    def accept() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            clients.append(client)
            threads.append(threading.Thread(target=handle, args=(client,), daemon=True))
            threads[-1].start()

    acceptor = threading.Thread(target=accept, daemon=True)
    acceptor.start()
    try:
        yield f"http://127.0.0.1:{server.getsockname()[1]}/v1", seen
    finally:
        over.set()
        for open_socket in (server, *clients):  # closing alone does not wake a thread blocked on the socket
            with suppress(OSError):
                open_socket.shutdown(socket.SHUT_RDWR)
        server.close()
        for thread in (acceptor, *threads):  # other tests in this process need it to be single-threaded
            thread.join(5)


def profile(base: str, **fields) -> dict:
    return validate_model({"id": "p", "name": "p", "model": "m", "base": base, "roles": ["code"], "timeout": 5,
                           "stream": True, "idle_timeout": 1, "pricing": PRICES, **fields})


def fail(reply, **fields) -> tuple[ProviderError, Router]:
    with serve(reply) as (base, seen):
        router = Router([profile(base, **fields)], threading.Event(), lambda line: None)
        try:
            with pytest.raises(ProviderError) as caught:
                router.complete("code", "system", lambda model: "user")
        finally:
            router.close()
        assert len(seen) == 1  # The router never repeats a request by itself.
    return caught.value, router


def available(router: Router) -> bool:
    return router.cooldowns["p"] <= time.monotonic() + 30


@pytest.mark.parametrize("reply", [
    CLOSE + PART,
    SSE + b"Transfer-Encoding: chunked\r\n\r\n" + chunk(PART) + b"40\r\ndata: {",
    (CLOSE + PART, RESET),
    (CLOSE + PART, STALL),
], ids=["closed", "chunk cut", "reset", "stalled"])
def test_dropped_stream_is_retryable_and_marked_as_unpriced(reply) -> None:
    error, router = fail(reply)
    assert error.retryable and available(router)
    metric = router.metrics["requests"][0]
    assert metric["usage_missing"] and metric["input_tokens"] is None and "_usage" not in metric
    assert compute_run_kpis({"model_metrics": router.metrics})["requests_usage_missing"] == 1


def test_cost_limit_counts_an_estimate_for_replies_without_usage() -> None:
    _, router = fail((CLOSE + PART, RESET), pricing=PRICES)
    assert router.cost_usd == 0  # the report stays exact
    assert router.unreported_cost_usd > 0
    _, router = fail((CLOSE + event({"content": "x"}, usage=USAGE), RESET), pricing=PRICES)
    assert router.cost_usd > 0 and router.unreported_cost_usd == 0


def test_usage_reported_before_the_drop_is_counted_once() -> None:
    error, router = fail(CLOSE + event({"content": "{"}, usage={"prompt_tokens": 100, "completion_tokens": 1})
                         + event({"content": "\""}, usage=USAGE))
    assert error.retryable
    assert router.usage["input_tokens"] == 100 and router.usage["output_tokens"] == 7
    assert router.cost_usd == pytest.approx(107e-6) and "usage_missing" not in router.metrics["requests"][0]


def test_finished_stream_without_done_is_complete() -> None:
    with serve(DONE.removesuffix(b"data: [DONE]\n\n")) as (base, _):
        router = Router([profile(base)], threading.Event(), lambda line: None)
        assert router.complete("code", "system", lambda model: "user")[0]["finish"] is True
        router.close()
    assert router.usage["output_tokens"] == 7


@pytest.mark.parametrize("finish", ["insufficient_system_resource", "aborted", "error"])
@pytest.mark.parametrize("stream", [True, False])
def test_reply_interrupted_by_the_provider_is_not_applied(finish, stream) -> None:
    content = json.dumps(ANSWER)  # Parses, yet more actions could have followed.
    reply = (CLOSE + event({"content": content}) + event(finish=finish, usage=USAGE) + b"data: [DONE]\n\n" if stream else
             body({"choices": [{"message": {"content": content}, "finish_reason": finish}], "usage": USAGE}))
    error, router = fail(reply, stream=stream)
    assert error.kind == "interrupted_reply" and error.retryable and available(router)
    assert router.usage["input_tokens"] == 100


@pytest.mark.parametrize("error,retryable,waits", [
    ({"message": "busy"}, True, False),
    ("busy", True, False),
    ({"code": 502, "message": "Provider disconnected unexpectedly"}, True, False),
    ({"code": "server_error", "message": "x"}, True, False),
    ({"type": "server_error", "code": None}, True, False),
    ({"code": "429"}, True, True),
    ({"code": "rate_limit_exceeded"}, True, True),
    ({"type": "overloaded_error"}, True, True),
    ({"code": 400}, False, False),
    ({"type": "invalid_request_error", "code": None}, False, False),
    ({"type": "insufficient_quota", "code": 429}, False, False),
    ({"code": "bio_policy"}, False, False),
    ({"code": "failed_to_download_image"}, False, False),
    ({"code": "data_residency_mismatch"}, False, False),
])
def test_upstream_error_codes(error, retryable, waits) -> None:
    result = providers.upstream_error(error)
    assert result[0] is retryable and bool(result[1]) is waits and result[1] <= 30


def test_stream_error_event_follows_its_code() -> None:
    head = CLOSE + PART
    error, router = fail(head + event(finish="error", error={"code": 502, "message": "Provider disconnected"}))
    assert error.kind == "stream_error" and error.retryable and available(router)
    error, router = fail(head + b'data: {"error":{"type":"invalid_request_error"}}\n\n')
    assert not error.retryable and not available(router)


@pytest.mark.parametrize("fields,kind,retryable", [
    ({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}, "output_limit", True),
    ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}, "refusal", False),
    ({"status": "failed", "error": {"code": "server_error", "message": "x"}}, "response_failed", True),
    ({"status": "failed", "error": {"code": "rate_limit_exceeded", "message": "x"}}, "response_failed", True),
    ({"status": "failed", "error": {"code": "invalid_prompt", "message": "x"}}, "invalid_prompt", False),
    ({"status": "failed", "error": {"code": "bio_policy", "message": "x"}}, "response_failed", False),
    ({"output": [{"type": "reasoning", "summary": []}]}, "ambiguous_response", True),
])
def test_responses_failures_block_the_model_only_when_permanent(fields, kind, retryable) -> None:
    error, router = fail(native(**fields), stream=False, api_protocol="responses")
    assert (error.kind, error.retryable) == (kind, retryable)
    assert router.usage["input_tokens"] == 100 and router.usage["output_tokens"] == 7
    if kind not in ("invalid_prompt", "refusal"):
        assert available(router) is retryable


def test_stop_during_a_stream_keeps_known_usage_and_sends_nothing_more() -> None:
    with serve((CLOSE + event({"content": "{"}, usage=USAGE), STALL)) as (base, seen):
        stop = threading.Event()
        router = Router([profile(base, idle_timeout=5)], stop, lambda line: None)
        threading.Timer(0.5, lambda: (stop.set(), router.close())).start()
        with pytest.raises(Cancelled):
            router.complete("code", "system", lambda model: "user")
        time.sleep(0.5)
        assert len(seen) == 1
    assert router.usage["output_tokens"] == 7 and router.metrics["requests"][0]["status"] == "cancelled"


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr("router.engine.random.uniform", lambda low, high: low)
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.py").write_text("def value():\n    return 1\n")

    def start(*replies, stop_after: float | None = None, **fields) -> tuple[dict, list, str]:
        with serve(*replies) as (base, seen):
            store = Store(tmp_path / "data")
            engine = Engine(store)
            try:
                store.put("project", validate_project({
                    "id": "p", "name": "p", "goal": "Return 2", "root": str(root), "commands": "{python} -c \"import a\"",
                    "review": False, "model_preflight": False, "command_sandbox": "none", **fields}, store.folder))
                store.put("model", profile(base, roles=["code"]))
                run_id = engine.start("p")["id"]
                if stop_after is not None:
                    time.sleep(stop_after)
                    engine.close()
                engine.thread.join(20)
                time.sleep(0.5 if stop_after is not None else 0)
                return store.get("run", run_id), seen, (root / "a.py").read_text()
            finally:
                engine.close()
                store.close()

    return start


def test_run_survives_one_dropped_stream(run) -> None:
    result, seen, source = run(CLOSE + PART, DONE)
    assert result["status"] == "done", result.get("error")
    assert len(seen) == result["calls"] == 2 and "return 2" in source
    assert result["usage"]["input_tokens"] == 100 and result["kpis"]["requests_usage_missing"] == 1


def test_retries_of_dropped_streams_are_bounded(run) -> None:
    result, seen, source = run(CLOSE + PART)
    assert result["status"] == "failed" and result["termination_kind"] == "incomplete_stream"
    assert len(seen) == 3 and "return 1" in source


def test_retries_stay_inside_the_call_budget(run) -> None:
    result, seen, _ = run(CLOSE + PART, max_calls=2)
    assert result["status"] == "failed" and len(seen) == 2


def test_no_retry_after_the_run_was_stopped(run) -> None:
    result, seen, source = run((CLOSE + PART, STALL), stop_after=0.6)
    assert result["status"] == "stopped" and len(seen) == 1 and "return 1" in source
