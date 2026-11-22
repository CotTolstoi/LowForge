"""Offline re-score saved matrix work snapshots with holdout scorer v2.4."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
HOLDOUT = ROOT / "benchmarks" / "holdout-20261022-v2"
RUN = ROOT / "benchmarks" / "results" / "lowforge-container-setup-20261022" / "swift-matrix-20261022t234944z-6ea5d41f"
IMAGE = "lowforge-holdout-scorer:20261022-v2-observability"
LIMIT = 1_000_000


def score(candidate, task):
    args = ["docker", "run", "--rm", "--network", "none", "--user", "1000:1000",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "128", "--memory", "2g", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "--mount", f"type=bind,source={candidate.resolve()},target=/candidate,readonly",
            IMAGE, "--candidate", "/candidate", "--task", task]
    proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
    output = (proc.stdout + proc.stderr).strip()
    if len(output.encode("utf-8")) > LIMIT:
        raise RuntimeError("scorer output exceeded size limit")
    try:
        data = json.loads(output.splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError(f"scorer emitted no JSON for {task} (exit {proc.returncode})") from None
    data["scorer_exit_code"] = proc.returncode
    return data


def main():
    manifest_bytes = (HOLDOUT / "manifest.json").read_bytes()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    if manifest_digest != (HOLDOUT / "manifest.sha256").read_text(encoding="ascii").split()[0]:
        raise SystemExit("manifest integrity check failed")
    record_path = RUN / "summary.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if len(record.get("cells", [])) != 80:
        raise SystemExit("expected exactly 80 completed matrix cells")
    started = time.monotonic()
    rescored = []
    for index, row in enumerate(record["cells"], 1):
        cell_dir = RUN / row["artifact_dir"]
        candidate = cell_dir / "work"
        if not candidate.is_dir():
            raise SystemExit(f"saved work snapshot missing for cell {index}")
        old_file = cell_dir / "scorer.json"
        old_copy = cell_dir / "scorer-v2.3.json"
        if old_file.is_file() and not old_copy.exists():
            shutil.copyfile(old_file, old_copy)
        new = score(candidate, row["task"])
        (cell_dir / "scorer.json").write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        row["acceptance"] = {"status": "passed" if new.get("passed") else "failed", **new}
        row["acceptance_status"] = ("passed_with_nonzero_harness_exit"
            if new.get("passed") and row.get("harness_exit_status") == "nonzero" else row["acceptance"]["status"])
        status_path = cell_dir / "status.json"
        if status_path.is_file():
            status = json.loads(status_path.read_text(encoding="utf-8"))
            status["acceptance"] = row["acceptance"]["status"]
            status["scorer_manifest"] = "lowforge-holdout-20261022-v2.4"
            status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        rescored.append({"task": row["task"], "harness": row["harness"],
                         "repetition": row["repetition"], "passed": bool(new.get("passed")),
                         "test_count": len(new.get("tests", [])),
                         "failed_tests": [test["name"] for test in new.get("tests", [])
                                          if test.get("status") in ("failed", "error")]})
        print(json.dumps({"event": "rescored", "cell": index, "total": 80,
                          "task": row["task"], "harness": row["harness"],
                          "repetition": row["repetition"], "passed": bool(new.get("passed")),
                          "test_count": len(new.get("tests", []))}), flush=True)
    record["holdout_manifest_sha256"] = manifest_digest
    record["scorer_image"] = IMAGE
    record["scorer_image_id_v2_4"] = subprocess.check_output(
        ["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"], text=True).strip()
    record["rescoring"] = {"scorer_version": "lowforge-holdout-20261022-v2.4",
        "reason": "v2.3 PerTestResult omitted failing subTest entries from JSON; scores are re-evaluated offline from saved candidates.",
        "model_calls": 0, "cell_count": len(rescored),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "results": rescored}
    record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (RUN / "runs.jsonl").open("w", encoding="utf-8") as stream:
        for row in record["cells"]:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    (RUN / "rescoring-v2.4.json").write_text(json.dumps(record["rescoring"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"event": "rescore_complete", "cells": len(rescored),
        "passed": sum(row["passed"] for row in rescored),
        "failed": sum(not row["passed"] for row in rescored),
        "elapsed_seconds": record["rescoring"]["elapsed_seconds"],
        "manifest_sha256": manifest_digest}, separators=(",", ":")))


if __name__ == "__main__":
    main()
