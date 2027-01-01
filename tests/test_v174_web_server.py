"""The dashboard server over real HTTP, with the real engine and a scripted model."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from router import checks
from router import engine as engine_mod
from router import workspace as workspace_mod
from router.engine import Engine
from router.providers import Router
from router.repl import lf_repl_daemon as daemon_mod
from router.repl import session as session_mod
from router.server import Server
from router.store import Store
from tests.test_router import model
from tests.test_v174_run_lifecycle import (APP, COMPILE, FINISH, GOOD, PATCH, PYTEST, SUITE, TEST_A, InProcessContainer, edit,
                                           py, submit)

FIXED = APP.replace("return 1", "return 2")
REPO = Path(__file__).resolve().parent.parent


def reply(turn, number=0):
    calls = turn if isinstance(turn, list) else [turn]
    return {"usage": {"prompt_tokens": 100, "completion_tokens": 10}, "choices": [{
        "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{number}_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
            for i, (name, arguments) in enumerate(calls)]}}]}


class Dashboard:
    def __init__(self, folder):
        self.root, self.script, self.calls = folder / "repo", [], 0
        for name, text in {"app.py": APP, "tests/test_a.py": TEST_A}.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
        self.store = Store(folder / "data")
        self.engine = Engine(self.store, lambda models, stop, log, keys: Router(models, stop, log, self.transport))
        self.server = Server(("127.0.0.1", 0), self.engine)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def transport(self, base, route, key, body, timeout):
        self.calls += 1
        turn = self.script.pop(0)
        return reply(turn() if callable(turn) else turn, self.calls)

    def post(self, path, data):
        return self.get(path, json.dumps(data).encode())

    def get(self, path, data=None):
        headers = {"Authorization": "Bearer " + self.server.token, "Content-Type": "application/json"}
        with urllib.request.urlopen(urllib.request.Request(self.server.url + path, data, headers), timeout=30) as response:
            return json.load(response)

    def project(self, **options):
        self.post("/api/model", model(**{"code_protocol": "native", **options.pop("model_options", {})}))
        self.post("/api/project", {"id": "p", "name": "P", "goal": "Fix app.py", "root": str(self.root), "review": False,
                                   "commands": COMPILE, "max_steps": 30, "max_calls": 30, **options})

    def run(self, *turns, resume=None):
        self.script[:] = turns
        sys.modules.pop("app", None)  # the in-process sandbox shares this interpreter's modules
        started = self.post("/api/start", {"id": "p", **({"resume_id": resume} if resume else {})})
        while self.get("/api/state")["active"]:
            time.sleep(0.02)
        return self.get("/api/run?id=" + started["id"])["run"]

    def diff(self, run):
        return self.get("/api/diff?id=" + run["id"])["diff"]

    def app(self):
        return (self.root / "app.py").read_text(encoding="utf-8")

    def close(self):
        self.server.shutdown()
        self.engine.close()
        self.server.server_close()
        self.store.close()


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    monkeypatch.setattr(daemon_mod, "signal", SimpleNamespace(
        SIGALRM=0, ITIMER_REAL=0, setitimer=lambda *a: None, signal=lambda *a: None))
    monkeypatch.setattr(session_mod, "ReplContainer", InProcessContainer)
    monkeypatch.setattr(session_mod, "LazyReplProxy", InProcessContainer)
    monkeypatch.setattr(engine_mod, "run_checks", lambda root, commands, timeout, stop, log, sandbox=None:
                        checks.run_checks(root, commands, timeout, stop, log))
    dashboard = Dashboard(tmp_path)
    yield dashboard
    dashboard.close()


@pytest.fixture
def staged(monkeypatch, tmp_path):
    """As on WSL2 with the project on /mnt/c: the run folder is outside the data folder."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(session_mod, "is_wsl", lambda *a: True)
    monkeypatch.setattr(session_mod, "is_wsl_mnt_path", lambda *a: True)


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True,
                   capture_output=True)


def test_finished_staged_run_can_be_inspected_committed_and_cleaned_up(web, staged) -> None:
    git(web.root, "init", "-q")
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        git(web.root, "config", key, value)
    git(web.root, "add", "-A")
    git(web.root, "commit", "-qm", "base")
    web.project()
    run = web.run(PATCH, SUITE, GOOD, FINISH)
    assert run["status"] == "done", run.get("error")
    assert "-    return 1\n+    return 2\n" in web.diff(run)
    assert run["checkpoint_steps"] == [1]
    assert web.get(f"/api/check?id={run['id']}&check={run['checks'][-1]['report_file']}")["report"]
    assert web.get("/api/storage")["runs_bytes"] > 0
    assert web.post("/api/commit", {"id": run["id"], "message": "fix"})["paths"] == ["app.py"]

    folder = Path(run["staged_run_dir"])
    assert folder.is_dir() and folder.parent != web.store.folder / "runs"
    web.store.put("run", {**web.store.get("run", run["id"]), "finished": 1})
    assert web.post("/api/cleanup", {"older_than_days": 30})["removed"] == 1
    assert not folder.exists()


def test_cleanup_never_deletes_a_folder_lowforge_did_not_create(web, staged, tmp_path) -> None:
    run_id = "a" * 32
    precious = tmp_path / "elsewhere" / run_id
    precious.mkdir(parents=True)
    web.store.put("run", {"id": run_id, "status": "done", "finished": 1, "staged_run_dir": str(precious)})
    assert web.post("/api/cleanup", {"older_than_days": 30})["removed"] == 0
    assert precious.is_dir()


@pytest.mark.parametrize("lazy", [False, True])
def test_a_looping_staged_run_can_be_resumed_without_losing_its_changes(web, staged, monkeypatch, lazy) -> None:
    if lazy:  # large projects compare file stats before hashing
        monkeypatch.setattr(workspace_mod, "LAZY_HASH_THRESHOLD", 1)
        (web.root / "app.py").chmod(0o700)
    web.project()
    run = web.run(PATCH, *[py("print(1)")] * 8)
    assert run["status"] == "loop_detected" and run["unpublished_changes"] == ["app.py"]
    assert "-    return 1\n+    return 2\n" in web.diff(run)
    run = web.run(SUITE, GOOD, FINISH, resume=run["id"])
    assert run["status"] == "done", run.get("error")
    assert run["changed"] == ["app.py"] and web.app() == FIXED
    assert "termination_kind" not in run and "unpublished_changes" not in run


def test_a_run_stopped_for_endless_research_can_be_resumed(web) -> None:
    web.project()
    run = web.run(*[py(f"print({i})") for i in range(45)])
    assert run["status"] == "failed"  # max_calls is 30 here; only the recorded status matters below
    web.project(max_calls=60)
    web.store.put("run", {**web.store.get("run", run["id"]), "status": "blocked", "termination_kind": "pre_edit_research_stall"})
    run = web.run(PATCH, SUITE, GOOD, FINISH, resume=run["id"])
    assert run["status"] == "done" and web.app() == FIXED


def test_edits_of_parallel_calls_are_shown_and_rolled_back_completely(web) -> None:
    def seen():
        shown.append(web.diff(web.store.all("run")[0]))
        return py("print(1)")

    shown, read = [], ("read_files", {"paths": ["app.py"]})
    web.project(max_calls=3, model_options={"parallel_tool_calls": True})
    run = web.run([read, PATCH], [read, submit(edit("return 2", "return 3"))], seen)
    assert "+    return 3\n" in shown[0]  # while the run is still active
    assert run["status"] == "failed" and "+    return 3\n" in web.diff(run)
    run = web.post("/api/rollback", {"id": run["id"], "step": run["checkpoint_steps"][0]})
    assert run["unpublished_changes"] == [] and (Path(run["work_dir"]) / "app.py").read_text(encoding="utf-8") == APP


def test_publish_conflict_keeps_the_list_of_changes_when_resuming_is_refused(web) -> None:
    mine = APP + "# mine\n"

    def user_edit():
        (web.root / "app.py").write_text(mine, encoding="utf-8")
        return FINISH

    web.project()
    run = web.run(PATCH, SUITE, GOOD, user_edit)
    assert run["status"] == "failed" and run["unpublished_changes"] == ["app.py"]
    run = web.run(resume=run["id"])
    assert run["status"] == "failed" and run["unpublished_changes"] == ["app.py"] and web.app() == mine
    (web.root / "app.py").write_text(APP, encoding="utf-8")
    run = web.run(SUITE, GOOD, FINISH, resume=run["id"])
    assert run["status"] == "done" and web.app() == FIXED


def test_a_run_that_made_no_progress_gets_a_new_chance_when_resumed(web, monkeypatch) -> None:
    monkeypatch.delenv("LOWFORGE_REPL_IMAGE")
    web.project(commands=PYTEST, model_options={"code_protocol": "json", "response_protocol": "native"})
    run = web.run(*[submit(verify=True)] * 6)
    assert run["termination_kind"] == "no_progress", run.get("error")
    run = web.run(submit(verify=True), submit(edit("return 1", "return 2"), finish=True), resume=run["id"])
    assert run["status"] == "done", run.get("error")


def test_going_on_after_the_call_or_step_limit_gives_a_new_budget(web, monkeypatch) -> None:
    web.project(max_calls=3)
    run = web.run(PATCH, py("print(1)"), py("print(2)"))
    assert (run["status"], run["termination_kind"], run["calls"]) == ("failed", "call_budget", 3)
    run = web.run(SUITE, GOOD, FINISH, resume=run["id"])
    assert (run["status"], run["calls"]) == ("done", 6), run["error"]
    assert web.app() == FIXED

    (web.root / "app.py").write_text(APP, encoding="utf-8")
    monkeypatch.delenv("LOWFORGE_REPL_IMAGE")
    web.project(commands=PYTEST, max_steps=1, model_options={"code_protocol": "json", "response_protocol": "native"})
    run = web.run(submit({"type": "read", "path": "app.py"}))
    assert (run["status"], run["termination_kind"]) == ("failed", "step_budget")
    run = web.run(submit(edit("return 1", "return 2"), finish=True), resume=run["id"])
    assert run["status"] == "done", run["error"]


def test_a_missing_working_copy_is_not_shown_as_deleted_files(web) -> None:
    web.project(max_calls=1)
    run = web.run(PATCH)
    Path(run["work_dir"]).rename(web.store.folder / "moved")
    with pytest.raises(urllib.error.HTTPError) as caught:
        web.diff(run)
    assert caught.value.code == 400


@pytest.mark.parametrize("ending", ["stopped", "killed", "edited", "new goal"])
def test_a_change_that_waited_for_approval_is_offered_again_without_the_model(web, ending) -> None:
    def waiting(**resume):
        started = web.post("/api/start", {"id": "p", **resume})["id"]
        while web.get("/api/run?id=" + started)["run"]["status"] != "awaiting_approval":
            assert web.get("/api/state")["active"]
            time.sleep(0.02)
        return started

    def ended():
        while web.get("/api/state")["active"]:
            time.sleep(0.02)

    web.project(publish_approval=True)
    web.script[:] = [PATCH, SUITE, GOOD, FINISH]
    sys.modules.pop("app", None)
    run_id = waiting()
    record = web.store.get("run", run_id)
    web.post("/api/stop", {})
    ended()
    if ending == "killed":  # the process died, so the record still says that the run waits
        web.store.put("run", record)
        web.store.recover()
    elif ending == "edited":
        (Path(record["work_dir"]) / "app.py").write_text(FIXED + "# more\n", encoding="utf-8")
    elif ending == "new goal":
        web.project(publish_approval=True, goal="Fix app.py and more")
    fresh = ending in ("edited", "new goal")
    web.script[:] = [SUITE, GOOD, FINISH] if fresh else []
    waiting(resume_id=run_id)
    assert web.calls == (7 if fresh else 4)
    web.post("/api/publication", {"id": run_id, "approve": True})
    ended()
    run = web.get("/api/run?id=" + run_id)["run"]
    assert (run["status"], run["verification_status"], run["changed"]) == ("done", "verified", ["app.py"]), run["error"]
    assert web.app().startswith(FIXED) and "unpublished_changes" not in run


@pytest.mark.parametrize("change", [{"commands": COMPILE + "\n{python} -c \"pass\""}, {"publish_approval": False},
                                    {"editable_test_files": ["tests/test_a.py"]}])
def test_changed_verification_settings_do_not_reuse_pending_approval(web, change) -> None:
    def ended():
        while web.get("/api/state")["active"]:
            time.sleep(0.02)

    web.project(publish_approval=True)
    web.script[:] = [PATCH, SUITE, GOOD, FINISH]
    sys.modules.pop("app", None)
    run_id = web.post("/api/start", {"id": "p"})["id"]
    while web.get("/api/run?id=" + run_id)["run"]["status"] != "awaiting_approval":
        assert web.get("/api/state")["active"]
        time.sleep(0.02)
    web.post("/api/stop", {})
    ended()
    web.project(**{"publish_approval": True, **change})
    web.script[:] = [SUITE, GOOD, FINISH]
    sys.modules.pop("app", None)
    web.post("/api/start", {"id": "p", "resume_id": run_id})
    while web.get("/api/state")["active"]:
        if web.get("/api/run?id=" + run_id)["run"]["status"] == "awaiting_approval":
            web.post("/api/publication", {"id": run_id, "approve": True})
        time.sleep(0.02)
    assert web.calls == 7


def test_rollback_and_resume_failure_clear_pending_approval(web) -> None:
    def ended():
        while web.get("/api/state")["active"]:
            time.sleep(0.02)

    web.project(publish_approval=True)
    web.script[:] = [PATCH, SUITE, GOOD, FINISH]
    sys.modules.pop("app", None)
    run_id = web.post("/api/start", {"id": "p"})["id"]
    while web.get("/api/run?id=" + run_id)["run"]["status"] != "awaiting_approval":
        assert web.get("/api/state")["active"]
        time.sleep(0.02)
    web.post("/api/stop", {})
    ended()
    run = web.get("/api/run?id=" + run_id)["run"]
    web.post("/api/rollback", {"id": run_id, "step": run["checkpoint_steps"][0]})
    assert not web.store.get("run", run_id).get("publication_pending")


def test_offer_again_keeps_first_pass_summary_and_clears_on_missing_work(web, monkeypatch) -> None:
    import threading
    from router import second_pass
    from router.workspace import Workspace
    run_id = "r" * 32
    ws = Workspace(web.root, web.store.folder / "runs" / run_id)
    ws.apply([{"type": "write", "path": "app.py", "content": FIXED}])
    record = {
        "id": run_id, "project": "p", "status": "stopped", "step": 1, "next_step": 2, "calls": 1,
        "created": time.time(), "project_config": {"root": str(web.root), "publish_approval": True},
        "verification_status": "verified", "completion_status": "verified",
    }
    second_pass.keep_first(record, ws, "first summary", "sig", 1, 1.0)
    record["second_pass"]["state"] = "running"
    record["summary"] = "stale second summary"
    monkeypatch.setattr(second_pass, "restore_first", lambda *_a: None)
    monkeypatch.setattr(web.engine, "_publication_allowed", lambda *_a: False)
    web.engine.store.put("run", record)
    web.engine._end_second_pass(record, ws, threading.Event())
    assert record["summary"] == "first summary"
    broken = {
        **record, "id": "b" * 32, "second_pass": None, "publication_pending": True,
        "staged_run_dir": str(web.store.folder / "missing"),
    }
    web.engine._offer_again(broken, threading.Event())
    assert broken["status"] == "failed" and not broken.get("publication_pending")


def test_dashboard_knows_every_final_status() -> None:
    script = (REPO / "web" / "app.js").read_text(encoding="utf-8-sig")
    labels = re.search(r"const statuses = \{(.*?)\};", script)[1]
    resumable = re.search(r"const RESUMABLE=\[(.*?)\];", script)[1]
    assert set(re.findall(r"'(\w+)'", resumable)) == set(engine_mod.RESUMABLE_STATUSES)
    for status in (*engine_mod.RESUMABLE_STATUSES, "done"):
        assert re.search(rf"\b{status}:", labels), status


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_termination_signal_stops_the_run_before_the_server_exits(tmp_path, name) -> None:
    busy, release = threading.Event(), threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            busy.set()
            release.wait(30)

    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text(APP, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key != "LOWFORGE_REPL_IMAGE"}
    process = subprocess.Popen([sys.executable, "-B", str(REPO / "main.py"), "--data-dir", str(tmp_path / "data"), "--port", "0",
                                "--no-browser"], stdout=subprocess.PIPE, text=True, encoding="utf-8",
                               env={**env, "PYTHONIOENCODING": "utf-8"})
    try:
        head = "".join(process.stdout.readline() for _ in range(5))
        url, token = re.search(r"http://127\.0\.0\.1:\d+", head)[0], re.search(r"Токен: (\S+)", head)[1]
        for path, data in (
                ("/api/model", {"id": "m", "name": "m", "model": "m", "base": f"http://127.0.0.1:{provider.server_port}/v1"}),
                ("/api/project", {"id": "p", "name": "P", "goal": "Fix", "root": str(root), "commands": COMPILE, "review": False}),
                ("/api/start", {"id": "p"})):
            headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
            urllib.request.urlopen(urllib.request.Request(url + path, json.dumps(data).encode(), headers), timeout=30).close()
        assert busy.wait(30)
        process.send_signal(getattr(signal, name))
        assert process.wait(40) == 0
    finally:
        release.set()
        process.kill()
        process.stdout.close()
        process.wait()
        provider.shutdown()
        provider.server_close()
    store = Store(tmp_path / "data")
    try:
        assert [run["status"] for run in store.all("run")] == ["stopped"]
    finally:
        store.close()
