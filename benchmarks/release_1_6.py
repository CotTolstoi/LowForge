"""Release 1.6 KPI & Gate validation harness (Gates 1-4)."""
from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from benchmarks.fixtures_v16.generate_fixtures import generate_micro_suite, generate_stress_repo
from router.repl.blob_store import BlobStore
from router.repl.lite import classify, scan_actions_unsafe
from router.repl.repo_index import build_pagerank_repo_map
from router.repl.test_tools import TestTools
from router.schemas import PROFILES, repl_tool_surface, tool_surface_digest
from router.telemetry import compute_run_kpis, export_otel_jsonl

EXPECTED_TOOL_SURFACE_DIGEST = "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"
REQUIRED_PROFILES = ("small_local_14_32b", "fast_low_reasoning", "frontier_reasoning")


def _check_gate_1() -> dict[str, Any]:
    digest = tool_surface_digest()
    tools = [t["function"]["name"] for t in repl_tool_surface()]
    missing_profiles = [name for name in REQUIRED_PROFILES if name not in PROFILES]
    passed = (
        digest == EXPECTED_TOOL_SURFACE_DIGEST
        and tools == ["read_files", "submit_actions", "py_repl", "py_poll"]
        and not missing_profiles
    )
    return {
        "passed": passed,
        "tool_surface_digest": digest,
        "tools": tools,
        "profiles": sorted(PROFILES),
        "missing_profiles": missing_profiles,
    }


def _check_gate_2(work_root: Path) -> dict[str, Any]:
    manifest = generate_micro_suite(work_root / "micro_suite")
    initial_lite = 0
    pure_passed = 0
    escalation_triggers: list[str] = []

    for item in manifest:
        task_dir = Path(item["path"])
        profile, _ = classify(task_dir, item["goal"], {"lite_host_checks": True})
        if profile.mode == "lite":
            initial_lite += 1

        blobs = BlobStore(work_root / f"blobs_{item['id']}.db")
        tools = TestTools(task_dir, work_root / f"run_{item['id']}", blobs)
        trigger = item["escalation_trigger"]
        if trigger is None:
            res = tools.run()
            if res.passed >= 1 and res.failed == 0 and res.errors == 0:
                pure_passed += 1
        elif trigger == "py_repl":
            escalation_triggers.append(trigger)
        elif trigger == "host_test_failure":
            res = tools.run()
            hits = blobs.grep(res.full_log_blob_id, r"ModuleNotFoundError", ctx=1, max_hits=3) if res.full_log_blob_id else []
            if (res.failed >= 1 or res.errors >= 1) and hits:
                escalation_triggers.append(trigger)
        elif trigger == "unsafe_patch":
            unsafe = scan_actions_unsafe([
                {"type": "write", "path": item["target_file"], "content": item["proposed_patch"]},
            ])
            if any(hit.startswith("import:") for hit in unsafe):
                escalation_triggers.append(trigger)

    passed = (
        len(manifest) == 10
        and initial_lite == 10
        and pure_passed == 7
        and escalation_triggers == ["py_repl", "host_test_failure", "unsafe_patch"]
        and tool_surface_digest() == EXPECTED_TOOL_SURFACE_DIGEST
    )
    return {
        "passed": passed,
        "total_tasks": len(manifest),
        "initial_lite_count": initial_lite,
        "pure_lite_passed": pure_passed,
        "escalation_triggers_verified": escalation_triggers,
    }


def _check_gate_3(work_root: Path) -> dict[str, Any]:
    stress_dir = work_root / "stress_repo"
    info = generate_stress_repo(stress_dir, module_count=200)
    t0 = time.perf_counter()
    repo_map = build_pagerank_repo_map(stress_dir, target_tokens=2000)
    elapsed_s = round(time.perf_counter() - t0, 4)
    passed = bool(repo_map) and "pkg/" in repo_map and info["module_count"] == 200
    return {
        "passed": passed,
        "module_count": info["module_count"],
        "repo_map_chars": len(repo_map),
        "repo_map_build_seconds": elapsed_s,
    }


def _check_gate_4(work_root: Path) -> dict[str, Any]:
    sample_run = {
        "id": "0" * 32,
        "status": "done",
        "calls": 3,
        "model_metrics": {
            "requests": [
                {"call": 1, "model": "gpt-6-luna", "input_tokens": 1000, "output_tokens": 120, "cached_input_tokens": 0, "wait_seconds": 0.25},
                {"call": 2, "model": "gpt-6-luna", "input_tokens": 1000, "output_tokens": 80, "cached_input_tokens": 850, "wait_seconds": 0.18},
                {"call": 3, "model": "gpt-6-luna", "input_tokens": 1000, "output_tokens": 60, "cached_input_tokens": 900, "wait_seconds": 0.15},
            ],
        },
        "tool_metrics": [
            {"name": "apply_batch", "actions": 4, "committed": 4, "failed": 0},
        ],
        "repl_completion_events": [
            {"event": "diff_audit_completed", "call": 2, "blockers": 0, "notes": 1},
            {"event": "patch_applied", "call": 2},
            {"event": "verify_passed", "call": 3},
        ],
    }
    otel_path = export_otel_jsonl(work_root / "otel_genai.jsonl", sample_run)
    rows = [json.loads(line) for line in otel_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    kpis = compute_run_kpis(sample_run)
    passed = (
        len(rows) == 4
        and all("gen_ai.operation.name" in r for r in rows)
        and rows[-1]["gen_ai.operation.name"] == "run_summary"
        and kpis["cache_hit_ratio"] > 0.5
        and kpis["edit_apply_fail_rate"] == 0.0
        and kpis["termination_lag_steps"] == 0
        and kpis["audit_false_blocker_rate"] == 0.0
    )
    return {
        "passed": passed,
        "otel_lines": len(rows),
        "kpis": kpis,
    }


def run_release_validation(*, dry_run: bool = True, work_root: Path | None = None) -> dict[str, Any]:
    """Run Release 1.6 verification gates 1-4 and return a structured report."""
    if work_root is not None:
        root = Path(work_root)
        root.mkdir(parents=True, exist_ok=True)
        return _run_all_gates(root, dry_run=dry_run)
    with tempfile.TemporaryDirectory(prefix="lowforge_v16_") as tmp:
        return _run_all_gates(Path(tmp), dry_run=dry_run)


def _run_all_gates(root: Path, *, dry_run: bool) -> dict[str, Any]:
    g1 = _check_gate_1()
    g2 = _check_gate_2(root)
    g3 = _check_gate_3(root)
    g4 = _check_gate_4(root)
    gates = {"gate_1": g1, "gate_2": g2, "gate_3": g3, "gate_4": g4}
    all_passed = all(bool(g["passed"]) for g in gates.values())
    return {
        "version": "1.6",
        "mode": "dry_run" if dry_run else "live",
        "tool_surface_digest": g1["tool_surface_digest"],
        "all_gates_passed": all_passed,
        "gates": gates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LowForge 1.6 release validation harness")
    parser.add_argument("--dry-run", action="store_true", help="Run deterministic offline Gates 1-4 checks")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parent / "v16-validation.json")
    args = parser.parse_args(argv)

    report = run_release_validation(dry_run=True if args.dry_run or True else False)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "all_gates_passed": report["all_gates_passed"],
        "tool_surface_digest": report["tool_surface_digest"],
        "gates_passed": {k: v["passed"] for k, v in report["gates"].items()},
        "output": str(args.output),
    }))
    return 0 if report["all_gates_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
