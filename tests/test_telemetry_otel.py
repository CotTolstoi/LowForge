import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from benchmarks.release_1_6 import EXPECTED_TOOL_SURFACE_DIGEST, run_release_validation
from router.engine import Engine
from router.providers import ProviderError, Router
from router.store import Store
from router.telemetry import compute_run_kpis, export_otel_jsonl, otel_request_record


def test_otel_record_kpis_and_export(tmp_path: Path) -> None:
    run = {
        "id": "a" * 32,
        "status": "done",
        "calls": 4,
        "model_metrics": {
            "requests": [
                {"call": 1, "model": "gpt-6-luna", "input_tokens": 1000, "output_tokens": 100, "cached_input_tokens": 0, "wait_seconds": 0.4},
                {"call": 2, "model": "gpt-6-luna", "input_tokens": 1000, "output_tokens": 150, "cached_input_tokens": 800, "wait_seconds": 0.2},
            ],
        },
        "tool_metrics": [
            {"name": "apply_batch", "actions": 4, "committed": 3, "failed": 1},
        ],
        "repl_completion_events": [
            {"event": "diff_audit_completed", "call": 2, "blockers": 1, "notes": 0},
            {"event": "diff_audit_completed", "call": 3, "blockers": 0, "notes": 1},
            {"event": "patch_applied", "call": 2},
            {"event": "verify_passed", "call": 3},
        ],
    }
    rec = otel_request_record(run["id"], run["model_metrics"]["requests"][1])
    assert rec["gen_ai.operation.name"] == "chat"
    assert rec["gen_ai.request.model"] == "gpt-6-luna"
    assert rec["gen_ai.usage.input_tokens"] == 1000
    assert rec["gen_ai.usage.cache_read.input_tokens"] == 800
    assert rec["lowforge.cached_tokens_ratio"] == 0.8

    kpis = compute_run_kpis(run)
    assert kpis["cache_hit_ratio"] == 0.4
    assert kpis["edit_apply_fail_rate"] == 0.25
    assert kpis["termination_lag_steps"] == 1
    assert kpis["audit_false_blocker_rate"] == 0.5

    out = export_otel_jsonl(tmp_path / "nested" / "otel_genai.jsonl", run)
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 3
    assert lines[0]["gen_ai.usage.cache_read.input_tokens"] == 0
    assert lines[-1]["gen_ai.operation.name"] == "run_summary"
    assert lines[-1]["lowforge.kpis"] == kpis


@pytest.mark.parametrize("fail_second", [False, True])
def test_engine_live_exports_otel_genai_jsonl(tmp_path: Path, fail_second: bool) -> None:
    project_root = tmp_path / "proj"
    project_root.mkdir()
    (project_root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (project_root / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n\nclass CalcTests(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
        encoding="utf-8",
    )

    store = Store(tmp_path / "data")
    store.put("project", {
        "id": "p1",
        "name": "p1",
        "goal": "Fix add(a, b) in calc.py",
        "root": str(project_root),
        "commands": "{python} -m unittest discover -s . -p test_*.py",
        "max_steps": 3,
    })
    store.put("model", {
        "id": "m1",
        "name": "mock-coder",
        "model": "gpt-6-luna",
        "base": "http://127.0.0.1:9/v1",
        "roles": ["code"],
        "enabled": True,
    })

    calls = 0

    def transport(base, route, key, body, timeout):
        nonlocal calls
        calls += 1
        if fail_second and calls == 2:
            raise ProviderError("Mock terminal error", False, kind="invalid_prompt")
        action = ({"type": "read", "path": "calc.py"} if fail_second else
                  {"type": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"})
        return {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "summary": "Fix add",
                        "finish": not fail_second,
                        "actions": [action],
                    }),
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 50,
                "prompt_tokens_details": {"cached_tokens": 400},
            },
        }

    def factory(models, stop, log, keys):
        return Router(models, stop, log, transport=transport)

    engine = Engine(store, factory)
    try:
        run = engine.start("p1")
        deadline = time.time() + 15
        while time.time() < deadline:
            cur = store.get("run", run["id"])
            if cur.get("status") not in ("queued", "running", "publishing"):
                run = cur
                break
            time.sleep(0.05)
    finally:
        engine.close()

    run = store.get("run", run["id"])  # The telemetry path is saved after the final status.
    assert run["status"] == ("failed" if fail_second else "done"), run.get("error")
    assert calls == run["calls"] == (2 if fail_second else 1)
    otel_path = Path(run["otel_telemetry_path"])
    assert otel_path.is_file()
    rows = [json.loads(line) for line in otel_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("gen_ai.operation.name") == "chat" for r in rows)
    assert rows[-1]["gen_ai.operation.name"] == "run_summary"
    assert rows[-1]["lowforge.kpis"]["cache_hit_ratio"] == 0.8
    assert rows[-1]["lowforge.kpis"]["calls"] == run["calls"]
    assert rows[-1]["lowforge.kpis"]["requests"] == len(rows) - 1 == calls


def test_release_1_6_dry_run_and_cli(tmp_path: Path) -> None:
    report = run_release_validation(dry_run=True, work_root=tmp_path / "work")
    assert report["all_gates_passed"] is True
    assert report["tool_surface_digest"] == EXPECTED_TOOL_SURFACE_DIGEST
    assert all(gate["passed"] for gate in report["gates"].values())

    out_json = tmp_path / "v16-validation.json"
    proc = subprocess.run(
        [sys.executable, "-m", "benchmarks.release_1_6", "--dry-run", "--output", str(out_json)],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(proc.stdout.strip())
    assert summary["all_gates_passed"] is True
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["all_gates_passed"] is True
    assert written["tool_surface_digest"] == EXPECTED_TOOL_SURFACE_DIGEST
