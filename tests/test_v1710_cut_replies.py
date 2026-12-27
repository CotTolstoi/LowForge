"""A reply that runs out of output tokens while the model is thinking must not lose what it worked out."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from benchmarks import run_lowforge

MARK = "[YOUR NOTES]"


def call(name: str, **arguments) -> dict:
    return {"message": {"content": None, "tool_calls": [{"id": f"call_{name}", "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}]}, "finish_reason": "tool_calls"}


def cut(thought: str | None) -> dict:
    return {"message": {"content": None, "reasoning_content": thought}, "finish_reason": "length"}


def run(tmp_path, monkeypatch, replies: list[dict]) -> tuple[dict, list[str]]:
    """Run LowForge against scripted replies. Returns the report and the last message of every request."""
    monkeypatch.setenv("TEST_CUT_KEY", "sk-cut-never-log")
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "lowforge-repl:1.6-wsl")
    monkeypatch.setenv("LOWFORGE_FEATURE_LITE", "1")
    project = tmp_path / "fixture"
    project.mkdir()
    (project / "task.md").write_text("Fix add(a, b) in calc.py.\n", encoding="utf-8")
    (project / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (project / "test_calc.py").write_text("from calc import add\n\n\ndef test_calc():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (tmp_path / "manifest.json").write_text(json.dumps([{"id": "cut", "path": str(project)}]), encoding="utf-8")
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(json.dumps(body["messages"][-1], ensure_ascii=False))
            data = json.dumps({"choices": [replies[min(len(seen), len(replies)) - 1]],
                               "usage": {"prompt_tokens": 500, "completion_tokens": 40}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError as error:
        if getattr(error, "winerror", None) == 10013:
            pytest.skip("Environment denies loopback sockets")
        raise
    Thread(target=server.serve_forever, daemon=True).start()
    out = tmp_path / "out" / "run.json"
    try:
        run_lowforge.main([
            "cut", str(project), "--v16-micro", "--task-file", str(project / "task.md"),
            "--base-url", f"http://127.0.0.1:{server.server_port}/v1", "--allow-insecure-http", "--api-key-env", "TEST_CUT_KEY",
            "--api-protocol", "chat_completions", "--model", "fake", "--no-planner", "--output", str(out),
            "--raw-log", str(tmp_path / "out" / "raw.log")])
    finally:
        server.shutdown()
        server.server_close()
    return json.loads(out.read_text(encoding="utf-8")), seen


FIX = call("submit_actions", summary="Fix add", verify=True, finish=False,
           actions=[{"type": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"}])
# LowForge does not accept a finish before the tests ran on the final code.
DONE = [FIX, call("py_repl", code="print(lf.test.run())"),
        call("submit_actions", summary="Done", verify=True, finish=True, actions=[])]
READ = call("read_files", paths=["calc.py"])


def test_the_next_request_carries_the_unfinished_notes(tmp_path, monkeypatch):
    report, seen = run(tmp_path, monkeypatch, [cut("PLAN-A change the sign"), *DONE])
    assert MARK not in seen[0]
    assert MARK in seen[1] and "PLAN-A change the sign" in seen[1]
    assert report["status"] == "complete"


def test_notes_of_two_cut_replies_add_up_and_end_with_the_next_good_reply(tmp_path, monkeypatch):
    _, seen = run(tmp_path, monkeypatch, [READ, cut("PLAN-A"), cut("PLAN-B"), READ, cut("PLAN-C"), FIX])
    assert "PLAN-A" in seen[2]
    assert "PLAN-A" in seen[3] and "PLAN-B" in seen[3]
    assert MARK not in seen[4]
    assert "PLAN-C" in seen[5] and "PLAN-A" not in seen[5]


def test_long_notes_keep_their_end_and_missing_notes_add_nothing(tmp_path, monkeypatch):
    _, seen = run(tmp_path, monkeypatch, [READ, cut("START" + "x" * 40_000 + "DECISION"), READ, cut(None), FIX])
    assert "DECISION" in seen[2] and "START" not in seen[2] and len(seen[2]) < 34_000
    assert "output token limit" in seen[4] and MARK not in seen[4]
