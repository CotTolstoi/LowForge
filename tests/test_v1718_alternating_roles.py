"""Mistral's API and the chat templates of its models refuse a user message after a tool result."""
from __future__ import annotations

from router.providers import ProviderError
from tests.test_v174_run_lifecycle import FINISH, GOOD, PATCH, SUITE, drive  # noqa: F401

REFUSED = "API HTTP 400: After the optional system message, conversation roles must alternate user and assistant roles"


def test_a_server_with_strict_roles_gets_the_hint_inside_the_tool_result(drive, monkeypatch) -> None:  # noqa: F811
    import tests.test_v174_run_lifecycle as lifecycle

    refused, roles = [], []

    class Strict(lifecycle.Router):
        def __init__(self, models, stop, log, transport):
            def strict(base, route, key, body, timeout):
                roles.append([m["role"] for m in body["messages"]])
                if any(pair == ("tool", "user") for pair in zip(roles[-1], roles[-1][1:])):
                    refused.append(body)
                    raise ProviderError(REFUSED, False, kind="http", status_code=400)
                return transport(base, route, key, body, timeout)
            super().__init__(models, stop, log, strict)

    monkeypatch.setattr(lifecycle, "Router", Strict)
    typo = ("read_files", {"path": "app.py"})
    result = drive([PATCH, typo, SUITE, typo, GOOD, FINISH])
    assert result.run["status"] == "done", result.run.get("error")
    assert len(refused) == 1  # found out once, then avoided
    assert "unexpected argument" in result.requests[2] and "unexpected argument" in result.requests[-1]


def test_other_servers_still_get_a_user_message(drive) -> None:  # noqa: F811
    result = drive([PATCH, ("read_files", {"path": "app.py"}), SUITE, GOOD, FINISH])
    assert '"role": "user", "content": "The last API response failed' in result.requests[2]


def test_capitalized_error_records_retry_metric_and_skips_unchanged_messages(drive, monkeypatch) -> None:  # noqa: F811
    import tests.test_v174_run_lifecycle as lifecycle

    routers, refused = [], []
    capitalized = "API HTTP 400: Roles must alternate user and assistant roles"

    class Strict(lifecycle.Router):
        def __init__(self, models, stop, log, transport):
            def strict(base, route, key, body, timeout):
                seq = [m["role"] for m in body["messages"]]
                if any(pair == ("tool", "user") for pair in zip(seq, seq[1:])):
                    refused.append(body)
                    raise ProviderError(capitalized, False, kind="http", status_code=400)
                return transport(base, route, key, body, timeout)
            super().__init__(models, stop, log, strict)
            routers.append(self)

    monkeypatch.setattr(lifecycle, "Router", Strict)
    typo = ("read_files", {"path": "app.py"})
    result = drive([PATCH, typo, SUITE, GOOD, FINISH])
    assert result.run["status"] == "done", result.run.get("error")
    assert len(refused) == 1
    statuses = [row["status"] for row in routers[0].metrics["requests"]]
    assert "error" in statuses and statuses[-1] == "ok"
    assert len(statuses) == len(result.requests) + len(refused)

    always_refused = []
    class AlwaysRefuse(lifecycle.Router):
        def __init__(self, models, stop, log, transport):
            def refuse(base, route, key, body, timeout):
                always_refused.append(body)
                raise ProviderError(capitalized, False, kind="http", status_code=400)
            super().__init__(models, stop, log, refuse)

    monkeypatch.setattr(lifecycle, "Router", AlwaysRefuse)
    failed = drive([PATCH])
    assert failed.run["status"] == "failed"
    assert len(always_refused) == 1
