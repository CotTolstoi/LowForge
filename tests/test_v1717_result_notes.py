"""What `lowforge run` and the web interface say about a finished change."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.cli import result_notes
from router.repl import regression
from test_v174_run_lifecycle import FINISH, GOOD, PATCH, drive  # noqa: F401
from test_v179_regression_check import BREAK, FILES, SELECTED

ROOT = Path(__file__).resolve().parents[1]


def test_a_verified_change_is_not_called_correct(drive) -> None:  # noqa: F811
    run = drive([PATCH, SELECTED, GOOD, FINISH], FILES).run
    assert run["verification_evidence"]["old_tests_passed"] == 3
    assert "old_tests_incomplete" not in run["verification_evidence"]
    notes = result_notes(run)
    assert "(`verified`)" in notes[0] and "does not show that it does what you asked for" in notes[0]
    assert notes[1:] == ["Tests that the agent ran on the final code: 1 passed.",
                         "The agent's own check of the change passed.",
                         "LowForge's own run of the existing tests: 3 passed, and it found none that the change broke."]


def test_an_unverified_change_names_its_reason_first(drive) -> None:  # noqa: F811
    run = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], FILES).run
    notes = result_notes(run)
    assert "(`unverified`)" in notes[0]
    assert notes[1].startswith("These existing tests passed before the change and fail now: tests/test_b.py::test_b.")
    assert notes[-1] == "LowForge's own run of the existing tests: 2 passed."


def test_a_comparison_that_was_cut_short_or_switched_off_is_named(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "PLUGIN", regression.PLUGIN.replace("pytest_sessionfinish", "stopped_before_the_end"))
    run = drive([PATCH, SELECTED, GOOD, FINISH], FILES).run
    assert run["verification_evidence"]["old_tests_incomplete"] is True
    assert result_notes(run)[-1].endswith("It may not have reached all of them.")


def test_a_comparison_that_did_not_run_is_named(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("LOWFORGE_REGRESSION_CHECK", "0")
    run = drive([BREAK, SELECTED, GOOD, FINISH], FILES).run
    assert run["verification_status"] == "verified"
    assert result_notes(run)[-1] == "The existing tests were not compared with your original project."


@pytest.mark.parametrize("run, expected", [
    ({"changed": []}, "No file was changed"),
    ({"verification": {"full": {"status": "failed", "current": True}}}, "These final checks failed: full."),
    ({"verification": {"full": {"status": "failed", "current": False}}}, "No passing test run counts"),
    ({"verification_status": "verified", "verification": {"full": {"status": "passed", "current": True, "test_runner": True}}},
     "A test command passed"),
    ({"verification_evidence": {"full_run_failed": {"failed": 2, "errors": 0, "cause": "unknown"}}}, "(2 failed, 0 errors)"),
    ({"verification_evidence": {"finish_refusal": "x"}}, "see `finish_refusal`"),
])
def test_other_results(run, expected) -> None:
    assert expected in "\n".join(result_notes({"changed": ["a.py"], "verification_status": "unverified", **run}))


def test_every_documented_reason_is_shown() -> None:
    table = (ROOT / "README.md").read_text(encoding="utf-8").split("| Field | Meaning |")[1].split("\n\n")[0]
    reasons = re.findall(r"^\| `(\w+)` \|.*(?:`unverified`)", table, re.M)
    web, command = ((ROOT / name).read_text(encoding="utf-8") for name in ("web/app.js", "router/cli.py"))
    assert "broken_tests" in reasons
    assert [name for name in reasons if "e." + name not in web or f'"{name}"' not in command] == []
def test_a_collection_error_marks_the_comparison_incomplete(drive) -> None:  # noqa: F811
    files = {**FILES, "tests/test_broken_collect.py": "raise RuntimeError('boom')\n"}
    run = drive([PATCH, SELECTED, GOOD, FINISH], files).run
    assert run["verification_evidence"].get("old_tests_incomplete") is True


def test_monorepo_subset_marks_the_comparison_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    (root / "libs/core/tests").mkdir(parents=True)
    (root / "libs/core/pyproject.toml").write_text("[project]\nname='core'\n", encoding="utf-8")
    (root / "libs/core/mod.py").write_text("X = 1\n", encoding="utf-8")
    (root / "libs/core/tests/test_m.py").write_text("def test_m():\n    assert 1 == 1\n", encoding="utf-8")
    ws = SimpleNamespace(work=root, root=root, before={"libs/core/mod.py": "h", "libs/core/tests/test_m.py": "h"}, changes=lambda: ["libs/core/mod.py"])
    session = SimpleNamespace(container=SimpleNamespace(artifacts=tmp_path), verification=None, _results_before={})

    def fake_run(_c, _rev, _files, _limit, results, _copied=False):
        results.passed.add("libs/core/tests/test_m.py::test_m")
        results.ended = True
        return 0.1

    monkeypatch.setattr(regression, "_related_tests", lambda _ws: ["libs/core/tests/test_m.py"])
    monkeypatch.setattr(regression, "_run", fake_run)
    regression.broken_tests(session, ws, "rev1")
    assert session.old_tests == ("rev1", 1, False)


def test_honest_wording_for_indirect_test_edits_discovered_runner_and_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from router import cli
    import json

    indirect = result_notes({"changed": ["a.py"], "verification_status": "unverified",
                             "verification_evidence": {"tests_changed_by_request": {"tests/test_a.py": "Make reliable."},
                                                       "tests_changed_without_direct_request": ["tests/test_a.py"]}})
    assert any("did not directly ask for it" in line for line in indirect)

    discovered = result_notes({"changed": ["a.py"], "verification_status": "verified",
                               "verification": {"discovered_existing_tests": {"status": "passed", "current": True, "test_runner": True}}})
    assert not any("configured test command" in line for line in discovered)

    config = tmp_path / "config.toml"
    config.write_text(cli.default_config_toml(), encoding="utf-8")
    run = {"changed": ["a.py"], "verification_status": "verified"}
    monkeypatch.setattr(cli, "run_headless", lambda *_, **__: {"run_record": run, "status": "complete", "exit_code": 0, "elapsed": 1})
    assert cli.main(["run", str(tmp_path), "--goal", "g", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["verification_notes"] == result_notes(run)
    note_lines = captured.err.strip().splitlines()[-len(result_notes(run)):]
    assert all(line.startswith("- ") for line in note_lines), repr(captured.err)

    assert "не просило про це прямо" in (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    assert "317 finished runs" not in (ROOT / "README.md").read_text(encoding="utf-8")


def test_late_files_that_do_not_finish_mark_the_comparison_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = SimpleNamespace(work=tmp_path, root=tmp_path, before={"app.py": "h", "tests/test_m.py": "h"}, changes=lambda: ["app.py"])
    session = SimpleNamespace(container=SimpleNamespace(artifacts=tmp_path), verification=None, _results_before={})

    def fake_run(_c, _rev, files, _limit, results, _copied=False):
        results.passed.add("tests/test_m.py::test_m")
        results.ended = files != ["tests/test_late.py"]
        return 0.1

    monkeypatch.setattr(regression, "_run", fake_run)
    for late, whole in (([], True), (["tests/test_late.py"], False)):
        monkeypatch.setattr(regression, "_not_reached", lambda *_: late)
        regression.broken_tests(session, ws, "rev1")
        assert session.old_tests == ("rev1", 1, whole)
