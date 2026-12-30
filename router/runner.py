"""Shared headless runner for CLI (`lowforge run`) and benchmarks."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import signal
import tempfile
import threading
import time
from typing import Any, Callable

from .engine import Engine, validate_project
from .providers import validate_model
from .store import Store, ident


def interrupt_on_termination() -> None:
    """Handle e.g. `timeout`, `systemctl stop`, a cancelled CI job or a closed terminal like Ctrl-C."""
    def interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) is not signal.SIG_IGN:  # nohup
                signal.signal(getattr(signal, name), interrupt)


def wait_for_engine(
    engine: Any,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Stop at the shared whole-run deadline, independent of the call budget."""
    while engine.active:
        remaining = deadline - clock() if deadline is not None else 0.2
        if deadline is None:
            sleep(0.2)
            continue
        if remaining <= 0:
            engine.close()
            return True
        sleep(min(0.2, remaining))
    return False


def build_model_profile(
    model_id: str,
    base_url: str,
    timeout: int = 240,
    key_env: str = "",
    max_input_tokens: int = 16000,
    max_output_tokens: int = 4096,
    roles: tuple[str, ...] | list[str] = ("plan", "code"),
    structured_output: bool = False,
    allow_insecure_http: bool = False,
    model_options: dict[str, Any] | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Build a validated, secret-free provider profile for a headless run."""
    record: dict[str, Any] = {
        "id": ident(),
        "name": name or f"{model_id} profile",
        "model": model_id,
        "base": base_url,
        "roles": list(roles),
        "enabled": True,
        "key_env": key_env,
        "timeout": timeout,
        "max_output": max_output_tokens,
        "context_chars": min(1000000, max(48000, max_input_tokens * 3)),
        "max_input_tokens": max_input_tokens,
        "structured_output": structured_output,
        "allow_insecure_http": allow_insecure_http,
    }
    if model_options:
        record.update({k: v for k, v in model_options.items() if v not in ("", None)})
    return validate_model(record)


@dataclass
class HeadlessRunConfig:
    workspace: Path
    goal: str
    models: list[dict[str, Any]]
    commands: str
    name: str = "LowForge Run"
    max_steps: int = 5
    max_calls: int = 12
    check_timeout: int = 120
    run_timeout: int | None = None
    resource_profile: str = "balanced"
    lite_host_checks: bool = False
    command_sandbox: str = "none"
    sandbox_image: str = ""
    sandbox_network: bool = False
    fast_path: bool = False
    benchmark_stages: tuple[dict[str, Any], ...] | list[dict[str, Any]] = ()
    benchmark_read_recovery: bool = False
    editable_test_files: tuple[str, ...] | list[str] = ()
    second_pass: bool = False
    guardrails: dict[str, Any] | None = None
    runtime_root: Path | None = None
    data_dir: Path | None = None
    cleanup_data_dir: bool = True
    otel_output: Path | None = None


def _discard_run_files(data_dir: Path, run_record: dict[str, Any]) -> str | None:
    """Delete the run's temporary files, but keep the working copy when it holds changes that were not published."""
    staged = run_record.get("staged_run_dir")
    folder = Path(staged) if staged else data_dir
    work = Path(str(run_record.get("work_dir") or ""))
    kept = None
    if run_record.get("unpublished_changes") and run_record.get("work_dir") and work.is_dir():
        target = folder.with_name(folder.name + "-unpublished")
        try:
            work.rename(target)
        except OSError:
            return str(work)
        kept = str(target)
    if staged:  # the log names the backup of the overwritten originals, so it stays
        for item in folder.iterdir() if folder.is_dir() else ():
            if item.name != "backup":
                shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
        if not (folder / "backup").is_dir():
            shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(data_dir, ignore_errors=True)
    return kept


def run_headless(
    config: HeadlessRunConfig,
    *,
    engine_cls: Any = Engine,
    final_verifier: Any = None,
    preflight_hook: Callable[[Path], None] | None = None,
    post_run_hook: Callable[[Path, Store, Any, dict[str, Any], dict[str, Any], str, float], Any] | None = None,
) -> dict[str, Any]:
    """Execute one isolated LowForge headless run and return structured records."""
    folder = Path(config.workspace).resolve()
    if config.data_dir is not None:
        data_dir = Path(config.data_dir).resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
    else:
        runtime_root = Path(config.runtime_root).resolve() if config.runtime_root is not None else None
        if runtime_root is not None:
            runtime_root.mkdir(parents=True, exist_ok=True)
        data_dir = Path(tempfile.mkdtemp(prefix="lfb-", dir=runtime_root))

    store = Store(data_dir)
    engine = None
    outcome: dict[str, Any] = {}
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    started = time.monotonic()

    project_payload: dict[str, Any] = {
        "id": ident(),
        "name": config.name,
        "goal": config.goal,
        "root": str(folder),
        "commands": config.commands,
        "max_steps": config.max_steps,
        "max_calls": config.max_calls,
        "check_timeout": config.check_timeout,
        "review": False,
        "publish_approval": False,
        "model_preflight": False,
        "resource_profile": config.resource_profile,
        "lite_host_checks": bool(config.lite_host_checks),
        "command_sandbox": config.command_sandbox,
        "sandbox_image": config.sandbox_image,
        "sandbox_network": bool(config.sandbox_network),
        "fast_path": bool(config.fast_path),
        "benchmark_stages": list(config.benchmark_stages),
        "benchmark_read_recovery": bool(config.benchmark_read_recovery),
        "editable_test_files": list(config.editable_test_files),
        "second_pass": bool(config.second_pass),
    }
    if config.guardrails is not None:
        project_payload["guardrails"] = config.guardrails

    try:
        project = validate_project(project_payload, data_dir)
        for model in config.models:
            store.put("model", model)
        store.put("project", project)
        if preflight_hook is not None:
            preflight_hook(data_dir)
        engine = engine_cls(store) if final_verifier is None else engine_cls(store, final_verifier=final_verifier)
        if config.run_timeout is not None:
            engine.run_window = (started, float(config.run_timeout))
        run_record = engine.start(project["id"])
        deadline = started + config.run_timeout if config.run_timeout is not None else None
        try:
            timed_out, interrupted = wait_for_engine(engine, deadline), False
        except KeyboardInterrupt:
            engine.close()
            timed_out, interrupted = False, True
        if timed_out or interrupted:
            run_record = store.get("run", run_record["id"])
            # The worker may have published while the deadline passed.
            status = "complete" if run_record.get("status") == "done" else "timeout" if timed_out else "stopped"
        else:
            run_record = store.get("run", run_record["id"])
            status = "complete" if run_record.get("status") == "done" else run_record.get("status", "failed")
        elapsed = round(time.monotonic() - started, 3)
        events = json.dumps(store.events(run_record["id"]), ensure_ascii=False)
        otel_path = str(config.otel_output) if config.otel_output else run_record.get("otel_telemetry_path")
        if config.otel_output is not None:
            otel_src = run_record.get("otel_telemetry_path")
            if otel_src and Path(otel_src).is_file():
                otel_dest = Path(config.otel_output)
                otel_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(otel_src, otel_dest)
        hook_data = None
        if post_run_hook is not None:
            hook_data = post_run_hook(data_dir, store, engine, run_record, project, status, elapsed)
        outcome.update({
            "started_at": started_at,
            "status": status,
            "exit_code": 0 if status == "complete" else 130 if interrupted else 1,
            "elapsed": elapsed,
            "run_record": run_record,
            "project": project,
            "events": events,
            "otel_telemetry_path": otel_path,
            "hook_data": hook_data,
            "data_dir": str(data_dir),
        })
        return outcome
    finally:
        if engine:
            engine.close()
        store.close()
        # A second signal, or a worker that never stopped: the state of the working copy is unknown, so keep it.
        if config.cleanup_data_dir and (outcome or engine is None or engine.thread is None) and not (
                engine and engine.thread and engine.thread.is_alive()):
            outcome["unpublished_work_dir"] = _discard_run_files(data_dir, outcome.get("run_record") or {})
