"""Expose a configurable, read-only catalog of Markdown skills."""
from __future__ import annotations

import re
from pathlib import Path


SAFE_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


class Skills:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def _path(self, name: str) -> Path:
        if not SAFE_STEM.fullmatch(name):
            raise ValueError("Invalid skill name")
        path = self.root / (name + ".md")
        if path.is_symlink() or not path.resolve().is_relative_to(self.root):
            raise ValueError("Skill path must stay inside the configured catalog")
        return path

    def load(self, name: str) -> str:
        return self._path(name).read_text(encoding="utf-8")

    def list(self) -> list[dict[str, str]]:
        result = []
        for path in sorted(self.root.glob("*.md")):
            if not path.is_file() or path.is_symlink() or not SAFE_STEM.fullmatch(path.stem):
                continue
            content = self.load(path.stem)
            lines = content.splitlines()
            front: dict[str, str] = {}
            if lines and lines[0].strip() == "---":
                for line in lines[1:]:
                    if line.strip() == "---":
                        break
                    key, sep, value = line.partition(":")
                    if sep and key in ("name", "description"):
                        front[key] = value.strip().strip('"').strip("'")
            heading = next((line.lstrip("# ").strip() for line in lines if line.startswith("# ")), "")
            result.append({"name": path.stem, "summary": front.get("description") or front.get("name") or heading})
        return result
