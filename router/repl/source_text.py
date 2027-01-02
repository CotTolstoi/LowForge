"""Decode source files and count their lines the way Python does. Used on the host and inside the sandbox."""
from __future__ import annotations

import io
import os
from pathlib import Path
import re
import tokenize


def is_environment(folder) -> bool:
    """True for a Python environment; a project may also have a package that is only named ``venv``."""
    path = Path(folder)
    return (any((path / name).is_file() for name in ("pyvenv.cfg", "bin/activate", "Scripts/activate.bat"))
            or ((path / "conda-meta").is_dir() and any((path / name).is_dir() for name in ("lib", "Lib"))))


def has_python(folder) -> bool:
    """True when this environment can run or holds packages; a test fixture often has no more than a ``pyvenv.cfg``."""
    path = Path(folder)
    return (any(os.path.lexists(path / name) for name in ("bin/python", "bin/python3", "Scripts/python.exe", "conda-meta"))
            or (path / "Lib/site-packages").is_dir() or any(path.glob("lib/python*/site-packages")))


def is_named_environment(folder) -> bool:
    return os.path.basename(folder).lower() == "venv" and is_environment(folder)


def declared_encoding(raw: bytes) -> str:
    """Encoding named by a coding comment in the first two lines if it extends ASCII, otherwise utf-8."""
    try:
        name = tokenize.detect_encoding(io.BytesIO(raw).readline)[0]
        return name if "\n#".encode(name) == b"\n#" else "utf-8"
    except (SyntaxError, LookupError, UnicodeError):
        return "utf-8"


def decode_source(raw: bytes) -> str:
    """Decode UTF-8, or the encoding the file declares; UnicodeError if neither restores the same bytes."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        encoding = declared_encoding(raw)
        text = raw.decode(encoding)
        if text.encode(encoding) != raw:
            raise
        return text


def read_source(path: Path) -> str:
    text = decode_source(path.read_bytes())
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text


def split_lines(text: str, keepends: bool = False) -> list[str]:
    """str.splitlines() that ends a line only at a newline, not at a form feed, U+2028 and the like."""
    if keepends:
        return re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+", text)
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines[-1]:
        lines.pop()
    return lines
