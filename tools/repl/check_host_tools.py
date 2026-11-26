"""Preflight check for LowForge 1.6 host verification tools."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys


def main() -> int:
    ruff_bin = shutil.which("ruff")
    ruff_version = None
    if ruff_bin:
        proc = subprocess.run([ruff_bin, "--version"], capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            ruff_version = proc.stdout.strip()

    pytest_proc = subprocess.run([sys.executable, "-m", "pytest", "--version"], capture_output=True, text=True, timeout=5)
    pytest_version = pytest_proc.stdout.strip() if pytest_proc.returncode == 0 else None

    payload = {
        "python": sys.version.split()[0],
        "ruff_available": bool(ruff_bin),
        "ruff_version": ruff_version,
        "pytest_version": pytest_version,
    }
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
