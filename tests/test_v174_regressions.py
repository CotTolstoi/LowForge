"""Regressions that an independent review found in the first version of the 1.7.4 fixes."""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from router import checks, cli, runner
from router.repl.session import _behavioral_contract_check
from router.runner import _discard_run_files
from tests.test_v174_run_lifecycle import FINISH, PATCH, PYTEST, drive, edit, py, submit  # noqa: F401

SUITE = py("print(lf.test.run())")
GOOD = py("import app\nassert app.value() == 2")
MANY = "import pytest\n@pytest.mark.parametrize('i', range(120))\ndef test_m(i):\n    assert True\n"


def test_a_change_that_breaks_a_test_outside_the_command_is_not_verified(drive):
    files = {"tests/test_b.py": "from app import value\ndef test_b():\n    assert value() == 1\n"}
    r = drive([PATCH, SUITE, py("print(lf.test.run(k='not test_b'))"), GOOD, *[FINISH] * 6], files,
              commands=PYTEST + " tests/test_a.py")
    assert r.run.get("verification_status") != "verified"


def test_reading_the_source_does_not_confirm_a_wrong_patch(drive):
    look = py("lines = open('app.py').read().splitlines()\nhits = [l for l in lines if 'return 3' in l]\nassert hits")
    r = drive([submit(edit("return 1", "return 3")), py("print(lf.test.run(targets=['tests']))"),
               py("print(lf.test.run(targets=['tests'], k='not test_a'))"), look, *[FINISH] * 6], {"tests/test_m.py": MANY})
    assert r.run.get("verification_status") != "verified"


@pytest.mark.parametrize("code, counts", [
    ("lines = open('a.py').read().splitlines()\nhits = [l for l in lines if 'x' in l]\nassert hits", False),
    ("import app\nr = app.render()\nlines = r.splitlines()\nassert lines[0] == 'x'", True),
    ("import app\nr = app.call()\nv = float(r.x[0])\nassert v == 1", True),
])
def test_assignments_are_followed_only_from_project_calls(code, counts):
    assert _behavioral_contract_check(code) is counts


def test_real_tests_after_skipped_ones_count(drive):
    files = {"tests/test_net.py": "import pytest\n@pytest.mark.skip\ndef test_n():\n    pass\n"}
    r = drive([PATCH, SUITE, GOOD, FINISH, FINISH, FINISH], files, commands=PYTEST + " tests/test_net.py")
    assert r.run["verification_status"] == "verified"


def test_src_modules_named_like_the_standard_library_stay_off_the_path(drive, tmp_path):
    (tmp_path / "x/src").mkdir(parents=True)
    assert checks.src_importable(tmp_path / "x")
    (tmp_path / "x/src/logging.py").write_text("")
    assert not checks.src_importable(tmp_path / "x")
    files = {"src/__init__.py": "", "src/logging.py": "def setup():\n    return 1\n"}
    r = drive([PATCH, SUITE, GOOD, FINISH, FINISH, FINISH], files, commands=PYTEST)
    assert (r.run["status"], r.run["verification_status"]) == ("done", "verified")


def test_json_out_probe_leaves_no_file_in_the_project(tmp_path, monkeypatch):
    out = tmp_path / "result.json"
    seen = []

    def fake(config, **_):
        seen.append(out.exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_headless", fake)
    config = tmp_path / "c.toml"
    config.write_text('[providers.mock]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\n'
                      'roles = ["code"]\nallow_insecure_http = true\n')
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM))}
    try:
        cli.main(["run", str(tmp_path), "--goal", "t", "--config", str(config), "--json-out", str(out)])
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler)
    assert seen == [False]


def test_a_second_interrupt_keeps_the_working_copy(drive, monkeypatch, tmp_path):
    removed = []
    monkeypatch.setattr(runner, "_discard_run_files", lambda *a: removed.append(a))

    def interrupted(*_a, **_k):
        raise SystemExit  # not handled by run_headless, like a signal during its clean-up

    monkeypatch.setattr(runner, "wait_for_engine", interrupted)
    with pytest.raises(SystemExit):
        drive([PATCH, SUITE, FINISH], data_dir=None, cleanup_data_dir=True)
    assert removed == []


def test_backup_of_a_staged_run_is_kept(tmp_path):
    data, staged = tmp_path / "data", tmp_path / "staged"
    data.mkdir()
    for name in ("backup/app.py", "work/app.py", "log.txt"):
        (staged / name).parent.mkdir(parents=True, exist_ok=True)
        (staged / name).write_text("x")
    assert _discard_run_files(data, {"staged_run_dir": str(staged), "work_dir": str(staged / "work")}) is None
    assert [p.name for p in staged.iterdir()] == ["backup"] and not data.exists()


@pytest.mark.skipif(os.name == "nt", reason="needs a shell script as cargo")
@pytest.mark.parametrize("passed, verified", [(0, False), (3, True)])
def test_cargo_without_tests_is_no_evidence(tmp_path, monkeypatch, passed, verified):
    import threading

    from router.engine import has_current_test_evidence, validate_project
    from router.verification import Verification
    from router.workspace import Workspace

    tool = tmp_path / "bin/cargo"
    tool.parent.mkdir()
    tool.write_text(f"#!/bin/sh\necho 'test result: ok. {passed} passed; 0 failed; 0 ignored'\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}{os.pathsep}{os.environ['PATH']}")
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src/lib.rs").write_text("pub fn f()->i32{1}\n")
    (root / "Cargo.toml").write_text("[package]\nname='demo'\n")
    workspace = Workspace(str(root), tmp_path / "run", {}, [])
    (workspace.work / "src/lib.rs").write_text("pub fn f()->i32{99}\n")
    project = validate_project({"id": "a" * 32, "name": "n", "goal": "g", "root": str(root), "commands": "cargo test"},
                               tmp_path / "d")
    verification = Verification(workspace, project, threading.Event(), lambda *_: None)
    assert verification.run_all(final=True)[0]
    assert has_current_test_evidence(verification, workspace) is verified


# --- files, search and streaming ---

def workspace_with(tmp_path, files, extra=0):
    from router.workspace import Workspace

    root = tmp_path / "p"
    root.mkdir()
    for i in range(extra):
        (root / f"m{i}.txt").write_text(str(i))
    for name, data in files.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(data)
    return root, Workspace(root, tmp_path / "state")


@pytest.mark.parametrize("change, conflict", [("touch", False), ("edit", True)])
def test_large_projects_conflict_only_on_real_changes(tmp_path, change, conflict):
    from router.repl.edit_apply import apply_batch

    root, ws = workspace_with(tmp_path, {"a.py": b"x = 1\n"}, extra=320)
    action = {"type": "edit", "path": "a.py", "old": "x = 1", "new": "x = 2"}
    ws.capture_step([action], 1)
    apply_batch(ws, [action])
    if change == "touch":
        os.utime(root / "a.py", ns=(1, 1))
    else:
        (root / "a.py").write_text("x = 9\n")
    if conflict:
        with pytest.raises(ValueError):
            ws.publish()
        assert (root / "a.py").read_text() == "x = 9\n"
    else:
        ws.publish()
        assert (root / "a.py").read_text() == "x = 2\n"


def test_a_minified_line_does_not_hide_other_search_results(tmp_path):
    from router.repl.source_reader import read_files

    files = {f"pkg/f{i}.py": b"needle = 1\n" for i in range(40)}
    files["pkg/a.min.js"] = b"var a=1;" * 2000 + b"needle" + b";b=2" * 4000
    _, ws = workspace_with(tmp_path, files)
    out = read_files(ws.work, ["pkg"], grep_pattern="needle")
    assert all(f"pkg/f{i}.py" in out for i in range(40))
    assert max(map(len, out.splitlines())) < 600


BODY = b"def f(rows):\n    for r in rows:\n        use(r)\n    log(rows)\n    done(rows)\n    return 1\n"


def test_an_already_indented_replacement_is_not_moved_into_the_loop(tmp_path):
    from router.repl.edit_apply import apply_batch

    _, ws = workspace_with(tmp_path, {"m.py": BODY})
    apply_batch(ws, [{"type": "edit", "path": "m.py", "old": "log(rows)\ndone(rows)",
                      "new": "    log(rows, 1)\n    done(rows)"}])
    assert (ws.work / "m.py").read_bytes() == BODY.replace(b"log(rows)", b"log(rows, 1)")


def test_edit_lines_accepts_the_revision_shown_for_a_file_with_bom(tmp_path):
    import re

    from router.repl.edit_apply import apply_batch
    from router.repl.source_reader import read_files

    _, ws = workspace_with(tmp_path, {"a.py": b"\xef\xbb\xbfx = 1\ny = 2\n"})
    rev = re.search(r"rev:(\w+)", read_files(ws.work, ["a.py"]))[1]
    batch = apply_batch(ws, [{"type": "edit_lines", "path": "a.py", "file_rev": rev,
                              "edits": [{"start_line": 2, "end_line": 2, "new_lines": "y = 5"}]}])
    assert [(o.status, o.code) for o in batch.outcomes] == [("ok", None)]
    assert (ws.work / "a.py").read_bytes() == b"\xef\xbb\xbfx = 1\ny = 5\n"


def test_a_stream_with_a_new_id_in_every_chunk_is_one_call():
    import json
    import time

    from router.streaming import ChatStream

    stream = ChatStream({}, time.monotonic(), 4000)
    parts = [("A", "read_files", ""), ("X1", None, '{"paths": '), ("X2", None, '["a.py"]}')]
    for i, (cid, name, args) in enumerate(parts):
        call = {"index": 0, "id": cid, "function": {"arguments": args, **({"name": name} if name else {})}}
        choice = {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls" if i == 2 else None}
        stream.feed(b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n")
    stream.feed(b"data: [DONE]\n\n")
    calls = stream.result()["choices"][0]["message"]["tool_calls"]
    assert [c["function"]["arguments"] for c in calls] == ['{"paths": ["a.py"]}']


def test_a_slow_warm_up_does_not_stop_the_sandbox(monkeypatch, tmp_path):
    from router.repl import container as module

    def slow(command, **_):
        raise subprocess.TimeoutExpired(command, 10)

    monkeypatch.setattr(module.subprocess, "run", slow)
    box = module.ReplContainer.__new__(module.ReplContainer)
    box.name = "x"
    box._precompile()


@pytest.mark.parametrize("text, kept", [
    ("self._password = raw_password", True),
    ("DB_PASSWORD=correcthorsebattery", False),
    ("db_password = hunter2hunter2", False),
    ("password = raw_password", False),
])
def test_redaction_keeps_plain_code(text, kept):
    from router.redaction import redact

    assert (redact(text) == text) is kept


def test_a_summary_may_mention_a_tool_call_tag():
    from router.providers import json_object
    from router.repl.tool_registry import decode_tool_turn

    turn = decode_tool_turn({"content": "Done. The parser now reads the <tool_call> tag."}, json_object, native=True)
    assert turn


@pytest.mark.parametrize("stdout, notice, scoped", [
    ("12 ", "pytest collected 12 tests.", False),
    ("0 pytest collection degraded (exit 124, log x)", "their number is unknown", True),  # targeted runs are enough
    ("0 pytest collection degraded (exit 2, log x)", "collected 0 tests (pytest collection degraded (exit 2", False),
])
def test_a_slow_test_listing_is_not_reported_as_no_tests(tmp_path, stdout, notice, scoped):
    from tests.test_v173_patch_gate import _phase_session

    sess = _phase_session(tmp_path)
    sess.run_window = None
    (tmp_path / "tests/runtests.py").unlink(missing_ok=True)
    sess.repo_graph = None
    sess.profile = SimpleNamespace(mode="standard")
    sess.container = SimpleNamespace(request=lambda *_a, **_k: {"status": "ok", "stdout": stdout + "\n"})
    sess.enter_phase(0, "rev")
    assert notice in sess.collection_notice
    assert sess.verification.allow_scoped is scoped
    assert not sess.verification.collection_deferred  # a project whose only "test" is a slow script can still finish


@pytest.mark.skipif(os.name != "posix", reason="signals a process group")
def test_ctrl_c_in_the_terminal_does_not_interrupt_docker(tmp_path):
    """A terminal sends Ctrl-C to the whole process group, which used to cut off the removal of the sandbox."""
    fake = tmp_path / "docker"
    fake.write_text(f"#!/bin/sh\ntouch {tmp_path}/started\nsleep 1\necho removed > {tmp_path}/done\n", encoding="utf-8")
    fake.chmod(0o755)
    code = ("import signal; signal.signal(signal.SIGINT, lambda *_: None)\n"  # docker runs in a worker thread
            "from router.repl.container import _docker; _docker('rm', timeout=20)")
    run = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stderr=subprocess.DEVNULL,
                           cwd=Path(__file__).parents[1], env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    deadline = time.monotonic() + 20
    while not (tmp_path / "started").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    os.killpg(run.pid, signal.SIGINT)
    run.wait(20)
    while not (tmp_path / "done").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (tmp_path / "done").exists()


INI = "[tool.pytest.ini_options]\n"


@pytest.mark.parametrize("name, before, after, hidden", [
    ("pyproject.toml", INI, INI + 'markers = ["slow: marks tests as slow (deselect with \'-m \\"not slow\\"\')"]\n', False),
    ("pyproject.toml", INI + "addopts = \"-m 'not slow'\"\n", INI + "addopts = \"-ra -m 'not slow'\"\n", False),
    ("pyproject.toml", INI + "addopts = \"-m 'not slow'\"\n", INI + "addopts = \"-m 'not slow and not net'\"\n", True),
    ("pyproject.toml", INI, INI + 'addopts = [\n  "-ra",\n  "--ignore=tests/test_a.py",\n]\n', True),
    ("setup.cfg", "[tool:pytest]\n", "[tool:pytest]\naddopts = -ra\n    --deselect tests/test_a.py::test_a\n", True),
    ("pytest.ini", "[pytest]\n", "[pytest]\naddopts = --cov=app --import-mode=importlib\n", False),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {"test": "jest --coverage"}}', False),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {"test": "tsc && jest"}}', False),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {"test": "jest -t smoke"}}', True),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {"test": "jest || true"}}', True),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {"test": "true"}}', True),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {}}', True),
])
def test_only_new_filters_can_hide_tests(tmp_path, name, before, after, hidden):
    from tests.test_v174_weak_evidence import evidence

    facts = evidence(tmp_path, {"tests/test_a.py": "def test_a(): pass\n", name: before}, {name: after})
    assert ("tests_may_be_hidden" in facts) is hidden


def test_a_character_the_encoding_cannot_store_leaves_the_whole_batch_undone(tmp_path):
    from router.workspace import Workspace

    root = tmp_path / "project"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "b.py").write_bytes(b"# -*- coding: latin-1 -*-\ny = 1\n")
    workspace = Workspace(root, tmp_path / "run")
    with pytest.raises(ValueError):
        workspace.apply([{"type": "edit", "path": "a.py", "old": "x = 1", "new": "x = 2"},
                         {"type": "edit", "path": "b.py", "old": "y = 1", "new": "y = '\u2192'"}])
    assert workspace.changes() == []


def test_an_empty_finish_reason_does_not_complete_a_cut_stream():
    from router.providers import ProviderError
    from router.streaming import ChatStream

    stream = ChatStream({}, time.monotonic(), 1000)
    stream.feed(b'data: {"choices":[{"index":0,"delta":{"content":"I will "},"finish_reason":""}]}\n\n')
    with pytest.raises(ProviderError):
        stream.result()


def test_the_cost_estimate_expects_the_repeated_prompt_to_be_cached():
    from router.providers import Router

    router = Router([], threading.Event(), lambda _message: None)
    model = {"id": "m", "pricing": {"input_per_1m_usd": 1.0, "cached_input_per_1m_usd": 0.1}}
    router._finalize_usage_and_cost(model, {}, {"estimated_input_tokens": 100_000})
    assert router.unreported_cost_usd == pytest.approx(0.1)
    router._finalize_usage_and_cost(model, {}, {"estimated_input_tokens": 110_000})
    assert router.unreported_cost_usd == pytest.approx(0.1 + 0.01 + 0.01)


def test_json_output_survives_a_code_page_without_the_character(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding="cp1251"))  # piped output on Windows
    monkeypatch.setattr(cli, "run_doctor", lambda **_: {"status": "ok", "detail": "a → b"})
    assert cli.main(["doctor", "--json"]) == 0
    sys.stdout.flush()
    assert json.loads(raw.getvalue())["detail"] == "a → b"
