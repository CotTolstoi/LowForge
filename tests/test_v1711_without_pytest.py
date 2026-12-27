"""A project whose environment has no pytest: lf.test.run uses unittest instead of failing on every call."""
from __future__ import annotations

import pytest

from router.repl import test_tools
from router.repl.blob_store import BlobStore
from router.repl.test_tools import TestTools

SUITE = '''import unittest
from app import value

class ValueTests(unittest.TestCase):
    def test_value(self):
        self.assertEqual(value(), 1)

    def test_broken(self):
        self.assertEqual(value(), 2)
'''


@pytest.fixture(params=["app.py", "src/app.py"])
def tools(tmp_path, monkeypatch, request) -> TestTools:
    monkeypatch.setattr(test_tools, "_pytest_installed", lambda: False)
    root, folder = tmp_path / "project", tmp_path / "run"
    folder.mkdir()
    for name, text in {request.param: "def value():\n    return 1\n", "tests/__init__.py": "", "tests/unit/__init__.py": "",
                       "tests/unit/test_value.py": SUITE}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return TestTools(root, folder, BlobStore(folder / "blobs.db"))


FILE = "tests/unit/test_value.py"


@pytest.mark.parametrize("options, counts, scope", [
    ({"targets": [FILE]}, (1, 1), "selected"),
    ({"targets": ["tests.unit.test_value"]}, (1, 1), "selected"),
    ({"targets": [f"{FILE}::ValueTests::test_value"]}, (1, 0), "selected"),
    ({"targets": [FILE], "k": "not test_broken"}, (1, 0), "selected"),
    ({"targets": [FILE], "k": "broken"}, (0, 1), "selected"),
    ({}, (1, 1), "all"),
    ({"k": "test_value"}, None, "selected"),
])
def test_tests_run_with_unittest(tools, options, counts, scope) -> None:
    digest = tools.run(**options)
    assert digest.scope == scope and digest.errors == 0
    assert "pytest is not installed here" in digest.filtered_log
    if counts:
        assert (digest.passed, digest.failed) == counts


def test_a_tests_folder_without_init_is_found(tools) -> None:
    (tools.workspace / "tests/__init__.py").unlink()
    (tools.workspace / "tests/unit/test_value.py").rename(tools.workspace / "tests/test_value.py")
    digest = tools.run()
    assert (digest.passed, digest.failed, digest.errors) == (1, 1, 0)


def test_a_wrong_target_is_an_error_and_not_a_pass(tools) -> None:
    digest = tools.run(targets=["tests/unit/test_missing.py"])
    assert digest.passed == 0 and digest.errors
    with pytest.raises(ValueError):
        tools.run(targets=["../outside.py"])


def test_the_start_of_a_phase_names_the_runner(tools) -> None:
    assert tools.collect() == 0 and tools.detected_runner == "unittest"
    assert "uses unittest" in tools.last_collection_warning
