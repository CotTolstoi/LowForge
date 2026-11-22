"""Create a preregistered schedule; model adapters run only with explicit --execute."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys


def load_frozen_suite(root: Path) -> tuple[dict, str]:
    manifest_path = root / "manifest.json"
    lock_path = root / "manifest.sha256"
    expected = lock_path.read_text(encoding="ascii").split()[0]
    actual = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError("frozen manifest SHA-256 does not match manifest.sha256")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for rel, sha256 in manifest["files"].items():
        path = root / rel
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != sha256:
            raise ValueError(f"frozen payload mismatch: {rel}")
    return manifest, actual


def add_pairs(pairs: list[list[dict]], rng: random.Random, *, phase: str, tasks: list[str],
              repeats: int, arms: tuple[str, str]) -> None:
    for task_id in tasks:
        for repeat in range(1, repeats + 1):
            pair_id = f"{phase}-{task_id}-r{repeat:02d}"
            order = list(arms)
            rng.shuffle(order)
            pair_rows = []
            for order_index, arm in enumerate(order, start=1):
                pair_rows.append({
                    "phase": phase,
                    "pair_id": pair_id,
                    "task_id": task_id,
                    "repeat": repeat,
                    "arm": arm,
                    "within_pair_order": order_index,
                    "fixture": f"fixtures/{task_id}",
                })
            pairs.append(pair_rows)


def build_schedule(manifest: dict, manifest_sha256: str, seed: int) -> dict:
    roster = manifest["tasks"]
    mode1 = list(roster["mode1"])
    mode2 = list(roster["mode2"])
    repeats = int(manifest["repetitions_per_task_harness_model"])
    if len(set(mode1 + mode2)) != len(mode1) + len(mode2):
        raise ValueError("task IDs must be unique across modes")
    if not mode1 or not mode2 or repeats < 1:
        raise ValueError("manifest must declare nonempty mode rosters and positive repeats")

    rng = random.Random(seed)
    pairs: list[list[dict]] = []
    add_pairs(pairs, rng, phase="primary", tasks=mode1 + mode2, repeats=repeats,
              arms=("v1.2.0-bench-restored", "v1.3"))
    add_pairs(pairs, rng, phase="fast-path-secondary", tasks=mode1, repeats=repeats,
              arms=("v1.3", "v1.3-fast-path"))
    rng.shuffle(pairs)
    rows = []
    for ordinal, pair in enumerate(pairs, start=1):
        for row in pair:
            row["pair_order"] = ordinal
            row["execution_order"] = len(rows) + 1
            rows.append(row)

    primary_pairs = (len(mode1) + len(mode2)) * repeats
    fast_pairs = len(mode1) * repeats
    return {
        "schema": "lowforge-v1.3-paired-schedule-v1",
        "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "manifest_sha256": manifest_sha256,
        "seed": seed,
        "repeats_per_task": repeats,
        "pair_policy": "randomized order within each pair; infrastructure retry reruns the whole pair, at most once",
        "primary": {
            "arms": ["v1.2.0-bench-restored", "v1.3"],
            "pairs": primary_pairs,
            "cells": primary_pairs * 2,
        },
        "fast_path_secondary": {
            "arms": ["v1.3", "v1.3-fast-path"],
            "mode": 1,
            "pairs": fast_pairs,
            "cells": fast_pairs * 2,
            "analyzed_separately": True,
        },
        "model_cells_total": len(rows),
        "model_execution_started": False,
        "schedule": rows,
    }


def sanitize(text: str, secret_values: list[str]) -> str:
    for value in secret_values:
        if value:
            text = text.replace(value, "[REDACTED]")
    text = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)\S+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)\bsk-[A-Za-z0-9_-]{16,}\b", "[REDACTED]", text)
    return text[-20000:]


def run_schedule(schedule: dict, suite_root: Path, runner_template: list[str],
                 artifacts_root: Path, timeout: int, redact_env: list[str]) -> dict:
    """Run explicit adapter cells; only structured pre-response infra faults retry a pair."""
    if not runner_template or any(not isinstance(part, str) for part in runner_template):
        raise ValueError("runner template must be a nonempty JSON array of argument strings")
    sensitive_names = set(redact_env)
    sensitive_names.update(name for name in os.environ
                           if re.search(r"(?i)(key|token|secret|password|credential)", name))
    secret_values = [os.environ.get(name, "") for name in sensitive_names]
    grouped: dict[str, list[dict]] = {}
    for row in schedule["schedule"]:
        grouped.setdefault(row["pair_id"], []).append(row)

    pair_results = []
    seed = int(schedule["seed"])
    for pair_index, (pair_id, rows) in enumerate(grouped.items(), start=1):
        rows.sort(key=lambda row: row["within_pair_order"])
        attempts = []
        for attempt in (1, 2):
            if attempt == 2:
                random.Random(f"{seed}:{pair_id}:{attempt}").shuffle(rows)
            attempt_dir = artifacts_root / pair_id / f"attempt-{attempt}"
            attempt_dir.mkdir(parents=True, exist_ok=True)
            cells = []
            infrastructure_failure = False
            for row in rows:
                context = {**row,
                           "fixture_path": str((suite_root / row["fixture"]).resolve()),
                           "attempt": attempt,
                           "artifact_dir": str((attempt_dir / row["arm"]).resolve()),
                           "manifest_sha256": schedule["manifest_sha256"]}
                cell_dir = Path(context["artifact_dir"])
                cell_dir.mkdir(parents=True, exist_ok=True)
                argv = [part.format_map(context) for part in runner_template]
                env = os.environ.copy()
                env.update({"LOWFORGE_PAIR_ID": pair_id,
                            "LOWFORGE_PAIR_ATTEMPT": str(attempt),
                            "LOWFORGE_TREATMENT": row["arm"],
                            "LOWFORGE_TASK_ID": row["task_id"],
                            "LOWFORGE_FIXTURE": context["fixture_path"],
                            "LOWFORGE_ARTIFACT_DIR": context["artifact_dir"]})
                try:
                    proc = subprocess.run(argv, cwd=suite_root, env=env, capture_output=True,
                                          text=True, encoding="utf-8", errors="replace",
                                          timeout=timeout, shell=False)
                    stdout, stderr, exit_code = proc.stdout, proc.stderr, proc.returncode
                    result = None
                    for line in reversed(stdout.splitlines()):
                        try:
                            candidate = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(candidate, dict):
                            result = candidate
                            break
                    if not isinstance(result, dict) or type(result.get("acceptance")) is not bool:
                        result = {"acceptance": False, "status": "invalid-adapter-result",
                                  "failure_class": "adapter", "before_model_response": False}
                    pre_response_infra = (result.get("failure_class") == "infrastructure" and
                                          result.get("before_model_response") is True)
                    infrastructure_failure |= pre_response_infra
                    cell = {"pair_id": pair_id, "task_id": row["task_id"],
                            "repeat": row["repeat"], "arm": row["arm"],
                            "exit_code": exit_code, "acceptance": result["acceptance"],
                            "status": str(result.get("status", "unknown")),
                            "failure_class": result.get("failure_class"),
                            "before_model_response": result.get("before_model_response") is True,
                            "stdout": sanitize(stdout, secret_values),
                            "stderr": sanitize(stderr, secret_values)}
                except subprocess.TimeoutExpired as exc:
                    infrastructure_failure = False
                    cell = {"pair_id": pair_id, "task_id": row["task_id"],
                            "repeat": row["repeat"], "arm": row["arm"],
                            "exit_code": None, "acceptance": False, "status": "timeout",
                            "failure_class": "timeout", "before_model_response": False,
                            "stdout": sanitize(exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""), secret_values),
                            "stderr": sanitize(exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""), secret_values)}
                except OSError as exc:
                    infrastructure_failure = False
                    cell = {"pair_id": pair_id, "task_id": row["task_id"],
                            "repeat": row["repeat"], "arm": row["arm"],
                            "exit_code": None, "acceptance": False, "status": "adapter-launch-failure",
                            "failure_class": "adapter", "before_model_response": True,
                            "stdout": "", "stderr": sanitize(str(exc), secret_values)}
                (cell_dir / "result.json").write_text(
                    json.dumps(cell, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                cells.append(cell)
                if infrastructure_failure:
                    break
            attempts.append({"attempt": attempt, "cells": cells,
                             "infrastructure_failure": infrastructure_failure})
            if not infrastructure_failure or attempt == 2:
                break
        pair_results.append({"pair_id": pair_id, "phase": rows[0]["phase"],
                             "unresolved_infrastructure": attempts[-1]["infrastructure_failure"],
                             "attempts": attempts})
        if pair_index % 5 == 0:
            print(f"completed pairs: {pair_index}/{len(grouped)}", flush=True)
    return {"manifest_sha256": schedule["manifest_sha256"],
            "seed": seed, "pair_results": pair_results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-root", required=True, type=Path,
                        help="read-only directory containing the frozen manifest")
    parser.add_argument("--output", required=True, type=Path,
                        help="path for the randomized schedule JSON")
    parser.add_argument("--seed", required=True, type=int,
                        help="pre-registered randomization seed")
    parser.add_argument("--execute", action="store_true",
                        help="explicitly run a supplied cell adapter; omitted means schedule-only")
    parser.add_argument("--runner-template",
                        help="JSON argv array; placeholders include {task_id}, {arm}, {fixture_path}, {artifact_dir}, {pair_id}, {repeat}, {attempt}, {phase}")
    parser.add_argument("--artifacts-root", type=Path,
                        help="cell diagnostics directory required with --execute")
    parser.add_argument("--timeout", type=int, default=600,
                        help="per-cell wall timeout; timeout is a scored failure")
    parser.add_argument("--redact-env", action="append", default=[], metavar="NAME",
                        help="environment variable whose value must be redacted from adapter output")
    args = parser.parse_args()
    try:
        manifest, manifest_sha256 = load_frozen_suite(args.suite_root.resolve())
        schedule = build_schedule(manifest, manifest_sha256, args.seed)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(schedule, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
        if args.execute:
            if not args.runner_template or not args.artifacts_root or args.timeout <= 0:
                raise ValueError("--execute requires --runner-template, --artifacts-root, and positive --timeout")
            template = json.loads(args.runner_template)
            if not isinstance(template, list) or not all(isinstance(part, str) for part in template):
                raise ValueError("--runner-template must be a JSON array of argument strings")
            result = run_schedule(schedule, args.suite_root.resolve(), template,
                                  args.artifacts_root.resolve(), args.timeout, args.redact_env)
            result_path = args.artifacts_root.resolve() / "paired-results.json"
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
            print(f"Completed adapter schedule; results: {result_path}")
            return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"schedule not written: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({key: value for key, value in schedule.items() if key != "schedule"},
                     ensure_ascii=False, indent=2))
    print(f"Wrote schedule only: {args.output}; no model calls were made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
