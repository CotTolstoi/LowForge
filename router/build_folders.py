"""Private copies of the folders that an editable install loads its compiled modules from.

meson-python leaves the compiled modules of an editable install in a build folder of the project, and rebuilds that
folder at every import. Such a folder is not part of the working copy, and the sandbox cannot write to it, so the
installed package could not be imported at all. Every sandbox gets its own copy: the project itself is only read, and
nothing that one sandbox writes reaches another one. The Python files are still loaded from the working copy.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil

from .workspace import linked

MAX_BYTES = 512 * 1024 * 1024
MAX_FILES = 20_000
# meson-python writes the first of these files, and meson writes the second one when the setup is complete.
_MARKS = ("meson-python-native-file.ini", "meson-info/intro-install_plan.json")


def find(project) -> list[str]:
    """Build folders of editable installs, up to two levels deep ("build/cp313" is the default)."""
    root = Path(project)
    found = []
    for mark in sorted([*root.glob("*/" + _MARKS[0]), *root.glob("*/*/" + _MARKS[0])]):
        folder = mark.parent
        if (folder / _MARKS[1]).is_file() and not linked(folder) and not linked(folder.parent) and _small(folder):
            name = folder.relative_to(root).as_posix()
            if not any(char in name for char in ',"\r\n'):  # not possible in a Docker mount
                found.append(name)
    return found


def _small(folder: Path) -> bool:
    size = count = 0
    for base, _folders, names in os.walk(folder):
        count += len(names)
        size += sum(os.lstat(os.path.join(base, name)).st_size for name in names)
        if count > MAX_FILES or size > MAX_BYTES:
            return False
    return True


def copy(project, workspace, target: Path, owner: tuple[int, int] | None = None) -> dict[str, Path]:
    """Copy the build folders into target and return them by their path in the project.

    The workspace gets an empty folder in the same place, because a mount in a read-only folder needs one.
    """
    copies: dict[str, Path] = {}
    if project is None:
        return copies
    try:
        shutil.rmtree(target, ignore_errors=True)  # left behind by a sandbox that crashed or did not start
        for name in find(project):
            place = target / str(len(copies))
            shutil.copytree(Path(project) / name, place, symlinks=True)  # keeps the times, which decide what is rebuilt
            if owner:
                for base, _folders, names in os.walk(place):
                    for path in (base, *(os.path.join(base, item) for item in names)):
                        os.chown(path, *owner, follow_symlinks=False)
            (Path(workspace) / name).mkdir(parents=True, exist_ok=True)
            copies[name] = place
    except OSError:  # as before: the tests then report that the package cannot be imported
        pass
    return copies
