"""Groq answers HTTP 400 when its model writes a broken tool call. One typo of the model must not end the run."""
from __future__ import annotations

import json
import time

import pytest

from router.providers import ProviderError
from router.streaming import ChatStream
from tests.test_v174_provider_recovery import ask, reply  # noqa: F401

ERROR = {"message": "Failed to call a function. See 'failed_generation' for more details.", "type": "invalid_request_error",
         "code": "tool_use_failed", "failed_generation": '<function=read_files>{"paths": ["a.py"}</function>'}


def test_a_broken_tool_call_is_sent_back_to_the_model(ask) -> None:  # noqa: F811
    with pytest.raises(ProviderError, match="failed_generation") as error:
        ask(reply("400 Bad Request", {"error": ERROR}))
    assert error.value.kind == "json_format" and error.value.retryable


def test_the_same_inside_a_stream() -> None:
    with pytest.raises(ProviderError) as error:
        ChatStream({}, time.monotonic(), 100).feed(b"data: " + json.dumps({"error": ERROR}).encode() + b"\n\n")
    assert error.value.kind == "json_format" and error.value.retryable


def test_other_bad_requests_still_end_the_run(ask) -> None:  # noqa: F811
    with pytest.raises(ProviderError) as error:
        ask(reply("400 Bad Request", {"error": {**ERROR, "code": "model_not_found"}}))
    assert not error.value.retryable
