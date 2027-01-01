"""Require passing evidence tied to the exact phase, revision, and locked spec contract."""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pytest_digest import TestDigest, only_missing_fixtures
from .repo_index import unmatched_prompt_symbols

VERIFY_WITH_REPL = "Call py_repl with print(lf.test.run()) to record verification."
CONTRACT_SMOKE_HOOK = (
    "[HARNESS HOOK] Pre-existing tests passed ({total_tests_run}); {test_addition_summary}, "
    "and only {changed_files_count} production file(s) changed ({changed_file_list}). Before "
    "finishing, audit EVERY requirement, phase, signature, return type, and error case in the "
    "user prompt against your diff, and run ONE concise py_repl behavioral check (<= 40-50 lines) "
    "using Python assert statements over project calls (plain print does not count) to verify public "
    "symbols, signatures, return shapes, error cases, and every new/changed requirement not covered "
    "by existing tests. py_repl keeps its state until the next edit, so if one assertion needs adjustment, "
    "re-run only that targeted check instead of re-emitting the whole script. Patch any missing "
    "requirements and re-run lf.test.run(); otherwise finish."
)

_REQ_ID_PATTERN = re.compile(r"R(?:[1-9]|1[0-2])")
_TEST_FN_REQ_PATTERN = re.compile(r"^test_(r\d+)(?:_|$)", re.IGNORECASE)
_MARKER_REQ_PATTERN = re.compile(r"\b(R\d+)\b")
_NON_PROJECT_CALLS = {
    "print", "len", "repr", "str", "int", "float", "bool", "list", "tuple", "dict", "set",
    "sorted", "enumerate", "range", "zip", "sum", "min", "max", "any", "all", "isinstance",
    "issubclass", "hasattr", "getattr", "setattr", "type", "open", "pytest", "raises",
}


@dataclass(frozen=True)
class Requirement:
    id: str
    clause: str
    symbol: str
    edge_case: str
    expected_outcome: str


def spec_smoke_repair(requirements: list[Requirement] | None = None) -> str:
    guidance = (
        ' Next call submit_actions with a write action whose path is ".lowforge/spec_smoke_test.py" '
        'and whose content is a complete pytest file. Set verify=true and finish=false. '
        'Import the actual workspace API and assert concrete expected results and edge cases. '
        'Name each linked test test_r<k>_* or mark it with # R<k>. '
        'After the write succeeds, call py_repl with print(lf.test.run()) to record passing evidence before finishing.'
    )
    if requirements:
        guidance += ' Cover these locked requirements: ' + '; '.join(
            f'{req.id}: {req.symbol} {req.clause} / {req.edge_case} -> {req.expected_outcome}'[:300]
            for req in requirements
        )
    return guidance


class RequirementsMatrix:
    """Turn 1-2 locked contract of behavioral requirements (immutable once locked)."""

    def __init__(self) -> None:
        self.requirements: list[Requirement] = []
        self.locked_turn: int | None = None
        self.raw_entries: list[dict[str, str]] = []

    @property
    def is_locked(self) -> bool:
        return self.locked_turn is not None

    def lock(self, entries: list[dict[str, Any]], turn: int) -> str | None:
        if not isinstance(entries, list) or not (1 <= len(entries) <= 12):
            raise ValueError("requirements_matrix must contain 1 to 12 entries")
        parsed: list[Requirement] = []
        normalized_raw: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for item in entries:
            if not isinstance(item, dict):
                raise ValueError("Each requirements_matrix entry must be an object")
            fields = ("id", "clause", "symbol", "edge_case", "expected_outcome")
            if any(not isinstance(item.get(name, ""), str) for name in fields):
                raise ValueError("requirements_matrix entry fields must be strings")
            req_id = str(item.get("id") or "").strip().upper()
            if not _REQ_ID_PATTERN.fullmatch(req_id):
                raise ValueError(f"Invalid requirement id {req_id!r}; expected R1..R12")
            if req_id in seen_ids:
                raise ValueError(f"Duplicate requirement id {req_id}")
            seen_ids.add(req_id)
            req = Requirement(
                id=req_id,
                clause=str(item.get("clause") or "").strip(),
                symbol=str(item.get("symbol") or "").strip(),
                edge_case=str(item.get("edge_case") or "").strip(),
                expected_outcome=str(item.get("expected_outcome") or "").strip(),
            )
            if not req.clause or not req.expected_outcome:
                raise ValueError(f"Requirement {req_id} requires non-empty clause and expected_outcome")
            parsed.append(req)
            normalized_raw.append({
                "id": req.id,
                "clause": req.clause,
                "symbol": req.symbol,
                "edge_case": req.edge_case,
                "expected_outcome": req.expected_outcome,
            })

        if self.is_locked:
            if normalized_raw == self.raw_entries:
                return None
            return "requirements_matrix is immutable once locked; ignoring modified matrix."

        self.requirements = parsed
        self.raw_entries = normalized_raw
        self.locked_turn = turn
        return None


def _workspace_module_roots(workspace_root: Path) -> set[str]:
    roots: set[str] = set()
    if not workspace_root.is_dir():
        return roots
    scan_bases = [workspace_root]
    if (workspace_root / "src").is_dir():
        scan_bases.append(workspace_root / "src")
    for base in scan_bases:
        for child in base.iterdir():
            name = child.name
            if name.startswith(".") or name in {"tests", "test", "__pycache__", "venv", ".venv"}:
                continue
            if child.is_file() and child.suffix == ".py" and child.stem != "__init__":
                roots.add(child.stem)
            elif child.is_dir() and (child / "__init__.py").is_file():
                roots.add(name)
    return roots


def _is_nontrivial_assert(node: ast.Assert) -> bool:
    test = node.test
    if isinstance(test, ast.Constant):
        return False
    if isinstance(test, ast.UnaryOp) and isinstance(test.operand, ast.Constant):
        return False
    if isinstance(test, ast.Compare):
        parts = [test.left, *test.comparators]
        if all(isinstance(p, ast.Constant) for p in parts):
            return False
    return any(isinstance(child, (ast.Name, ast.Call, ast.Attribute, ast.Subscript)) for child in ast.walk(test))


def _call_root_and_tail(node: ast.Call) -> tuple[str, str]:
    parts = []
    cur = node.func
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    parts.reverse()
    if not parts:
        return "", ""
    return parts[0], parts[-1]


def validate_spec_smoke_file(
    path: Path,
    workspace_root: Path,
    requirements: list[Requirement] | None = None,
) -> dict[str, Any]:
    """Verify .lowforge/spec_smoke_test.py is non-trivial, imports workspace code, and links R1..Rk."""
    if not path.is_file():
        return {"ok": False, "errors": ["Missing .lowforge/spec_smoke_test.py"], "linked": {}}
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, UnicodeError, SyntaxError) as err:
        return {"ok": False, "errors": [f"Cannot parse spec_smoke_test.py: {err}"], "linked": {}}

    lines = source.splitlines()
    workspace_mods = _workspace_module_roots(workspace_root)
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    errors: list[str] = []
    if workspace_mods and not (imported_roots & workspace_mods):
        errors.append(
            "spec_smoke_test.py must import at least one workspace module "
            f"({', '.join(sorted(workspace_mods)[:8])})."
        )

    all_asserts = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    nontrivial_asserts = [node for node in all_asserts if _is_nontrivial_assert(node)]
    if not nontrivial_asserts:
        errors.append("spec_smoke_test.py must contain at least one non-trivial assert statement.")

    has_project_call = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            root, tail = _call_root_and_tail(node)
            if root and root not in _NON_PROJECT_CALLS and tail not in _NON_PROJECT_CALLS:
                has_project_call = True
                break
    if not has_project_call:
        errors.append("spec_smoke_test.py must call workspace functions/methods, not only trivial expressions.")

    linked: dict[str, list[str]] = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test_"):
            continue
        fn_asserts = [n for n in ast.walk(node) if isinstance(n, ast.Assert) and _is_nontrivial_assert(n)]
        if not fn_asserts:
            continue
        matched_ids: set[str] = set()
        name_match = _TEST_FN_REQ_PATTERN.match(node.name)
        if name_match:
            matched_ids.add(name_match.group(1).upper())
        doc = ast.get_docstring(node) or ""
        for m in _MARKER_REQ_PATTERN.finditer(doc):
            matched_ids.add(m.group(1).upper())
        start_idx = max(0, node.lineno - 4)
        end_idx = min(len(lines), getattr(node, "end_lineno", node.lineno))
        for raw_line in lines[start_idx:end_idx]:
            if "#" in raw_line:
                comment_part = raw_line[raw_line.index("#"):]
                for m in _MARKER_REQ_PATTERN.finditer(comment_part):
                    matched_ids.add(m.group(1).upper())
        for req_id in matched_ids:
            linked.setdefault(req_id, []).append(node.name)

    if requirements:
        missing = [req.id for req in requirements if req.id not in linked]
        if missing:
            errors.append(
                "spec_smoke_test.py is missing linked assertions for requirements: "
                + ", ".join(missing)
                + " (name tests test_r<k>_* or add # R<k> / docstring marker)."
            )

    return {"ok": not errors, "errors": errors, "linked": linked}


@dataclass
class LowCoverageGuard:
    """One-shot low-coverage finish hook, independently keyed by workspace revision."""

    fired_revisions: set[str] = field(default_factory=set)
    pending_revisions: set[str] = field(default_factory=set)
    intervention_count: int = 0
    max_interventions: int = 2
    intervention_cap_reached: bool = False
    unmatched_prompt_symbols: list[str] = field(default_factory=list, init=False)
    reminded_revisions: set[str] = field(default_factory=set, init=False)
    released_revisions: set[str] = field(default_factory=set, init=False)  # finished without the check that was asked for

    def release(self, workspace_rev: str) -> None:
        self.pending_revisions.discard(workspace_rev)
        self.released_revisions.add(workspace_rev)

    def finish_message(
        self,
        *,
        workspace_rev: str,
        changed_files: int,
        changed_lines: int,
        total_tests_run: int,
        added_test_functions: int,
        tests_passed: bool,
        behavioral_smoke_passed: bool,
        changed_file_list: list[str] | None = None,
        repo_prod_files: int = 0,
        task_prompt_chars: int = 0,
        workspace_root: Path | None = None,
        task_prompt: str = "",
        requirements_count: int = 0,
        spec_smoke_ok: bool = True,
        editable_test_files: bool = True,
    ) -> str | None:
        self.unmatched_prompt_symbols = []
        self.released_revisions.discard(workspace_rev)
        changed_prod_files = int(changed_files)
        changed_prod_lines = int(changed_lines)
        has_production_edits = changed_prod_files >= 1 and changed_prod_lines >= 1
        nontrivial_scope = int(repo_prod_files) >= 4 or changed_prod_lines >= 20 or int(task_prompt_chars) >= 600
        thin_test_evidence = total_tests_run <= 2 or (bool(editable_test_files) and added_test_functions == 0)
        needs_spec_smoke = requirements_count >= 2 and not spec_smoke_ok
        if not has_production_edits or not tests_passed:
            return None
        unmatched = (
            unmatched_prompt_symbols(workspace_root, task_prompt)
            if workspace_root is not None and task_prompt
            else []
        )
        has_unmatched_symbols = bool(unmatched)
        if not needs_spec_smoke and not has_unmatched_symbols and (not nontrivial_scope or not thin_test_evidence):
            return None
        if not needs_spec_smoke and (behavioral_smoke_passed or added_test_functions > 0):
            self.pending_revisions.discard(workspace_rev)
            return None
        if workspace_rev in self.reminded_revisions:  # asked twice about exactly this code: a third time changes nothing
            self.release(workspace_rev)
            return None
        if workspace_rev in self.fired_revisions:
            self.reminded_revisions.add(workspace_rev)
            self.pending_revisions.add(workspace_rev)
            return (
                "Contract Smoke Gate remains pending for this workspace revision. Run one clean "
                "behavioral py_repl check on the latest code before finishing."
            )
        if self.intervention_count >= self.max_interventions:
            self.intervention_cap_reached = True
            return (
                "Contract Smoke Gate reached its two-intervention session cap without verification; "
                "the change is accepted, but reported as unverified."
            )
        self.fired_revisions.add(workspace_rev)
        self.pending_revisions.add(workspace_rev)
        self.intervention_count += 1
        paths = ", ".join(sorted(changed_file_list or [])) or "(path list unavailable)"
        test_addition_summary = (
            "0 new tests were added" if added_test_functions == 0 else
            f"{added_test_functions} new test function(s) were added"
        )
        message = CONTRACT_SMOKE_HOOK.format(
            total_tests_run=total_tests_run,
            test_addition_summary=test_addition_summary,
            changed_files_count=changed_prod_files,
            changed_file_list=paths,
        )
        if needs_spec_smoke:
            message += spec_smoke_repair()
        self.unmatched_prompt_symbols = unmatched
        if self.unmatched_prompt_symbols:
            symbols = ", ".join(self.unmatched_prompt_symbols)
            message += (
                " Potentially missing symbols referenced in the prompt (not found in workspace AST "
                f"— verify if required): {symbols}. Assert exact symbol names, signatures, and return "
                "types or dict keys directly against the task prompt (not only your own helper names)."
            )
        return message


def _normalize_test_target(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/").lstrip("./")
    if "::" in text:
        text = text.split("::", 1)[0]
    return text.rstrip("/")


def _is_test_file(name: str) -> bool:
    base = name.rsplit("/", 1)[-1]
    return base == "tests.py" or (base.endswith(".py") and base.startswith("test_")) or base.endswith("_test.py")


def _test_file_from_nodeid(nodeid: str) -> str:
    """Return tests/pkg/test_x.py for the dotted JUnit id tests.pkg.test_x.TestCase::test_name."""
    parts = nodeid.split("::", 1)[0].split(".")
    for index, part in enumerate(parts, 1):
        if part != "tests" and _is_test_file(part + ".py"):  # "tests" is usually the package
            return "/".join(parts[:index]) + ".py"
    return ""


def left_out(k_expr: str) -> list[str]:
    """Names, or parts of names, of single tests that a pytest -k expression such as "not (test_a or part_of_b)" excludes.

    A word without an underscore, as in "not slow", is more likely a marker or a whole group of tests.
    """
    excluded = re.findall(r"\bnot\s+(\([^()]*\)|\w+)", k_expr or "")
    return list(dict.fromkeys(name for part in excluded for name in re.findall(r"\btest\w+|\b\w+_\w+", part)))


def _is_not_k_filter(k_expr: str) -> bool:
    text = str(k_expr or "").strip()
    if not text:
        return False
    return bool(re.search(r"(?:^|\s|\()not\s+", text, re.IGNORECASE))


def _is_narrowing_k(k_expr: str) -> bool:
    return bool(str(k_expr or "").strip())


def _is_empty_zero_test_overwrite(current: TestDigest | None, candidate: TestDigest) -> bool:
    return (
        current is not None
        and current.workspace_rev == candidate.workspace_rev
        and current.passed > 0
        and current.failed == 0
        and current.errors == 0
        and candidate.passed == 0
        and candidate.failed == 0
        and candidate.errors == 0
    )


@dataclass
class VerificationState:
    collected: int | None = None
    digest: TestDigest | None = None
    selected_digest: TestDigest | None = None
    allow_scoped: bool = False
    full_suite_unviable: bool = False
    collection_deferred: bool = False
    detected_runner: str = "pytest"
    fast_revision: str | None = None
    smoke_revision: str | None = None
    smoke_failed_rev: str | None = None
    matrix: RequirementsMatrix | None = None
    failed_selected_rev: str | None = None
    failed_selected_targets: set[str] = field(default_factory=set)
    failed_selected_nodeids: set[str] = field(default_factory=set)
    failed_selected_digest: TestDigest | None = None
    narrowed_passing_rev: str | None = None
    narrowed_targets: set[str] = field(default_factory=set)  # passed since the last failure, with tests excluded
    narrowed_passing_digest: TestDigest | None = None
    _unrelated_selected_rejected_rev: str | None = None
    passed_after_failure: bool = False
    failure_refusals: int = 0  # finishes refused on this revision because of the failed targets
    only_skipped_rev: str | None = None
    nothing_left_rev: str | None = None
    failed_only_missing_fixtures: bool = False
    left_out_tests: dict[str, None] = field(default_factory=dict)  # names that the model excluded from its test runs

    def clear_revision_failures(self) -> None:
        self.failed_only_missing_fixtures = False
        self.nothing_left_rev = None
        self.failed_selected_rev = None
        self.failed_selected_targets.clear()
        self.narrowed_targets.clear()
        self.failed_selected_nodeids.clear()
        self.failed_selected_digest = None
        self.narrowed_passing_rev = None
        self.narrowed_passing_digest = None
        self._unrelated_selected_rejected_rev = None
        self.passed_after_failure = False
        self.failure_refusals = 0

    def checks_failed(self, workspace_rev: str) -> bool:
        """Whether chosen tests, a full run or the import check failed on exactly this code."""
        full = self.digest
        return (workspace_rev in (self.failed_selected_rev, self.smoke_failed_rev)
                or full is not None and full.workspace_rev == workspace_rev and bool(full.failed or full.errors))

    def unresolved_failures(self, workspace_rev: str) -> list[str] | None:
        """The failed targets, once they no longer hold back the finish: it was refused twice, although later tests passed.

        Such targets often cannot pass here at all, e.g. a folder with a test file that needs a missing package.
        """
        if self.failed_selected_rev == workspace_rev and self.passed_after_failure and self.failure_refusals >= 2:
            return sorted(self.failed_selected_targets)
        return None

    def _drop_passed_targets(self, targets: list[str] | None) -> None:
        """Failed targets may pass again in several runs, not only in one that covers all of them."""
        ran = {_normalize_test_target(t) for t in (targets or []) if "::" not in str(t)} - {""}
        self.failed_selected_targets = {failed for failed in self.failed_selected_targets
                                        if not any(failed == name or failed.startswith(name + "/") for name in ran)}

    def _targets_cover_failures(self, targets: list[str] | None) -> bool:
        norm_new = {_normalize_test_target(t) for t in (targets or []) if _normalize_test_target(t)}
        if self.failed_selected_targets:
            # Running a directory runs every test file below it.
            return all(any(failed == new or failed.startswith(new + "/") for new in norm_new)
                       for failed in self.failed_selected_targets)
        return not norm_new

    def _nodeids_cover_failures(self, digest: TestDigest) -> bool:
        if not self.failed_selected_nodeids or not digest.passed_nodeids:
            return False
        passed_set = set(digest.passed_nodeids)
        return self.failed_selected_nodeids.issubset(passed_set)

    def record_digest(
        self,
        digest: TestDigest,
        *,
        targets: list[str] | None = None,
        k_expr: str = "",
        behavioral_smoke_rev: str | None = None,
        synthetic_error: bool = False,
    ) -> bool:
        """Record a TestDigest while protecting passing digests from 0-test wipes and failed selected digests from narrower/unrelated wipes."""
        rev = digest.workspace_rev
        self.left_out_tests.update(dict.fromkeys(left_out(k_expr)))
        if self.failed_selected_rev is not None and self.failed_selected_rev != rev:
            self.clear_revision_failures()

        if digest.passed > 0 and not digest.failed and not digest.errors:
            self.only_skipped_rev = None  # real tests passed after all

        if digest.scope == "all":
            if _is_empty_zero_test_overwrite(self.digest, digest):
                return False
            self.digest = digest
            if digest.passed > 0 and not digest.failed and not digest.errors:
                if self.failed_selected_rev == rev:
                    self.clear_revision_failures()
            return True

        if digest.scope == "selected":
            if (self.failed_selected_rev == rev and not (digest.passed or digest.failed or digest.errors or digest.skipped)
                    and _is_not_k_filter(k_expr) and self._targets_cover_failures(targets)):
                self.nothing_left_rev = rev  # Every test of these files was excluded as failing.
            if _is_empty_zero_test_overwrite(self.selected_digest, digest):
                return False
            if digest.failed or digest.errors:
                cannot_start = only_missing_fixtures(digest)
                if cannot_start and self.has_passing_digest(rev, behavioral_smoke_rev=behavioral_smoke_rev):
                    return False
                if not synthetic_error:
                    self.failed_only_missing_fixtures = cannot_start and (
                        self.failed_selected_rev != rev or self.failed_only_missing_fixtures)
                    self.failed_selected_rev = rev
                    self.failed_selected_digest = digest
                    self.nothing_left_rev = None
                    self.narrowed_targets.clear()
                    self.passed_after_failure = False
                    self.narrowed_passing_rev = None
                    self.narrowed_passing_digest = None
                    self._unrelated_selected_rejected_rev = None
                    for t in (targets or []):
                        nt = _normalize_test_target(t)
                        if nt:
                            self.failed_selected_targets.add(nt)
                    for fg in getattr(digest, "failure_groups", ()) or ():
                        loc = str(getattr(fg, "location", "") or "").split(":", 1)[0].strip()
                        nid = str(getattr(fg, "sample_nodeid", "") or "").strip()
                        # The deepest frame is often production code or a helper, which no test target can cover.
                        name = _normalize_test_target(loc)
                        if not _is_test_file(name):
                            name = "" if targets else _test_file_from_nodeid(nid)
                        if name:
                            self.failed_selected_targets.add(name)
                        if nid:
                            self.failed_selected_nodeids.add(nid)
                self.selected_digest = digest
                return True

            if digest.passed > 0 and not digest.failed and not digest.errors:
                if self.failed_selected_rev == rev and self.failed_only_missing_fixtures:
                    self.clear_revision_failures()
                if self.failed_selected_rev == rev:
                    self.passed_after_failure = True
                    if self.failed_selected_targets and not k_expr.strip():
                        self._drop_passed_targets(targets)
                        if not self.failed_selected_targets:
                            self.clear_revision_failures()
                            self.selected_digest = digest
                            return True
                    targets_ok = self._targets_cover_failures(targets)
                    nodeids_ok = self._nodeids_cover_failures(digest)
                    node_targets = any("::" in str(t) for t in (targets or []))
                    if not _is_narrowing_k(k_expr) and (nodeids_ok or (targets_ok and not node_targets)):
                        self.clear_revision_failures()
                        self.selected_digest = digest
                        return True
                    if _is_not_k_filter(k_expr) and not node_targets:
                        self.narrowed_targets.update(str(t) for t in targets or [])  # the files may pass one by one
                        targets_ok = targets_ok or self._targets_cover_failures(list(self.narrowed_targets))
                    if ((_is_not_k_filter(k_expr) or (node_targets and not _is_narrowing_k(k_expr)))
                            and (targets_ok or not self.failed_selected_targets)):
                        if behavioral_smoke_rev == rev:
                            self.clear_revision_failures()
                            self.selected_digest = digest
                            return True
                        self.narrowed_passing_rev = rev
                        self.narrowed_passing_digest = digest
                        self._unrelated_selected_rejected_rev = None
                        return False
                    self._unrelated_selected_rejected_rev = rev
                    return False
                self.selected_digest = digest
                return True

            self.selected_digest = digest
            return True

        return False

    def _scoped_allowed(self) -> bool:
        return bool(
            self.allow_scoped
            or self.full_suite_unviable
            or (self.collected is not None and self.collected >= 100)
        )

    def passing_digest(self, workspace_rev: str, *, behavioral_smoke_rev: str | None = None) -> TestDigest | None:
        digest = self.digest
        if (
            digest is not None
            and digest.workspace_rev == workspace_rev
            and digest.scope == "all"
            and digest.passed > 0
            and not digest.failed
            and not digest.errors
        ):
            return digest
        if self.failed_selected_rev == workspace_rev:
            if (
                self.narrowed_passing_rev == workspace_rev
                and self.narrowed_passing_digest is not None
                and behavioral_smoke_rev == workspace_rev
            ):
                promoted = self.narrowed_passing_digest
                self.clear_revision_failures()
                self.selected_digest = promoted
                return promoted
            return None
        if self._scoped_allowed() or self.collected == 0:
            for cand in (self.selected_digest, digest):
                if (
                    cand is not None
                    and cand.workspace_rev == workspace_rev
                    and cand.scope == "selected"
                    and cand.passed > 0
                    and not cand.failed
                    and not cand.errors
                ):
                    return cand
        return None

    def has_passing_digest(self, workspace_rev: str, *, behavioral_smoke_rev: str | None = None) -> bool:
        return self.passing_digest(workspace_rev, behavioral_smoke_rev=behavioral_smoke_rev) is not None

    def record_host_pass(self, workspace_rev: str, report: str) -> TestDigest:
        """Credit a passing host test run for the exact workspace revision."""
        text = str(report or "")
        passed = 0
        skipped = 0
        if match := re.search(r"\b(\d+)\s+passed\b", text):
            passed = int(match.group(1))
        elif match := re.search(r"\bRan\s+(\d+)\s+tests?\b", text):
            passed = int(match.group(1))
        elif match := re.search(r"(?m)^\s*(?:[#ℹi]\s+)?pass\s+(\d+)\b", text):
            passed = int(match.group(1))
        if match := re.search(r"\b(\d+)\s+skipped\b", text):
            skipped = int(match.group(1))
        elif match := re.search(r"(?m)^\s*(?:[#ℹi]\s+)?skipped\s+(\d+)\b", text):
            skipped = int(match.group(1))
        self.only_skipped_rev = workspace_rev if passed <= 0 < skipped else None
        if passed <= 0:
            passed = max(1, int(self.collected or 1))
        digest = TestDigest(
            workspace_rev=workspace_rev,
            scope="all",
            passed=passed,
            failed=0,
            errors=0,
            skipped=skipped,
            duration_sec=0.0,
        )
        self.digest = digest
        return digest

    def record_repl_runner_pass(self, workspace_rev: str, output: str, *, runner: str = "unittest") -> TestDigest | None:
        """Credit a passing unittest/runtests.py execution inside py_repl on the exact revision."""
        text = str(output or "")
        match = re.search(r"\bRan\s+(\d+)\s+tests?\b", text)
        if not match:
            return None
        ran = int(match.group(1))
        if ran <= 0:
            return None
        if re.search(r"(?m)^FAILED\b", text) or re.search(r"(?m)^ERROR:", text):
            return None
        if not re.search(r"(?m)^OK\b", text):
            return None
        skipped = 0
        if m_skip := re.search(r"\bskipped=(\d+)", text):
            skipped = int(m_skip.group(1))
        digest = TestDigest(
            workspace_rev=workspace_rev,
            scope="selected",
            passed=max(1, ran - skipped),
            failed=0,
            errors=0,
            skipped=skipped,
            duration_sec=0.0,
        )
        self.selected_digest = digest
        self.detected_runner = runner
        return digest

    def requirements_blocker(self, workspace_rev: str, workspace_root: Path | None = None) -> str | None:
        if self.matrix is None or not self.matrix.requirements:
            return None
        digest = self.passing_digest(workspace_rev)
        if digest is None:
            if self._scoped_allowed():
                return "Call py_repl with print(lf.test.run(targets=[...])) on the relevant test file(s) (or print(lf.test.run())) to record verification."
            return VERIFY_WITH_REPL

        if workspace_root is not None and len(self.matrix.requirements) >= 2:
            smoke_path = workspace_root / ".lowforge" / "spec_smoke_test.py"
            smoke_res = validate_spec_smoke_file(smoke_path, workspace_root, self.matrix.requirements)
            if not smoke_res["ok"]:
                return "Spec Smoke Gate: " + "; ".join(smoke_res["errors"]) + spec_smoke_repair(self.matrix.requirements)
            passed_tails = {nid.split("::")[-1] for nid in digest.passed_nodeids}
            unverified = []
            for req in self.matrix.requirements:
                fn_names = smoke_res["linked"].get(req.id, [])
                if not any(fn in passed_tails for fn in fn_names):
                    unverified.append(req.id)
            if unverified:
                return (
                    "Requirements not verified by a passing test on the latest revision: "
                    + ", ".join(unverified)
                    + "." + spec_smoke_repair(self.matrix.requirements)
                )
        return None

    def _failed_selected_blocker(self) -> str:
        targets = sorted(self.failed_selected_targets)
        together = f" Still to pass, in one run or several: targets={targets[:8]}." if 0 < len(targets) <= 8 else ""
        return self._failed_selected_advice() + together

    def _failed_selected_advice(self) -> str:
        if self.detected_runner in ("django_runtests", "unittest"):
            return (
                "Targeted unittest run has failures or errors; fix them and re-run lf.test.run(targets=[...]). "
                "If a failure is strictly from the sandbox (missing plugin, no network, read-only project folder) or a protected test asserting the old buggy behavior, "
                "target compatible test classes/methods directly via lf.test.run(targets=['path/to/test_file.py::ClassName::test_method']) "
                "(or a positive substring k='pattern') and verify the new behavior via py_repl assert."
            )
        return (
            "Targeted pytest run has failures or errors; fix them and re-run lf.test.run(targets=[...]). "
            "If a failure is strictly from the sandbox (missing plugin, no network, read-only project folder) or a protected test asserting the old buggy behavior, "
            "narrow with k='not <conflicting_test>' and verify the new behavior via py_repl assert."
        )

    def finish_blocker(
        self,
        workspace_rev: str,
        workspace_root: Path | None = None,
        *,
        behavioral_smoke_rev: str | None = None,
    ) -> str | None:
        if self.collected is None:
            return "Test collection has not completed successfully."
        if (self.nothing_left_rev == self.failed_selected_rev == workspace_rev
                and not self.has_passing_digest(workspace_rev, behavioral_smoke_rev=behavioral_smoke_rev)):
            if behavioral_smoke_rev == workspace_rev:
                return None  # No passing digest exists, so the change can only be published as unverified.
            return ("No test is left after excluding the failing ones. Run other relevant tests, or one concise py_repl "
                    "behavioral assert verifying the requirement, then finish; without a passing test the change will be "
                    "reported as unverified.")
        if self.collection_deferred:
            if self.has_passing_digest(workspace_rev, behavioral_smoke_rev=behavioral_smoke_rev):
                return self.requirements_blocker(workspace_rev, workspace_root)
            if self.failed_selected_rev == workspace_rev:
                if self.narrowed_passing_rev == workspace_rev:
                    return (
                        "Narrowed test run passed, but a prior targeted test failed on this revision; "
                        "run one concise py_repl behavioral assert verifying the requirement before finishing."
                    )
                if self._unrelated_selected_rejected_rev == workspace_rev and self.failed_selected_targets:
                    targets_str = ", ".join(sorted(self.failed_selected_targets)[:5])
                    return (
                        f"Unresolved test failure on this revision in: {targets_str}. "
                        + self._failed_selected_blocker()
                    )
                return self._failed_selected_blocker()
            selected = self.selected_digest
            if selected is not None and selected.workspace_rev == workspace_rev and (
                selected.failed or selected.errors
            ):
                return self._failed_selected_blocker()
            if self.detected_runner == "django_runtests":
                return (
                    "Django test runner detected (tests/runtests.py). Run targeted tests via "
                    "print(lf.test.run(targets=['tests/.../test_file.py'])) on the current revision "
                    "with passed > 0 and 0 failures before finishing."
                )
            return (
                "Large repository deferred full pytest collection; run targeted tests via "
                "print(lf.test.run(targets=[...])) on the current revision with passed > 0 and 0 failures."
            )
        if self.collected == 0:
            if self.has_passing_digest(workspace_rev, behavioral_smoke_rev=behavioral_smoke_rev):
                return self.requirements_blocker(workspace_rev, workspace_root)
            if self.failed_selected_rev == workspace_rev:
                if self.narrowed_passing_rev == workspace_rev:
                    return (
                        "Narrowed test run passed, but a prior targeted test failed on this revision; "
                        "run one concise py_repl behavioral assert verifying the requirement before finishing."
                    )
                if self._unrelated_selected_rejected_rev == workspace_rev and self.failed_selected_targets:
                    targets_str = ", ".join(sorted(self.failed_selected_targets)[:5])
                    return (
                        f"Unresolved test failure on this revision in: {targets_str}. "
                        + self._failed_selected_blocker()
                    )
                return self._failed_selected_blocker()
            if self.fast_revision == self.smoke_revision == workspace_rev:
                return self.requirements_blocker(workspace_rev, workspace_root)
            return "No tests collected at phase entry. Fast Gate and smoke imports must pass on this revision."
        if self.has_passing_digest(workspace_rev, behavioral_smoke_rev=behavioral_smoke_rev):
            return self.requirements_blocker(workspace_rev, workspace_root)
        digest = self.digest
        if digest is not None and digest.workspace_rev == workspace_rev and (
            digest.failed or digest.errors or not digest.passed
        ):
            if self._scoped_allowed():
                if self.failed_selected_rev == self.narrowed_passing_rev == workspace_rev:
                    return (
                        "Narrowed test run passed, but a prior targeted test failed on this revision; "
                        "run one concise py_repl behavioral assert verifying the requirement before finishing."
                    )
                if self.failed_selected_rev == workspace_rev:  # the full run is not what is open here
                    return self._failed_selected_blocker()
                return (
                    "Full pytest suite failed/unviable; run targeted tests via "
                    "print(lf.test.run(targets=[...])) on the current revision with passed > 0 and 0 failures."
                )
            narrowed = self.selected_digest
            if (narrowed is not None and narrowed.workspace_rev == workspace_rev and narrowed.passed
                    and not narrowed.failed and not narrowed.errors
                    and self.failed_selected_rev != workspace_rev and behavioral_smoke_rev == workspace_rev):
                return None  # No passing digest exists, so the change can only be published as unverified.
            return ("The current pytest suite requires at least one pass and zero failures or errors. If the remaining "
                    "failure is unrelated to your change, run lf.test.run(k='not <failing_test>') and one py_repl "
                    "behavioral assert, then finish; the change will be reported as unverified.")
        if self.failed_selected_rev == workspace_rev:
            if self.narrowed_passing_rev == workspace_rev:
                return (
                    "Narrowed test run passed, but a prior targeted test failed on this revision; "
                    "run one concise py_repl behavioral assert verifying the requirement before finishing."
                )
            if self._unrelated_selected_rejected_rev == workspace_rev and self.failed_selected_targets:
                targets_str = ", ".join(sorted(self.failed_selected_targets)[:5])
                return (
                    f"Unresolved test failure on this revision in: {targets_str}. "
                    + self._failed_selected_blocker()
                )
            return self._failed_selected_blocker()
        selected = self.selected_digest
        if selected is not None and selected.workspace_rev == workspace_rev and (
            selected.failed or selected.errors
        ):
            return self._failed_selected_blocker()
        if self._scoped_allowed():
            return (
                "Call py_repl with print(lf.test.run(targets=[...])) on the relevant test file(s) "
                "(or print(lf.test.run())) to record verification."
            )
        return VERIFY_WITH_REPL
