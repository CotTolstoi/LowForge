"""Offline environment and configuration diagnostics for `lowforge doctor`."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from typing import Any

from . import VERSION
from .config import discover_config_path, load_config
from .providers import DEEPSEEK_API_MAX_OUTPUT, short_output_limit
from .providers import request as http_request
from .repl.session import ext4_runs_root, is_wsl, is_wsl_mnt_path
from .schemas import tool_surface_digest

EXPECTED_TOOL_SURFACE_DIGEST = "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"


def _status_summary(checks: list[dict[str, Any]]) -> str:
    statuses = {item["status"] for item in checks}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "ok"


def run_doctor(
    *,
    config_path: Path | str | None = None,
    data_dir: Path | str | None = None,
    probe: bool = False,
    cwd: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Run offline-by-default diagnostics ($0.00 API; optional --probe uses GET /models)."""
    checks: list[dict[str, Any]] = []
    work_dir = Path(cwd) if cwd is not None else Path.cwd()

    # 1. Python runtime + stdlib tomllib/sqlite3
    py_ok = sys.version_info >= (3, 11) and hasattr(tomllib, "loads") and hasattr(sqlite3, "connect")
    checks.append({
        "name": "python_runtime",
        "status": "ok" if py_ok else "fail",
        "detail": {
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "stdlib_tomllib": hasattr(tomllib, "loads"),
            "sqlite3_version": sqlite3.sqlite_version,
        },
    })

    # 2. TOML config discovery and validation
    loaded_cfg: dict[str, Any] | None = None
    try:
        discovered = discover_config_path(config_path, cwd=work_dir, home=home)
        if discovered is None:
            checks.append({
                "name": "config",
                "status": "warn",
                "detail": {
                    "path": None,
                    "message": "No config.toml or .lowforge.toml found; run `lowforge init`.",
                },
            })
        else:
            loaded_cfg = load_config(config_path, cwd=work_dir, home=home)
            checks.append({
                "name": "config",
                "status": "warn" if loaded_cfg["warnings"] else "ok",
                "detail": {
                    **({"message": " ".join(loaded_cfg["warnings"])} if loaded_cfg["warnings"] else {}),
                    "path": loaded_cfg["path"],
                    "default_provider": loaded_cfg["defaults"].get("provider") or "",
                    "providers_count": len(loaded_cfg["providers"]),
                    "guardrails": loaded_cfg["guardrails"],
                },
            })
    except (OSError, ValueError) as error:
        checks.append({
            "name": "config",
            "status": "fail",
            "detail": {"error": str(error)},
        })

    # 3. Provider API key env status (NEVER expose actual secret values)
    key_statuses: dict[str, dict[str, str]] = {}
    if loaded_cfg is not None:
        for pname, profile in loaded_cfg["providers"].items():
            key_env = str(profile.get("key_env") or "").strip()
            if not key_env:
                state = "NOT_REQUIRED"
            elif os.environ.get(key_env):
                state = "SET"
            else:
                state = "MISSING"
            key_statuses[pname] = {"key_env": key_env, "state": state}
        missing_remote = [
            pname
            for pname, info in key_statuses.items()
            if info["state"] == "MISSING" and pname == loaded_cfg["defaults"].get("provider")
        ]
        checks.append({
            "name": "provider_keys",
            "status": "warn" if missing_remote else "ok",
            "detail": key_statuses,
        })
        short = [pname for pname, profile in loaded_cfg["providers"].items() if short_output_limit(profile)]
        if short:
            checks.append({
                "name": "output_limit",
                "status": "warn",
                "detail": {
                    "providers": short,
                    "hint": f"Set max_output_tokens = {DEEPSEEK_API_MAX_OUTPUT}: reasoning counts towards the limit, and a "
                            "reply that is cut off is paid for and thrown away.",
                },
            })
    else:
        checks.append({
            "name": "provider_keys",
            "status": "ok",
            "detail": {},
        })

    # 4. Optional zero-cost network probe (GET /models only, no token generation)
    if probe and loaded_cfg is not None and loaded_cfg["providers"]:
        probe_results: dict[str, dict[str, Any]] = {}
        any_failed = False
        for pname, profile in loaded_cfg["providers"].items():
            key_env = str(profile.get("key_env") or "").strip()
            key = os.environ.get(key_env, "") if key_env else ""
            if key_env and not key:
                probe_results[pname] = {"status": "skipped", "reason": "key_env not set"}
                continue
            try:
                resp = http_request(
                    profile["base"],
                    "/models",
                    key=key,
                    body=None,
                    timeout=5,
                    allow_insecure_http=bool(profile.get("allow_insecure_http", False)),
                )
                count = len(resp.get("data") or []) if isinstance(resp, dict) else None
                probe_results[pname] = {"status": "ok", "models_count": count}
            except Exception as error:
                any_failed = True
                probe_results[pname] = {"status": "fail", "error": str(error)[:240]}
        checks.append({
            "name": "provider_probe",
            "status": "warn" if any_failed else "ok",
            "detail": probe_results,
        })

    # 5. Docker daemon + LOWFORGE_REPL_IMAGE
    docker_bin = shutil.which("docker")
    repl_image = os.environ.get("LOWFORGE_REPL_IMAGE", "").strip()
    docker_detail: dict[str, Any] = {
        "docker_found": bool(docker_bin),
        "repl_image": repl_image or None,
    }
    if not docker_bin:
        docker_status = "warn"
    else:
        try:
            proc = subprocess.run(
                [docker_bin, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                docker_detail["server_version"] = proc.stdout.strip()
                docker_status = "ok"
                if repl_image:
                    img_proc = subprocess.run(
                        [docker_bin, "image", "inspect", repl_image, "--format", "{{.Id}}"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    docker_detail["repl_image_present"] = img_proc.returncode == 0
                    if img_proc.returncode != 0:
                        docker_status = "warn"
                else:
                    docker_status = "warn"
                    docker_detail["message"] = ("LOWFORGE_REPL_IMAGE is not set, so runs have no sandbox: test commands run "
                                                "directly on this machine. Set it in every shell that starts LowForge.")
            else:
                docker_detail["error"] = (proc.stderr or proc.stdout or "").strip()[:240]
                docker_status = "warn"
        except (OSError, subprocess.SubprocessError) as error:
            docker_detail["error"] = str(error)[:240]
            docker_status = "warn"
    checks.append({"name": "docker", "status": docker_status, "detail": docker_detail})

    # 6. Local tools & WSL2 9P filesystem hint
    git_bin = shutil.which("git")
    pytest_check = subprocess.run(
        [sys.executable, "-m", "pytest", "--version"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    wsl_flag = is_wsl()
    wsl_mnt = is_wsl_mnt_path(work_dir) if wsl_flag else False
    tools_status = "warn" if (not git_bin or wsl_mnt) else "ok"
    checks.append({
        "name": "local_tools",
        "status": tools_status,
        "detail": {
            "git": bool(git_bin),
            "pytest": pytest_check.returncode == 0,
            "is_wsl": wsl_flag,
            "wsl_mnt_9p_warning": wsl_mnt,
        },
    })

    # 7. Working copies of runs that ended without publishing; they may hold the only copy of that work
    kept = [folder for root, pattern in ((Path(tempfile.gettempdir()), "lfb-*-unpublished"), (ext4_runs_root(), "*-unpublished"))
            for folder in root.glob(pattern) if folder.is_dir()]
    checks.append({
        "name": "unpublished_runs",
        "status": "ok",
        "detail": {"count": len(kept), "folders": sorted(str(folder) for folder in kept)[:20]},
    })

    # 8. Core invariants & writable data_dir
    actual_digest = tool_surface_digest()
    digest_ok = actual_digest == EXPECTED_TOOL_SURFACE_DIGEST
    data_dir_writable = None
    if data_dir is not None:
        target = Path(data_dir)
        try:
            target.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target, prefix="doctor-", delete=True):
                pass
            data_dir_writable = True
        except OSError:
            data_dir_writable = False
    inv_ok = digest_ok and (data_dir_writable is not False)
    checks.append({
        "name": "invariants",
        "status": "ok" if inv_ok else "fail",
        "detail": {
            "tool_version": VERSION,
            "tool_surface_digest": actual_digest,
            "tool_surface_digest_ok": digest_ok,
            "data_dir_writable": data_dir_writable,
        },
    })

    return {
        "schema_version": 1,
        "tool": "LowForge",
        "tool_version": VERSION,
        "status": _status_summary(checks),
        "checks": checks,
    }


def format_doctor_text(report: dict[str, Any]) -> str:
    lines = [
        f"LowForge {report.get('tool_version', VERSION)} doctor — overall: {str(report.get('status', 'unknown')).upper()}"
    ]
    for item in report.get("checks", []):
        lines.append(f"[{item['status'].upper():4s}] {item['name']}: {item['detail']}")
    return "\n".join(lines)
