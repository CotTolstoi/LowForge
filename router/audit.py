"""Selective 1-shot clean-context diff audit (Verification Level C)."""
from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass, field
from typing import Any

from .repl.source_text import read_source
from .schemas import flag_value
from .workspace import Workspace, safe

AUDIT_RUBRIC = """You are an independent, read-only code defect auditor.
Cross-check every requirement in task_prompt against the provided clean git-style diff.
Focus strictly on logic defects: inverted booleans (True/False), wrong default arguments,
missing error/exception handling, incorrect state formulas, edge-case regressions, or missing requirements.
EXPLICITLY IGNORE style, formatting, naming taste, comments, and refactoring preferences.

Return JSON matching the audit schema:
{"findings": [{"severity": "blocker"|"note", "spec_quote": "...", "diff_file_line": "...", "counterexample_assert": "..."|null}]}

Rules:
- Keep internal reasoning brief and focused strictly on concrete logic defects; do not exhaust the output budget.
- Return at most 5 highest-impact findings (prioritizing blockers); if no defects exist, return {"findings": []} immediately.
- Output only the single JSON object with no surrounding prose.
- Mark severity="blocker" ONLY when you can write a concrete, runnable Python counterexample_assert
  (for example: "assert ledger.submit('k1', 100) == expected") proving the defect against the spec.
- Any observation without a concrete counterexample_assert MUST use severity="note" and counterexample_assert=null.
"""


@dataclass
class AuditResult:
    findings: list[dict[str, Any]] = field(default_factory=list)
    executable_blockers: list[dict[str, Any]] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)


def should_audit(
    changed_files: int,
    changed_lines: int,
    prompt_len: int,
    *,
    policy: str = "standard",
) -> bool:
    """Trigger Level C audit according to the active capability profile policy."""
    if policy == "always":
        return int(changed_files) >= 1 or int(changed_lines) >= 1
    if policy == "selective":
        return int(changed_files) > 5 or int(changed_lines) > 150
    return int(changed_files) >= 2 or int(changed_lines) >= 40 or int(prompt_len) > 1500


def build_clean_diff(workspace: Workspace, max_chars: int = 14_000) -> str:
    """Build unified diff from workspace.before to workspace.work, excluding .lowforge/*."""
    chunks: list[str] = []
    for name in workspace.changes():
        norm = name.replace("\\", "/")
        if norm.startswith(".lowforge/"):
            continue
        old_path = safe(workspace.root, name) if name in workspace.before else None
        new_path = safe(workspace.work, name)
        old_text = ""
        new_text = ""
        if old_path is not None and old_path.is_file():
            try:
                old_text = read_source(old_path)
            except (OSError, UnicodeError):
                continue
        if new_path.is_file():
            try:
                new_text = read_source(new_path)
            except (OSError, UnicodeError):
                continue
        diff = list(
            difflib.unified_diff(
                old_text.splitlines(),
                new_text.splitlines(),
                fromfile=f"a/{norm}",
                tofile=f"b/{norm}",
                n=3,
                lineterm="",
            )
        )
        if diff:
            chunks.append("\n".join(diff))
    joined = "\n\n".join(chunks)
    if len(joined) > max_chars:
        joined = joined[:max_chars] + "\n... [diff truncated]"
    return joined


def format_audit_blocker_feedback(blockers: list[dict[str, Any]]) -> str:
    lines = [
        "[DIFF AUDIT BLOCKER] Clean-context diff audit found executable logic defect(s). "
        "Run each counterexample_assert in py_repl and fix the implementation:"
    ]
    for idx, item in enumerate(blockers, 1):
        lines.append(
            f"{idx}. [{item.get('diff_file_line', '?')}] Spec: {item.get('spec_quote', '')} | "
            f"counterexample_assert: {item.get('counterexample_assert', '')}"
        )
    return "\n".join(lines)


def audit_model_available(router: Any) -> bool:
    if router.has_role("audit"):
        return True
    configured = flag_value("LOWFORGE_AUDIT_MODEL").strip()
    if not configured:
        return False
    return any(
        m.get("enabled", True) and (m.get("id") == configured or m.get("model") == configured)
        for m in getattr(router, "models", [])
    )


def run_diff_audit(router: Any, task_prompt: str, clean_diff: str) -> AuditResult:
    """Execute one isolated, zero-tool audit request."""
    user_payload = (
        f"## task_prompt\n{task_prompt[:8000]}\n\n"
        f"## clean_diff\n```diff\n{clean_diff}\n```"
    )
    answer, _model_id = router.complete(
        "audit",
        AUDIT_RUBRIC,
        lambda _profile: user_payload,
        one_shot=True,
    )
    findings = answer.get("findings") if isinstance(answer, dict) else []
    if not isinstance(findings, list):
        findings = []
    blockers: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    for item in findings:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "note").lower()
        counterexample = str(item.get("counterexample_assert") or "").strip()
        if severity == "blocker" and counterexample:
            blockers.append(item)
        else:
            notes.append(item)
    return AuditResult(
        findings=findings,
        executable_blockers=blockers,
        notes=notes,
        usage=dict(getattr(router, "usage", {})),
    )


def diff_fingerprint(clean_diff: str) -> str:
    return hashlib.sha256(clean_diff.encode("utf-8")).hexdigest()[:12]
