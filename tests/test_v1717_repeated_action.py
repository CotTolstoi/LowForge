"""A model that repeats an action with no workspace changes ends as `loop_detected`."""
from __future__ import annotations

from tests.test_v174_run_lifecycle import APP, BAD, drive, submit  # noqa: F401
from tests.test_v174_web_server import web  # noqa: F401

FAILED_EDIT = [submit(BAD)] * 5


def test_without_a_change_the_run_ends_as_loop_detected(drive) -> None:  # noqa: F811
    result = drive(FAILED_EDIT)
    assert (result.run["status"], result.run["termination_kind"]) == ("loop_detected", "loop_detected")
    assert result.app == APP and len(result.left) == 3


def test_without_the_sandbox_and_no_change_the_run_ends_as_loop_detected(web, monkeypatch) -> None:  # noqa: F811
    monkeypatch.delenv("LOWFORGE_REPL_IMAGE")
    web.project(model_options={"code_protocol": "json", "response_protocol": "native"})
    run = web.run(*[submit({"type": "read", "path": "app.py"})] * 5)
    assert (run["status"], run["termination_kind"]) == ("loop_detected", "loop_detected")
    assert web.app() == APP
