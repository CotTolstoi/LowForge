"""Offline unit tests for LowForge v1.7.0 TOML config and provider compatibility flags."""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event

import pytest

from router.config import (
    DEFAULT_GUARDRAILS,
    default_config_toml,
    discover_config_path,
    load_config,
    provider_to_model,
)
from router.providers import Router, validate_model
from router.repl.tool_registry import ToolHistory


def test_default_config_toml_parses_and_uses_safe_defaults(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(default_config_toml(), encoding="utf-8")

    loaded = load_config(cfg_path)
    assert loaded["schema_version"] == 1
    assert loaded["defaults"]["provider"] == "deepseek"
    assert loaded["guardrails"] == DEFAULT_GUARDRAILS
    assert loaded["guardrails"]["max_step_tokens"] == 0
    assert set(loaded["providers"]) == {"deepseek", "gemini", "strata", "ollama"}

    strata = provider_to_model("strata", loaded)
    assert strata["supports_prompt_cache_key"] is False
    assert strata["supports_thinking_param"] is False
    assert strata["supports_stream_options"] is False
    assert strata["supports_reasoning_effort"] is False
    assert strata["send_ollama_options"] is False

    deepseek = provider_to_model("deepseek", loaded)
    assert deepseek["pricing"]["input_per_1m_usd"] == pytest.approx(0.15)
    assert deepseek["pricing"]["cached_input_per_1m_usd"] == pytest.approx(0.003)
    assert deepseek["pricing"]["output_per_1m_usd"] == pytest.approx(0.60)


def test_config_discovery_priority(tmp_path: Path) -> None:
    home = tmp_path / "home"
    user_cfg = home / ".config" / "lowforge" / "config.toml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text('schema_version = 1\n[defaults]\nprovider = "u"\n[providers.u]\nbase_url = "http://127.0.0.1:8000/v1"\nmodel = "m"\n', encoding="utf-8")

    cwd = tmp_path / "repo"
    cwd.mkdir()
    assert discover_config_path(cwd=cwd, home=home) == user_cfg.resolve()

    local_cfg = cwd / ".lowforge.toml"
    local_cfg.write_text('schema_version = 1\n[defaults]\nprovider = "l"\n[providers.l]\nbase_url = "http://127.0.0.1:8000/v1"\nmodel = "m"\n', encoding="utf-8")
    assert discover_config_path(cwd=cwd, home=home) == local_cfg.resolve()

    explicit_cfg = tmp_path / "explicit.toml"
    explicit_cfg.write_text('schema_version = 1\n', encoding="utf-8")
    assert discover_config_path(explicit_cfg, cwd=cwd, home=home) == explicit_cfg.resolve()

    with pytest.raises(FileNotFoundError):
        discover_config_path(tmp_path / "missing.toml", cwd=cwd, home=home)


def test_config_rejects_plaintext_api_key(tmp_path: Path) -> None:
    cfg_path = tmp_path / "bad.toml"
    cfg_path.write_text(
        'schema_version = 1\n'
        '[providers.deepseek]\n'
        'base_url = "https://api.deepseek.com/v1"\n'
        'model = "deepseek-chat"\n'
        'api_key = "sk-should-fail"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Plaintext 'api_key' is forbidden"):
        load_config(cfg_path)


def test_local_deepseek_on_vllm_ollama_strata_and_gemini_omit_unsupported_fields() -> None:
    seen_bodies: list[dict] = []

    def transport(base, route, key, body, timeout):
        seen_bodies.append(body)
        if body.get("tools"):
            return {
                "choices": [{
                    "message": {
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "py_repl", "arguments": json.dumps({"code": "1 + 1"})},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
            }
        return {
            "choices": [{"message": {"content": '{"findings": []}'}, "finish_reason": "stop"}],
        }

    local_deepseek = validate_model({
        "name": "local-deepseek-vllm",
        "model": "deepseek-r1-distill-32b",
        "base": "http://127.0.0.1:8000/v1",
        "roles": ["code", "audit"],
        "reasoning_effort": "medium",
        "stream": False,
        "supports_prompt_cache_key": False,
        "supports_thinking_param": False,
        "supports_stream_options": False,
        "supports_reasoning_effort": False,
        "send_parallel_tool_calls": False,
        "send_ollama_options": False,
        "extra_body": {
            "chat_template_kwargs": {"thinking": False},
            "model": "evil-override",
            "messages": [],
        },
        "merge_extra_body": True,
    })
    local_deepseek["id"] = "local-ds"

    router = Router([local_deepseek], Event(), lambda _: None, transport=transport)
    try:
        router.complete("code", "sys", lambda _: "task", tool_history=ToolHistory())
        router.complete("audit", "sys", lambda _: "diff")
    finally:
        router.close()

    code_body, audit_body = seen_bodies
    for forbidden in ("prompt_cache_key", "thinking", "stream_options", "reasoning_effort", "parallel_tool_calls", "options", "extra_body"):
        assert forbidden not in code_body
        assert forbidden not in audit_body
    # Top-level merge preserves protected keys
    assert code_body["chat_template_kwargs"] == {"thinking": False}
    assert code_body["model"] == "deepseek-r1-distill-32b"
    assert isinstance(code_body["messages"], list) and len(code_body["messages"]) > 0


def test_responses_protocol_strips_chat_completions_only_fields() -> None:
    captured: list[dict] = []

    def transport(base, route, key, body, timeout):
        captured.append({"route": route, "body": body})
        return {
            "id": "resp_1",
            "model": "gpt-6-luna",
            "status": "completed",
            "output": [{
                "type": "message",
                "role": "assistant",
                "phase": "final_answer",
                "content": [{"type": "output_text", "text": json.dumps({"plan": ["step 1"]})}],
            }],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    model = validate_model({
        "name": "resp-test",
        "model": "deepseek-chat",
        "base": "https://api.deepseek.com/v1",
        "roles": ["plan"],
        "api_protocol": "responses",
        "stream": False,
        "extra_body": {"foo": "bar"},
        "options": {"num_ctx": 32768},
        "supports_thinking_param": True,
    })
    model["id"] = "m-resp"

    router = Router([model], Event(), lambda _: None, transport=transport)
    try:
        ans, _ = router.complete("plan", "sys", lambda _: "goal")
    finally:
        router.close()

    assert ans == {"plan": ["step 1"]}
    assert captured[0]["route"] == "/responses"
    assert "thinking" not in captured[0]["body"]
    assert "options" not in captured[0]["body"]
    assert "extra_body" not in captured[0]["body"]
