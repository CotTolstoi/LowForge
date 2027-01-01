"""A project that cannot be imported in the sandbox at all: the change is not to blame, and must not be lost."""
import pytest

from test_v174_run_lifecycle import FINISH, SUITE, drive, edit, submit  # noqa: F401

APP = "import package_that_is_missing\n\n\ndef value():\n    return 1\n"
CHANGE = submit(edit("return 1", "return 2"))


@pytest.mark.parametrize("steps", [[FINISH] * 9, [("text", "value() returns 2 now. Tests cannot run here.")] * 9])
def test_a_change_to_a_project_that_could_not_be_imported_before_is_delivered(drive, steps):  # noqa: F811
    result = drive([CHANGE, SUITE, *steps], {"app.py": APP})
    assert result.run["status"] == "done" and "return 2" in result.app
    assert result.run["verification_status"] == "unverified"
    assert not any("Smoke imports failed" in request for request in result.requests)


@pytest.mark.parametrize("app, change", [
    ("def value():\n    return 1\n", edit("def value", "import package_that_is_missing\n\n\ndef value")),
    (APP, edit("import package", "import another_package\nimport package")),
])
def test_a_change_that_breaks_the_import_itself_is_refused_and_ends_unverified(drive, app, change):  # noqa: F811
    result = drive([submit(change), *[FINISH] * 9], {"app.py": app, "tests/test_a.py": "# no tests\n"})
    assert "Smoke imports failed" in result.requests[2]
    assert result.run["status"] == "done" and result.run["verification_status"] == "unverified"
    assert "Smoke imports failed" in result.run["verification_evidence"]["finish_refusal"]


def test_a_second_file_breaking_with_the_same_error_is_refused_and_ends_unverified(drive):  # noqa: F811
    files = {"app.py": APP, "other.py": "def other():\n    return 1\n"}
    change = submit(edit("return 1", "return 2"), edit("def other", "import package_that_is_missing\n\n\ndef other", "other.py"))
    result = drive([change, *[FINISH] * 9], files)
    assert "Smoke imports failed" in result.requests[2]
    assert result.run["status"] == "done" and result.run["verification_status"] == "unverified"
    assert "Smoke imports failed" in result.run["verification_evidence"]["finish_refusal"]


def test_a_new_file_with_the_same_missing_package_is_refused_and_ends_unverified(drive):  # noqa: F811
    change = submit(edit("return 1", "return 2"), {"type": "write", "path": "extra.py", "content": "import package_that_is_missing\n"})
    result = drive([change, *[FINISH] * 9], {"app.py": APP})
    assert "Smoke imports failed" in result.requests[2]
    assert result.run["status"] == "done" and result.run["verification_status"] == "unverified"


def test_a_timeout_is_not_treated_as_a_matching_old_error(monkeypatch):
    from types import SimpleNamespace
    from router.repl import regression

    class Box:
        def request(self, op, **kwargs):
            return {"status": "ok", "stdout": '{"app.py": "timeout"}\n'}

    session = SimpleNamespace(container=Box())
    workspace = SimpleNamespace(before={"app.py": APP})
    assert not regression.imports_failed_before(session, workspace, "r1", ["app.py"])


def test_smoke_imports_failing_before_records_evidence_and_stays_unverified(drive, monkeypatch):  # noqa: F811
    from router.verification import Verification

    monkeypatch.setattr(Verification, "run_all", lambda *a, **k: (True, "ok"))
    check = ("py_repl", {"code": "import sys, types\nsys.modules['package_that_is_missing'] = types.ModuleType('m')\nimport app\nassert app.value() == 2"})
    result = drive([CHANGE, check, SUITE, *[FINISH] * 4], {"app.py": APP})
    assert result.run["status"] == "done"
    assert result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"].get("smoke_imports_failed_before") is True
