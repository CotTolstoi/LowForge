"""Find existing tests that a change broke: they fail now and pass on the original project. Costs no model tokens."""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any

TIME_LIMIT = 60  # seconds for one full run of the project's tests
MAX_FILES = 20


def enabled() -> bool:
    return os.environ.get("LOWFORGE_REGRESSION_CHECK", "1").strip().lower() not in ("0", "false", "off", "no")


def _run(container: Any, revision: str, files: list[str] | None, limit: int) -> dict[str, Any] | None:
    """Run tests in a sandbox without telling the model or the verification state."""
    code = f"""_lf_env = __import__("os").environ
_lf_old = _lf_env.get("PYTEST_ADDOPTS")
_lf_env["PYTEST_ADDOPTS"] = ((_lf_old or "") + " --continue-on-collection-errors").strip()
try:
    lf.test.run(targets={files!r}, maxfail=50, timeout={limit})
finally:
    _lf_env.pop("PYTEST_ADDOPTS") if _lf_old is None else _lf_env.update(PYTEST_ADDOPTS=_lf_old)
"""
    response = container.request("exec", code=code,
                                 workspace_rev=revision, timeout_sec=limit + 30)
    digests = response.get("test_digests") or []
    # An older sandbox image does not name the failing tests.
    return digests[-1] if digests and "failed_nodeids" in digests[-1] else None


def _file_of(nodeid: str, known: Any) -> str:
    """Project file of a JUnit id such as tests.pkg.test_x.TestCase::test_name."""
    parts = nodeid.split("::", 1)[0].split(".")
    names = ("/".join(parts[:size]) + ".py" for size in range(len(parts), 0, -1))
    return next((name for name in names if name in known), "")


def _overlays(workspace: Any, folder: Path) -> dict[str, Path] | None:
    """Original contents of the changed files, and empty files in place of the added ones."""
    result = {}
    for index, name in enumerate(workspace.changes()):
        if not (Path(workspace.work) / name).is_file():
            return None  # A deleted file cannot be put back into the read-only project folder.
        copy = folder / str(index)
        copy.write_bytes((Path(workspace.root) / name).read_bytes() if name in workspace.before else b"")
        copy.chmod(0o644)
        result[name] = copy
    return result


def broken_tests(session: Any, workspace: Any, revision: str) -> list[str] | None:
    """Ids of existing tests broken by the change; None when the comparison was not possible."""
    limit = TIME_LIMIT
    if window := getattr(session, "run_window", None):
        started, total = window
        limit = min(limit, int((started + total - time.monotonic()) / 6))
    if limit < 10:
        return None
    now = _run(session.container, revision, None, limit)
    if now is None:
        return None
    failed = {nodeid: _file_of(nodeid, workspace.before) for nodeid in now["failed_nodeids"]}
    files = sorted(set(filter(None, failed.values())))[:MAX_FILES]
    if not files:
        return [] if now["passed"] and not now["errors"] else None
    with tempfile.TemporaryDirectory(dir=session.container.session, prefix="baseline-") as name:
        folder = Path(name)
        folder.chmod(0o755)
        overlays = _overlays(workspace, folder)
        if overlays is None:
            return None
        baseline = type(session.container)(session.container.workspace, session.container.skills, folder / "run",
                                           session.container.image, overlays=overlays)
        try:
            baseline.start()
            before = _run(baseline, revision, files, limit)
        finally:
            try:
                baseline.close()
            finally:
                baseline.release_sockets()
    if before is None:
        return None
    passed = before["passed_nodeids"]
    worked = set(passed)

    def used_to_pass(nodeid: str) -> bool:
        # A test file that can no longer be imported is reported by its module name alone.
        return nodeid in worked or "::" not in nodeid and any(item.startswith((nodeid + "::", nodeid + ".")) for item in passed)

    suspects = [nodeid for nodeid, file in failed.items() if file in files and used_to_pass(nodeid)]
    if not suspects:
        return [] if passed or now["passed_nodeids"] else None  # None: not a single test works in this sandbox
    # Run them once more in the same way as on the original project: a flaky or order-dependent test proves nothing.
    again = _run(session.container, revision, sorted({failed[nodeid] for nodeid in suspects}), limit)
    return None if again is None else sorted(set(suspects) & set(again["failed_nodeids"]))
