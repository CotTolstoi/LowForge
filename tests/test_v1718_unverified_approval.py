"""With `publish_approval`, the user is also asked about a finished change that the final checks did not confirm."""
import pytest

from router import engine as engine_module
from router.engine import Engine
from test_v174_run_lifecycle import APP, FINISH, PATCH, PYTEST, SUITE, drive  # noqa: F401


@pytest.mark.parametrize("approve", [True, False])
def test_the_user_decides_about_an_unconfirmed_change(drive, monkeypatch, approve):  # noqa: F811
    original, asked = engine_module.validate_project, []
    monkeypatch.setattr(engine_module, "validate_project", lambda data, folder: {**original(data, folder), "publish_approval": True})

    def decide(self, run, workspace, stop, log, real=Engine._publication_allowed):
        asked.append((workspace.text("app.py"), run.get("publication_warnings")))
        self.publication_approved = approve
        self.publication_decision.set()
        return real(self, run, workspace, stop, log)

    monkeypatch.setattr(Engine, "_publication_allowed", decide)
    result = drive([PATCH, SUITE, *[FINISH] * 3], {"tests/test_a.py": "import a_missing_package\n"}, commands=PYTEST)
    assert len(asked) == 1 and "return 2" in asked[0][0] and isinstance(asked[0][1], list)
    assert result.run["status"] == ("done" if approve else "stopped")
    if approve:
        assert "return 2" in result.app and result.run["verification_status"] == "unverified"
    else:
        assert result.app == APP and result.run["unpublished_changes"] == ["app.py"]


def test_an_interrupted_question_keeps_the_summary(drive, monkeypatch):  # noqa: F811
    original, seen = engine_module.validate_project, []
    monkeypatch.setattr(engine_module, "validate_project", lambda data, folder: {**original(data, folder), "publish_approval": True})
    monkeypatch.setattr(Engine, "_publication_allowed", lambda self, run, *_: seen.append(run.get("summary")))
    drive([PATCH, SUITE, *[FINISH] * 3], {"tests/test_a.py": "import a_missing_package\n"}, commands=PYTEST)
    assert seen and seen[0]  # asked again after a restart, LowForge only has what is stored here
