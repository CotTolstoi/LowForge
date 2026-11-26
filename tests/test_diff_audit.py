import json
from pathlib import Path
from threading import Event

from router.audit import (
    build_clean_diff,
    format_audit_blocker_feedback,
    run_diff_audit,
    should_audit,
)
from router.providers import Router, validate_model
from router.workspace import SPEC_SMOKE_PATH, Workspace, safe_spec_smoke


def _audit_model() -> dict:
    model = validate_model({
        "name": "auditor",
        "model": "gpt-6-luna",
        "base": "http://127.0.0.1:9999/v1",
        "roles": ["audit"],
        "reasoning_effort": "medium",
        "response_protocol": "json_schema",
    })
    model["id"] = "audit-1"
    return model


def test_should_audit_thresholds() -> None:
    assert should_audit(1, 10, 200) is False
    assert should_audit(2, 5, 100) is True
    assert should_audit(1, 40, 100) is True
    assert should_audit(1, 5, 1501) is True


def test_clean_diff_excludes_lowforge_files(tmp_path: Path) -> None:
    src = tmp_path / "repo"
    src.mkdir()
    (src / "app.py").write_text("x = 1\n", encoding="utf-8")
    ws = Workspace(src, tmp_path / "run")
    (ws.work / "app.py").write_text("x = 2\n", encoding="utf-8")
    safe_spec_smoke(ws.work).write_text("def test_r1():\n    assert 1 == 1\n", encoding="utf-8")

    diff = build_clean_diff(ws)
    assert "app.py" in diff
    assert SPEC_SMOKE_PATH not in diff


def test_diff_audit_zero_tools_and_executable_blocker_rule() -> None:
    requests = []
    payload = {
        "findings": [
            {
                "severity": "blocker",
                "spec_quote": "duplicate key returns replayed=True",
                "diff_file_line": "ledger.py:14",
                "counterexample_assert": "assert ledger.submit('k1', 10)['replayed'] is True",
            },
            {
                "severity": "blocker",
                "spec_quote": "style preference without counterexample",
                "diff_file_line": "ledger.py:20",
                "counterexample_assert": None,
            },
            {
                "severity": "note",
                "spec_quote": "variable naming",
                "diff_file_line": "ledger.py:3",
                "counterexample_assert": None,
            },
        ]
    }

    def transport(base, route, key, body, timeout):
        requests.append(body)
        return {
            "choices": [{"message": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 80},
        }

    router = Router([_audit_model()], Event(), lambda _: None, transport=transport)
    result = run_diff_audit(router, "Idempotency replay spec", "--- a/ledger.py\n+++ b/ledger.py\n")

    assert "tools" not in requests[0]
    assert requests[0]["reasoning_effort"] == "medium"
    assert len(result.executable_blockers) == 1
    assert len(result.notes) == 2
    blocker_msg = format_audit_blocker_feedback(result.executable_blockers)
    assert "counterexample_assert" in blocker_msg
    assert "ledger.py:14" in blocker_msg
