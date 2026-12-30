import sys

import pytest


@pytest.fixture(autouse=True)
def import_state():
    """Tests that run the sandbox in this process leave their project on sys.path, and its "tests" package hides ours."""
    path, own = list(sys.path), sys.modules.get("tests")
    yield
    sys.path[:] = path
    if sys.modules.get("tests") is not own:
        sys.modules.pop("tests", None)
        if own is not None:
            sys.modules["tests"] = own
