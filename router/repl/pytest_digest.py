"""Parse JUnit results and preserve full pytest logs in SQLite."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree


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
        key = (exception, location)
        if key in groups:
            groups[key].count += 1
        else:
            groups[key] = FailureGroup(exception, location, "\n".join(lines[-9:])[-1300:], nodeid)
    digest.failure_groups = list(groups.values())
    return digest
