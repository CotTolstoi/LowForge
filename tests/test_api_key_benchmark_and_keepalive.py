"""Offline regression tests for KV-prefix invariance, HTTP keep-alive reuse, and API-key benchmark CLI."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Thread

import pytest

from benchmarks import run_lowforge
from router.providers import Router, validate_model
from router.repl.tool_registry import ToolHistory
from router.responses import responses_payload
from router.schemas import repl_tool_surface, tool_surface_digest


def test_kv_prefix_stays_byte_identical_across_turns() -> None:
    history = ToolHistory()
    tools = repl_tool_surface()
    model = validate_model({
        "id": "m-prefix",
        "name": "prefix-check",
        "model": "gpt-6-luna",
        "base": "https://api.example.invalid/v1",
        "roles": ["code"],
        "api_protocol": "chat_completions",
        "response_protocol": "native",
        "reasoning_effort": "low",
    })
    seen_chat: list[dict] = []

    def chat_transport(base, route, key, body, timeout):
        seen_chat.append(json.loads(json.dumps(body)))
        call_n = len(seen_chat)
        return {
            "choices": [{
                "message": {
                    "content": None,
                    "tool_calls": [{
                        "id": f"call_{call_n}",
                        "type": "function",
                        "function": {"name": "read_files", "arguments": json.dumps({"paths": ["a.py"]})},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }

    router = Router([model], Event(), lambda _: None, transport=chat_transport)
    try:
        router.complete("code", "SYS_PROMPT", lambda _: "USER_TASK", tool_history=history)
        history.commit(seen_chat[0]["messages"],
                       {"role": "assistant", "content": None, "tool_calls": [
                           {"id": "call_1", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["a.py"]}'}}]},
                       '{"ok":true,"files":{"a.py":"x = 1\\n"}}', native=True, responses=False)
        router.complete("code", "SYS_PROMPT", lambda _: "USER_TASK", tool_history=history)
    finally:
        router.close()

    assert len(seen_chat) == 2
    assert json.dumps(seen_chat[0]["tools"], sort_keys=True) == json.dumps(seen_chat[1]["tools"], sort_keys=True)
    assert json.dumps(tools, sort_keys=True) == json.dumps(seen_chat[0]["tools"], sort_keys=True)
    prefix_len = len(seen_chat[0]["messages"])
    assert seen_chat[1]["messages"][:prefix_len] == seen_chat[0]["messages"]

    # Also verify stateless Responses API wire translation keeps prefix items byte-identical.
    resp_0 = responses_payload({"model": "gpt-6-luna", "messages": seen_chat[0]["messages"], "max_tokens": 1024, "prompt_cache_key": "k-fixed"})
    resp_1 = responses_payload({"model": "gpt-6-luna", "messages": seen_chat[1]["messages"][:prefix_len], "max_tokens": 1024, "prompt_cache_key": "k-fixed"})
    assert json.dumps(resp_0, sort_keys=True) == json.dumps(resp_1, sort_keys=True)


def test_http_keep_alive_reuses_connection_and_closes_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "")
    monkeypatch.setenv("HTTPS_PROXY", "")
    monkeypatch.setenv("ALL_PROXY", "")

    call_count = 0

    class KeepAliveHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            nonlocal call_count
            call_count += 1
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = json.dumps({
                "choices": [{"message": {"content": '{"summary":"ok","finish":true,"actions":[]}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(payload)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
    except OSError as error:
        if getattr(error, "winerror", None) == 10013:
            pytest.skip("Environment denies loopback sockets")
        raise

    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    model = validate_model({
        "id": "m-ka",
        "name": "keepalive-check",
        "model": "deepseek-chat",
        "base": f"http://127.0.0.1:{server.server_port}/v1",
        "roles": ["code"],
        "enabled": True,
        "allow_insecure_http": True,
        "stream": False,
        "response_protocol": "text",
        "timeout": 15,
    })
    router = Router([model], Event(), lambda _: None)
    try:
        router.complete("code", "sys", lambda _: "task1")
        router.complete("code", "sys", lambda _: "task2")
        reqs = router.metrics["requests"]
        assert len(reqs) == 2
        assert reqs[0]["http_client_reused"] is False
        assert reqs[1]["http_client_reused"] is True
        assert router._http_pool._connection is not None
    finally:
        router.close()
        assert router._http_pool._connection is None
        server.shutdown()
        server.server_close()


def test_benchmark_cli_api_key_isolated_audit_and_otel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BENCH_API_KEY", "sk-secret-value-never-log")
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "lowforge-repl:1.6-wsl")
    monkeypatch.setenv("LOWFORGE_FEATURE_LITE", "1")
    monkeypatch.setenv("LOWFORGE_AUDIT_THRESHOLD", "1")

    workspace = tmp_path / "fixture"
    workspace.mkdir()
    (workspace / "task.md").write_text("Fix add(a, b) in calc.py and mul(a, b) in helper.py.\n", encoding="utf-8")
    (workspace / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (workspace / "helper.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
    (workspace / "test_calc.py").write_text(
        "from calc import add\nfrom helper import mul\n\n\ndef test_calc():\n    assert add(2, 3) == 5\n    assert mul(2, 3) == 6\n",
        encoding="utf-8",
    )
    (tmp_path / "manifest.json").write_text(
        json.dumps([{"id": "bench_api_key", "path": str(workspace)}]),
        encoding="utf-8",
    )

    recorded_bodies: list[dict] = []
    auth_headers: list[str] = []

    class MockAPIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            recorded_bodies.append(body)
            auth_headers.append(self.headers.get("Authorization", ""))
            # Role="audit" calls have 0 tools and model == "audit-reviewer"
            if body.get("model") == "audit-reviewer":
                message = {"content": json.dumps({"findings": []})}
                finish_reason = "stop"
                prompt_toks, cached_toks = 400, 0
            else:
                message = {
                    "content": None,
                    "tool_calls": [{
                        "id": "call_submit_1",
                        "type": "function",
                        "function": {
                            "name": "submit_actions",
                            "arguments": json.dumps({
                                "summary": "Fix add and mul",
                                "verify": True,
                                "finish": True,
                                "actions": [
                                    {"type": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"},
                                    {"type": "edit", "path": "helper.py", "old": "return a + b", "new": "return a * b"},
                                ],
                            }),
                        },
                    }],
                }
                finish_reason = "tool_calls"
                prompt_toks, cached_toks = 800, 640
            payload = json.dumps({
                "choices": [{"message": message, "finish_reason": finish_reason}],
                "usage": {
                    "prompt_tokens": prompt_toks,
                    "completion_tokens": 35,
                    "prompt_tokens_details": {"cached_tokens": cached_toks},
                },
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(payload)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockAPIHandler)
    except OSError as error:
        if getattr(error, "winerror", None) == 10013:
            pytest.skip("Environment denies loopback sockets")
        raise

    Thread(target=server.serve_forever, daemon=True).start()
    out_json = tmp_path / "out" / "run.json"
    raw_log = tmp_path / "out" / "raw" / "run.log"
    otel_jsonl = tmp_path / "out" / "otel_genai.jsonl"
    try:
        rc = run_lowforge.main([
            "bench_api_key", str(workspace),
            "--v16-micro",
            "--no-planner",
            "--lite-host-checks",
            "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
            "--allow-insecure-http",
            "--api-key-env", "TEST_BENCH_API_KEY",
            "--api-protocol", "chat_completions",
            "--reasoning-effort", "low",
            "--model", "deepseek-chat",
            "--audit-model", "audit-reviewer",
            "--audit-reasoning-effort", "medium",
            "--output", str(out_json),
            "--raw-log", str(raw_log),
            "--otel-output", str(otel_jsonl),
        ])
    finally:
        server.shutdown()
        server.server_close()

    assert rc == 0
    result = json.loads(out_json.read_text(encoding="utf-8"))
    assert result["status"] == "complete"
    assert result["lite_host_checks"] is True
    assert result["audit_model"] == "audit-reviewer"
    assert result["calls"] == 2
    assert len(recorded_bodies) == 2
    assert recorded_bodies[0]["model"] == "deepseek-chat"
    assert recorded_bodies[1]["model"] == "audit-reviewer"
    assert not recorded_bodies[1].get("tools")
    assert all(h == "Bearer sk-secret-value-never-log" for h in auth_headers)

    otel_rows = [json.loads(line) for line in otel_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert otel_rows[-1]["gen_ai.operation.name"] == "run_summary"
    assert otel_rows[-1]["lowforge.kpis"]["calls"] == 2
    assert otel_rows[-1]["lowforge.kpis"]["audit_false_blocker_rate"] == 0.0
    for artifact in (out_json, raw_log, otel_jsonl):
        assert "sk-secret-value-never-log" not in artifact.read_text(encoding="utf-8")

    assert tool_surface_digest() == "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"
