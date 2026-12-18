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
from router.telemetry import compute_run_kpis, export_otel_jsonl, otel_request_record, response_fields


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


def test_deepseek_reasoning_content_roundtrip_and_kv_prefix() -> None:
    history = ToolHistory()
    model = validate_model({
        "id": "m-ds",
        "name": "deepseek-low",
        "model": "deepseek-flash",
        "base": "https://api.deepseek.com",
        "roles": ["code"],
        "api_protocol": "chat_completions",
        "response_protocol": "native",
        "reasoning_effort": "low",
    })
    seen_bodies: list[dict] = []

    def chat_transport(base, route, key, body, timeout):
        assert base == "https://api.deepseek.com/v1"
        assert route == "/chat/completions"
        seen_bodies.append(json.loads(json.dumps(body)))
        call_n = len(seen_bodies)
        if call_n == 1:
            return {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "step 1 thought",
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read_files", "arguments": json.dumps({"paths": ["a.py"]})},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
            }
        if call_n == 2:
            return {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "step 2 parallel thought",
                        "tool_calls": [
                            {"id": "call_2", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["b.py"]})}},
                            {"id": "call_3", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["c.py"]})}},
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
            }
        return {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "step 3 finish",
                    "tool_calls": [{
                        "id": "call_4",
                        "type": "function",
                        "function": {"name": "submit_actions", "arguments": json.dumps({"summary": "done", "actions": [], "finish": True})},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }

    router = Router([model], Event(), lambda _: None, transport=chat_transport)
    try:
        ans1, _ = router.complete("code", "SYS_PROMPT", lambda _: "USER_TASK", tool_history=history)
        msgs1, exch1, nat1, resp1 = ans1["_tool_exchange"]
        history.commit(msgs1, exch1, '{"ok":true,"files":{"a.py":"x = 1\\n"}}', native=nat1, responses=resp1)

        ans2, _ = router.complete("code", "SYS_PROMPT", lambda _: "USER_TASK", tool_history=history)
        msgs2, exch2, nat2, resp2 = ans2["_tool_exchange"]
        history.commit(
            msgs2,
            exch2,
            [("call_2", '{"ok":true,"files":{"b.py":"y = 2\\n"}}'), ("call_3", '{"ok":true,"files":{"c.py":"z = 3\\n"}}')],
            native=nat2,
            responses=resp2,
        )

        router.complete("code", "SYS_PROMPT", lambda _: "USER_TASK", tool_history=history)
    finally:
        router.close()

    assert len(seen_bodies) == 3
    for body in seen_bodies:
        assert body["tool_choice"] == "auto"
        assert "prompt_cache_key" not in body

    # Turn 2 echoes Turn 1 reasoning_content and keeps initial KV prefix byte-identical.
    assert seen_bodies[1]["messages"][:2] == seen_bodies[0]["messages"]
    assert seen_bodies[1]["messages"][2]["reasoning_content"] == "step 1 thought"
    assert seen_bodies[1]["messages"][3]["role"] == "tool"

    # Turn 3 echoes Turn 2 parallel reasoning_content and keeps Turn 2 prefix byte-identical.
    assert seen_bodies[2]["messages"][:4] == seen_bodies[1]["messages"]
    assert seen_bodies[2]["messages"][4]["reasoning_content"] == "step 2 parallel thought"
    assert seen_bodies[2]["messages"][5]["tool_call_id"] == "call_2"
    assert seen_bodies[2]["messages"][6]["tool_call_id"] == "call_3"


def test_thinking_mode_never_sends_named_or_required_tool_choice() -> None:
    model = validate_model({
        "id": "m-ds-nonrepl",
        "name": "deepseek-nonrepl",
        "model": "deepseek-flash",
        "base": "https://api.deepseek.com/v1",
        "roles": ["code"],
        "api_protocol": "chat_completions",
        "response_protocol": "native",
        "reasoning_effort": "low",
    })
    seen: list[dict] = []

    def chat_transport(base, route, key, body, timeout):
        seen.append(json.loads(json.dumps(body)))
        return {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_sub_1",
                        "type": "function",
                        "function": {"name": "submit_actions", "arguments": json.dumps({"summary": "ok", "actions": [], "finish": True})},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }

    router = Router([model], Event(), lambda _: None, transport=chat_transport)
    try:
        router.complete("code", "SYS", lambda _: "USER")
    finally:
        router.close()

    assert len(seen) == 1
    assert seen[0]["tool_choice"] == "auto"


def test_non_deepseek_without_reasoning_content_unchanged() -> None:
    for extra in ({}, {"reasoning_content": None}, {"reasoning_content": ""}):
        history = ToolHistory()
        base_msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
        assistant = {
            "role": "assistant",
            "content": None,
            **extra,
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "read_files", "arguments": '{"paths":["a.py"]}'},
            }],
        }
        history.commit(base_msgs, assistant, '{"ok":true}', native=True, responses=False)
        req_msgs = history.request("sys", "usr")
        assert "reasoning_content" not in req_msgs[2]


def test_telemetry_reasoning_tokens_and_prompt_cache_hit_fallback(tmp_path: Path) -> None:
    fields_std = response_fields({
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 250,
            "prompt_tokens_details": {"cached_tokens": 700},
            "completion_tokens_details": {"reasoning_tokens": 180},
        },
    })
    assert fields_std["reasoning_tokens"] == 180
    assert fields_std["cached_input_tokens"] == 700

    fields_fallback = response_fields({
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 250,
            "prompt_cache_hit_tokens": 640,
            "completion_tokens_details": {"reasoning_tokens": 120},
        },
    })
    assert fields_fallback["reasoning_tokens"] == 120
    assert fields_fallback["cached_input_tokens"] == 640

    run = {
        "id": "ds-run-1",
        "status": "done",
        "calls": 1,
        "model_metrics": {
            "requests": [{
                "call": 1,
                "model": "deepseek-flash",
                "input_tokens": 1000,
                "output_tokens": 250,
                "cached_input_tokens": 640,
                "reasoning_tokens": 120,
                "wait_seconds": 0.5,
            }],
        },
    }
    rec = otel_request_record(run["id"], run["model_metrics"]["requests"][0])
    assert rec["gen_ai.usage.reasoning_tokens"] == 120
    assert rec["gen_ai.usage.cache_read.input_tokens"] == 640

    kpis = compute_run_kpis(run)
    assert kpis["total_reasoning_tokens"] == 120
    assert kpis["total_cached_input_tokens"] == 640

    otel_path = export_otel_jsonl(tmp_path / "otel.jsonl", run)
    rows = [json.loads(line) for line in otel_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert rows[0]["gen_ai.usage.reasoning_tokens"] == 120
    assert rows[-1]["lowforge.kpis"]["total_reasoning_tokens"] == 120


def test_holdout_tasks_allow_authored_tests_without_weakening_pinned_tests() -> None:
    from types import SimpleNamespace
    from router.verification import Verification, task_editable_tests

    catalog = json.loads((Path(__file__).resolve().parents[1] / "benchmarks" / "tasks.json").read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in catalog["tasks"]}
    for tid in ("holdout-csv-ledger", "holdout-intervals", "holdout-ttl-cache"):
        assert by_id[tid]["editable_test_files"] == ["test_authored.py"]
    assert by_id["add-parameter"]["editable_test_files"] == ["test_names.py"]

    paths = {"test_authored.py": "h1", "test_hidden_other.py": "h2", "ledger.py": "h3"}
    assert task_editable_tests("Write test_authored.py and run it.", paths) == ["test_authored.py"]
    assert task_editable_tests("Do not write test_authored.py.", paths) == []
    assert task_editable_tests(
        "Update the unit tests in test_names.py to cover the default.",
        {"test_names.py": "a", "test_other.py": "b"},
    ) == ["test_names.py"]

    verifier = Verification(
        SimpleNamespace(before=paths),
        {"commands": "", "goal": "Write test_authored.py and run it.", "editable_test_files": ["test_authored.py"]},
        Event(),
        lambda _: None,
    )
    verifier.guard_actions([{"type": "write", "path": "test_authored.py", "content": "pass\n"}])
    with pytest.raises(ValueError) as exc_info:
        verifier.guard_actions([{"type": "write", "path": "test_hidden_other.py", "content": "pass\n"}])
    msg = str(exc_info.value)
    assert "Зміна початкового тесту заборонена: test_hidden_other.py" in msg
    assert "Protected test file policy blocked editing 'test_hidden_other.py'" in msg
    assert "editable_test_files=[test_authored.py]" in msg


def test_run_lowforge_external_task_file_does_not_require_workspace_task_md(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_TASK_FILE_KEY", "sk-task-file-test-never-log")
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "lowforge-repl:1.6-wsl")
    monkeypatch.setenv("LOWFORGE_FEATURE_LITE", "1")

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (workspace / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    external_prompt = tmp_path / "external_prompt.md"
    external_prompt.write_text("Fix add(a, b) in calc.py.\n", encoding="utf-8")
    (tmp_path / "manifest.json").write_text(
        json.dumps([{"id": "ext_task", "path": str(workspace)}]),
        encoding="utf-8",
    )

    class MockHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = json.dumps({
                "choices": [{
                    "message": {
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "submit_actions",
                                "arguments": json.dumps({
                                    "summary": "Fix add",
                                    "verify": True,
                                    "finish": True,
                                    "actions": [{"type": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"}],
                                }),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 200, "completion_tokens": 20},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    except OSError as error:
        if getattr(error, "winerror", None) == 10013:
            pytest.skip("Environment denies loopback sockets")
        raise

    Thread(target=server.serve_forever, daemon=True).start()
    out_json = tmp_path / "out" / "run.json"
    raw_log = tmp_path / "out" / "raw.log"
    try:
        rc = run_lowforge.main([
            "ext_task", str(workspace),
            "--v16-micro",
            "--task-file", str(external_prompt),
            "--no-planner",
            "--lite-host-checks",
            "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
            "--allow-insecure-http",
            "--api-key-env", "TEST_TASK_FILE_KEY",
            "--api-protocol", "chat_completions",
            "--model", "deepseek-flash",
            "--output", str(out_json),
            "--raw-log", str(raw_log),
        ])
    finally:
        server.shutdown()
        server.server_close()

    assert rc == 0
    assert not (workspace / "task.md").exists()
    assert json.loads(out_json.read_text(encoding="utf-8"))["status"] == "complete"


def test_chat_stream_accumulates_reasoning_content_with_tool_calls() -> None:
    import time as _time
    from router.streaming import ChatStream

    metric: dict = {}
    stream = ChatStream(metric, _time.monotonic(), max_tokens=1024)
    chunks = [
        b'data: {"model":"deepseek-flash","choices":[{"index":0,"delta":{"role":"assistant","reasoning_content":"think 1 "}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{"reasoning_content":"think 2","tool_calls":[{"index":0,"id":"call_1","function":{"name":"read_files","arguments":"{\\"paths\\":[\\"a.py\\"]}"}}]}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":100,"completion_tokens":30,"completion_tokens_details":{"reasoning_tokens":12}}}\n\n',
        b'data: [DONE]\n\n',
    ]
    for chunk in chunks:
        stream.feed(chunk)
    res = stream.result()
    msg = res["choices"][0]["message"]
    assert msg["reasoning_content"] == "think 1 think 2"
    assert msg["tool_calls"][0]["id"] == "call_1"
    assert msg["tool_calls"][0]["function"]["name"] == "read_files"


def test_engine_preserves_no_progress_termination_kind(tmp_path: Path) -> None:
    import time as _time
    from router.engine import Engine
    from router.store import Store

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "test_app.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_fail(self):\n        self.fail('pending')\n",
        encoding="utf-8",
    )

    store = Store(tmp_path / "data")
    store.put("project", {
        "id": "p-noprog",
        "name": "p-noprog",
        "goal": "Fix app.py",
        "root": str(proj),
        "commands": "{python} -m unittest discover -s . -p test_*.py",
        "max_steps": 10,
        "max_calls": 10,
    })
    store.put("model", {
        "id": "m1",
        "name": "mock-code",
        "model": "deepseek-flash",
        "base": "http://127.0.0.1:9/v1",
        "roles": ["code"],
        "enabled": True,
        "response_protocol": "text",
    })

    def transport(base, route, key, body, timeout):
        return {
            "choices": [{
                "message": {"content": json.dumps({"summary": "noop", "actions": [], "verify": False, "finish": False})},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        }

    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport=transport))
    try:
        run = engine.start("p-noprog")
        deadline = _time.time() + 15
        while _time.time() < deadline:
            cur = store.get("run", run["id"])
            if cur.get("status") not in ("queued", "running", "publishing"):
                run = cur
                break
            _time.sleep(0.05)
    finally:
        engine.close()

    assert run["status"] == "failed"
    assert run["termination_kind"] == "no_progress"


def test_diff_audit_output_limit_does_not_abort_verified_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_AUDIT_LIMIT_KEY", "sk-audit-limit-never-log")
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
        json.dumps([{"id": "bench_audit_limit", "path": str(workspace)}]),
        encoding="utf-8",
    )

    class MockAuditLimitHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if body.get("model") == "audit-reviewer":
                payload = json.dumps({
                    "choices": [{"message": {"content": None, "reasoning_content": "long thought"}, "finish_reason": "length"}],
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 16384,
                        "completion_tokens_details": {"reasoning_tokens": 16384},
                    },
                }).encode("utf-8")
            else:
                payload = json.dumps({
                    "choices": [{
                        "message": {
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
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"prompt_tokens": 800, "completion_tokens": 35},
                }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockAuditLimitHandler)
    except OSError as error:
        if getattr(error, "winerror", None) == 10013:
            pytest.skip("Environment denies loopback sockets")
        raise

    Thread(target=server.serve_forever, daemon=True).start()
    out_json = tmp_path / "out" / "run.json"
    raw_log = tmp_path / "out" / "raw.log"
    try:
        rc = run_lowforge.main([
            "bench_audit_limit", str(workspace),
            "--v16-micro",
            "--no-planner",
            "--lite-host-checks",
            "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
            "--allow-insecure-http",
            "--api-key-env", "TEST_AUDIT_LIMIT_KEY",
            "--api-protocol", "chat_completions",
            "--reasoning-effort", "low",
            "--model", "deepseek-flash",
            "--audit-model", "audit-reviewer",
            "--audit-reasoning-effort", "high",
            "--output", str(out_json),
            "--raw-log", str(raw_log),
        ])
    finally:
        server.shutdown()
        server.server_close()

    assert rc == 0
    result = json.loads(out_json.read_text(encoding="utf-8"))
    assert result["status"] == "complete"
    assert result["verification_passed"] is True
    assert "return a + b" in (workspace / "calc.py").read_text(encoding="utf-8")
    assert "Diff audit failed (output_limit)" in raw_log.read_text(encoding="utf-8")


def test_repl_output_limit_recovers_with_smaller_batch_guidance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_OUT_LIMIT_KEY", "sk-out-limit-never-log")
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "lowforge-repl:1.6-wsl")
    monkeypatch.setenv("LOWFORGE_FEATURE_LITE", "1")

    workspace = tmp_path / "fixture"
    workspace.mkdir()
    (workspace / "task.md").write_text("Fix add(a, b) in calc.py.\n", encoding="utf-8")
    (workspace / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (workspace / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_calc():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (tmp_path / "manifest.json").write_text(
        json.dumps([{"id": "bench_out_limit", "path": str(workspace)}]),
        encoding="utf-8",
    )

    seen_bodies: list[dict] = []

    class MockOutputLimitHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                payload = json.dumps({
                    "choices": [{"message": {"content": None, "reasoning_content": "oversized thought"}, "finish_reason": "length"}],
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 16384,
                        "completion_tokens_details": {"reasoning_tokens": 16384},
                    },
                }).encode("utf-8")
            else:
                payload = json.dumps({
                    "choices": [{
                        "message": {
                            "content": None,
                            "tool_calls": [{
                                "id": "call_submit_1",
                                "type": "function",
                                "function": {
                                    "name": "submit_actions",
                                    "arguments": json.dumps({
                                        "summary": "Fix add",
                                        "verify": True,
                                        "finish": True,
                                        "actions": [{"type": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"}],
                                    }),
                                },
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"prompt_tokens": 600, "completion_tokens": 40},
                }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockOutputLimitHandler)
    except OSError as error:
        if getattr(error, "winerror", None) == 10013:
            pytest.skip("Environment denies loopback sockets")
        raise

    Thread(target=server.serve_forever, daemon=True).start()
    out_json = tmp_path / "out" / "run.json"
    raw_log = tmp_path / "out" / "raw.log"
    try:
        rc = run_lowforge.main([
            "bench_out_limit", str(workspace),
            "--v16-micro",
            "--no-planner",
            "--lite-host-checks",
            "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
            "--allow-insecure-http",
            "--api-key-env", "TEST_OUT_LIMIT_KEY",
            "--api-protocol", "chat_completions",
            "--reasoning-effort", "low",
            "--model", "deepseek-flash",
            "--output", str(out_json),
            "--raw-log", str(raw_log),
        ])
    finally:
        server.shutdown()
        server.server_close()

    assert rc == 0
    assert len(seen_bodies) == 2
    assert "Keep reasoning brief and emit a smaller batch" in seen_bodies[1]["messages"][-1]["content"]
    result = json.loads(out_json.read_text(encoding="utf-8"))
    assert result["status"] == "complete"
    assert result["calls"] == 2
    assert result["retry_metrics"]["protocol"] == 1
    assert "return a + b" in (workspace / "calc.py").read_text(encoding="utf-8")
