"""Run exactly one isolated smoke cell per holdout task and harness."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "benchmarks" / "container-bench"
HOLDOUT = ROOT / "benchmarks" / "holdout-20261022-v2"
IMAGE = "lowforge-bench-agent:2026-10-22"
SCORER = "lowforge-holdout-scorer:20261022-v2-observability"
TAG = "v1.2.0-bench.20261022"
TIMEOUT = 600
ARTIFACT_FILE_LIMIT = 1_000_000
ARTIFACT_TOTAL_LIMIT = 20_000_000
TOOLS = ("LowForge", "Pi", "OpenCode", "Aider", "Codex")
MODE_TASKS = {
    "1": ("slugify", "parse_duration", "unique_ordered", "parse_bool"),
    "2": ("reading_list", "inventory_api", "file_catalog", "hash_manifest"),
}
RUN1_ID = "20261022t200514z-30b8641f"


class SafeFailure(RuntimeError):
    pass


def key():
    return secrets.token_urlsafe(32)


def secret_hit(text, values):
    return any(value and value in text for value in values)


def run(args, env, secret_values, timeout=900, check=True):
    code, stdout, stderr, timed_out = run_detailed(args, env, secret_values, timeout)
    output = stdout + stderr
    if check and (timed_out or code):
        lines = [line.strip() for line in output.splitlines()
                 if re.search(r"error|failed|invalid|denied|not found", line, re.I)]
        excerpt = " | ".join(lines[-3:])[-400:]
        raise SafeFailure("command failed" + (": " + excerpt if excerpt else ""))
    return code, output, timed_out


def run_detailed(args, env, secret_values, timeout=900):
    try:
        proc = subprocess.run(args, cwd=ROOT, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout or ""
        stderr = error.stderr or ""
        if isinstance(stdout, bytes): stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes): stderr = stderr.decode("utf-8", "replace")
        output = stdout + stderr
        if secret_hit(output, secret_values): raise SafeFailure("credential substring detected in command output")
        return None, stdout, stderr, True
    output = proc.stdout + proc.stderr
    if secret_hit(output, secret_values):
        raise SafeFailure("credential substring detected in command output")
    return proc.returncode, proc.stdout, proc.stderr, False


def bounded_write(path, data, limit=ARTIFACT_FILE_LIMIT):
    path = Path(path)
    if isinstance(data, str): data = data.encode("utf-8", "replace")
    if len(data) > limit:
        note = ("[TRUNCATED; original_bytes=%d]\n" % len(data)).encode()
        data = note + data[-max(0, limit-len(note)):]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def archive_work(work, fixture, cell_dir, secret_values):
    snapshot = cell_dir / "work"
    diff_lines = []
    inventory = []
    total = 0
    def capture_tree(root):
        files_map, links_map, errors_map = {}, {}, {}
        def onerror(error):
            try: name = Path(error.filename).relative_to(root).as_posix() if error.filename else "."
            except (ValueError, OSError): name = Path(error.filename).name if error.filename else "."
            errors_map[name] = type(error).__name__
        for current, dirs, filenames in os.walk(root, topdown=True, followlinks=False, onerror=onerror):
            current_path = Path(current)
            keep_dirs = []
            for dirname in dirs:
                path = current_path / dirname
                name = path.relative_to(root).as_posix()
                try:
                    info = path.lstat()
                    is_link = stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
                    if is_link:
                        try: links_map[name] = os.readlink(path)
                        except OSError as error: errors_map[name] = type(error).__name__
                    else:
                        keep_dirs.append(dirname)
                except OSError as error:
                    errors_map[name] = type(error).__name__
            dirs[:] = keep_dirs
            for filename in filenames:
                path = current_path / filename
                name = path.relative_to(root).as_posix()
                try:
                    info = path.lstat()
                    is_link = stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
                    if is_link:
                        try: links_map[name] = os.readlink(path)
                        except OSError as error: errors_map[name] = type(error).__name__
                    elif stat.S_ISREG(info.st_mode):
                        files_map[name] = path.read_bytes()
                except OSError as error:
                    errors_map[name] = type(error).__name__
        return files_map, links_map, errors_map

    baseline, baseline_links, baseline_errors = capture_tree(fixture)
    final, final_links, final_errors = capture_tree(work)
    control = {"task.md", "tasks.json", ".container-run-result.json"}
    all_names = set(baseline) | (set(final)-control) | set(baseline_links) | (set(final_links)-control) | (set(final_errors)-control)
    for name in sorted(all_names):
        if name in final_errors:
            inventory.append({"path": name, "change": "inaccessible", "error_type": final_errors[name]})
            diff_lines.append(f"Inaccessible work item {name}: {final_errors[name]} (not followed)\n")
            continue
        old, new = baseline.get(name), final.get(name)
        old_link, new_link = baseline_links.get(name), final_links.get(name)
        if old_link is not None or new_link is not None:
            state = "added" if old_link is None else "deleted" if new_link is None else "unchanged" if old_link == new_link else "modified"
            if state != "unchanged":
                inventory.append({"path": name, "change": state, "type": "symlink",
                    "before_target": old_link, "after_target": new_link})
                diff_lines.append(f"Symlink {name}: {state}; target={new_link!r}\n")
            continue
        state = "added" if old is None else "deleted" if new is None else "unchanged" if old == new else "modified"
        if state != "unchanged":
            inventory.append({"path": name, "change": state,
                              "before_sha256": hashlib.sha256(old).hexdigest() if old is not None else None,
                              "after_sha256": hashlib.sha256(new).hexdigest() if new is not None else None})
            try:
                before = old.decode("utf-8").splitlines(keepends=True) if old is not None else []
                after = new.decode("utf-8").splitlines(keepends=True) if new is not None else []
                diff_lines.extend(__import__("difflib").unified_diff(before, after,
                    fromfile="fixture/"+name, tofile="work/"+name))
            except UnicodeDecodeError:
                diff_lines.append(f"Binary file {name}: {state}\n")
    snapshot.mkdir(parents=True, exist_ok=True)
    for name, data in sorted(final.items()):
        if total >= ARTIFACT_TOTAL_LIMIT: break
        target = snapshot / name
        remaining = min(ARTIFACT_FILE_LIMIT, ARTIFACT_TOTAL_LIMIT-total)
        safe = data
        if len(safe) > remaining:
            safe = ("[OMITTED/TRUNCATED FOR ARTIFACT SIZE CAP; original_bytes=%d]\n" % len(data)).encode()
            safe += data[-max(0, remaining-len(safe)):]
        for secret in secret_values:
            if secret:
                safe = safe.replace(secret.encode("utf-8", "ignore"), b"[REDACTED]")
        bounded_write(target, safe, remaining)
        total += len(safe)
    link_records = []
    for name, target in sorted(final_links.items()):
        link_records.append({"path": name, "target": target})
    (snapshot / "symlinks.json").write_text(json.dumps(link_records, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    (snapshot / "capture-errors.json").write_text(json.dumps(final_errors, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    (cell_dir / "diff.patch").write_text("".join(diff_lines), encoding="utf-8")
    (cell_dir / "file-changes.json").write_text(json.dumps({"changed_files": inventory,
        "captured_file_count": len(final), "captured_symlink_count": len(final_links),
        "inaccessible_items": final_errors, "captured_bytes_capped_at": ARTIFACT_TOTAL_LIMIT},
        ensure_ascii=False, indent=2)+"\n", encoding="utf-8")


def scan_artifacts(cell_dir, secret_values):
    for path in Path(cell_dir).rglob("*"):
        if not path.is_file(): continue
        data = path.read_bytes()
        for secret in secret_values:
            if secret:
                data = data.replace(secret.encode("utf-8", "ignore"), b"[REDACTED]")
        path.write_bytes(data)
        for secret in secret_values:
            if secret and secret.encode("utf-8", "ignore") in data:
                raise SafeFailure("BENCH credential scan failed for saved cell artifact")


def archive_run1(results_root):
    old = Path(results_root) / ("swift-smoke-" + RUN1_ID)
    summary_path = old / "summary.json"
    rows_path = old / "runs.jsonl"
    if not summary_path.is_file() or not rows_path.is_file():
        raise SafeFailure("the accepted run 1 summary is missing")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["archive_label"] = "run 1 without per-cell artifacts"
    stale = [{"task": "hash_manifest", "harness": tool,
              "reason": "stale after explicit path-contract revision; not comparable to v2.1"}
             for tool in TOOLS]
    summary["stale_cells"] = stale
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    note = ("# Archived smoke run 1\n\n"
            "Label: **run 1 without per-cell artifacts**. The harness work folders and detailed telemetry were not retained. "
            "Its five `hash_manifest` acceptance results are **stale** after the path-contract clarification in holdout v2.1. "
            "The other 35 cells retain their original meaning.\n")
    (old / "ARCHIVE-NOTE.md").write_text(note, encoding="utf-8")
    report_path = old / "report.md"
    report = report_path.read_text(encoding="utf-8")
    banner = "**Archive: run 1 without per-cell artifacts. All five `hash_manifest` results are stale after the v2.1 contract revision.**\n\n"
    if banner not in report:
        report_path.write_text(report.replace("\n\n", "\n\n"+banner, 1), encoding="utf-8")


def compare_run1(output_dir, rows):
    old_dir = output_dir.parent / ("swift-smoke-" + RUN1_ID)
    old_rows = [json.loads(line) for line in (old_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    old_map = {(r["task"], r["harness"]): r for r in old_rows}
    comparisons = []
    for new in rows:
        old = old_map[(new["task"], new["harness"])]
        stale = new["task"] == "hash_manifest"
        comparisons.append({"task": new["task"], "mode": new["mode"], "harness": new["harness"],
            "run1_acceptance": old.get("acceptance", {}).get("status"),
            "run2_acceptance": new.get("acceptance", {}).get("status"),
            "run1_seconds": old.get("duration_seconds"), "run2_seconds": new.get("duration_seconds"),
            "seconds_delta": round(new.get("duration_seconds", 0)-old.get("duration_seconds", 0), 3),
            "run1_harness_exit": old.get("harness_exit_status", "unknown"),
            "run2_harness_exit": new.get("harness_exit_status", "unknown"),
            "run1_stale": stale, "comparison_valid": not stale})
    (output_dir / "run-comparison.json").write_text(json.dumps(comparisons, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    lines = ["| Task | Harness | Run 1 | Run 2 | Seconds Δ | Run 1 status |",
             "|---|---|---:|---:|---:|---|"]
    for row in comparisons:
        run1 = "STALE" if row["run1_stale"] else str(row["run1_acceptance"])
        lines.append(f"| {row['task']} | {row['harness']} | {run1} ({row['run1_seconds']}s) | {row['run2_acceptance']} ({row['run2_seconds']}s) | {row['seconds_delta']:+.3f} | {row['run1_harness_exit']} → {row['run2_harness_exit']} |")
    (output_dir / "run-comparison.md").write_text("# Run 1 vs run 2 by cell\n\n"+"\n".join(lines)+"\n", encoding="utf-8")


def locate_strata_key():
    env_value = os.environ.get("LOWFORGE_STRATA_KEY", "")
    home = Path(os.environ.get("STRATA_HOME", Path.home() / ".strata"))
    state_path = home / "data" / "state.json"
    state_value = ""
    if state_path.is_file():
        try:
            state_value = str(json.loads(state_path.read_text(encoding="utf-8"))["serving"]["apiKey"])
        except Exception:
            raise SafeFailure("could not read active Strata key state; value suppressed")
    selected = state_value or env_value
    if not selected:
        raise SafeFailure("no active Strata key found in service state or environment")
    return selected, env_value


def verify_freeze(manifest):
    source = BENCH / "build-context" / "src"
    expected = manifest.get("lowforge_snapshot") or {}
    try:
        tagged = subprocess.check_output(["git", "-C", str(source), "rev-parse", f"refs/tags/{TAG}^{{commit}}"], text=True, stderr=subprocess.DEVNULL).strip()
        if tagged != expected.get("commit_sha"):
            raise SafeFailure("LowForge tag does not match the holdout manifest")
        status = subprocess.check_output(["git", "-C", str(source), "status", "--porcelain"], text=True, stderr=subprocess.DEVNULL).strip()
        if status:
            raise SafeFailure("tagged LowForge source has uncommitted changes")
    except (subprocess.CalledProcessError, FileNotFoundError):
        # This workspace carries an exported source tree but no .git metadata.
        # Preserve the manifest-pinned commit identity and report that limitation.
        tagged = expected.get("commit_sha")
        if not tagged:
            raise SafeFailure("LowForge tag metadata and frozen commit identity are unavailable")
    image_id = subprocess.check_output(["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"], text=True).strip()
    if image_id != expected.get("agent_image_id"):
        raise SafeFailure("agent image ID differs from the frozen manifest")
    scorer_image_id = subprocess.check_output(["docker", "image", "inspect", SCORER, "--format", "{{.Id}}"], text=True).strip()
    manifest_digest = hashlib.sha256((HOLDOUT / "manifest.json").read_bytes()).hexdigest()
    if manifest_digest != (HOLDOUT / "manifest.sha256").read_text(encoding="ascii").split()[0]:
        raise SafeFailure("holdout manifest hash verification failed")
    return tagged, image_id, scorer_image_id, manifest_digest


def parse_agent_result(text):
    for line in reversed(text.splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def source_tree_digest(source):
    digest = hashlib.sha256()
    for root_name in ("router", "benchmarks"):
        root = Path(source) / root_name
        for path in sorted(root.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            relative = path.relative_to(source).as_posix().encode("utf-8")
            content = path.read_bytes()
            digest.update(len(relative).to_bytes(4, "big")); digest.update(relative)
            digest.update(len(content).to_bytes(8, "big")); digest.update(content)
    return digest.hexdigest()


def sanitize_diagnostic(text, secrets_to_scan):
    if secret_hit(text, secrets_to_scan):
        return "diagnostic suppressed after credential scan"
    lines = [line.strip() for line in text.splitlines()
             if re.search(r"error|fail|invalid|denied|timeout|exception|not found|PASS", line, re.I)]
    return " | ".join(lines[-8:])[-1000:] or "no structured run result"


def hidden_score(candidate, task, env, secrets_to_scan):
    args = ["docker", "run", "--rm", "--network", "none", "--user", "1000:1000",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "128", "--memory", "2g", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "--mount", f"type=bind,source={candidate.resolve()},target=/candidate,readonly",
            SCORER, "--candidate", "/candidate", "--task", task]
    code, output, timed_out = run(args, env, secrets_to_scan, timeout=180, check=False)
    if timed_out or code is None:
        return {"status": "scorer-timeout", "passed": False}
    if secret_hit(output, secrets_to_scan):
        raise SafeFailure("credential substring detected in scorer output")
    try:
        payload = json.loads(output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"status": "scorer-infrastructure-error", "passed": False,
                "diagnostic": sanitize_diagnostic(output, secrets_to_scan)}
    passed = bool(payload.get("passed"))
    return {"status": "passed" if passed else "failed", **payload,
            "scorer_exit_code": code}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume-run", help="resume missing cells in an interrupted smoke run id")
    parser.add_argument("--repeats", type=int, default=1, choices=(1, 2),
                        help="run each task/harness cell this many times; 2 is the frozen v2.3 matrix")
    args = parser.parse_args()
    RESULTS = ROOT / "benchmarks" / "results" / "lowforge-container-setup-20261022"
    RESULTS.mkdir(parents=True, exist_ok=True)
    try:
        verified = subprocess.run([sys.executable, str(HOLDOUT / "verify_manifest.py")],
                                  capture_output=True, text=True, encoding="utf-8", check=True)
    except Exception:
        print(json.dumps({"status": "blocked", "reason": "frozen manifest verification failed"}))
        return 2
    manifest = json.loads((HOLDOUT / "manifest.json").read_text(encoding="utf-8"))
    try:
        tagged_commit, image_id, scorer_image_id, manifest_digest = verify_freeze(manifest)
        source_snapshot_before = source_tree_digest(BENCH / "build-context" / "src")
        strata, env_strata = locate_strata_key()
    except Exception as error:
        print(json.dumps({"status": "blocked", "reason": str(error) if not isinstance(error, SafeFailure) else str(error)}))
        return 2

    if args.resume_run:
        if not re.fullmatch(r"\d{8}t\d{6}z-[0-9a-f]{8}", args.resume_run):
            raise SafeFailure("invalid resume run id")
        run_id = args.resume_run
    else:
        run_id = (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)).lower()
    project = "lowforge-smoke-" + run_id.replace("t", "-").replace("z", "") + ("-resume" if args.resume_run else "")
    temp_root = ROOT / ".test-temp"
    temp_root.mkdir(exist_ok=True)
    work_root = Path(tempfile.mkdtemp(prefix="holdout-smoke-" + run_id + ("-resume" if args.resume_run else "") + "-", dir=temp_root))
    output_dir = RESULTS / (("swift-matrix-" if args.repeats == 2 else "swift-smoke-") + run_id)
    if args.resume_run:
        if not output_dir.is_dir() or not (output_dir / "partial.json").is_file():
            raise SafeFailure("resume run directory or partial record is missing")
    else:
        output_dir.mkdir(parents=True, exist_ok=False)
        (output_dir / "cells").mkdir()
        if args.repeats == 1:
            archive_run1(RESULTS)
    compose = ["docker", "compose", "-p", project,
               "-f", str(BENCH / "compose.yaml"),
               "-f", str(BENCH / "compose.holdout-smoke.yaml")]
    env = os.environ.copy()
    bench_key, luna_key, cpa_dummy = key(), key(), key()
    secrets_to_scan = [bench_key, luna_key, cpa_dummy, strata]
    if env_strata:
        secrets_to_scan.append(env_strata)
    env.update({"BENCH_KEY": bench_key, "LUNA_BENCH_KEY": luna_key, "REAL_KEY": strata,
                "CLIPROXY_KEY": cpa_dummy, "CLIPROXY_PORT": os.environ.get("LOWFORGE_CLIPROXY_PORT", "8317")})

    existing_rows = []
    if args.resume_run and (output_dir / "runs.jsonl").is_file():
        existing_rows = [json.loads(line) for line in (output_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    results = list(existing_rows)
    infrastructure = []
    harness_exit_failures = []
    cells = [(task, tool, repetition) for repetition in range(1, args.repeats + 1)
             for task_list in MODE_TASKS.values() for task in task_list for tool in TOOLS]
    completed_keys = {(row["task"], row["harness"], row.get("repetition", 1)) for row in existing_rows}
    order_seed = secrets.randbits(32)
    random.Random(order_seed).shuffle(cells)
    if args.resume_run:
        cells = [cell for cell in cells if cell not in completed_keys]
        previous_partial = json.loads((output_dir / "partial.json").read_text(encoding="utf-8"))
        infrastructure = list(previous_partial.get("infrastructure_failures", []))
        for row in existing_rows:
            if row.get("acceptance", {}).get("status") in ("scorer-timeout", "scorer-infrastructure-error"):
                infrastructure.append({"task": row["task"], "harness": row["harness"],
                    "kind": row["acceptance"]["status"], "detail": row["acceptance"].get("diagnostic", "scorer failed")})
            if row.get("harness_exit_status") == "nonzero":
                harness_exit_failures.append({"task": row["task"], "harness": row["harness"],
                    "exit_code": row.get("harness_exit_code"), "timeout": row.get("launch_status") == "timeout",
                    "detail": row.get("launch_diagnostic", "resumed from saved run row")})
    started = time.monotonic()
    started_utc = datetime.now(timezone.utc).isoformat()
    if args.resume_run:
        stamp = re.match(r"(\d{8})t(\d{6})z-", run_id)
        started_utc = datetime.strptime(stamp.group(1)+stamp.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
    try:
        # Preflight uses a disposable copy and contains no hidden scorer files.
        preflight = work_root / "preflight"
        preflight.mkdir()
        preflight_artifacts = preflight / "artifacts"
        preflight_artifacts.mkdir()
        (preflight / "task.md").write_text("Container isolation preflight fixture.\n", encoding="utf-8")
        (preflight / "tasks.json").write_text(json.dumps({"tasks": [{
            "id": "py-bugfix", "task_file": "task.md",
            "acceptance_command": "{python} -m compileall -q ."}]}), encoding="utf-8")
        env["WORK_DIR"] = str(preflight)
        env["ARTIFACT_DIR"] = str(preflight_artifacts)
        code, output, _ = run(compose + ["up", "-d", "--no-build", "proxy"], env, secrets_to_scan)
        if code:
            raise SafeFailure("Caddy proxy did not start")
        code, output, timed_out = run(compose + ["run", "--rm", "--no-deps", "agent",
                                                 "python", "/opt/bench/isolation-smoke.py"],
                                     env, secrets_to_scan, timeout=90, check=False)
        if timed_out or code != 0:
            detail = sanitize_diagnostic(output, secrets_to_scan)
            raise SafeFailure(f"container isolation preflight failed (exit={code}, timeout={timed_out}); {detail}; no harness cells launched")
        (preflight / "probe").unlink(missing_ok=True)
        env.pop("ARTIFACT_DIR", None)
        print(json.dumps({"event": "preflight_passed", "manifest_sha256": manifest_digest}), flush=True)

        for index, (task, tool, repetition) in enumerate(cells, 1):
            position = len(existing_rows) + index
            prefix = f"resume-{order_seed:08x}-{index:02d}" if args.resume_run else f"{position:02d}"
            work = work_root / f"{prefix}-r{repetition}-{task}-{tool.lower().replace(' ', '-') }"
            fixture = HOLDOUT / "fixtures" / task
            prompt = HOLDOUT / "tasks" / f"{task}.md"
            shutil.copytree(fixture, work)
            shutil.copyfile(prompt, work / "task.md")
            (work / "tasks.json").write_text(json.dumps({"tasks": [{
                "id": "py-bugfix", "task_file": "task.md",
                "acceptance_command": "{python} -m compileall -q ."}]}), encoding="utf-8")
            cell_dir = output_dir / "cells" / f"{prefix}-r{repetition}-{task}-{tool.lower()}"
            cell_dir.mkdir(parents=True, exist_ok=False)
            cell_env = dict(env)
            cell_env["ARTIFACT_DIR"] = str(cell_dir.resolve())
            for name in ("BENCH_KEY", "LUNA_BENCH_KEY", "LOWFORGE_MATRIX_KEY"):
                if name not in ("BENCH_KEY", "LUNA_BENCH_KEY"):
                    cell_env[name] = bench_key
            cell_env["WORK_DIR"] = str(work)
            container_name = "lf-smoke-" + secrets.token_hex(6)
            cell_start = time.monotonic()
            code, harness_stdout, harness_stderr, timed_out = run_detailed(
                compose + ["run", "--rm", "--no-deps", "--name", container_name,
                           "agent", "python", "/opt/bench/agent-runner.py",
                           "--tool", tool, "--timeout", str(TIMEOUT)],
                cell_env, secrets_to_scan, timeout=TIMEOUT + 120)
            bounded_write(cell_dir / "runner.stdout.log", harness_stdout)
            bounded_write(cell_dir / "runner.stderr.log", harness_stderr)
            if timed_out:
                # Compose may leave its container behind after the client is killed.
                run(["docker", "rm", "-f", container_name], cell_env, secrets_to_scan, timeout=30, check=False)
            host_result = work / ".container-run-result.json"
            agent = None
            if host_result.is_file():
                raw = host_result.read_text(encoding="utf-8")
                if secret_hit(raw, secrets_to_scan):
                    raise SafeFailure("credential substring detected in a container result")
                try:
                    agent = json.loads(raw)
                except ValueError:
                    agent = None
            launch_ok = code == 0 and not timed_out
            if agent is None:
                row = {"task": task, "mode": "1" if task in MODE_TASKS["1"] else "2", "harness": tool,
                       "repetition": repetition,
                       "launch_status": "timeout" if timed_out else "launch-error",
                       "infrastructure_error": sanitize_diagnostic(harness_stdout + harness_stderr, secrets_to_scan),
                       "duration_seconds": round(time.monotonic() - cell_start, 3),
                       "acceptance": {"status": "not-scored", "passed": False}}
                infrastructure.append({"task": task, "harness": tool, "kind": row["launch_status"],
                                       "detail": row["infrastructure_error"]})
                archive_work(work, fixture, cell_dir, secrets_to_scan)
                (cell_dir / "status.json").write_text(json.dumps({"launch_status": row["launch_status"],
                    "compose_exit_code": code, "timed_out": timed_out,
                    "acceptance": "not-scored"}, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
                scan_artifacts(cell_dir, secrets_to_scan)
            else:
                acceptance = hidden_score(work, task, cell_env, secrets_to_scan)
                (cell_dir / "scorer.json").write_text(json.dumps(acceptance, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
                (cell_dir / "status.json").write_text(json.dumps({
                    "harness_status": agent.get("status"), "compose_exit_code": code,
                    "harness_process_exit_code": agent.get("process_exit_code"),
                    "timed_out": timed_out, "acceptance": acceptance.get("status"),
                    "duration_seconds": agent.get("duration_seconds")}, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
                archive_work(work, fixture, cell_dir, secrets_to_scan)
                for stream_name, field in (("harness.stdout.log", "stdout_tail"), ("harness.stderr.log", "stderr_tail")):
                    if not (cell_dir / stream_name).exists():
                        bounded_write(cell_dir / stream_name, agent.get(field, ""))
                scan_artifacts(cell_dir, secrets_to_scan)
                row = {"task": task, "mode": "1" if task in MODE_TASKS["1"] else "2", "harness": tool,
                       "repetition": repetition,
                       "launch_status": "launched",
                       "harness_exit_status": "zero" if launch_ok else "nonzero",
                       "harness_status": agent.get("status"),
                       "harness_process_exit_code": agent.get("process_exit_code"),
                       "duration_seconds": agent.get("duration_seconds", round(time.monotonic() - cell_start, 3)),
                       "harness_exit_code": code,
                       "acceptance": acceptance,
                       "acceptance_status": ("passed_with_nonzero_harness_exit" if acceptance.get("passed") and not launch_ok else acceptance.get("status")),
                       "artifact_dir": str(cell_dir.relative_to(output_dir)).replace("\\", "/"),
                       "effort": {"reasoning_effort": "low", "wall_timeout_seconds": TIMEOUT,
                                  "max_input_tokens": 16000, "max_output_tokens": 4096,
                                  "native_request_limit": 12 if tool in ("LowForge", "Codex") else None,
                                  "native_step_limit": 6 if tool in ("LowForge", "OpenCode", "Codex") else None}}
                if not launch_ok:
                    row["launch_diagnostic"] = sanitize_diagnostic(harness_stdout + harness_stderr, secrets_to_scan)
                    harness_exit_failures.append({"task": task, "harness": tool,
                                                  "exit_code": code, "timeout": timed_out,
                                                  "detail": row["launch_diagnostic"]})
                if acceptance["status"] in ("scorer-timeout", "scorer-infrastructure-error"):
                    infrastructure.append({"task": task, "harness": tool,
                                           "kind": acceptance["status"],
                                           "detail": acceptance.get("diagnostic", "offline scorer failed")})
            results.append(row)
            with (output_dir / "runs.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(json.dumps({"event": "cell_complete", "index": position, "total": len(cells),
                              "task": task, "harness": tool, "repetition": repetition, "launch": row["launch_status"],
                              "seconds": row["duration_seconds"], "acceptance": row["acceptance"]["status"]},
                             ensure_ascii=False), flush=True)
            shutil.rmtree(work, ignore_errors=True)
            snapshot_partial = {"run_id": run_id, "model": "swift-iq2_xs", "completed_cells": results,
                "infrastructure_failures": infrastructure, "lowforge_tag": TAG,
                "lowforge_commit_sha": tagged_commit, "agent_image_id": image_id,
                "scorer_image_id": scorer_image_id, "holdout_manifest_sha256": manifest_digest,
                "continuation_randomization_seed": order_seed}
            (output_dir / "partial.json").write_text(json.dumps(snapshot_partial, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")

        source_dir = BENCH / "build-context" / "src"
        try:
            end_source_status = subprocess.check_output(["git", "-C", str(source_dir), "status", "--porcelain"], text=True, stderr=subprocess.DEVNULL).strip()
            end_tag = subprocess.check_output(["git", "-C", str(source_dir), "rev-parse", f"refs/tags/{TAG}^{{commit}}"], text=True, stderr=subprocess.DEVNULL).strip()
            if end_source_status or end_tag != tagged_commit:
                raise SafeFailure("LowForge tagged source changed during the matrix")
            source_provenance = {"git_tag_verified": True, "tag": TAG, "commit_sha": end_tag}
        except (subprocess.CalledProcessError, FileNotFoundError):
            source_snapshot_after = source_tree_digest(source_dir)
            if source_snapshot_after != source_snapshot_before:
                raise SafeFailure("LowForge staged source tree changed during the matrix")
            source_provenance = {"git_tag_verified": False, "tag": TAG,
                "commit_sha_from_frozen_manifest": tagged_commit,
                "limitation": "This workspace has a source export without .git metadata; tag ref cannot be independently re-read.",
                "staged_source_tree_sha256": source_snapshot_after}
        proxy_log_code, proxy_logs, _ = run(compose + ["logs", "--no-color", "proxy"], env, secrets_to_scan, check=False)
        if proxy_log_code != 0:
            infrastructure.append({"kind": "proxy-log-check-failed", "detail": "could not retrieve Caddy logs"})
        elif secret_hit(proxy_logs, secrets_to_scan):
            raise SafeFailure("credential substring detected in proxy logs")

        lowforge_configuration = {"structured_output": False, "response_protocol": "text",
            "action_contract": "LowForge JSON action envelope validated internally",
            "max_input_tokens": 16000, "max_output_tokens": 4096,
            "max_requests": 12, "max_steps": 6, "max_tool_calls": 12,
            "require_authored_tests": False, "auto_ast_identifiers": True,
            "telemetry_output_tail_limit_chars": 300000,
            "public_acceptance_command": "{python} -m compileall -q ."}
        lowforge_configuration_sha256 = hashlib.sha256(json.dumps(lowforge_configuration, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
        invalidated_attempts = []
        referenced_artifact_dirs = {row.get("artifact_dir") for row in results if row.get("artifact_dir")}
        for cell_dir in sorted((output_dir / "cells").iterdir()):
            if not cell_dir.is_dir() or not (cell_dir / "scorer.json").is_file():
                continue
            relative_dir = str(cell_dir.relative_to(output_dir)).replace("\\", "/")
            if relative_dir in referenced_artifact_dirs:
                continue
            for task_name in (task for task_list in MODE_TASKS.values() for task in task_list):
                for harness_name in TOOLS:
                    if cell_dir.name.endswith("-" + task_name + "-" + harness_name.lower()):
                        invalidated_attempts.append({"task": task_name, "harness": harness_name,
                            "artifact_dir": str(cell_dir.relative_to(output_dir)).replace("\\", "/"),
                            "reason": "archiving the scored candidate failed; this attempt is excluded and a complete-artifact rerun supersedes it",
                            "scorer_result": json.loads((cell_dir / "scorer.json").read_text(encoding="utf-8"))})
        record = {
            "run_id": run_id,
            "model": "swift-iq2_xs",
            "scope": f"{len(results)} cells: {args.repeats} repetitions for each of 8 frozen tasks × 5 harnesses",
            "full_repeats_per_task": args.repeats,
            "mode_counts": {"1": 20 * args.repeats, "2": 20 * args.repeats},
            "randomization_seed": None if args.resume_run else order_seed,
            "randomization_segments": ([{"segment": "initial", "seed": None,
                 "note": "the interrupted runner did not persist its seed; original launch order is reflected by run rows"},
                {"segment": "continuation", "seed": order_seed, "cells_randomized": len(cells)}]
                if args.resume_run else [{"segment": "full-run", "seed": order_seed, "cells_randomized": len(cells)}]),
            "invalidated_attempts": invalidated_attempts,
            "started_utc": started_utc,
            "elapsed_seconds": round((datetime.now(timezone.utc)-datetime.fromisoformat(started_utc)).total_seconds(), 3) if args.resume_run else round(time.monotonic() - started, 3),
            "lowforge_tag": TAG,
            "lowforge_commit_sha": tagged_commit,
            "source_provenance": source_provenance,
            "agent_image_id": image_id,
            "scorer_image_id": scorer_image_id,
            "holdout_manifest_sha256": manifest_digest,
            "scorer_image": SCORER,
            "artifacts": {"per_cell": "cells/<n>-<task>-<harness>", "max_file_bytes": ARTIFACT_FILE_LIMIT,
                          "max_work_snapshot_bytes_per_cell": ARTIFACT_TOTAL_LIMIT,
                          "secret_scan": "BENCH_KEY, LUNA_BENCH_KEY, CLIPROXY_KEY, and active Strata keys"},
            "lowforge_configuration": lowforge_configuration,
            "lowforge_configuration_sha256": lowforge_configuration_sha256,
            "isolation_preflight": "passed",
            "infrastructure_failures": infrastructure,
            "harness_exit_failures": harness_exit_failures,
            "cells": results,
            "effort_interpretation": {
                "shared": "same frozen fixture, model, reasoning_effort=low, 600-second wall cap, 16,000 input and 4,096 output tokens",
                "Pi": "native per-run request and step counter is unavailable; 600-second wall cap applies but the actual request count may vary",
                "Aider": "one-shot user-message workflow has no comparable multi-step agent cycle; it may still issue internal requests",
                "other_limits": "LowForge and Codex bridges enforce 12 requests/6 steps; OpenCode enforces 6 build steps. Caddy does not meter calls for Pi or Aider.",
                "interpretation": "smoke outcomes check launch and acceptance; they are not equal-consumed-effort rankings"
            },
        }
        result_path = output_dir / "summary.json"
        result_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.repeats == 1:
            compare_run1(output_dir, results)
        pass_count = sum(row.get("acceptance", {}).get("passed", False) for row in results)
        (output_dir / "report.md").write_text(
            (("# Swift smoke results\n\n" if args.repeats == 1 else "# Swift holdout matrix results\n\n") +
            f"Run: `{run_id}`. LowForge `{TAG}` at `{tagged_commit}`; image `{image_id}`.\n\n"
            f"{len(results)} cells completed across 8 frozen tasks, {args.repeats} repetitions and 5 harnesses; acceptance passed {pass_count}/{len(results)}.\n\n"
            f"Infrastructure/scorer failures: {len(infrastructure)}; nonzero harness exits: {len(harness_exit_failures)}. "
            f"Elapsed {record['elapsed_seconds']:.1f} seconds. Invalidated attempts: {len(invalidated_attempts)}.\n\n"
            f"Per-cell artifacts: `cells/`; per-test scorer output is in each `scorer.json`. Config SHA-256: `{lowforge_configuration_sha256}`.\n\n"
            "Pi has no native per-run request/step meter; Aider uses a one-shot workflow without a comparable agent cycle. "
            "The common wall/token/reasoning ceilings do not equalize consumed effort. Treat acceptance as smoke evidence, not a ranking.\n"),
            encoding="utf-8")
        print(json.dumps({"event": "series_complete", "cells": len(results), "acceptance_passed": pass_count,
                          "infrastructure_failures": len(infrastructure), "report": str(result_path)}, ensure_ascii=False), flush=True)
        return 0
    except Exception as error:
        safe = str(error) if not secret_hit(str(error), secrets_to_scan) else "sensitive failure details suppressed"
        print(json.dumps({"event": "series_stopped", "completed_cells": len(results),
                          "error_type": type(error).__name__, "detail": safe}, ensure_ascii=False), flush=True)
        partial = {"run_id": run_id, "model": "swift-iq2_xs", "completed_cells": results,
                   "infrastructure_failures": infrastructure, "stopped_error_type": type(error).__name__,
                   "stopped_detail": safe, "lowforge_tag": TAG, "lowforge_commit_sha": tagged_commit,
                   "agent_image_id": image_id, "scorer_image_id": scorer_image_id,
                   "holdout_manifest_sha256": manifest_digest, "continuation_randomization_seed": order_seed,
                   "started_utc": started_utc}
        (output_dir / "partial.json").write_text(json.dumps(partial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 2
    finally:
        try:
            run(compose + ["down", "--remove-orphans"], env, secrets_to_scan, timeout=60, check=False)
        except Exception:
            pass
        shutil.rmtree(work_root, ignore_errors=True)
        for name in ("BENCH_KEY", "LUNA_BENCH_KEY", "REAL_KEY", "CLIPROXY_KEY", "CLIPROXY_PORT", "WORK_DIR", "LOWFORGE_MATRIX_KEY"):
            env.pop(name, None)
        strata = None
        secrets_to_scan.clear()


if __name__ == "__main__":
    raise SystemExit(main())
