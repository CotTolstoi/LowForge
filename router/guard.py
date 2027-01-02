"""Run any coding agent on a private copy and check its change before delivery (`lowforge guard`)."""
from __future__ import annotations

from fnmatch import fnmatchcase
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from .checks import kill
from .repl import regression
from .repl.container import DEFAULT_REPL_IMAGE, ReplContainer
from .repl.session import ensure_container_readable
from .repl.verification_state import _is_test_file
from .verification import is_library_module, is_test
from .workspace import (PLACEHOLDERS, SECRET_PATTERNS, Workspace, _is_private_dir_name, _is_private_file_name,
                        _output_parents, atomic, linked, safe)

AGENT_SECONDS, RUN_SECONDS, LARGE, SHOWN = 3600, 90, 1024 * 1024, 12
TEST_CONFIGS = {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py", "package.json"}
AUTOMATION = (".github/", ".gitlab", ".circleci/", ".claude/", ".vscode/", ".husky/", ".githooks/")
AUTO_NAMES = {".pre-commit-config.yaml", ".gitattributes", "Jenkinsfile", "AGENTS.md", "CLAUDE.md"}
_API_KEY = re.compile(r"\b(?:sk-(?:[A-Za-z]+-)*[A-Za-z0-9_-]{24,}|AIza[0-9A-Za-z_-]{35}|gh[pousr]_[A-Za-z0-9]{36})")
_TEST_CFG_RE = re.compile(r"(?:jest|vitest)\.config\.\w+|\.mocharc\.\w+")
GUARD_PLUGIN = regression.PLUGIN + (
    "\ndef pytest_sessionfinish(session, exitstatus):\n"
    "    if exitstatus in (0, 1, 5) and not (session.shouldfail or session.shouldstop):\n"
    "        open(_out.name + '.ended', 'w').close()\n"
)


class GuardError(Exception):
    """The change could not be checked."""


def _git(folder: Path, *args: str, data: bytes | None = None, may_fail: bool = False) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    cmd = ["git", "-c", "safe.directory=*", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
           "-c", "core.pager=cat", "-c", "user.name=LowForge guard", "-c", "user.email=guard@localhost", "-C", str(folder), *args]
    try:
        done = subprocess.run(cmd, input=data, capture_output=True, timeout=300, env=env)
    except (OSError, subprocess.SubprocessError) as error:
        raise GuardError(f"git failed: {error}") from None
    if done.returncode and not may_fail:
        raise GuardError(f"git failed: {os.fsdecode(done.stderr).strip()[-300:]}")
    return done


def _names(out: bytes) -> list[str]:
    return [n for n in os.fsdecode(out).split("\0") if n]


def _packed(names: Any) -> bytes:
    return b"".join(os.fsencode(n) + b"\0" for n in names)


def _deliverable(name: str) -> bool:
    try:
        return bool(safe(Path(tempfile.gettempdir()), name, copy=True))
    except ValueError:
        return False


def _transfer(names: Any, source: Path, target: Path) -> None:
    for name in names:
        src, dst = source / name, target / name
        if not src.is_symlink() and src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        elif not src.is_symlink():
            dst.unlink(missing_ok=True)


def _git_meta(project: Path) -> dict[str, bytes]:
    git_dir = project / ".git"
    if git_dir.is_file() and not linked(git_dir):  # a linked worktree: the file names its folder
        found = re.match(r"gitdir:\s*(.+)", git_dir.read_text(encoding="utf-8", errors="replace"))
        git_dir = (project / found[1].strip()) if found else git_dir
    if not git_dir.is_dir() or linked(git_dir):
        return {}
    shared = git_dir  # hooks and settings of a worktree are in the folder of the main repository
    if (common := git_dir / "commondir").is_file():
        shared = git_dir / common.read_text(encoding="utf-8", errors="replace").strip()
    paths = {"HEAD": git_dir / "HEAD", "config.worktree": git_dir / "config.worktree", "config": shared / "config",
             "info/attributes": shared / "info" / "attributes", "hooks": shared / "hooks"}
    if paths["hooks"].is_dir() and not linked(paths["hooks"]):
        paths |= {"hooks/" + p.name: p for p in paths["hooks"].iterdir()}
    return {name: b"link to " + os.fsencode(os.readlink(p)) if p.is_symlink() else p.read_bytes() if p.is_file() else b"a folder"
            for name, p in paths.items() if os.path.lexists(p) and (name != "hooks" or linked(p))}


def _private_git(project: Path, work: Path) -> set[str]:
    clone = work.parent / "clone"
    if (project / ".git").exists() and not _git(project, "clone", "--quiet", "--shared", "--no-checkout", str(project), str(clone), may_fail=True).returncode:
        (clone / ".git").rename(work / ".git")
        shutil.rmtree(clone)
        _git(work, "remote", "remove", "origin")
        if not _git(work, "reset", "--quiet", may_fail=True).returncode:
            missing = [n for n in _names(_git(work, "ls-files", "--deleted", "-z").stdout) if os.path.lexists(project / n)]
            _git(work, "update-index", "-z", "--skip-worktree", "--stdin", data=_packed(missing))
            return {*_names(_git(work, "diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", "HEAD").stdout),
                    *_names(_git(work, "ls-files", "--others", "--exclude-standard", "-z").stdout)}
        shutil.rmtree(work / ".git")
    _git(work, "init", "--quiet")
    _git(work, "add", "--all")
    _git(work, "commit", "--quiet", "--no-verify", "--allow-empty", "-m", "Before the agent")
    return set()


def _run_agent(command: list[str], project: Path, work: Path, seconds: float | None) -> str:
    env = {**os.environ, "PWD": str(work)}
    for key in ("PATH", "VIRTUAL_ENV", "PYTHONPATH"):
        if key in env:
            env[key] = os.pathsep.join(str(work) + p[len(str(project)):] if p == str(project) or p.startswith(str(project) + os.sep) else p for p in env[key].split(os.pathsep))
    if (program := shutil.which(command[0], path=env.get("PATH"))) is None:
        raise GuardError(f"The command {command[0]!r} was not found")
    tty = bool(sys.stdin and sys.stdin.isatty())
    group, before = os.name == "posix" and not tty, signal.signal(signal.SIGINT, lambda *_: None) if tty else None
    try:
        proc = subprocess.Popen([program, *command[1:]], cwd=work, env=env, start_new_session=group)
        try:
            code = proc.wait(seconds if seconds or tty else AGENT_SECONDS)
        except subprocess.TimeoutExpired:
            return f"The agent was stopped after {seconds or AGENT_SECONDS:g} seconds"
        finally:
            kill(proc)
            if group:
                try: os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError): pass
    finally:
        if tty: signal.signal(signal.SIGINT, before)
    return f"The agent ended with exit code {code}" if code else ""


def _left_out(work: Path) -> tuple[set[str], set[str]]:
    links, priv, skip = set(), set(), {"__pycache__", ".pytest_cache", ".git", "htmlcov", ".coverage"}
    for base, folders, names in os.walk(work):
        here = Path(base).relative_to(work)
        for name in [*folders, *names]:
            path, rel = Path(base) / name, (here / name).as_posix()
            if linked(path): links.add(rel)
            elif _is_private_dir_name(name) if name in folders else _is_private_file_name(name): priv.add(rel)
        folders[:] = [n for n in folders if not _is_private_dir_name(n) and not linked(Path(base) / n)]
    return links, {n for n in priv if not n.endswith(("/__pycache__", "/.pytest_cache")) and n not in skip}


def _recorded_change(project: Path, ref: str, folder: Path) -> tuple[Path, Workspace, list[str], list[str]]:
    if (base := _git(project, "merge-base", ref, "HEAD", may_fail=True)).returncode:
        raise GuardError(f"No common commit of {ref!r} and HEAD: {os.fsdecode(base.stderr).strip()[:300]}")
    commit = base.stdout.decode().strip()
    parts = _names(_git(project, "diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", "--no-textconv", "--relative", "-z", commit).stdout)
    modes = {n: info.split()[:2] for info, n in zip(parts[::2], parts[1::2])}
    for name in _names(_git(project, "ls-files", "--others", "--exclude-standard", "-z").stdout):
        try: mode = os.lstat(project / name).st_mode
        except OSError: mode = 0
        modes[name] = [":000000", "120000" if stat.S_ISLNK(mode) else "100644" if stat.S_ISREG(mode) else "000000"]
    original, other, links = Workspace(project, folder / "seed").work, [], []
    for name, (old, new) in modes.items():
        if old[1:4] == "120" or new[:3] == "120":
            links.append(name); other.append(name)
        elif not {old[1:4], new[:3]} <= {"100", "000"} or not _deliverable(name) or _is_private_file_name(PurePosixPath(name).name):
            other.append(name)
        elif old == ":000000":
            (original / name).unlink(missing_ok=True)
        else:
            dest = original / name; dest.parent.mkdir(parents=True, exist_ok=True); dest.unlink(missing_ok=True)
            dest.write_bytes(_git(project, "cat-file", "blob", f"{commit}:./{name}").stdout)
    full = Workspace(original, folder / "agent")
    _transfer([n for n in modes if n not in other], project, full.work)
    return original, full, other, links


def _write_patch(original: Path, full: Workspace, names: list[str], folder: Path) -> str:
    store = str(folder / "patch.git")
    _git(folder, "init", "--quiet", "--bare", store)
    (Path(store) / "info").mkdir(exist_ok=True)
    (Path(store) / "info" / "attributes").write_text("* -text -filter -ident\n", encoding="utf-8")
    opts = ("--literal-pathspecs", "--git-dir", store, "-c", "core.autocrlf=false", "-c", "core.bare=false", "-c", "core.quotePath=false", "--work-tree")
    stdin_opts = ("--pathspec-from-file=-", "--pathspec-file-nul")
    if old := [n for n in names if (original / n).is_file()]: _git(original, *opts, str(original), "add", "--force", *stdin_opts, data=_packed(old))
    if added := [n for n in names if n not in old]: _git(full.work, *opts, str(full.work), "add", "--force", "--intent-to-add", *stdin_opts, data=_packed(added))
    done = _git(full.work, *opts, str(full.work), "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames")
    (folder / "change.patch").write_bytes(done.stdout)
    return done.stdout.decode("utf-8", "replace")


def _only_read_by_people(original: Path, name: str, tests: Any) -> bool:
    """A text that no old test mentions, so there is no need to run the tests for it."""
    path = PurePosixPath(name)
    return path.suffix.lower() in (".md", ".rst") and not any(
        path.name.encode() in (original / test).read_bytes() for test in tests if (original / test).is_file())


def _secrets(patch: str) -> list[str]:
    found, name, line = [], "", 0
    for text in patch.split("\n"):
        if text.startswith("+++ "): name = text[4:].strip('"\t').removeprefix("b/")
        elif m := re.match(r"@@ -\S+ \+(\d+)", text): line = int(m[1]) - 1
        elif text.startswith(("+", " ")):
            line += 1
            if text.startswith("+"):  # a placeholder counts only inside the value: a comment next to a real key does not hide it
                if labels := [lbl for lbl, pat in (*SECRET_PATTERNS, ("API key", _API_KEY))
                              if any(not any(w in m[0].casefold() for w in PLACEHOLDERS) for m in pat.finditer(text))]:
                    found.append(f"{name}:{line} ({', '.join(labels)})")
    return found


def _run_batch(sandbox: Any, files: list[str], limit: int, options: str) -> tuple[regression.Results, bool]:
    name = "guard-" + uuid4().hex
    sandbox.request("exec", code=regression.RUN.format(name=name, plugin=GUARD_PLUGIN, files=files, limit=limit, options=options, copied=False, only=""),
                    workspace_rev="guard", timeout_sec=limit + 30)
    found, folder = regression.Results(options=options), sandbox.artifacts / name
    if folder.is_symlink(): return found, False
    record = folder / "results.jsonl"
    found.add(regression._read(record))
    ended = record.with_name(record.name + ".ended").is_file()
    if not ended and found.running and time.time() - record.lstat().st_mtime >= regression.HANGING: found.failed.update(found.running)
    return found, ended


def _compare_tests(project: Path, old: Workspace, first: list[str], image: str, seconds: float, folder: Path) -> dict[str, Any]:
    res: dict[str, Any] = {"broken": [], "unclear": [], "passed": 0, "failed_before": 0, "files": 0, "of": 0, "unrun": 0, "missing": ""}
    if seconds <= 0: return res | {"missing": "switched off with --test-time 0"}
    every = [n for n in sorted(old.before) if n.endswith(".py") and _is_test_file(n) and (PurePosixPath(n).name.startswith("test") or n.endswith("_test.py"))]
    first = list(dict.fromkeys([n for n in first + regression._related_tests(old) if n in every]))
    files, res["of"] = first + [n for n in every if n not in first], len(every)
    if not files: return res | {"missing": "the project has no Python tests"}
    ensure_container_readable(old.work); (folder / "skills").mkdir(parents=True, exist_ok=True)
    sandbox = ReplContainer(old.work, folder / "skills", folder / "sandbox", image)
    sandbox.project_root, session, now, finished = project, SimpleNamespace(container=sandbox), regression.Results(), set()
    try:
        sandbox.start(); end = time.monotonic() + seconds
        for part in (files[i:i + 20] for i in range(0, len(files), 20)):
            if (left := int(end - time.monotonic())) < 10: break
            found, ended = _run_batch(sandbox, part, min(RUN_SECONDS, left), now.options)
            if found.failed and not found.passed and not any("::" in t for t in found.failed):
                found, ended = _run_batch(sandbox, part, min(RUN_SECONDS, left), regression.KEEP_WARNINGS)
            if ended: finished |= set(part)
            now.passed |= found.passed
            now.failed |= {t: (n, found.options) for t, n in found.failed.items()}
        for opts in ("", regression.KEEP_WARNINGS):
            names = list(dict.fromkeys(n for n, used in now.failed.values() if used == opts))
            for part in (names[i:i + 5] for i in range(0, len(names), 5)):
                failed, left = {t: n for t, (n, _) in now.failed.items() if n in part}, int(end - time.monotonic()) // 2 - regression.REPEAT_EXTRA  # the comparison may need two runs
                broken = regression._compare(session, old, "guard", min(RUN_SECONDS - regression.REPEAT_EXTRA, left),
                                             regression.Results(passed=set(now.passed), failed=failed, options=opts)) if left > 0 else None
                if broken is None: res["unclear"] += sorted(failed)
                else: res["broken"] += broken; res["failed_before"] += len(failed) - len(broken)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        res["missing"] = f"the sandbox did not work ({str(error).strip()[-200:] or type(error).__name__})"
    finally:
        try: sandbox.close()
        except (OSError, subprocess.SubprocessError): pass
        sandbox.release_sockets()
    res["passed"], res["unrun"] = len(now.passed), len(set(files) - finished)
    res["files"] = len({t.partition("::")[0] for t in (*now.passed, *now.failed)})
    if not now.passed and not res["broken"] and not res["missing"]: res["missing"] = f"no old test passes in {image}; see --image"
    return res


def check(project: Path, original: Path, full: Workspace, folder: Path, *, image: str, seconds: float,
          allowed: list[str], editable: list[str], ignored: list[str] = ()) -> dict[str, Any]:
    problems, notes, skip = [], [], set(ignored)
    add = lambda dst, kind, text, items: (lst := list(items)) and dst.append({"kind": kind, "text": text, "items": lst})
    matches = lambda n, pats: any(fnmatchcase(n, p) or n.startswith(p.rstrip("/") + "/") for p in pats)
    raw = [n for n in full.changes() if n not in skip]
    bad, names = [n for n in raw if not _deliverable(n)], [n for n in raw if _deliverable(n)]
    patch = _write_patch(original, full, names, folder)
    before = SimpleNamespace(root=original, work=full.work, before=full.before)
    configs = [n for n in names if (b := PurePosixPath(n).name) in TEST_CONFIGS or _TEST_CFG_RE.fullmatch(b)]
    tests = [n for n in names if n in full.before and is_test(n) and not is_library_module(before, n) and n not in configs]
    deleted, edited = [n for n in tests if not (full.work / n).is_file()], [n for n in tests if (full.work / n).is_file()]
    add(problems, "file_name", "Files whose names cannot be delivered safely:", bad)
    add(problems, "outside", "Files changed outside --allow:", [n for n in names if allowed and not matches(n, allowed)])
    add(problems, "secret", "Possible secrets in added lines:", _secrets(patch))
    add(problems, "test_config", "Test configuration files added or changed:", configs)
    add(problems, "automation", "CI, git or agent control files changed:", [n for n in names if n.startswith(AUTOMATION) or PurePosixPath(n).name in AUTO_NAMES])
    for kind, text, items in (("deleted_test", "Old test files deleted:", deleted), ("changed_test", "Old test files edited:", edited)):
        add(problems, kind, text, [i for i in items if not matches(i, editable)])
        add(notes, kind, text[:-1] + " (--tests-may-change):", [i for i in items if matches(i, editable)])
    added = [n for n in names if n not in full.before]
    # The patch shows nothing readable of a binary file, so a changed one has to be looked at as well.
    large = [n for n in names if (full.work / n).is_file() and (
        b"\0" in (full.work / n).read_bytes()[:8192]
        or (full.work / n).stat().st_size > LARGE and (n in added or (original / n).stat().st_size <= LARGE))]
    add(problems, "large_file", "Binary or large files added or changed:", large)
    add(notes, "top_level", "New files in project root:", [n for n in added if "/" not in n and n not in large])
    add(notes, "ignored", "Files ignored by git (kept, not delivered):", sorted(skip))
    compared = None
    if any(n not in tests and not _only_read_by_people(original, n, filter(is_test, full.before)) for n in names) or any(n.endswith(".py") for n in tests):
        old = Workspace(original, folder / "old")
        _transfer([n for n in names if n not in tests], full.work, old.work)
        compared = _compare_tests(project, old, tests, image, seconds, folder)
        add(problems, "broken_test", "Old tests that passed before fail now:", [t for t in compared["broken"] if not matches(t.partition("::")[0], editable)])
        add(notes, "broken_test", "Old tests failing (--tests-may-change):", [t for t in compared["broken"] if matches(t.partition("::")[0], editable)])
        add(notes, "unclear", "Old tests failed without time to compare:", compared["unclear"])
        if compared.get("unrun") and not compared["missing"]:
            notes.append({"kind": "not_reached", "items": [], "text": f"{compared['unrun']} of {compared['of']} test files did not finish in time"})
    lines = patch.split("\n")
    return {"changed": names, "added_lines": sum(l.startswith("+") and not l.startswith("+++ ") for l in lines),
            "removed_lines": sum(l.startswith("-") and not l.startswith("--- ") for l in lines), "problems": problems, "notes": notes,
            "tests": compared, "complete": not (compared and (compared["missing"] or compared["unclear"] or compared.get("unrun")))}


def _say(text: str = "") -> None:
    enc = sys.stdout.encoding or "utf-8"
    print("".join(c if c == "\n" or c.isprintable() else repr(c)[1:-1] for c in text).encode(enc, "backslashreplace").decode(enc), flush=True)


def _show(report: dict[str, Any]) -> None:
    _say(f"\nLowForge guard: {len(report['changed'])} files changed, +{report['added_lines']} -{report['removed_lines']} lines")
    if (t := report["tests"]) and t["missing"]: _say(f"Old tests: NOT COMPARED, {t['missing']}")
    elif t: _say(f"Old tests: {t['passed']} pass, {len(t['broken'])} broken, {t['failed_before']} failed before ({t['files']} of {t['of']} files)")
    for title, items in (("PROBLEMS", report["problems"]), ("PLEASE LOOK", report["notes"])):
        if items: _say(f"\n{title}")
        for item in items:
            _say(f"  - {item['text']}")
            for name in item["items"][:SHOWN]: _say(f"      {name}")
            if len(item["items"]) > SHOWN: _say(f"      ... and {len(item['items']) - SHOWN} more")
    if not report["problems"]: _say("\nNo problems found." if report["complete"] else "\nNo problems found, but the check is not complete.")


def _user_agrees(patch: Path) -> bool:
    while True:
        try: answer = input("\nDeliver this change to the project? [y]es, [n]o, [d]iff: ").strip().lower()
        except (EOFError, KeyboardInterrupt): return False
        if answer in ("d", "diff"): _say(patch.read_bytes().decode("utf-8", "replace"))
        elif answer in ("y", "yes", "n", "no"): return answer[0] == "y"


def _undone(work: Path, original: Path, head: str, unsaved: set[str], names: list[str]) -> list[str]:
    return sorted(n for n in unsaved.intersection(names) if (original / n).is_file() and (
        ((work / n).read_bytes() if (work / n).is_file() else None)
        == (c.stdout if not (c := _git(work, "cat-file", "blob", f"{head}:./{n}", may_fail=True)).returncode else None)))


def main(args: Any, command: list[str]) -> int:
    """Exit codes: 0 clean or delivered after yes (or --deliver never), 1 problems, 2 incomplete."""
    if bool(command) == (args.diff is not None): print("Use either `lowforge guard -- <agent command>` or `lowforge guard --diff [REVISION]`.", file=sys.stderr); return 2
    if not (project := Path(args.project).resolve()).is_dir(): print(f"The project folder does not exist: {project}", file=sys.stderr); return 2
    folder, keep = Path(tempfile.mkdtemp(prefix="lowforge-guard-")).resolve(), False
    try:
        image, failure, ignored, extra_p, extra_n = args.image or os.environ.get("LOWFORGE_REPL_IMAGE") or DEFAULT_REPL_IMAGE, "", [], [], []
        if args.diff is not None:
            original, full, other, links = _recorded_change(project, args.diff, folder)
            secret = [n for n in other if _is_private_file_name(PurePosixPath(n).name) and n not in links]
            extra_p += [("symlink", "Symbolic links are refused:", links), ("private_file", "Private files changed:", secret)]
            extra_n.append(("not_compared", "Submodules or unusual files not checked:", [n for n in other if n not in secret and n not in links]))
        else:
            original, full = Workspace(project, folder / "seed").work, Workspace(project, folder / "agent")
            work, unsaved = full.work, _private_git(project, full.work)
            head, git_before = _git(work, "rev-parse", "HEAD").stdout.decode().strip(), _git_meta(project)
            for name in (".venv", "venv", "node_modules"):
                if (src := project / name).is_dir() and not linked(src) and not (work / name).exists(): shutil.copytree(src, work / name, symlinks=True)
            old_links, old_priv = _left_out(work)
            print(f"LowForge guard: the agent works in {work}", file=sys.stderr, flush=True)
            keep, failure = True, _run_agent(command, project, work, args.timeout)
            for name in full._differences():
                if _output_parents(name): full.accept(name); full.edited(name)
            new_links, new_priv = _left_out(work)
            new = [n for n in full.changes() if n not in full.before]
            ignored = _names(_git(work, "check-ignore", "-z", "--stdin", data=_packed(new), may_fail=True).stdout)
            git_after = _git_meta(project)
            git_drift = [f".git/{k}" for k in sorted(git_before.keys() | git_after.keys()) if git_before.get(k) != git_after.get(k)]
            extra_p += [("symlink", "Symbolic links are refused:", sorted(new_links - old_links)),
                        ("undone", "Agent discarded your uncommitted changes:", _undone(work, original, head, unsaved, full.changes())),
                        ("project_changed", "Files in the project changed during the run:", sorted(full._source_drift()) + git_drift)]
            extra_p.append(("hard_link", "Hard links to other files are refused:", [n for n in full.changes() if (work / n).is_file() and (work / n).stat().st_nlink > 1]))
            extra_n.append(("not_delivered", "Private files not delivered:", sorted(new_priv - old_priv)))
        report = check(project, original, full, folder, image=image, seconds=float(args.test_time), allowed=args.allow, editable=args.tests_may_change, ignored=ignored)
        for place, items in ((report["problems"], extra_p), (report["notes"], extra_n)): place += [{"kind": k, "text": t, "items": ns} for k, t, ns in items if ns]
        if failure: report["problems"].insert(0, {"kind": "agent", "text": failure + "; its change may be unfinished.", "items": []})
        report["delivered"], code = False, (1 if report["problems"] else 0 if report["complete"] else 2)
        _show(report)
        if args.diff is None and report["changed"]:
            rule = args.deliver or ("ask" if sys.stdin and sys.stdin.isatty() else "clean")
            if rule == "ask" and _user_agrees(folder / "change.patch") or rule == "clean" and not code:
                stops = {n: signal.signal(n, signal.SIG_IGN) for n in (signal.SIGINT, signal.SIGTERM)}
                try:
                    for name in ignored:
                        if (src := full.work / name).exists() or src.is_symlink():
                            dst = folder / "ignored" / name; dst.parent.mkdir(parents=True, exist_ok=True); shutil.move(str(src), str(dst))
                    full.publish()
                    for name in report["changed"]:
                        if os.name == "posix" and (full.work / name).is_file() and (full.work / name).stat().st_mode & 0o100: (project / name).chmod((project / name).stat().st_mode | 0o111)
                    shutil.rmtree(full.work, ignore_errors=True)
                    report["delivered"], code = True, 0
                    _say(f"\nDelivered to {project}. Backup: {full.backup}" + (f"\nIgnored files kept: {folder / 'ignored'}" if ignored else ""))
                except (OSError, ValueError) as error: _say(f"The change could not be delivered: {error}"); code = 1
                finally:
                    for n, h in stops.items(): signal.signal(n, h)
            if not report["delivered"]:
                _say(f"\nNot delivered; the project is unchanged by LowForge.\n  Change: {folder / 'change.patch'}\n  Files:  {full.work}")
                if rule != "never": code = code or 1
        else: keep = False
        if args.json_out: atomic(Path(args.json_out).resolve(), (json.dumps({"schema_version": 1, "exit_code": code, **report}, ensure_ascii=False, indent=2) + "\n").encode("utf-8", "backslashreplace"))
        return code
    except (GuardError, OSError, ValueError) as error: _say(f"LowForge guard could not check the change: {error}" + (f"\nAgent files: {folder / 'agent' / 'work'}" if keep else "")); return 2
    except KeyboardInterrupt: _say("LowForge guard was interrupted; the project was not changed." + (f"\nAgent files: {folder / 'agent' / 'work'}" if keep else "")); return 130
    finally:
        for item in folder.iterdir():
            if not keep or item.name not in ("agent", "change.patch", "ignored"): shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
        if not keep: shutil.rmtree(folder, ignore_errors=True)
