"""Require passing evidence tied to the exact phase and workspace revision."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .pytest_digest import TestDigest
from .repo_index import unmatched_prompt_symbols

VERIFY_WITH_REPL = "Call py_repl with print(lf.test.run()) to record verification."
CONTRACT_SMOKE_HOOK = ("[HARNESS HOOK] Pre-existing tests passed ({total_tests_run}); {test_addition_summary}, "
                      "and only {changed_files_count} production file(s) changed ({changed_file_list}). Before "
                      "finishing, audit EVERY requirement, phase, signature, return type, and error case in the "
                      "user prompt against your diff, and run ONE py_repl behavioral check using Python assert "
                      "statements (plain print does not count) to verify public symbols, signatures, return "
                      "shapes, error cases, and every "
                      "new/changed requirement not covered by existing tests. Patch any missing requirements "
                      "and re-run lf.test.run(); otherwise finish.")


@dataclass
class LowCoverageGuard:
    """One-shot low-coverage finish hook, independently keyed by workspace revision."""

    fired_revisions: set[str] = field(default_factory=set)
    pending_revisions: set[str] = field(default_factory=set)
    intervention_count: int = 0
    max_interventions: int = 2
    intervention_cap_reached: bool = False
    unmatched_prompt_symbols: list[str] = field(default_factory=list, init=False)

    def finish_message(self, *, workspace_rev: str, changed_files: int, changed_lines: int,
                       total_tests_run: int, added_test_functions: int,
                       tests_passed: bool, behavioral_smoke_passed: bool,
                       changed_file_list: list[str] | None = None,
                       repo_prod_files: int = 0, task_prompt_chars: int = 0,
                       workspace_root: Path | None = None, task_prompt: str = "") -> str | None:
        self.unmatched_prompt_symbols = []
        changed_prod_files = int(changed_files)
        changed_prod_lines = int(changed_lines)
        has_production_edits = changed_prod_files >= 1 and changed_prod_lines >= 1
        nontrivial_scope = int(repo_prod_files) >= 4 or changed_prod_lines >= 20 or int(task_prompt_chars) >= 600
        thin_test_evidence = total_tests_run <= 2 or added_test_functions == 0
        if not has_production_edits or not nontrivial_scope or not tests_passed or not thin_test_evidence:
            return None
        if behavioral_smoke_passed or added_test_functions > 0:
            self.pending_revisions.discard(workspace_rev)
            return None
        if workspace_rev in self.fired_revisions:
            self.pending_revisions.add(workspace_rev)
            return ("Contract Smoke Gate remains pending for this workspace revision. Run one clean "
                    "behavioral py_repl check on the latest code before finishing.")
        if self.intervention_count >= self.max_interventions:
            self.intervention_cap_reached = True
            return ("Contract Smoke Gate reached its two-intervention session cap without verification; "
                    "stopping this run as loop_detected rather than accepting unverified completion.")
        self.fired_revisions.add(workspace_rev)
        self.pending_revisions.add(workspace_rev)
        self.intervention_count += 1
        paths = ", ".join(sorted(changed_file_list or [])) or "(path list unavailable)"
        test_addition_summary = ("0 new tests were added" if added_test_functions == 0 else
                                 f"{added_test_functions} new test function(s) were added")
        message = CONTRACT_SMOKE_HOOK.format(total_tests_run=total_tests_run,
                                             test_addition_summary=test_addition_summary,
                                             changed_files_count=changed_prod_files,
                                             changed_file_list=paths)
        if workspace_root is not None:
            self.unmatched_prompt_symbols = unmatched_prompt_symbols(workspace_root, task_prompt)
        if self.unmatched_prompt_symbols:
            symbols = ", ".join(self.unmatched_prompt_symbols)
            message += (" Potentially missing symbols referenced in the prompt (not found in workspace AST "
                        f"— verify if required): {symbols}. Assert exact symbol names, signatures, and return "
                        "types or dict keys directly against the task prompt (not only your own helper names).")
        return message

@dataclass
class VerificationState:
    collected: int | None = None
    digest: TestDigest | None = None
    fast_revision: str | None = None
    smoke_revision: str | None = None

    def finish_blocker(self, workspace_rev: str) -> str | None:
        if self.collected is None:
            return "Test collection has not completed successfully."
        if self.collected == 0:
            if self.fast_revision == self.smoke_revision == workspace_rev:
                return None
            return "No tests collected at phase entry. Fast Gate and smoke imports must pass on this revision."
        digest = self.digest
        if digest is None or digest.workspace_rev != workspace_rev or digest.scope != "all":
            return VERIFY_WITH_REPL
        if digest.failed or digest.errors or not digest.passed:
            return "The current pytest suite requires at least one pass and zero failures or errors."
        return None
