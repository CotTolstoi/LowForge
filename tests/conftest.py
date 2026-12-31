import os
import shutil
import sys
import sysconfig
import tempfile
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def import_state():
    """Tests that run the sandbox in this process leave their project on sys.path, and its "tests" package hides ours."""
    path, own = list(sys.path), sys.modules.get("tests")
    yield
    sys.path[:] = path
    if sys.modules.get("tests") is not own:
        sys.modules.pop("tests", None)
        if own is not None:
            sys.modules["tests"] = own


ROOTS = sorted({sysconfig.get_path(name) for name in ("stdlib", "purelib", "platlib")}, key=len)


def _link_shipped_bytecode(tree: Path) -> None:
    """Lay out the bytecode that is installed with Python and pytest the way PYTHONPYCACHEPREFIX expects it."""
    for root in ROOTS:
        for folder, folders, _names in os.walk(root):
            if "__pycache__" not in folders:
                continue
            folders.remove("__pycache__")
            shipped, target = Path(folder, "__pycache__"), Path(f"{tree}{folder}")
            target.mkdir(parents=True, exist_ok=True)
            for file in shipped.iterdir():
                if not (target / file.name).exists():
                    (target / file.name).symlink_to(file)


def _use_tree(prefix: Path, tree: Path) -> list[Path]:
    """Point the installed folders of one prefix to the tree. The bytecode of the project under test stays out of it."""
    made = []
    for root in ROOTS:
        link = Path(f"{prefix}{root}")
        try:
            if not link.exists():
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(f"{tree}{root}", target_is_directory=True)
                made.append(link)
        except OSError:
            pass  # only slower
    return made


@pytest.fixture(scope="session", autouse=True)
def shipped_bytecode(tmp_path_factory):
    """LowForge hides all bytecode behind an empty PYTHONPYCACHEPREFIX, so each of the ~1100 Python processes that the
    tests start would compile pytest and the standard library again. The sandbox image does the same linking at its start."""
    if os.name != "posix":
        yield
        return
    from router.repl.test_tools import TestTools

    tree = tmp_path_factory.mktemp("bytecode")
    _link_shipped_bytecode(tree)
    checks = _use_tree(Path(tempfile.gettempdir()) / "lowforge-pycache", tree)  # router/checks.py
    start = TestTools._start

    def _start(self, *args, **kwargs):
        _use_tree(self.run_dir / "pycache", tree)
        return start(self, *args, **kwargs)

    TestTools._start = _start
    yield
    TestTools._start = start
    for link in checks:
        link.unlink(missing_ok=True)
    shutil.rmtree(tree, ignore_errors=True)
