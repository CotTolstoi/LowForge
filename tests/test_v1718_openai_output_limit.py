"""OpenAI refuses max_tokens for its reasoning models; most other servers know only that name."""
from __future__ import annotations

from threading import Event

import pytest

from router.providers import Router, validate_model
from router.repl.tool_registry import ToolHistory


@pytest.mark.parametrize("base, name, other", [
    ("https://api.openai.com/v1", "max_completion_tokens", "max_tokens"),
    ("https://mine.openai.azure.com/openai/v1", "max_completion_tokens", "max_tokens"),
    ("https://api.deepseek.com/v1", "max_tokens", "max_completion_tokens"),
    ("http://127.0.0.1:8080/v1", "max_tokens", "max_completion_tokens"),
    ("https://notopenai.com/v1", "max_tokens", "max_completion_tokens"),
    ("https://fakeopenai.azure.com/v1", "max_tokens", "max_completion_tokens"),
])
def test_the_output_limit_has_the_name_that_the_server_accepts(base, name, other) -> None:
    sent = []

    def transport(base, route, key, body, timeout):
        sent.append(body)
        return {"choices": [{"message": {"content": "Done."}, "finish_reason": "stop"}]}

    model = validate_model({"id": "m", "name": "m", "model": "gpt-5", "base": base, "max_output": 5000})
    router = Router([model], Event(), lambda _: None, transport)
    router.complete("code", "system", lambda _: "task", tool_history=ToolHistory())
    assert sent[0][name] == 5000 and other not in sent[0]
    assert router.metrics["requests"][0]["max_tokens"] == 5000


def test_probe_uses_the_same_output_limit_field(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace
    import router.server as server_mod
    from router.store import Store

    sent = []

    def fake_request(profile, key, payload, timeout=None):
        sent.append(payload)
        return {"choices": [{"message": {"content": "READY"}}]}

    monkeypatch.setattr(server_mod, "profile_request", fake_request)
    store = Store(tmp_path / "data")
    try:
        store.put("model", {"id": "oai", "name": "oai", "model": "gpt-5", "base": "https://api.openai.com/v1"})
        store.put("model", {"id": "other", "name": "other", "model": "gpt-5", "base": "https://notopenai.com/v1"})
        handler = server_mod.Handler.__new__(server_mod.Handler)
        handler.server = SimpleNamespace(engine=SimpleNamespace(keys={}), store=store)
        handler.action("/api/probe", {"id": "oai"})
        handler.action("/api/probe", {"id": "other"})
    finally:
        store.close()
    assert sent[0]["max_completion_tokens"] == 64 and "max_tokens" not in sent[0]
    assert sent[1]["max_tokens"] == 64 and "max_completion_tokens" not in sent[1]
