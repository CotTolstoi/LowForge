"""Deterministic generators for LowForge 1.6 micro-task (Gate 2) and large-repo (Gate 3) suites."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


_PURE_MICRO_TASKS = [
    ("micro_01_slugify", "slug.py", "def slugify(text: str) -> str:\n    return text.strip().lower().replace(' ', '-')\n",
     "from slug import slugify\n\ndef test_slugify():\n    assert slugify('Hello World') == 'hello-world'\n",
     "Normalize repeated spaces in slug.py."),
    ("micro_02_clamp", "bounds.py", "def clamp(value: int, lo: int, hi: int) -> int:\n    return max(lo, min(hi, value))\n",
     "from bounds import clamp\n\ndef test_clamp():\n    assert clamp(15, 0, 10) == 10\n",
     "Raise ValueError in clamp when lo > hi."),
    ("micro_03_chunk", "chunks.py", "def chunked(items: list, size: int) -> list[list]:\n    return [items[i:i + size] for i in range(0, len(items), size)]\n",
     "from chunks import chunked\n\ndef test_chunked():\n    assert chunked([1, 2, 3], 2) == [[1, 2], [3]]\n",
     "Validate positive size in chunked."),
    ("micro_04_csv_row", "csv_util.py", "def parse_line(line: str) -> list[str]:\n    return [part.strip() for part in line.split(',')]\n",
     "from csv_util import parse_line\n\ndef test_parse():\n    assert parse_line('a, b') == ['a', 'b']\n",
     "Skip empty trailing parts in parse_line."),
    ("micro_05_backoff", "retry.py", "def backoff(attempt: int, base: float = 0.5) -> float:\n    return base * (2 ** attempt)\n",
     "from retry import backoff\n\ndef test_backoff():\n    assert backoff(2) == 2.0\n",
     "Cap backoff at max_delay=30.0."),
    ("micro_06_lru", "cache.py", "def make_key(*parts: str) -> str:\n    return ':'.join(p.strip() for p in parts)\n",
     "from cache import make_key\n\ndef test_make_key():\n    assert make_key('u', '1') == 'u:1'\n",
     "Ignore empty parts in make_key."),
    ("micro_07_money", "money.py", "def cents(dollars: float) -> int:\n    return round(dollars * 100)\n",
     "from money import cents\n\ndef test_cents():\n    assert cents(1.25) == 125\n",
     "Reject negative dollars in cents."),
]

_ESCALATION_TASKS = [
    ("micro_08_subprocess", "runner.py", "import subprocess\n\ndef echo(msg: str) -> str:\n    return subprocess.check_output(['echo', msg], text=True).strip()\n",
     "def test_placeholder():\n    assert True\n",
     "Harden runner.py timeout."),
    ("micro_09_missing_dep", "client.py", "import nonexistent_pkg_v16\n\ndef ping():\n    return nonexistent_pkg_v16.ping()\n",
     "def test_placeholder():\n    assert True\n",
     "Add retry in client.py."),
    ("micro_10_multiphase", "pipeline.py", "def step_one(x: int) -> int:\n    return x + 1\n",
     "from pipeline import step_one\n\ndef test_step():\n    assert step_one(1) == 2\n",
     "Phase 1: update step_one.\nPhase 2: add validation.\n" + ("Detail requirement.\n" * 90)),
]


def generate_micro_suite(root: Path) -> list[dict[str, Any]]:
    """Create 10 micro-task workspaces (7 pure LITE + 3 STANDARD/escalation)."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []

    for idx, (task_id, mod_name, mod_code, test_code, prompt) in enumerate(
        [*_PURE_MICRO_TASKS, *_ESCALATION_TASKS], 1
    ):
        task_dir = root / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / mod_name).write_text(mod_code, encoding="utf-8")
        (task_dir / f"test_{mod_name}").write_text(test_code, encoding="utf-8")
        (task_dir / "task.md").write_text(prompt, encoding="utf-8")
        manifest.append({
            "id": task_id,
            "path": str(task_dir),
            "expected_mode": "lite" if idx <= 7 else "standard",
            "goal": prompt,
        })

    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def generate_stress_repo(root: Path, module_count: int = 200) -> dict[str, Any]:
    """Deterministically generate a synthetic multi-module repo (150-400 modules) for Gate 3."""
    if not 150 <= module_count <= 400:
        raise ValueError("module_count must be between 150 and 400")
    root = Path(root)
    pkg = root / "pkg"
    tests = root / "tests"
    pkg.mkdir(parents=True, exist_ok=True)
    tests.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('"""Synthetic Gate 3 stress package."""\n', encoding="utf-8")

    modules: list[str] = []
    for i in range(module_count):
        name = f"mod_{i:03d}"
        if i == 0:
            body = (
                f"def compute_{i:03d}(x: int) -> int:\n"
                f"    return x + 1\n"
            )
        else:
            prev = f"mod_{i - 1:03d}"
            body = (
                f"from .{prev} import compute_{i - 1:03d}\n\n\n"
                f"class Service_{i:03d}:\n"
                f"    def run(self, x: int) -> int:\n"
                f"        return compute_{i - 1:03d}(x) + 1\n\n\n"
                f"def compute_{i:03d}(x: int) -> int:\n"
                f"    return Service_{i:03d}().run(x)\n"
            )
        (pkg / f"{name}.py").write_text(body, encoding="utf-8")
        modules.append(f"pkg/{name}.py")

    (tests / "test_chain.py").write_text(
        f"from pkg.mod_{module_count - 1:03d} import compute_{module_count - 1:03d}\n\n"
        f"def test_end_to_end():\n"
        f"    assert compute_{module_count - 1:03d}(0) == {module_count}\n",
        encoding="utf-8",
    )
    return {"root": str(root), "module_count": module_count, "modules": modules}


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    micro = generate_micro_suite(base / "micro_suite")
    print(f"Generated {len(micro)} micro tasks under {base / 'micro_suite'}")
