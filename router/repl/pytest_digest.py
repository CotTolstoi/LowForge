"""Parse JUnit results and preserve full pytest logs in SQLite."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree


MISSING_FIXTURE = "MissingFixture"  # usually its pytest plugin is not installed


@dataclass
class FailureGroup:
    exception_type: str
    location: str
    traceback: str
    sample_nodeid: str
    count: int = 1

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.exception_type}\0{self.location}".encode()).hexdigest()


@dataclass
class TestDigest:
    __test__ = False

    workspace_rev: str
    scope: str
    passed: int
    failed: int
    errors: int
    skipped: int
    duration_sec: float
    failure_groups: list[FailureGroup] = field(default_factory=list)
    full_log_blob_id: str = ""
    passed_nodeids: list[str] = field(default_factory=list)
    filtered_log: str = ""
    targets: list[str] | None = None  # selector of this run; None when the runtime image predates it
    k_expr: str = ""
    unfinished: list[str] = field(default_factory=list)  # test files that a time limit kept from running, or from running to the end

    def __repr__(self) -> str:
        groups = self.failure_groups
        if len(groups) > 5:
            fg_repr = "[" + ", ".join(repr(g) for g in groups[:5]) + f", ... (+{len(groups) - 5} more)]"
        else:
            fg_repr = repr(groups)
        if len(fg_repr) > 2000:
            fg_repr = fg_repr[:1980] + "...]"
        prefix = (
            f"TestDigest(workspace_rev={self.workspace_rev!r}, scope={self.scope!r}, "
            f"passed={self.passed}, failed={self.failed}, errors={self.errors}, "
            f"skipped={self.skipped}, duration_sec={self.duration_sec!r}, "
            f"failure_groups={fg_repr}, full_log_blob_id={self.full_log_blob_id!r}, "
            f"passed_nodeids_count={len(self.passed_nodeids)}, filtered_log="
        )
        budget = max(0, 3900 - len(prefix) - 1)
        fl = self.filtered_log
        fl_repr = repr(fl)
        if len(fl_repr) > budget:
            keep = max(0, budget - 24)
            fl_repr = repr((fl[:keep] + "... [truncated]") if keep else "[truncated]")
            while len(fl_repr) > budget and keep > 0:
                keep = max(0, keep - max(16, (len(fl_repr) - budget) // 2 + 8))
                fl_repr = repr((fl[:keep] + "... [truncated]") if keep else "[truncated]")
        return prefix + fl_repr + ")"


NO_SUCH_TEST_FILE = "No such test file"


def only_missing_files(digest: TestDigest) -> bool:
    """True when every target was a wrong path: an error for the model to see, but nothing that could ever pass."""
    return not (digest.passed or digest.failed) and digest.errors == 1 and digest.filtered_log.startswith(f"[{NO_SUCH_TEST_FILE}")


def only_missing_fixtures(digest: TestDigest) -> bool:
    """No test failed; some could not start because a fixture does not exist here. This says nothing about the code."""
    return digest.errors > 0 and not digest.failed and digest.errors == sum(
        group.count for group in digest.failure_groups if group.exception_type == MISSING_FIXTURE)


def parse_junit(path: Path, workspace_rev: str, scope: str, duration_sec: float,
                full_log_blob_id: str, workspace: Path = Path("/workspace")) -> TestDigest:
    root = ElementTree.parse(path).getroot()
    digest = TestDigest(workspace_rev, scope, 0, 0, 0, 0, duration_sec,
                        full_log_blob_id=full_log_blob_id)
    groups: dict[tuple[str, str], FailureGroup] = {}
    for case in root.iter("testcase"):
        if case.find("skipped") is not None:
            digest.skipped += 1
            continue
        failure = case.find("failure")
        error = case.find("error")
        nodeid = "::".join(filter(None, (case.get("classname"), case.get("name"))))
        if failure is None and error is None:
            digest.passed += 1
            if nodeid:
                digest.passed_nodeids.append(nodeid)
            continue
        node = error if error is not None else failure
        assert node is not None
        if error is not None:
            digest.errors += 1
        else:
            digest.failed += 1
        traceback = (node.text or node.get("message") or "").strip()
        lines = traceback.splitlines()
        location = case.get("file") or nodeid
        for line in reversed(lines):
            match = re.search(r'([^\s"]+\.py)(?::(\d+)|", line (\d+))', line)
            if match:
                candidate = Path(match[1])
                if not candidate.is_absolute() or candidate.is_relative_to(workspace):
                    if candidate.is_absolute():
                        candidate = candidate.relative_to(workspace)
                    location = f"{candidate}:{match[2] or match[3]}"
                    break
        exception = node.get("type", "")
        if not exception:
            for line in reversed(lines):
                match = re.search(r"(?:^|\s)([\w.]+(?:Error|Exception|Failure|Exit))(?=[:\s]|$)", line)
                if match:
                    exception = match[1]
                    break
        exception = exception or node.tag
        if error is not None and (missing := re.search(r"^E\s+(fixture '[^']+' not found)", traceback, re.M)):
            # The list of all available fixtures that follows is long and would push out the reason.
            exception, lines = MISSING_FIXTURE, [missing[1]]
        key = (exception, location)
        if key in groups:
            groups[key].count += 1
        else:
            groups[key] = FailureGroup(exception, location, "\n".join(lines[-9:])[-1300:], nodeid)
    digest.failure_groups = list(groups.values())
    return digest


def filter_pytest_log(
    raw_log: str,
    *,
    obs_archive_dir: Path | None = None,
    turn_id: str = "",
    max_chars: int = 3500,
) -> str:
    """Linear O(N) pytest log filter collapsing passes to 1 summary line and retaining failures."""
    lines = raw_log.splitlines()
    if not lines:
        return ""

    kept: list[str] = []
    summary_line = ""
    unittest_ran_line = ""
    unittest_result_line = ""
    passed_count = 0
    in_failures = False
    in_short_summary = False
    in_unittest_block = False
    unittest_body_started = False
    unittest_block_lines = 0

    for line in lines:
        stripped = line.strip()
        if stripped and len(stripped) >= 10 and stripped[0] == "=" and len(set(stripped)) == 1:
            in_failures = False
            in_short_summary = False
            in_unittest_block = False
            unittest_body_started = False
            continue

        if in_unittest_block:
            if stripped and len(stripped) >= 10 and stripped[0] == "-" and len(set(stripped)) == 1:
                if not unittest_body_started:
                    unittest_body_started = True
                    kept.append(line)
                else:
                    in_unittest_block = False
                    unittest_body_started = False
                continue
            if line.startswith("Ran ") and re.match(r"^Ran\s+\d+\s+tests?\b", stripped):
                in_unittest_block = False
                unittest_body_started = False
                unittest_ran_line = stripped
                continue
            if unittest_block_lines < 30:
                kept.append(line)
                unittest_block_lines += 1
            continue

        if line.startswith(("FAIL: ", "ERROR: ")):
            in_failures = False
            in_short_summary = False
            in_unittest_block = True
            unittest_body_started = False
            unittest_block_lines = 0
            kept.append(line)
            continue

        if line.startswith("==="):
            if "FAILURES" in line or "ERRORS" in line:
                in_failures = True
                in_short_summary = False
                kept.append(line)
                continue
            if "short test summary info" in line:
                in_failures = False
                in_short_summary = True
                kept.append(line)
                continue
            in_failures = False
            in_short_summary = False
            if "passed" in line or "failed" in line or "error" in line:
                summary_line = line
            continue

        if in_failures:
            if line.startswith((">       available fixtures: ", ">       use 'pytest --fixtures")):
                continue  # for each missing fixture the same long list
            if (
                line.startswith(("___ ", "E   ", ">   ", "FAILED ", "ERROR "))
                or "AssertionError" in line
                or "Error:" in line
                or "Exception:" in line
                or ".py:" in line
            ):
                kept.append(line)
            continue

        if in_short_summary:
            if line.startswith(("FAILED ", "ERROR ")):
                kept.append(line)
            continue

        if "PASSED" in line:
            passed_count += 1
        elif stripped.endswith(" ... ok") or stripped == "ok":
            passed_count += 1
        elif stripped and all(ch in ".sFxX" for ch in stripped):
            passed_count += stripped.count(".")
        elif stripped == "OK" or stripped.startswith(("OK (", "FAILED (")):
            unittest_result_line = stripped
        elif line.startswith(("FAILED ", "ERROR ")):
            kept.append(line)
        elif line.startswith("Ran ") and re.match(r"^Ran\s+\d+\s+tests?\b", stripped):
            unittest_ran_line = stripped
        elif stripped and (" passed" in stripped or " failed" in stripped or " error" in stripped):
            if stripped[0].isdigit() or stripped.startswith("=="):
                summary_line = line

    if not summary_line and (unittest_ran_line or unittest_result_line):
        summary_line = " — ".join(filter(None, (unittest_ran_line, unittest_result_line)))
    header = summary_line or (f"[pytest summary] {passed_count} passed test markers collapsed" if passed_count else "[pytest summary]")
    parts = [header]
    if kept:
        parts.extend(kept)
    elif not summary_line and not passed_count:  # the run ended before any test, e.g. with an error in conftest.py
        said = [line.rstrip() for line in lines if line.strip()]
        parts.extend(said if len(said) <= 24 else [*said[:14], "...", *said[-10:]])
    output = "\n".join(parts)

    archive_note = ""
    if obs_archive_dir is not None:
        from .compaction import archive_observation

        safe_tid = re.sub(r"[^A-Za-z0-9._-]+", "_", turn_id or "latest").strip("._-") or "latest"
        filename = f"pytest_{safe_tid}"[:120] + ".log"
        vpath = archive_observation(obs_archive_dir, filename, raw_log)
        archive_note = f"\n[Full pytest log archived: {vpath}]"

    budget = max(128, int(max_chars) - len(archive_note))
    if len(output) > budget:
        # The names of the failed tests are at the end of the log, and they matter most.
        names = "".join(dict.fromkeys("\n" + line.partition(" - ")[0][:200] for line in kept if line.startswith(("FAILED ", "ERROR "))))
        names = names[:budget // 3].rpartition("\n")[0] if len(names) > budget // 3 else names
        output = output[: max(0, budget - 20 - len(names))].rstrip() + "\n... [truncated]" + names
    return output + archive_note
