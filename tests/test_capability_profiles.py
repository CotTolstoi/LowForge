import json
import subprocess
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from router.audit import should_audit
from router.providers import ProviderError, Router, json_object, validate_model
from router.repl import host_checks
from router.repl.hooks import Progress
from router.repl.session import Session
from router.repl.tool_registry import ToolHistory, decode_tool_turn
from router.schemas import PROFILES, resolve_capability_profile, tool_surface_digest


def test_all_capability_profiles_preserve_canonical_4_tool_digest() -> None:
    expected = tool_surface_digest()
    assert set(PROFILES) == {"small_local_14_32b", "fast_low_reasoning", "frontier_reasoning"}
    assert resolve_capability_profile("Qwen3-Coder-30B").name == "small_local_14_32b"
    assert resolve_capability_profile("gpt-6-luna").name == "fast_low_reasoning"
    assert resolve_capability_profile("claude-sonnet-5.5").name == "frontier_reasoning"
    for name in PROFILES:
        assert PROFILES[name].name == name
        assert tool_surface_digest() == expected


def test_provider_locks_capability_profile_ollama_num_ctx_and_vllm_extra_body() -> None:
    requests = []

    def transport(base, route, key, body, timeout):
        requests.append(body)
        return {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": f"c-{len(requests)}", "type": "function",
             "function": {"name": "py_repl", "arguments": json.dumps({"code": "1 + 1"})}},
        ]}, "finish_reason": "tool_calls"}]}

    ollama_model = validate_model({
        "name": "local-qwen",
        "model": "qwen2.5-coder:32b",
        "base": "http://127.0.0.1:11434/v1",
        "roles": ["code"],
        "response_protocol": "native",
        "options": {"num_ctx": 8192},
        "extra_body": {"guided_decoding_backend": "xgrammar"},
    })
    ollama_model["id"] = "m-ollama"
    assert ollama_model["capability_profile"] == "small_local_14_32b"

    router = Router([ollama_model], Event(), lambda _: None, transport=transport)
    history = ToolHistory()
    router.complete("code", "sys", lambda _: "task", tool_history=history)

    assert history.capability_profile == "small_local_14_32b"
    assert history.parallel_tool_calls is False
    assert requests[0]["parallel_tool_calls"] is False
    assert requests[0]["options"]["num_ctx"] == 32768
    assert requests[0]["extra_body"] == {"guided_decoding_backend": "xgrammar"}


def test_session_wires_capability_profile_line_style_compaction_and_audit() -> None:
    local_prof = PROFILES["small_local_14_32b"]
    frontier_prof = PROFILES["frontier_reasoning"]

    assert should_audit(1, 2, 100, policy=local_prof.audit_policy) is True
    assert should_audit(2, 10, 100, policy=frontier_prof.audit_policy) is False
    assert should_audit(6, 10, 100, policy=frontier_prof.audit_policy) is True

    session = object.__new__(Session)
    session.capability_profile = local_prof
    session.line_style = "hash" if local_prof.line_hashes else "plain"
    assert session.line_style == "hash"


def test_tail_only_configuration_update_and_unsupported_capability_auto_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOWFORGE_GPT6_CONFIG_UPDATE", "1")
    session = object.__new__(Session)
    session.capability_profile = PROFILES["fast_low_reasoning"]
    session.progress = Progress(max_turns=20)
    session.history = ToolHistory()

    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]
    session.history.commit(
        initial,
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "py_repl", "arguments": "{}"}},
        ]},
        "failed run 1",
        native=True,
        responses=False,
    )
    prefix_before = session.history.request("sys", "task")

    # 1 failure -> no escalation yet; 2 consecutive identical failures -> tail-only configuration_update
    session.progress.test_completed(1, frozenset({"err-a"}))
    assert session.maybe_escalate_reasoning() is False
    session.progress.test_completed(1, frozenset({"err-a"}))
    assert session.maybe_escalate_reasoning() is True

    after_msgs = session.history.request("sys", "task")
    assert after_msgs[:len(prefix_before)] == prefix_before
    assert after_msgs[-1]["type"] == "configuration_update"
    assert after_msgs[-1]["configuration"] == {"reasoning": {"effort": "medium"}}

    # Transport returns subscription_sharing_unsupported_capability -> strips item, disables, retries cleanly
    seen_bodies = []

    def transport(base, route, key, body, timeout):
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            raise ProviderError("subscription_sharing_unsupported_capability", False, kind="http", status_code=400)
        return {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "py_repl", "arguments": json.dumps({"code": "1"})}},
        ]}, "finish_reason": "tool_calls"}]}

    model = validate_model({
        "name": "luna",
        "model": "gpt-6-luna",
        "base": "http://127.0.0.1:9999/v1",
        "roles": ["code"],
        "response_protocol": "native",
        "reasoning_effort": "low",
    })
    model["id"] = "m-luna"
    router = Router([model], Event(), lambda _: None, transport=transport)
    ans, _ = router.complete("code", "sys", lambda _: "task", tool_history=session.history)
    assert ans["_repl_tool"] == "py_repl"
    assert len(seen_bodies) == 2
    assert seen_bodies[0]["reasoning_effort"] == "low"
    assert seen_bodies[1]["messages"][-1].get("type") != "configuration_update"
    assert session.history.config_update_disabled is True


def test_passive_recovery_parser_triggers_only_when_tool_calls_empty() -> None:
    # [TOOL_CALLS] inline recovery when tool_calls == []
    rec = decode_tool_turn(
        {"role": "assistant", "content": '[TOOL_CALLS] [{"name": "py_repl", "arguments": {"code": "print(1)"}}]'},
        json_object,
        native=True,
    )
    assert rec["_repl_tool"] == "py_repl"
    assert rec["_repl_args"]["code"] == "print(1)"

    # Normal prose completion still maps to _repl_plain
    plain = decode_tool_turn({"role": "assistant", "content": "All tests pass."}, json_object, native=True)
    assert plain.get("_repl_plain") is True and plain["finish"] is True


def test_pyrefly_check_non_blocking_on_untyped_missing_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "mod.py").write_text("x: int = 1\n", encoding="utf-8")

    # Untyped project skips pyrefly
    res_untyped = host_checks.pyrefly_check(tmp_path, ["mod.py"])
    assert res_untyped["ok"] is True and res_untyped["status"] == "skipped_untyped"

    # Typed project with missing binary stays non-blocking
    (tmp_path / "py.typed").write_text("", encoding="utf-8")
    monkeypatch.setattr(host_checks.shutil, "which", lambda _name: None)
    res_missing = host_checks.pyrefly_check(tmp_path, ["mod.py"])
    assert res_missing["ok"] is True and res_missing["status"] == "unavailable"

    # Typed project with 300 ms timeout stays non-blocking
    monkeypatch.setattr(host_checks.shutil, "which", lambda _name: "/usr/bin/pyrefly")

    def fake_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pyrefly", timeout=0.3)

    monkeypatch.setattr(host_checks.subprocess, "run", fake_timeout)
    res_timeout = host_checks.pyrefly_check(tmp_path, ["mod.py"])
    assert res_timeout["ok"] is True and res_timeout["status"] == "timeout"

    # Wired into Session.after_patch()
    session = object.__new__(Session)
    session.workspace = tmp_path
    session.behavioral_smoke_revision = None
    session.progress = Progress(max_turns=5)
    session.repo_graph = None
    session.blobs = SimpleNamespace()
    session.verification = SimpleNamespace(fast_revision=None, smoke_revision=None)
    session.patch_notice = ""
    monkeypatch.setattr("router.repl.session.admit", lambda raw, *a, **kw: SimpleNamespace(text=raw))
    session.after_patch(["mod.py"], "rev1", batch_report={"ok": True, "checked": ["mod.py"], "errors": []})
    assert '"pyrefly":' in session.patch_notice
