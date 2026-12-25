"""Phase-local progress notices and repeated failure detection."""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field


@dataclass
class CompletionLoop:
    """Bound repeated replies and allow one host verification per revision."""

    revision: str | None = None
    evidence: tuple[str, str, int, int, int] | None = None
    seen: set[tuple[str, str]] = field(default_factory=set)
    stalled: int = 0
    guard: str | None = None
    guard_count: int = 0
    host_attempted: bool = False

    def sync(self, revision: str, evidence: tuple[str, str, int, int, int] | None) -> None:
        if (revision, evidence) != (self.revision, self.evidence):
            if revision != self.revision:
                self.host_attempted = False
            self.revision, self.evidence = revision, evidence
            self.seen.clear()
            self.stalled = self.guard_count = 0
            self.guard = None

    def observe(self, kind: str, signature: str = "", *, missing_verification: bool = False) -> str:
        key = (kind, signature)
        repeated = key in self.seen
        self.seen.add(key)
        self.stalled = self.stalled + 1 if kind in ("guard", "empty") or repeated else 0
        if kind == "guard":
            self.guard_count = self.guard_count + 1 if self.guard == signature else 1
            self.guard = signature
        else:
            self.guard_count = 0
            self.guard = None
        if self.stalled >= 5:
            return "loop_detected"
        if self.guard_count >= 3 and missing_verification and not self.host_attempted:
            return "verify"
        return "continue"


@dataclass
class Progress:
    max_turns: int
    exploration_limit: int = 5
    research_limit: int = 8
    turns_used: int = 0
    repl_turns_since_patch: int = 0
    research_turns_since_patch: int = 0
    post_patch_repl_turns: int = 0
    patches_applied: int = 0
    tests_run_since_patch: int = 0
    passing_test_since_patch: bool = False
    suggested_test_target: str | None = None
    consecutive_identical_failures: int = 0
    consecutive_single_reads: int = 0
    _last_failure_sig: tuple[int, frozenset[str]] | None = None
    _failures: deque[tuple[int, int, frozenset[str]]] = field(default_factory=lambda: deque(maxlen=3))

    def turn(self, *, repl: bool = False) -> None:
        self.turns_used += 1
        self.repl_turns_since_patch += int(repl)
        if self.patches_applied == 0:
            self.research_turns_since_patch += 1
        elif repl:
            self.post_patch_repl_turns += 1
        if repl:
            self.consecutive_single_reads = 0

    def record_read_files(
        self,
        paths_count: int,
        *,
        has_search: bool = False,
        has_line_range: bool = False,
        parallel_batch: bool = False,
    ) -> None:
        if parallel_batch:
            self.consecutive_single_reads = 0
        elif paths_count == 1 and not has_search and not has_line_range:
            self.consecutive_single_reads += 1
        else:
            self.consecutive_single_reads = 0

    def patch_applied(self, *, suggested_test: str | None = None) -> None:
        self.patches_applied += 1
        self.repl_turns_since_patch = 0
        self.research_turns_since_patch = 0
        self.post_patch_repl_turns = 0
        self.tests_run_since_patch = 0
        self.passing_test_since_patch = False
        self.suggested_test_target = suggested_test
        self.consecutive_single_reads = 0

    def test_completed(
        self,
        failed: int,
        error_hashes: frozenset[str],
        *,
        passed: int | None = None,
        synthetic_error: bool = False,
    ) -> None:
        self.consecutive_single_reads = 0
        if synthetic_error:
            return
        self.tests_run_since_patch += 1
        if not failed and not error_hashes and (passed is None or passed > 0):
            self._failures.clear()
            self.consecutive_identical_failures = 0
            self._last_failure_sig = None
            self.passing_test_since_patch = True
            self.post_patch_repl_turns = 0
        else:
            self.passing_test_since_patch = False
            sig = (failed, error_hashes)
            if sig == self._last_failure_sig:
                self.consecutive_identical_failures += 1
            else:
                self.consecutive_identical_failures = 1
                self._last_failure_sig = sig
            if self._failures and self._failures[-1][0] == self.patches_applied:
                self._failures[-1] = (self.patches_applied, failed, error_hashes)
            else:
                self._failures.append((self.patches_applied, failed, error_hashes))

    def notices(self) -> list[str]:
        notices: list[str] = []
        if self.consecutive_single_reads >= 3:
            notices.append(
                f"{self.consecutive_single_reads} consecutive single-file read_files calls. "
                "Batch 3-6 related files in one read_files(paths=[...]) call (up to 32,000 chars) "
                "to reduce round trips."
            )
        if self.repl_turns_since_patch >= self.exploration_limit:
            notices.append(f"{self.repl_turns_since_patch} exploration turns without a patch. "
                           "Synthesize findings and submit your next patch batch or report the blocker.")
        elif self.patches_applied == 0 and self.research_turns_since_patch >= self.research_limit:
            notices.append(
                f"{self.research_turns_since_patch} research turns without a patch. "
                "Synthesize findings, use read_files(symbol_queries=[...]) or read_files(grep_pattern=...) "
                "for any remaining lookup, and submit a minimal patch when ready."
            )
        if self.patches_applied > 0 and not self.passing_test_since_patch and self.post_patch_repl_turns >= 3:
            target_hint = (
                f"print(lf.test.run(targets=[{self.suggested_test_target!r}]))"
                if self.suggested_test_target
                else "print(lf.test.run(targets=['path/to/relevant_test.py']))"
            )
            notices.append(
                f"{self.post_patch_repl_turns} post-edit py_repl turns without a passing test run. "
                f"Run existing targeted tests via {target_hint} instead of manual reproduction scripts."
            )
        if self.turns_used >= math.ceil(0.6 * self.max_turns) and self.patches_applied == 0:
            notices.append(">60% turn budget spent with no code changes. Stop broad exploration "
                           "and apply a minimal working patch now.")
        if (self.turns_used >= math.ceil(0.75 * self.max_turns)
                and self.patches_applied > 0 and self.tests_run_since_patch == 0):
            notices.append(">75% turn budget spent with unverified edits. Run lf.test.run() immediately.")
        if len(self._failures) == 3:
            first, second, last = self._failures
            if (first[2] and first[2] == second[2] == last[2]) or first[1] <= second[1] <= last[1]:
                notices.append("Failures have persisted across three patch cycles. Stop micro-patching "
                               "and inspect the call graph via lf.ast before the next patch.")
        return ["[HARNESS HOOK] " + notice for notice in notices]

    def append_to(self, tool_result: str) -> str:
        return "\n".join([tool_result, *self.notices()])
