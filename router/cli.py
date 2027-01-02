"""LowForge CLI entry point (`lowforge run`, `init`, `doctor`, `serve`, `guard`)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

from . import VERSION
from .config import default_config_path, default_config_toml, load_config, provider_to_model
from .doctor import format_doctor_text, run_doctor
from .engine import Engine
from .redaction import redact
from .runner import HeadlessRunConfig, interrupt_on_termination, run_headless


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lowforge", description=f"LowForge {VERSION} CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start the local LowForge Web UI server")
    serve_p.add_argument("--data-dir", type=Path, default=None)
    serve_p.add_argument("--port", type=int, default=8876)
    serve_p.add_argument("--no-browser", action="store_true")

    init_p = sub.add_parser("init", help="Write a clean template TOML configuration (no secrets)")
    init_p.add_argument("--path", type=Path, default=None)
    init_p.add_argument("--force", action="store_true")

    doc_p = sub.add_parser("doctor", help="Check Python, config, key env vars, Docker, and invariants")
    doc_p.add_argument("--config", type=Path, default=None)
    doc_p.add_argument("--data-dir", type=Path, default=None)
    doc_p.add_argument("--probe", action="store_true", help="Send free GET /models check to configured endpoints")
    doc_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    run_p = sub.add_parser("run", help="Run one headless coding task against a workspace")
    run_p.add_argument("workspace", type=Path)
    goal_group = run_p.add_mutually_exclusive_group(required=True)
    goal_group.add_argument("--goal", type=str)
    goal_group.add_argument("--goal-file", type=Path)
    run_p.add_argument("--commands", type=str, default="{python} -m pytest -q -p no:cacheprovider")
    run_p.add_argument("--provider", type=str, default="")
    run_p.add_argument("--config", type=Path, default=None)
    run_p.add_argument("--max-calls", type=int, default=None)
    run_p.add_argument("--max-steps", type=int, default=None)
    run_p.add_argument("--run-timeout", type=int, default=None)
    run_p.add_argument("--second-pass", action=argparse.BooleanOptionalAction, default=None,
                       help="Let a fresh conversation check the finished change (about twice the price and time)")
    run_p.add_argument("--max-cost-usd", type=float, default=None)
    run_p.add_argument("--max-step-seconds", type=float, default=None)
    run_p.add_argument("--max-step-tokens", type=int, default=None)
    run_p.add_argument("--circuit-breaker-repeats", type=int, default=None)
    run_p.add_argument("--json-out", type=Path, default=None)

    guard_p = sub.add_parser("guard", help="Run any coding agent on a private copy and check its change before it is delivered",
                             usage="lowforge guard [options] -- <agent command>   or   lowforge guard [options] --diff [REVISION]")
    guard_p.add_argument("--diff", nargs="?", const="HEAD", default=None, metavar="REVISION",
                         help="Check a change that exists already: the files of the project compared with this git revision (HEAD)")
    guard_p.add_argument("--project", type=Path, default=Path("."))
    guard_p.add_argument("--deliver", choices=("ask", "clean", "never"), default=None,
                         help="Ask, deliver only a change without problems, or never deliver (ask in a terminal, otherwise clean)")
    guard_p.add_argument("--allow", action="append", default=[], metavar="PATTERN", help="Only these files or folders may change")
    guard_p.add_argument("--tests-may-change", action="append", default=[], metavar="PATTERN",
                         help="Old tests that the task asks to change")
    guard_p.add_argument("--timeout", type=float, default=None, help="Seconds for the agent (3600, or no limit in a terminal)")
    guard_p.add_argument("--test-time", type=float, default=300, help="Seconds for running old tests (300); 0 switches this off")
    guard_p.add_argument("--image", default="", help="Sandbox image with the packages of the project (LOWFORGE_REPL_IMAGE)")
    guard_p.add_argument("--json-out", type=Path, default=None)
    return parser


def _print_json(value: dict[str, Any]) -> None:
    try:
        print(json.dumps(value, ensure_ascii=False, indent=2))
    except UnicodeEncodeError:  # piped output on Windows uses the local code page, which has no "\u2192", for example
        print(json.dumps(value, indent=2))


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser() if args.path is not None else default_config_path()
    if target.exists() and not args.force:
        print(f"Config already exists: {target} (use --force to overwrite)", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(default_config_toml(), encoding="utf-8")
    print(f"Wrote LowForge config template: {target}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(config_path=args.config, data_dir=args.data_dir, probe=bool(args.probe))
    if args.as_json:
        _print_json(report)
    else:
        print(format_doctor_text(report))
    return 1 if report.get("status") == "fail" else 0


def _cmd_serve(args: argparse.Namespace) -> int:
    import main as entry_main

    serve_argv: list[str] = []
    if args.data_dir is not None:
        serve_argv.extend(["--data-dir", str(args.data_dir)])
    if args.port is not None:
        serve_argv.extend(["--port", str(args.port)])
    if args.no_browser:
        serve_argv.append("--no-browser")
    return entry_main.serve_main(serve_argv)


def result_notes(run: dict[str, Any]) -> list[str]:
    """What is known about a finished change, in plain sentences. Passing checks are never called a proof."""
    if not run.get("changed"):
        return ["No file was changed. The agent's closing message is in `summary`."]
    evidence = run.get("verification_evidence") or {}
    verified = run.get("verification_status") == "verified"
    checks = {name: item for name, item in (run.get("verification") or {}).items() if item.get("current")}
    notes = ["The change passed LowForge's checks (`verified`). This does not show that it does what you asked for: "
             "review it before you use it." if verified else
             "LowForge's checks did not confirm the change (`unverified`). Look at it closely before you use it."]
    failed = sorted(name for name, item in checks.items() if item.get("status") == "failed")
    if failed and not verified:
        notes.append("These final checks failed: " + ", ".join(failed) + ".")
    for key, text, end in (
            ("broken_tests", "These existing tests passed before the change and fail now: ",
             ". The agent's reason, if it gave one, is in `summary`."),
            ("unresolved_tests", "These test files failed on the final code and never passed: ", "."),
            ("tests_may_be_hidden", "These changed test settings can skip or hide existing tests: ", "."),
            ("tests_changed_without_direct_request", "Existing tests were changed (the task did not directly ask for it): ", "."),
            ("tests_changed_by_request", "Existing tests were changed because the task asks for it: ", "."),
            ("existing_tests_changed", "Existing tests were changed: ", "."),
            ("test_files_not_finished", "These test files did not run to the end: ", "."),
            ("project_changed_during_run", "Other project files changed during the run, and the checks did not see that: ", ".")):
        names = [name for name in evidence.get(key) or ()
                 if (key != "existing_tests_changed" or name not in (evidence.get("tests_changed_by_request") or ()))
                 and (key != "tests_changed_by_request" or name not in (evidence.get("tests_changed_without_direct_request") or ()))]
        if names:
            notes.append(text + ", ".join(names) + end)
    if full := evidence.get("full_run_failed"):
        notes.append(f"The full test run failed ({full['failed']} failed, {full['errors']} errors): " + {
            "change": "a test file can no longer be imported.", "environment": "this looks like a limit of the sandbox.",
        }.get(full["cause"], "LowForge does not know whether the change is the reason."))
    if evidence.get("own_check") == "failed":
        notes.append("The agent's own last check of the change failed.")
    if evidence.get("own_check_missing"):
        notes.append("LowForge asked the agent for a check of its own and got none that counts.")
    if evidence.get("smoke_imports_failed_before"):
        notes.append("Changed files could not be imported in the sandbox. That failed before the change too, so it was not checked.")
    for key in ("finish_refusal", "admitted_gap", "reported_blocker", "second_pass_found"):
        if evidence.get(key):
            notes.append(f"Something was still open at the end: see `{key}` in `verification_evidence`.")
    passed = evidence.get("tests_passed")
    if passed:
        notes.append(f"Tests that the agent ran on the final code: {passed} passed"
                     + (f", {evidence['tests_skipped']} skipped." if evidence.get("tests_skipped") else "."))
    elif any(item.get("test_runner") and item.get("status") == "passed" for item in checks.values()):
        notes.append("A test command passed on the final code.")
    else:
        notes.append("No passing test run counts for the final code.")
    if evidence.get("own_check") == "passed":
        notes.append("The agent's own check of the change passed.")
    elif evidence.get("own_check") == "none":
        notes.append("Apart from tests, the agent ran no check of its own on the final code.")
    if (old := evidence.get("old_tests_passed")) is None:
        if not evidence.get("broken_tests"):
            notes.append("The existing tests were not compared with your original project.")
    else:
        notes.append(f"LowForge's own run of the existing tests: {old} passed"
                     + ("" if evidence.get("broken_tests") else ", and it found none that the change broke")
                     + (". It may not have reached all of them." if evidence.get("old_tests_incomplete") else "."))
    return notes


def _cmd_run(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        print(f"Workspace directory does not exist: {workspace}", file=sys.stderr)
        return 2
    if args.goal_file is not None:
        goal_path = Path(args.goal_file).resolve()
        if not goal_path.is_file():
            print(f"Goal file does not exist: {goal_path}", file=sys.stderr)
            return 2
        raw = goal_path.read_bytes()
        try:  # Windows PowerShell 5 writes UTF-16 with ">"
            goal = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
        except UnicodeError:
            print(f"Goal file is not UTF-8 text: {goal_path}", file=sys.stderr)
            return 2
    else:
        goal = str(args.goal or "")
    if not goal.strip():
        print("Goal must not be empty", file=sys.stderr)
        return 2

    try:
        cfg = load_config(args.config, cwd=workspace)
    except (FileNotFoundError, OSError, ValueError) as error:
        print(f"Config error: {error}", file=sys.stderr)
        return 2

    for warning in cfg["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)
    defaults = dict(cfg["defaults"])
    guardrails = dict(cfg["guardrails"])
    if args.max_cost_usd is not None:
        guardrails["max_cost_usd"] = args.max_cost_usd
    if args.max_step_seconds is not None:
        guardrails["max_step_seconds"] = args.max_step_seconds
    if args.max_step_tokens is not None:
        guardrails["max_step_tokens"] = args.max_step_tokens
    if args.circuit_breaker_repeats is not None:
        guardrails["circuit_breaker_repeats"] = args.circuit_breaker_repeats

    provider_name = (args.provider or defaults.get("provider") or "").strip()
    if not provider_name:
        if len(cfg["providers"]) == 1:
            provider_name = next(iter(cfg["providers"]))
        else:
            print("No provider selected; pass --provider or set defaults.provider in config.toml (`lowforge init` creates it)", file=sys.stderr)
            return 2

    try:
        models = [provider_to_model(provider_name, cfg)]
        audit_name = str(defaults.get("audit_provider") or "").strip()
        if audit_name and audit_name != provider_name:
            models.append(provider_to_model(audit_name, cfg, roles=["audit"]))
    except ValueError as error:
        print(f"Provider error: {error}", file=sys.stderr)
        return 2

    max_calls = args.max_calls if args.max_calls is not None else int(defaults["max_calls"])
    max_steps = args.max_steps if args.max_steps is not None else int(defaults["max_steps"])
    run_cfg = HeadlessRunConfig(
        workspace=workspace,
        goal=goal,
        models=models,
        commands=args.commands,
        name=f"CLI {workspace.name}",
        max_steps=max_steps,
        max_calls=max_calls,
        run_timeout=args.run_timeout,
        resource_profile=str(defaults.get("resource_profile", "balanced")),
        second_pass=bool(defaults.get("second_pass", False)) if args.second_pass is None else args.second_pass,
        guardrails=guardrails,
        cleanup_data_dir=True,
    )
    if not os.environ.get("LOWFORGE_REPL_IMAGE"):
        print("Warning: LOWFORGE_REPL_IMAGE is not set, so this run has no sandbox: its test commands run directly on this "
              "machine, and existing tests are not compared with the original project.", file=sys.stderr)
    key_env = models[0].get("key_env")
    if key_env and not os.environ.get(key_env):
        print(f"Warning: the environment variable {key_env} (key_env of provider {provider_name!r}) is not set.", file=sys.stderr)
    if guardrails["max_cost_usd"]:
        for model in models:
            if model.get("key_env") and not any(float(v or 0) > 0 for v in (model.get("pricing") or {}).values()):
                name = model.get("provider_key") or model.get("id") or provider_name
                print(f"Warning: provider {name!r} has no non-zero [providers.{name}.pricing], so its cost is counted as 0 "
                      "and max_cost_usd cannot stop the run.", file=sys.stderr)
    if args.json_out is not None:
        try:  # Find out before the run, not after the work is done and paid for.
            Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
            existed = Path(args.json_out).exists()
            with Path(args.json_out).open("a", encoding="utf-8"):
                pass
            if not existed:  # an empty .json inside the project would fail the structure check
                Path(args.json_out).unlink()
        except OSError as error:
            print(f"Cannot write --json-out: {error}", file=sys.stderr)
            return 2

    interrupt_on_termination()
    try:
        outcome = run_headless(run_cfg, engine_cls=Engine)
    except KeyboardInterrupt:
        print("LowForge run interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError) as error:
        print(f"LowForge run failed: {redact(error)}", file=sys.stderr)
        return 2

    run_record = outcome["run_record"]
    usage = dict(run_record.get("usage") or {})
    result: dict[str, Any] = {
        "schema_version": 1,
        "tool": "LowForge",
        "tool_version": VERSION,
        "workspace": str(workspace),
        "provider": provider_name,
        "status": outcome["status"],
        "exit_code": outcome["exit_code"],
        "termination_kind": run_record.get("termination_kind"),
        "verification_status": run_record.get("verification_status"),
        "verification_evidence": run_record.get("verification_evidence"),
        "verification_notes": result_notes(run_record) if outcome["status"] == "complete" else None,
        "second_pass": {key: run_record["second_pass"].get(key) for key in ("state", "reason")} if run_record.get("second_pass") else None,
        "calls": run_record.get("calls"),
        "steps": run_record.get("step"),
        "duration_seconds": outcome["elapsed"],
        "usage": usage,
        "cost_usd": float(run_record.get("cost_usd") if run_record.get("cost_usd") is not None else (usage.get("cost_usd") or 0.0)),
        "kpis": run_record.get("kpis"),
        "changed": list(run_record.get("changed") or []) if outcome["status"] == "complete" else [],
        "unpublished_changes": list(run_record.get("unpublished_changes") or []),
        "unpublished_work_dir": outcome.get("unpublished_work_dir"),
        "error": redact(run_record.get("error") or "") or None,
        "summary": redact(str(run_record.get("summary") or ""))[:3000] or None,
    }
    if args.json_out is not None:
        out_path = Path(args.json_out)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if result["unpublished_work_dir"]:
        print("The project was not changed. The unfinished changes are in " + result["unpublished_work_dir"], file=sys.stderr)
    _print_json(result)
    if result["verification_notes"]:
        print("\n".join("- " + note for note in result["verification_notes"]), file=sys.stderr)
    return int(result["exit_code"])


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if argv[:1] == ["guard"] and "--" in argv:  # everything after it belongs to the agent
        at = argv.index("--")
        argv, command = argv[:at], argv[at + 1:]
    args = parser.parse_args(argv)
    if args.command == "guard":
        from .guard import main as guard_main

        interrupt_on_termination()
        return guard_main(args, command)
    if args.command == "init":
        return _cmd_init(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "run":
        return _cmd_run(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
