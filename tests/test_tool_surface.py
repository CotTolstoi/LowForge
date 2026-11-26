import json
from threading import Event

import pytest

from router.providers import ProviderError, Router, validate_model
from router.repl.tool_registry import ToolHistory, definitions
from router.schemas import (
    FEATURE_FLAG_DEFAULTS,
    ExecutionProfile,
    flag_enabled,
    flag_value,
    repl_tool_surface,
    tool_surface_bytes,
    tool_surface_digest,
)


def test_tool_order_is_read_submit_repl_poll() -> None:
    surface = repl_tool_surface()
    assert [tool["function"]["name"] for tool in surface] == [
        "read_files",
        "submit_actions",
        "py_repl",
        "py_poll",
    ]
    assert len(definitions()) == 3
    submit_props = surface[1]["function"]["parameters"]["properties"]
    assert "requirements_matrix" in submit_props
    read_props = surface[0]["function"]["parameters"]["properties"]
    assert "force" in read_props


def test_tool_surface_bytes_identical_across_turns_and_profiles() -> None:
    lite = ExecutionProfile(mode="lite", reason="small")
    standard = ExecutionProfile(mode="standard", reason="escalated", escalated_turn=2)
    assert lite.mode != standard.mode

    requests = []
    responses = [
        {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "call-1", "type": "function",
             "function": {"name": "py_repl", "arguments": json.dumps({"code": "1 + 1"})}},
        ]}, "finish_reason": "tool_calls"}]},
        {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "call-2", "type": "function",
             "function": {"name": "submit_actions", "arguments": json.dumps({
                 "summary": "done", "actions": [], "finish": True, "verify": False,
                 "check_stage": None, "blocked": None})}},
        ]}, "finish_reason": "tool_calls"}]},
    ]

    def transport(base, route, key, body, timeout):
        requests.append(body)
        return responses[len(requests) - 1]

    model = validate_model({
        "name": "test", "model": "gpt-6-luna", "base": "http://127.0.0.1:9999/v1",
        "roles": ["code"], "response_protocol": "native", "reasoning_effort": "low",
    })
    model["id"] = "m1"
    router = Router([model], Event(), lambda msg: None, transport=transport)
    history = ToolHistory()

    first, _ = router.complete("code", "sys", lambda _: "task", tool_history=history)
    expected_bytes = tool_surface_bytes()
    expected_digest = tool_surface_digest()
    assert history.tool_digest == expected_digest
    assert tool_surface_bytes(requests[0]["tools"]) == expected_bytes

    msgs, assistant, native, resp_flag = first["_tool_exchange"]
    history.commit(msgs, assistant, "ok", native=native, responses=resp_flag)
    router.complete("code", "sys", lambda _: "task", tool_history=history)
    assert tool_surface_bytes(requests[1]["tools"]) == expected_bytes


def test_router_rejects_tool_surface_drift() -> None:
    def transport(base, route, key, body, timeout):
        return {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}

    model = validate_model({
        "name": "test", "model": "gpt-6-luna", "base": "http://127.0.0.1:9999/v1",
        "roles": ["code"], "response_protocol": "native", "reasoning_effort": "low",
    })
    model["id"] = "m1"
    router = Router([model], Event(), lambda msg: None, transport=transport)
    history = ToolHistory()
    history.tool_digest = "0" * 64

    with pytest.raises(ProviderError) as exc_info:
        router.complete("code", "sys", lambda _: "task", tool_history=history)
    assert exc_info.value.kind == "tool_surface_drift"
    assert exc_info.value.retryable is False


def test_feature_flag_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in FEATURE_FLAG_DEFAULTS:
        monkeypatch.delenv(key, raising=False)
    assert flag_enabled("LOWFORGE_LITE") is True
    assert flag_enabled("LOWFORGE_PARALLEL_TOOLS") is True
    assert flag_enabled("LOWFORGE_COMPACTION") is True
    assert flag_enabled("LOWFORGE_FORK_WORKER") is True
    assert flag_enabled("LOWFORGE_PATCH_LSP") is False
    assert flag_enabled("LOWFORGE_GPT6_CONFIG_UPDATE") is False
    assert flag_value("LOWFORGE_AUDIT_MODEL") == ""

    monkeypatch.setenv("LOWFORGE_PATCH_LSP", "1")
    assert flag_enabled("LOWFORGE_PATCH_LSP") is True
