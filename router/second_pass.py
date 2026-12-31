"""Optional second pass: a fresh conversation checks the finished change against the task before it is published.

The finished first result is kept aside. It is delivered whenever the second pass does not end with a better supported one.
"""
from __future__ import annotations

from pathlib import Path
import shutil
import threading
import time

from .audit import build_clean_diff
from .workspace import Workspace, _hash_file, linked, safe

MAX_DIFF_CHARS = 60_000
MIN_SECONDS = 90  # a shorter rest of the run is not enough to check anything
OUTCOME = ('verification_status', 'completion_status', 'completion_basis', 'verification_evidence')
# What the first conversation concluded. The second one judges the change by the task alone.
CONVERSATION = ('recent_steps', 'stagnant_steps', 'history_digest', 'feedback', 'verification_repair_attempts',
                'host_verification_repair_attempts', 'last_failed_executor', 'last_failed_attempts')

INSTRUCTIONS = """

# State of the work: read this last
The working copy already contains a complete attempt at this task by another engineer. Its diff against the original project is below. The checks that its author ran may pass, but about half of such attempts miss something that the task asks for.
Do not start over. Go through the task sentence by sentence. For each requirement, think of what a strict independent test would check, including the edge cases that the sentence implies, and try it with py_repl on the code as it is now. Repair what does not follow the text. Leave alone what already follows it. When everything holds, finish; finishing without any edit is fine.

"""


def instructions(workspace: Workspace) -> str:
    diff = build_clean_diff(workspace, MAX_DIFF_CHARS)
    if len(diff) > MAX_DIFF_CHARS:
        diff += '\nThe diff is cut. All changed files: ' + ', '.join(workspace.changes()[:100])
    return INSTRUCTIONS + diff


class PassStop(threading.Event):
    """Ends the second pass a little before the run's own deadline, so that the first result can still be delivered."""

    def __init__(self, outer: threading.Event, deadline: float | None):
        super().__init__()
        self.outer, self.deadline = outer, deadline

    def late(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def is_set(self) -> bool:
        return super().is_set() or self.outer.is_set() or self.late()

    def wait(self, timeout: float | None = None) -> bool:
        end = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            left = None if end is None else end - time.monotonic()
            if left is not None and left <= 0:
                return False
            self.outer.wait(0.2 if left is None else min(0.2, left))
        return True


def deadline(run_window: tuple[float, float] | None) -> float | None:
    if not run_window:
        return None
    started, allowed = run_window
    return started + allowed - min(20.0, 0.1 * allowed)


def why_not(project: dict, repl: bool, changes: list[str], run_window: tuple[float, float] | None) -> str:
    """The reason to publish the first result at once, or an empty string."""
    if not project.get('second_pass'):
        return 'off'
    if not repl:
        return 'it needs the REPL sandbox'
    if not changes:
        return 'there is no change to check'
    end = deadline(run_window)
    if end is not None and end - time.monotonic() < MIN_SECONDS:
        return 'there is not enough time left'
    return ''


def keep_first(run: dict, workspace: Workspace, summary: str, signature: str, calls: int, seconds: float) -> None:
    """Save the finished change and what is known about it, and mark the run for a second pass."""
    folder = workspace.folder / 'first_pass'
    shutil.rmtree(folder, ignore_errors=True)
    names, present = workspace.changes(), []
    for name in names:
        source = workspace.delivered(name)
        if source.is_file() and not linked(source):
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            present.append(name)
    run['second_pass'] = {'state': 'pending', 'names': names, 'present': present, 'signature': signature, 'calls_before': calls,
                          'seconds_before': round(seconds, 3), 'steps_before': int(run.get('step') or 0), 'summary': summary,
                          'first': {key: run[key] for key in OUTCOME if key in run}}
    for key in CONVERSATION:
        run.pop(key, None)


def _original(workspace: Workspace, name: str) -> Path:
    """A file as it was before the run. The project itself may have been edited by the user in the meantime."""
    copies = [safe(step, name, copy=True) for step in sorted((workspace.folder / 'checkpoints').glob('step-*'))]
    copies = [path for path in [*copies, workspace.root / name] if path.is_file()]  # from before the edits of each step
    wanted = workspace._baseline_hashes.get(name) or workspace.before.get(name)
    return next((path for path in copies if _hash_file(path, path.stat().st_size) == wanted), copies[0] if copies else workspace.root / name)


def restore_first(run: dict, workspace: Workspace) -> None:
    """Put the working copy back to the first result."""
    record, folder = run['second_pass'], workspace.folder / 'first_pass'
    names, present = set(record['names']), set(record['present'])
    for name in sorted(names | set(workspace.changes())):
        target = safe(workspace.work, name)
        source = (folder / name if name in present else
                  _original(workspace, name) if name in workspace.before and name not in names else None)
        if source is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        workspace.edited(name)
    if set(workspace.changes()) != names or any(
            workspace.delivered(name).read_bytes() != Path(folder / name).read_bytes() for name in present):
        raise ValueError('The first result could not be restored in the working copy')


def close(run: dict, state: str, **fields) -> None:
    """The second pass is over. If the run goes on, it may use what the first pass left of its calls and steps."""
    record = run['second_pass']
    for key, total in (('calls_before', run.get('calls')), ('steps_before', run.get('step'))):
        record[key] = max(0, int(total or 0) - int(record.get(key) or 0))
    record.update(state=state, **fields)


def forget(run: dict) -> None:
    """The task or the working copy is no longer the one of the first result, so an interrupted run goes on without it."""
    if (run.get('second_pass') or {}).get('state') in ('pending', 'running'):
        run['second_pass'] = {**run['second_pass'], 'state': 'ended'}


def first_outcome(record: dict) -> dict:
    """What is known about the first result, together with what the second pass found out about the same code."""
    first, found = dict(record['first']), record.get('found') or {}
    full, doubt = found.get('full_run'), '; '.join(found[key] for key in ('own_check', 'tests') if key in found)
    evidence = dict(first.get('verification_evidence') or {})
    if full:
        evidence['full_run_failed'] = full
        if full['cause'] == 'change' or evidence.get('test_scope') != 'selected':  # as for a result without a second pass
            doubt = doubt or f"the full test run failed ({full['failed']} failed, {full['errors']} errors)"
    if doubt:
        evidence['second_pass_found'] = doubt
        first.update(verification_status='unverified', completion_status='unverified', completion_basis='changed_code_unverified')
    if evidence:
        first['verification_evidence'] = evidence
    return first


def prefer_first(run: dict, changes: list[str], signature: str, verified: bool, contradicted: bool) -> str:
    """Why the first result is the better one to deliver although the second pass finished, or an empty string."""
    record = run['second_pass']
    if not changes:
        return 'the second pass removed the whole change'
    if verified:
        return ''
    if signature == record['signature']:
        return '' if contradicted else 'nothing to repair'
    if first_outcome(record).get('verification_status') == 'verified':
        return 'the first result passed its checks, the second one did not'
    return ''
