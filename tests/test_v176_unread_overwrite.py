"""A write must not silently replace an existing file that the agent has never seen."""
import pytest

from router.repl.edit_apply import apply_batch
from router.repl.session import ServedFileRegistry
from router.workspace import Workspace


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo/notes.md").write_text("old notes\n", encoding="utf-8")
    (tmp_path / "repo/empty.md").write_text("", encoding="utf-8")
    return Workspace(tmp_path / "repo", tmp_path / "run")


def write(path="notes.md", **extra):
    return {"type": "write", "path": path, "content": "new\n", **extra}


def text(ws, path="notes.md"):
    return (ws.work / path).read_text(encoding="utf-8")


@pytest.mark.parametrize("action", [write(), write(type="write_chunk", offset_bytes=0)])
def test_first_blind_overwrite_is_refused_and_shows_the_file(ws, action):
    seen = ServedFileRegistry()
    first = apply_batch(ws, [action, write("new.md")], registry=seen)
    assert first.failed == ["notes.md"] and first.committed == ["new.md"] and text(ws) == "old notes\n"
    outcome = next(item for item in first.outcomes if item.path == "notes.md")
    assert outcome.code == "E_EXISTS" and outcome.retryable and "old notes" in outcome.fresh_window
    assert apply_batch(ws, [action], registry=seen).committed == ["notes.md"] and text(ws) == "new\n"


def test_other_writes_are_not_affected(ws):
    seen = ServedFileRegistry()
    assert apply_batch(ws, [write("empty.md"), write("new.md")], registry=seen).failed == []
    assert apply_batch(ws, [write("new.md", content="again\n")], registry=seen).committed == ["new.md"]  # its own file
    seen.register("notes.md", "sha", "rev", 1, [(1, 1)], 0, "old notes\n")
    assert apply_batch(ws, [write()], registry=seen).committed == ["notes.md"]  # it was read


def test_an_edit_followed_by_a_write_in_one_batch_is_allowed(ws):
    actions = [{"type": "edit", "path": "notes.md", "old": "old notes", "new": "x"}, write()]
    assert apply_batch(ws, actions, registry=ServedFileRegistry()).committed == ["notes.md"]
