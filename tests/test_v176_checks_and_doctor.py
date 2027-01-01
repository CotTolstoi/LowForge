"""Checks that expect an exception, and the working copies that `lowforge doctor` lists."""
import tempfile

import pytest

from router import cli, doctor
from router.repl.session import _behavioral_contract_check

CALL = "import app\ntry:\n    app.validate(2)\n"


@pytest.mark.parametrize("code, counts", [
    (CALL + "except app.Invalid as e:\n    assert e.code == 'x', e.code\nelse:\n    raise AssertionError('no error')", True),
    (CALL + "except ValueError:\n    pass\nelse:\n    raise AssertionError('no error')", True),
    (CALL + "    raise AssertionError('no error')\nexcept (ValueError, TypeError):\n    pass", True),
    (CALL + "except ValueError as e:\n    assert e.args", False),  # passes when nothing is raised
    (CALL + "except ValueError:\n    pass", False),
    (CALL + "except Exception:\n    pass\nelse:\n    raise AssertionError('no error')", False),  # any mistake passes
    (CALL + "except:\n    pass\nelse:\n    raise AssertionError('no error')", False),
    (CALL + "    raise AssertionError('no error')\nexcept AssertionError:\n    pass", False),
    ("try:\n    int('x')\nexcept ValueError:\n    pass\nelse:\n    raise AssertionError", False),  # not the project's code
    ("def check():\n    " + CALL.replace("\n", "\n    ") + "except ValueError:\n        pass\n    else:\n        raise AssertionError", False),
])
def test_an_expected_exception_counts_as_a_check(code, counts):
    compile(code, "check", "exec")
    assert _behavioral_contract_check(code) is counts


def test_doctor_lists_kept_working_copies(tmp_path, monkeypatch):
    temp, cache = tmp_path / "tmp", tmp_path / "cache"
    for folder in (temp / "lfb-abc-unpublished", temp / "lfb-running", cache / "run1-unpublished", cache / "run2"):
        folder.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setattr(doctor, "ext4_runs_root", lambda: cache)
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: None)
    checks = {item["name"]: item for item in doctor.run_doctor(cwd=tmp_path, home=tmp_path)["checks"]}
    assert checks["unpublished_runs"]["detail"] == {
        "count": 2, "folders": sorted([str(temp / "lfb-abc-unpublished"), str(cache / "run1-unpublished")])}


def test_doctor_and_run_say_that_there_is_no_sandbox(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("LOWFORGE_REPL_IMAGE", raising=False)
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: "/bin/echo")  # a working docker
    checks = {item["name"]: item for item in doctor.run_doctor(cwd=tmp_path, home=tmp_path)["checks"]}
    assert checks["docker"]["status"] == "warn" and "no sandbox" in checks["docker"]["detail"]["message"]

    def stop(*_args, **_kwargs):
        raise ValueError("stop")

    monkeypatch.setattr("router.cli.run_headless", stop)
    config = tmp_path / "c.toml"
    config.write_text('[providers.p]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\n')
    command = ["run", str(tmp_path), "--goal", "t", "--config", str(config)]
    assert cli.main(command) == 2 and "no sandbox" in capsys.readouterr().err
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "image")
    assert cli.main(command) == 2 and "no sandbox" not in capsys.readouterr().err
