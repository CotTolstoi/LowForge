"""Recover from default pytest options that belong to a plugin which is not installed."""
from __future__ import annotations

import configparser
import re
import shlex
from pathlib import Path


def addopts_without_missing_plugins(output: str, args: list[str], root: Path | None = None) -> str | None:
    """The project's own pytest options minus those pytest does not know, or None if they are not the problem.

    Projects often set options of plugins such as pytest-cov by default. Without the plugin no test can start.
    `root` is the host folder that a container shows as /workspace.
    """
    refused = re.search(r"error: unrecognized arguments: (.+)", output)
    ini = re.search(r"^\s*inifile: (.+)$", output, re.M)
    if not refused or not ini or ini[1].strip() == "None":
        return None
    path = Path(ini[1].strip())
    if root is not None and path.is_relative_to("/workspace"):
        path = root / path.relative_to("/workspace")
    try:
        unknown = set(shlex.split(refused[1]))
        if path.suffix == ".toml":
            import tomllib
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            value = data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("addopts", "")
        else:
            parser = configparser.RawConfigParser(strict=False)
            parser.read_string(path.read_text(encoding="utf-8"))
            section = "tool:pytest" if path.name == "setup.cfg" else "pytest"
            value = parser.get(section, "addopts", fallback="")
        options = [str(item) for item in value] if isinstance(value, list) else shlex.split(str(value), comments=True)
    except (ImportError, OSError, ValueError, AttributeError, configparser.Error):
        return None
    unknown -= {"--no-cov", "--"}  # "--" is listed when no target follows it
    if not unknown & set(options) or unknown & set(args):
        return None
    kept: list[str] = []
    dropped = False
    for option in options:
        if option.startswith("-"):
            # The settings and markers of a missing plugin are unknown as well, so the strict modes would stop pytest again.
            dropped = option in unknown
            if not dropped and option not in ("--strict", "--strict-config", "--strict-markers"):
                kept.append(option)
        elif not dropped:
            kept.append(option)
        else:
            dropped = False  # the separate value of a dropped option, as in "--cov package"
    return shlex.join(kept)
