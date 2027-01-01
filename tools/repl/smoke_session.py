"""Exercises actual Docker mounts, both local sockets, and daemon restart."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from router.repl.session import Session, resolve_ext4_run_dir
from router.engine import Engine, validate_project
from router.providers import Router, validate_model
from router.store import Store
from tests.test_lsp import RICH_SERVER
from tests.test_mcp import LEGACY_SERVER, config as mcp_config


def exercise_engine(root: Path, image: str) -> None:
    workspace = root / "engine-work"
    workspace.mkdir()
    (workspace / "app.py").write_text("value = 1\n", encoding="utf-8")
    (workspace / "test_app.py").write_text(
        "from app import value\n\ndef test_value():\n    assert value == 2\n", encoding="utf-8")
    os.environ["LOWFORGE_REPL_IMAGE"] = image
    store = Store(root / "data")
    store.put("model", validate_model({"id": "mock", "model": "mock", "name": "Mock",
                                       "base": "http://127.0.0.1:9876/v1", "reasoning_effort": "none",
                                       "response_protocol": "text"}))
    store.put("project", validate_project({"id": "p", "name": "pytest revision smoke",
              "root": str(workspace), "goal": "Change value to 2 in app.py.",
              "model_preflight": False, "review": False, "max_calls": 10,
              "commands": "{python} -m pytest -q", "max_steps": 8}, store.folder))
    inspect = {"tool": "py_repl", "arguments": {"code": "lf.ast.outline('app.py')"}}
    patch = {"summary": "Update value", "actions": [{"type": "edit", "path": "app.py",
             "old": "value = 1", "new": "value = 2"}], "finish": True}
    verify = {"tool": "py_repl", "arguments": {"code": "lf.test.run()"}}
    finish = {"summary": "Verified", "actions": [], "finish": True}
    responses = [inspect, inspect, inspect, inspect, inspect, patch, verify, finish]
    requests: list[list[dict[str, object]]] = []

    def transport(_base: str, _route: str, _key: str, body: dict[str, Any],
                  _timeout: int) -> dict[str, Any]:
        messages = body["messages"]
        if requests:
            previous = requests[-1]
            assert messages[:len(previous)] == previous
        requests.append(messages)
        result = responses[len(requests) - 1]
        return {"choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}]}

    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        run = engine.start("p")
        thread = engine.thread
        assert thread is not None
        thread.join(45)
        assert not thread.is_alive(), "Timed out waiting for Engine"
        saved = store.get("run", run["id"])
        assert saved["status"] == "done", saved.get("error") or saved.get("report")
        assert saved["completion_status"] == "verified"
        assert (workspace / "app.py").read_text(encoding="utf-8").strip() == "value = 2"
        assert "5 exploration turns" in str(requests[5][-1]["content"])
        assert "Auto Fast Gate" in str(requests[6][-1]["content"])
        assert "Phase Done Guard" in str(requests[6][-1]["content"])
        assert "test_digests" in str(requests[7][-1]["content"])
    finally:
        engine.close()
        store.close()
        os.environ.pop("LOWFORGE_REPL_IMAGE", None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="lowforge-repl:1.6-wsl")
    parser.add_argument("--directory", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="lf-smoke-", dir=args.directory) as temporary:
        root = Path(temporary)
        workspace = root / "work"
        skills = root / "skills"
        workspace.mkdir()
        skills.mkdir()
        (workspace / "test_sample.py").write_text("def test_ready():\n    assert True\n", encoding="utf-8")
        (skills / "review.md").write_text("# Review instructions\n", encoding="utf-8")
        run_dir, staged_smoke = resolve_ext4_run_dir(workspace, root / "run", f"smoke-{os.getpid()}")
        session = Session(workspace, run_dir, args.image, skills,
                          [mcp_config(LEGACY_SERVER)],
                          {"python": [sys.executable, "-u", "-c", RICH_SERVER]}, 10)
        try:
            session.start()
            session.sandbox_ready()
            session.enter_phase(0, "a")
            assert session.verification.collected == 1
            result = session.container.request("exec", code=(
                "import os\nassert os.getuid() != 0\nassert not os.access('/workspace', os.W_OK)\n"
                "assert not os.access('/skills', os.W_OK)\nassert lf.skills.load('review').strip() == '# Review instructions'\n"
                "assert sorted(os.listdir('/sys/class/net')) == ['lo']\n"
                "assert lf.mcp.search('echo')[0]['name'] == 'fixture/echo'\n"
                "assert lf.mcp.search('hidden') == []\n"
                "assert lf.mcp.describe('fixture/echo')['inputSchema']['type'] == 'object'\n"
                "assert lf.mcp.call('fixture/echo', text='hello')['content'][0]['text'] == 'hello'\n"
                "assert lf.mcp.call('fixture/echo', text='x' * 5000)['blob_id'].startswith('b')\n"
                "assert lf.lsp.diagnostics(['test_sample.py'])[0]['message'] == 'fixture diagnostic'\n"
                "lf.test.run()"), workspace_rev="a")
            assert result["status"] == "ok", result
            assert result["test_digests"][0]["passed"] == 1, result
            blob = result["test_digests"][0]["full_log_blob_id"]
            assert any(row["blob_id"] == blob for row in session.blobs.list())
            subprocess.run(["docker", "stop", "-t", "1", session.container.name], check=True, capture_output=True)
            restart = session.container.request("ping")
            assert restart["repl_restarted"] is True, restart
            result = session.container.request(
                "exec", code=f"assert any(row['blob_id'] == '{blob}' for row in lf.blobs.list())")
            assert result["status"] == "ok", result
            (workspace / "test_sample.py").unlink()
            (workspace / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
            session.enter_phase(1, "b")
            assert session.verification.collected == 0
            assert session.finish_blocker("b", ["sample.py"]) is None
            (workspace / "sample.py").write_text("raise RuntimeError('broken import')\n", encoding="utf-8")
            assert "Smoke imports failed" in (session.finish_blocker("c", ["sample.py"]) or "")
        finally:
            session.close()
            if staged_smoke and run_dir.exists():
                shutil.rmtree(run_dir, ignore_errors=True)
        exercise_engine(root, args.image)
    print("PASS: readonly mounts, non-root UID, both Unix sockets, pytest, and blob persistence after restart")
    print("PASS: Engine append-only messages, Progress Hook, Fast Gate, Phase Done Guard, and verified publication")


if __name__ == "__main__":
    main()
