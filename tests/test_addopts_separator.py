from router.repl.pytest_addopts import addopts_without_missing_plugins


def test_the_separator_before_no_targets_is_not_the_users_option(tmp_path):
    ini = tmp_path / "pytest.ini"
    ini.write_text("[pytest]\naddopts = --cov=pkg -ra\n", encoding="utf-8")
    output = f"__main__.py: error: unrecognized arguments: --cov=pkg --\n  inifile: {ini}\n"
    assert addopts_without_missing_plugins(output, ["-q", "--"]) == "-ra"
