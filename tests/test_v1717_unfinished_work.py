"""A finish whose own summary says that the work is not complete."""
from __future__ import annotations

import pytest

from router.verification import admitted_gap
from test_v174_run_lifecycle import GOOD, PATCH, drive, edit, submit  # noqa: F401
from test_v179_regression_check import FILES, SELECTED


def finish(summary, *actions):
    name, arguments = submit(*actions, finish=True, verify=True)
    return name, {**arguments, "summary": summary}


PARTIAL = finish("Added the value. **The request remains incomplete:** the new parameters are not implemented.")
DONE = finish("Implemented the value.")
CHECKED = [PATCH, SELECTED, GOOD]


def evidence(result):
    return result.run["verification_evidence"].get("admitted_gap")


@pytest.mark.parametrize("summary", [
    "The implementation is **incomplete**. I added the declarations.",
    "**The request is not complete.** History snapshots still need implementation.",
    "The broader request remains incomplete: the parameters have not been implemented.",
    "The implementation is not yet complete: a nested prefix still raises `ConversionError`.",
    "All tests pass.\nRetries are not implemented yet.",
    "I didn\u2019t implement the WebSocket transport.",
    "Left the async engine as a TODO.",
    "Error handling for empty files is not yet implemented.",
    "All tests pass, but the new parameter is not implemented.",
    "Added foo; note that the bar option is not implemented.",
    "The change handles X, while Y is not yet implemented.",
    "I ran the checks and confirmed the request is incomplete.",
    "The backend has not yet implemented retries.",
])
def test_an_admission_is_found(summary) -> None:
    gap = admitted_gap(summary)
    assert gap and "*" not in gap


@pytest.mark.parametrize("summary", [
    "", None, "Nothing left to do.", "Implemented the TODO parser.", "Implemented everything; 12 tests passed.",
    "Downloads that are incomplete are now retried.", "The client raises an error if the upload is not complete.",
    "`Base.run` raises `NotImplementedError` when a hook is not implemented.",
    "A finish whose summary says 'X is not implemented yet' or \"X remains unimplemented\" is refused once.",
    "The targeted tests did not finish in the sandbox.", "Verification is incomplete: the build directory is missing.",
    "Backend-specific behavior has not been fully verified.", "Disabled recovery remains unchanged.",
    "No part of the task is incomplete.",
    "Nothing is unimplemented.",
    "Previously foo() did not implement bar(); now it does.",
    "Previously, foo() did not implement bar(); now it does.",
    "Users cannot save a draft whose title is incomplete.",
])
def test_an_ordinary_summary_is_left_alone(summary) -> None:
    assert admitted_gap(summary) == ""


def test_the_missing_part_is_asked_for_and_then_counts(drive) -> None:  # noqa: F811
    more = submit(edit("return 2", "return 1 + 1"))
    result = drive([*CHECKED, PARTIAL, more, SELECTED, GOOD, DONE], FILES)
    assert "The request remains incomplete" in result.requests[4] and "implement the missing part" in result.requests[4]
    assert result.run["verification_status"] == "verified" and result.left == [] and evidence(result) is None


def test_a_repeated_admission_is_delivered_as_unverified(drive) -> None:  # noqa: F811
    result = drive([*CHECKED, PARTIAL, PARTIAL], FILES)
    assert result.run["status"] == "done" and result.left == [] and "return 2" in result.app
    assert result.run["verification_status"] == "unverified"
    assert evidence(result).startswith("The request remains incomplete")


def test_leaving_the_sentence_out_is_not_enough(drive) -> None:  # noqa: F811
    result = drive([*CHECKED, PARTIAL, DONE], FILES)
    assert result.run["verification_status"] == "unverified" and evidence(result)


def test_an_admission_in_a_closing_message_without_a_tool_call_counts_too(drive) -> None:  # noqa: F811
    text = ("text", PARTIAL[1]["summary"])
    result = drive([*CHECKED, text, text], FILES)
    assert result.run["verification_status"] == "unverified" and result.left == [] and evidence(result)


def test_the_change_is_not_lost_on_the_last_call(drive) -> None:  # noqa: F811
    result = drive([*CHECKED, PARTIAL], FILES, max_calls=4)
    assert result.run["status"] == "done" and "return 2" in result.app
    assert result.run["verification_status"] == "unverified" and evidence(result)


def test_non_repl_finish_refuses_an_admitted_gap_once(tmp_path) -> None:
    import json
    from router.engine import Engine, validate_project
    from router.providers import Router, validate_model
    from router.store import Store

    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests/test_a.py").write_text("from app import value\ndef test_a():\n    assert value() > 0\n", encoding="utf-8")
    store = Store(tmp_path / "data")
    try:
        project = validate_project(dict(
            id="p", name="Demo", root=str(root), goal="Return 2 with parameters.",
            commands="{python} -m unittest discover -s tests -v", max_steps=10, max_calls=10,
        ), store.folder)
        store.put("project", project)
        store.put("model", validate_model(dict(id="m1", name="m1", model="test-model", base="http://127.0.0.1:1234/v1")))
        replies = [
            {"summary": "Added value. The request remains incomplete: parameters are not implemented.",
             "actions": [{"type": "edit", "path": "app.py", "old": "return 1", "new": "return 2"}],
             "verify": True, "finish": True},
            {"summary": "Parameters are impossible without a schema change.",
             "actions": [], "verify": True, "finish": True},
        ]
        seen = []

        def transport(*args):
            seen.append(args)
            reply = replies[min(len(seen) - 1, len(replies) - 1)]
            return {"choices": [{"message": {"content": json.dumps(reply)}, "finish_reason": "stop"}]}

        engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport),
                        checker=lambda *a, **k: (True, "Ran 1 test\nOK"))
        try:
            queued = engine.start("p")
            engine.thread.join(15)
            assert not engine.thread.is_alive()
            run = store.get("run", queued["id"])
        finally:
            engine.close()
    finally:
        store.close()
    assert len(seen) == 2 and "implement the missing part" in repr(seen[1])
    assert run["status"] == "done" and run["verification_status"] == "unverified"
    assert run["verification_evidence"]["admitted_gap"].startswith("The request remains incomplete")
