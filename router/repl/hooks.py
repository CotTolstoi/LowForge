"""Phase-local progress notices and repeated failure detection."""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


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


PATCH_GATE_TIME_FRACTION = 0.5
PATCH_GATE_READS = 2
PATCH_GATE_VERIFICATIONS = 3


@dataclass
class Progress:
    max_turns: int
    exploration_limit: int = 5
    research_limit: int = 8
    research_stall_limit: int | None = None
    hard_stall_limit: int | None = None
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
    seen_read_paths: set[str] = field(default_factory=set)
    compaction_seen: bool = False
    post_compaction_rereads: dict[str, int] = field(default_factory=dict)
    _pending_reread_notice: list[str] = field(default_factory=list)
    patch_gate_enabled: bool = True
    reviewing: bool = False  # a second pass over a finished change: no edit is needed
    patch_gate_at: float | None = None
    patch_gate_reasoning: int = 0
    pre_edit_reasoning: int = 0
    clock: Callable[[], float] = time.monotonic
    calls_left: Callable[[], int] | None = None
    run_window: tuple[float, float] | None = None  # (start on the clock above, allowed seconds)
    patch_gate_reason: str | None = None
    patch_gate_reads_left: int = PATCH_GATE_READS
    patch_gate_repl_left: int = 0
    _finish_was_rejected: bool = False
    patch_gate_events: list[dict[str, Any]] = field(default_factory=list)
    _patch_gate_lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)
    _last_failure_sig: tuple[int, frozenset[str]] | None = None
    _failures: deque[tuple[int, int, frozenset[str]]] = field(default_factory=lambda: deque(maxlen=3))

    def stall_escalation_threshold(self) -> int:
        if self.research_stall_limit is not None and int(self.research_stall_limit) > 0:
            return int(self.research_stall_limit)
        return max(34, math.ceil(0.6 * self.max_turns))

    def hard_stall_threshold(self) -> int:
        if self.hard_stall_limit is not None and int(self.hard_stall_limit) > 0:
            return int(self.hard_stall_limit)
        return max(42, math.ceil(0.75 * self.max_turns))

    def note_compaction(self) -> None:
        self.compaction_seen = True

    def is_pre_edit_stalled(self) -> bool:
        return (not self.reviewing and self.patches_applied == 0
                and self.research_turns_since_patch >= self.hard_stall_threshold())

    def patch_gate_open(self) -> bool:
        """Latch once research has used its share of the run without any patch; a patch releases it."""
        if not self.patch_gate_enabled or self.patches_applied:
            return False
        if self.patch_gate_reason is None:
            if self.patch_gate_at is not None and self.clock() >= self.patch_gate_at:
                self.patch_gate_reason = "time"
            elif self.research_turns_since_patch >= max(1, self.hard_stall_threshold() - 3):
                self.patch_gate_reason = "turns"
            else:
                return False
            self._record_gate_opened()
        return True

    def _record_gate_opened(self) -> None:
        self.patch_gate_events.append({
            "action": "opened", "reason": self.patch_gate_reason,
            "research_turns": self.research_turns_since_patch,
        })

    def note_reasoning(self, tokens: int) -> None:
        if not self.patches_applied:
            self.pre_edit_reasoning += max(0, int(tokens or 0))

    def _close_research_on_reasoning(self) -> None:
        """Runs with the notices, after the turn's own tools, so the model is told before anything is refused."""
        with self._patch_gate_lock:
            if (self.patch_gate_enabled and 0 < self.patch_gate_reasoning <= self.pre_edit_reasoning
                    and not self.patches_applied and self.patch_gate_reason is None):
                self.patch_gate_reason = "reasoning"
                self._record_gate_opened()

    def patch_gate_refusal(self, tool: str, args: dict[str, Any]) -> str | None:
        """Refuse further research while the gate is open, except a few reads of exact source text."""
        with self._patch_gate_lock:
            if tool not in ("py_repl", "read_files") or not self.patch_gate_open():
                return None
            if tool == "py_repl" and self.patch_gate_repl_left > 0:
                self.patch_gate_repl_left -= 1
                return None
            targeted = tool == "read_files" and bool(
                args.get("symbol_queries")
                or args.get("start_line") is not None
                or args.get("end_line") is not None
            )
            if targeted and self.patch_gate_reads_left > 0:
                self.patch_gate_reads_left -= 1
                return None
            self.patch_gate_events.append({"action": "refused", "tool": tool, "targeted": targeted})
            allowance = (
                f" {self.patch_gate_reads_left} targeted read_files call(s) (start_line/end_line or symbol_queries) "
                "remain for exact source text." if self.patch_gate_reads_left else ""
            )
            return (
                f"{tool} rejected: research is closed because no patch has been submitted yet. "
                "Submit your best minimal patch now via submit_actions; py_repl, tests and reads reopen as soon as "
                "an edit is applied, so you can verify and refine it." + allowance
                + " Set blocked only if an external failure prevents any edit."
            )

    def finish_rejected(self) -> None:
        """A no-edit finish needs evidence, so allow a few verification calls, once per phase."""
        with self._patch_gate_lock:
            if not self._finish_was_rejected and not self.patches_applied:
                self._finish_was_rejected = True
                self.patch_gate_repl_left = PATCH_GATE_VERIFICATIONS

    def patch_gate_blocks_repl(self) -> bool:
        """Report, without spending any allowance, whether the next py_repl call would be refused."""
        with self._patch_gate_lock:
            return self.patch_gate_repl_left <= 0 and self.patch_gate_open()

    def edit_failed(self) -> None:
        """Let the model re-read exact text after an edit that matched nothing."""
        with self._patch_gate_lock:
            if self.patch_gate_reason is not None and not self.patches_applied:
                self.patch_gate_reads_left = max(1, self.patch_gate_reads_left)

    def drain_patch_gate_events(self) -> list[dict[str, Any]]:
        with self._patch_gate_lock:
            events, self.patch_gate_events = self.patch_gate_events, []
        return events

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
        paths: list[str] | None = None,
    ) -> None:
        if parallel_batch:
            self.consecutive_single_reads = 0
        elif paths_count == 1 and not has_search and not has_line_range:
            self.consecutive_single_reads += 1
        else:
            self.consecutive_single_reads = 0
        if self.patches_applied == 0 and paths:
            for raw in paths:
                norm = str(raw or "").replace("\\", "/").lstrip("./")
                if not norm:
                    continue
                if self.compaction_seen and norm in self.seen_read_paths:
                    self.post_compaction_rereads[norm] = self.post_compaction_rereads.get(norm, 0) + 1
                    if norm not in self._pending_reread_notice:
                        self._pending_reread_notice.append(norm)
                self.seen_read_paths.add(norm)

    def patch_applied(self, *, suggested_test: str | None = None) -> None:
        self.patches_applied += 1
        self.repl_turns_since_patch = 0
        self.research_turns_since_patch = 0
        self.post_patch_repl_turns = 0
        self.tests_run_since_patch = 0
        self.passing_test_since_patch = False
        self.suggested_test_target = suggested_test
        self.consecutive_single_reads = 0
        self.seen_read_paths.clear()
        self.compaction_seen = False
        self.post_compaction_rereads.clear()
        self._pending_reread_notice.clear()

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
        waiting = not self.reviewing or self.patches_applied > 0
        if waiting and self.repl_turns_since_patch >= self.exploration_limit and not self.passing_test_since_patch:
            notices.append(f"{self.repl_turns_since_patch} exploration turns without a patch. "
                           "Synthesize findings and submit your next patch batch or report the blocker.")
        if waiting and self.patches_applied == 0:
            self._close_research_on_reasoning()
            stall_at = self.stall_escalation_threshold()
            hard_at = self.hard_stall_threshold()
            if self.research_turns_since_patch >= max(stall_at, hard_at - 2):
                notices.append(
                    f"{self.research_turns_since_patch} research turns without a patch (near pre-edit limit {hard_at}). "
                    "Stop broad exploration and on your next turn submit a minimal reversible patch via submit_actions "
                    "or report blocked with the exact reason."
                )
            elif self.research_turns_since_patch >= stall_at:
                notices.append(
                    f"{self.research_turns_since_patch} research turns without a patch. "
                    "Stop re-reading already inspected files; on your next turn submit a minimal reversible patch "
                    "via submit_actions or set blocked with the specific blocker."
                )
            elif self.patch_gate_open():
                notices.append(
                    f"{self.research_turns_since_patch} research turns and much of the run used without a patch. "
                    "Research is now closed: submit your best minimal patch via submit_actions on your next turn. "
                    "py_repl, tests and reads reopen once an edit is applied."
                )
            elif self.research_turns_since_patch >= self.research_limit:
                notices.append(
                    f"{self.research_turns_since_patch} research turns without a patch. "
                    "Synthesize findings, use read_files(symbol_queries=[...]) or read_files(grep_pattern=...) "
                    "for any remaining lookup, and submit a minimal patch when ready."
                )
            if self._pending_reread_notice:
                reread_list = ", ".join(self._pending_reread_notice[:5])
                seen_list = ", ".join(sorted(self.seen_read_paths)[:8])
                notices.append(
                    f"Re-reading already inspected file(s) after compaction ({reread_list}); "
                    f"already inspected this phase: {seen_list}. Synthesize findings and submit a patch or report blocked."
                )
                self._pending_reread_notice.clear()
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
        if waiting and self.turns_used >= math.ceil(0.6 * self.max_turns) and self.patches_applied == 0:
            notices.append(">60% turn budget spent with no code changes. Stop broad exploration "
                           "and apply a minimal working patch now.")
        if (self.turns_used >= math.ceil(0.75 * self.max_turns)
                and self.patches_applied > 0 and self.tests_run_since_patch == 0):
            notices.append(">75% turn budget spent with unverified edits. Run lf.test.run() immediately.")
        if (self.patches_applied > 0 or self.reviewing) and (left := self._nearly_over()):
            notices.append(f"Only {left} left in this run, and a change that is not finished is not delivered. "
                           "Finish now with submit_actions(finish=true); a change without full verification is delivered too.")
        if len(self._failures) == 3:
            first, second, last = self._failures
            if (first[2] and first[2] == second[2] == last[2]) or first[1] <= second[1] <= last[1]:
                notices.append("Failures have persisted across three patch cycles. Stop micro-patching "
                               "and inspect the call graph via lf.ast before the next patch.")
        return ["[HARNESS HOOK] " + notice for notice in notices]

    def _nearly_over(self) -> str:
        """What is about to run out: the last few model calls or the last 15% of the time."""
        calls = self.calls_left() if self.calls_left else None
        if calls is not None and 0 < calls <= min(5, self.max_turns // 5):
            return f"{calls} model call{'s' if calls > 1 else ''}"
        if self.run_window:
            started, allowed = self.run_window
            seconds = started + allowed - self.clock()
            if 0 < seconds <= 0.15 * allowed:
                return f"{int(seconds)} seconds"
        return ""

    def append_to(self, tool_result: str) -> str:
        return "\n".join([tool_result, *self.notices()])
