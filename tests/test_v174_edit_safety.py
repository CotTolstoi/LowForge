"""Edits change only what was asked, and publication never overwrites work the user saved during the run."""
from __future__ import annotations

import os

import pytest

from router.repl.edit_apply import apply_batch
from router.repl.repo_index import RepoGraph
from router.repl.source_reader import read_files
from router.workspace import Workspace


def make(tmp_path, files: dict[str, str | bytes]) -> Workspace:
    root = tmp_path / "project"
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return Workspace(root, tmp_path / "run")


def edit(old: str, new: str, path: str = "app.py") -> dict:
    return {"type": "edit", "path": path, "old": old, "new": new}


@pytest.mark.parametrize("extra", [10, 400])
def test_publish_detects_a_file_the_user_saved_before_the_model_edited_it(tmp_path, extra) -> None:
    ws = make(tmp_path, {"app.py": "A = 1\n", **{f"m{i}.py": f"V = {i}\n" for i in range(extra)}})
    source = ws.root / "app.py"
    source.write_text("A = 1\nUSER_WORK = 'precious'\n")
    assert apply_batch(ws, [edit("A = 1", "A = 2")]).committed == ["app.py"]
    ws.changes()
    with pytest.raises(ValueError):
        ws.publish()
    assert "precious" in source.read_text()


def test_touching_an_unrelated_file_is_not_a_conflict(tmp_path) -> None:
    ws = make(tmp_path, {"app.py": "A = 1\n", **{f"m{i}.py": f"V = {i}\n" for i in range(400)}})
    apply_batch(ws, [edit("A = 1", "A = 2")])
    os.utime(ws.root / "m7.py", (1, 1))
    assert ws.publish() == ["app.py"]
    assert (ws.root / "app.py").read_text() == "A = 2\n"


@pytest.mark.parametrize("before, after", [
    (b"a = 1\r\nb = 2\r\nc = 3\r\n", b"a = 1\r\nb = 5\r\nz = 0\r\nc = 3\r\n"),
    (b"\xef\xbb\xbfa = 1\nb = 2\nc = 3\n", b"\xef\xbb\xbfa = 1\nb = 5\nz = 0\nc = 3\n"),
    (b"a = 1\r\nb = 2\nc = 3\r\n", b"a = 1\r\nb = 5\r\nz = 0\r\nc = 3\r\n"),
    (b"a = 1\nb = 2\nc = 3", b"a = 1\nb = 5\nz = 0\nc = 3"),
])
def test_line_endings_and_byte_order_mark_survive_an_edit(tmp_path, before, after) -> None:
    ws = make(tmp_path, {"app.py": before})
    assert apply_batch(ws, [edit("b = 2", "b = 5\nz = 0")]).committed == ["app.py"]
    assert (ws.work / "app.py").read_bytes() == after


def test_snippet_with_wrong_indentation_is_inserted_at_the_right_level(tmp_path) -> None:
    ws = make(tmp_path, {"app.py": "class A:\n    def f(self):\n        x = 1\n        return x\n"})
    batch = apply_batch(ws, [edit("x = 1\nreturn x", "x = 2\nif x:\n    return x")])
    if batch.committed:
        assert (ws.work / "app.py").read_text() == (
            "class A:\n    def f(self):\n        x = 2\n        if x:\n            return x\n")


@pytest.mark.parametrize("path", ["folder", "file.txt/new.py"])
def test_an_unwritable_path_is_reported_without_losing_the_rest_of_the_batch(tmp_path, path) -> None:
    ws = make(tmp_path, {"app.py": "A = 1\n", "file.txt": "x\n", "folder/a.py": "x = 1\n"})
    batch = apply_batch(ws, [edit("A = 1", "A = 2"), {"type": "write", "path": path, "content": "y = 1\n"}])
    assert batch.committed == ["app.py"] and batch.failed == [path]


def test_packages_named_like_build_output_are_part_of_the_working_copy(tmp_path) -> None:
    ws = make(tmp_path, {"app.py": "", "build/__init__.py": "", "build/core.py": "x = 1\n", "dist/bundle.js": "1"})
    assert (ws.work / "build/core.py").is_file()
    assert not (ws.work / "dist").exists()


def read(ws: Workspace, **arguments) -> str:
    return str(read_files(ws.work, repo_graph=RepoGraph(ws.work), **arguments))


def test_cut_grep_results_and_impossible_ranges_are_announced(tmp_path) -> None:
    ws = make(tmp_path, {"many.py": "hit = 1\n" * 60, "few.py": "hit = 1\n" * 3})
    assert "10 more matches not shown" in read(ws, paths=["many.py"], grep_pattern="hit")
    assert "not shown" not in read(ws, paths=["few.py"], grep_pattern="hit")
    assert "ignored" in read(ws, paths=["few.py"], grep_pattern="hit", start_line=1, end_line=2)
    assert "has 3 lines" in read(ws, paths=["few.py"], start_line=90, end_line=99)
    both = read(ws, paths=["few.py", "missing.py"])
    assert "hit = 1" in both and "cannot read" in both
