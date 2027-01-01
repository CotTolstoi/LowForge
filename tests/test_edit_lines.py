from pathlib import Path

from router.protocol import decode_answer
from router.providers import json_object
from router.repl.edit_apply import apply_batch, file_rev, seek_sequence
from router.repl.source_reader import _line_hash, read_files
from router.schemas import repl_tool_surface, tool_surface_digest
from router.workspace import Workspace


def _make_ws(tmp_path: Path, files_map: dict[str, str]) -> Workspace:
    src = tmp_path / "repo"
    src.mkdir()
    for rel, content in files_map.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return Workspace(src, tmp_path / "run")


def test_edit_lines_bottom_up_multi_hunk(tmp_path: Path) -> None:
    content = "\n".join([
        "def first():",
        "    return 1",
        "",
        "def second():",
        "    return 2",
        "",
        "def third():",
        "    return 3",
    ]) + "\n"
    ws = _make_ws(tmp_path, {"mod.py": content})
    rev = file_rev(content)

    # Provide hunks out of order; lower hunk expands from 1 line to 3 lines.
    res = apply_batch(
        ws,
        [{
            "type": "edit_lines",
            "path": "mod.py",
            "file_rev": rev,
            "edits": [
                {"start_line": 2, "end_line": 2, "new_lines": "    return 10"},
                {"start_line": 8, "end_line": 8, "new_lines": "    val = 30\n    val += 1\n    return val"},
            ],
        }],
    )
    assert res.committed == ["mod.py"]
    updated = (ws.work / "mod.py").read_text(encoding="utf-8")
    assert "def first():\n    return 10\n" in updated
    assert "def third():\n    val = 30\n    val += 1\n    return val\n" in updated


def test_edit_lines_stale_file_rev_returns_e_stale_checksum(tmp_path: Path) -> None:
    content = "x = 1\ny = 2\n"
    ws = _make_ws(tmp_path, {"mod.py": content})
    res = apply_batch(
        ws,
        [{
            "type": "edit_lines",
            "path": "mod.py",
            "file_rev": "deadbeef",
            "edits": [{"start_line": 1, "end_line": 1, "new_lines": "x = 99"}],
        }],
    )
    assert res.committed == []
    assert res.outcomes[0].code == "E_STALE_CHECKSUM"
    assert res.outcomes[0].fresh_window.startswith(f"rev:{file_rev(content)}")
    assert (ws.work / "mod.py").read_text(encoding="utf-8") == content


def test_edit_lines_rejects_overlapping_ranges(tmp_path: Path) -> None:
    content = "a = 1\nb = 2\nc = 3\n"
    ws = _make_ws(tmp_path, {"mod.py": content})
    res = apply_batch(
        ws,
        [{
            "type": "edit_lines",
            "path": "mod.py",
            "file_rev": file_rev(content),
            "edits": [
                {"start_line": 1, "end_line": 2, "new_lines": "a = 10"},
                {"start_line": 2, "end_line": 3, "new_lines": "c = 30"},
            ],
        }],
    )
    assert res.committed == []
    assert res.outcomes[0].code == "E_OVERLAP"
    assert (ws.work / "mod.py").read_text(encoding="utf-8") == content


def test_edit_lines_hash_anchors_validate_and_reject_mismatch(tmp_path: Path) -> None:
    content = "def alpha():\n    return 1\n"
    ws = _make_ws(tmp_path, {"mod.py": content})
    numbered = read_files(ws.work, ["mod.py"], line_style="hash")
    h1 = _line_hash("def alpha():")
    h2 = _line_hash("    return 1")
    assert f"1:{h1}|def alpha():" in numbered
    assert f"2:{h2}|    return 1" in numbered

    bad = apply_batch(
        ws,
        [{
            "type": "edit_lines",
            "path": "mod.py",
            "edits": [{"start_line": 2, "end_line": 2, "start_hash": "00", "end_hash": h2, "new_lines": "    return 2"}],
        }],
    )
    assert bad.outcomes[0].code == "E_STALE_CHECKSUM"
    assert f"2:{h2}|    return 1" in bad.outcomes[0].fresh_window

    good = apply_batch(
        ws,
        [{
            "type": "edit_lines",
            "path": "mod.py",
            "edits": [{"start_line": 2, "end_line": 2, "start_hash": h2, "end_hash": h2, "new_lines": "    return 2"}],
        }],
    )
    assert good.committed == ["mod.py"]
    assert "    return 2" in (ws.work / "mod.py").read_text(encoding="utf-8")


def test_seek_sequence_four_levels_and_fail_closed_no_fuzzy() -> None:
    # Level 1: exact
    src1 = "def f():\n    return 1\n"
    r1 = seek_sequence(src1, "    return 1")
    assert r1.status == "matched" and r1.level == "exact"

    # Level 2: trailing_ws
    src2 = "def f():   \n    return 1\t \n"
    r2 = seek_sequence(src2, "def f():\n    return 1\n")
    assert r2.status == "matched" and r2.level == "trailing_ws"
    assert src2[: r2.start] + "def g():\n    return 2\n" + src2[r2.end :] == "def g():\n    return 2\n"

    # Level 3: trimmed
    src3 = "def f():\n        return 1\n"
    r3 = seek_sequence(src3, "  def f():\nreturn 1")
    assert r3.status == "matched" and r3.level == "trimmed"

    # Level 4: unicode
    src4 = "msg = 'hello'  # note - ok\n"
    r4 = seek_sequence(src4, "msg = \u2018hello\u2019  # note \u2014 ok")
    assert r4.status == "matched" and r4.level == "unicode"

    # Fail-closed on ambiguity at exact or trimmed levels
    dup = "    x = 1\n    y = 2\n    x = 1\n"
    r_ambig = seek_sequence(dup, "x = 1")
    assert r_ambig.status == "ambiguous" and r_ambig.count == 2

    # Fail-closed on fuzzy/near-miss (no fuzzy matching)
    r_fuzzy = seek_sequence("def compute_value(x):\n    return x + 1\n", "def compute_val(x):\n    return x + 1\n")
    assert r_fuzzy.status == "no_match"


def test_edit_lines_protocol_op_alias_and_4_tool_surface(tmp_path: Path) -> None:
    decoded = decode_answer(
        '{"actions":[{"op":"edit_lines","path":"mod.py","edits":[{"start_line":1,"end_line":1,"new_lines":"x = 2"}]}],"finish":false}',
        json_object,
    )
    assert decoded["actions"][0]["type"] == "edit_lines"
    surface = repl_tool_surface()
    assert [t["function"]["name"] for t in surface] == ["read_files", "submit_actions", "py_repl", "py_poll"]
    assert len(tool_surface_digest()) == 64


def test_line_numbers_mean_the_file_before_the_batch(tmp_path: Path) -> None:
    source = "import os\n" + "".join(f"v{n} = {n}\n" for n in range(2, 9))
    ws = _make_ws(tmp_path, {"named.py": source, "plain.py": source, "twice.py": source})
    text = {"type": "edit", "old": "import os\n", "new": "import os\nimport re\nimport sys\n"}

    def lines(number: int, new: str, rev: str | None = None) -> dict:
        return {"type": "edit_lines", "file_rev": rev, "edits": [{"start_line": number, "end_line": number, "new_lines": new}]}

    result = apply_batch(ws, [
        {**text, "path": "named.py"}, {**lines(5, "v5 = 50", file_rev(source)), "path": "named.py"},
        {**text, "path": "plain.py"}, {**lines(5, "v5 = 50"), "path": "plain.py"},
        {**lines(2, "v2 = 2\nw = 0"), "path": "twice.py"}, {**lines(5, "v5 = 50"), "path": "twice.py"},
    ])
    assert result.failed == []
    wanted = source.replace("v5 = 5\n", "v5 = 50\n")
    with_text = wanted.replace(text["old"], text["new"])
    assert [(ws.work / name).read_text(encoding="utf-8") for name in ("named.py", "plain.py", "twice.py")] == [
        with_text, with_text, wanted.replace("v2 = 2\n", "v2 = 2\nw = 0\n")]


def test_line_numbers_first_keeps_empty_edits_non_string_rev_and_positions(tmp_path: Path) -> None:
    source = "import os\n" + "".join(f"v{n} = {n}\n" for n in range(2, 9))
    ws = _make_ws(tmp_path, {"empty.py": source, "non_str.py": source, "pos.py": source})

    def lines(number: int, new: str, rev: object = None) -> dict:
        return {"type": "edit_lines", "file_rev": rev, "edits": [{"start_line": number, "end_line": number, "new_lines": new}]}

    result = apply_batch(ws, [
        {**lines(5, "v5 = 50"), "path": "empty.py"},
        {"type": "edit_lines", "path": "empty.py", "edits": []},
        {**lines(2, "v2 = 20", 123), "path": "non_str.py"},
        {**lines(5, "v5 = 50"), "path": "non_str.py"},
        {"type": "edit", "path": "pos.py", "old": "missing\n", "new": "x\n"},
        {**lines(5, "v5 = 50"), "path": "pos.py"},
    ])
    by_path = {o.path: o for o in result.outcomes}
    assert by_path["empty.py"].status == "failed" and by_path["empty.py"].code == "E_INVALID"
    assert (ws.work / "empty.py").read_text(encoding="utf-8") == source
    assert by_path["non_str.py"].status == "ok"
    assert (ws.work / "non_str.py").read_text(encoding="utf-8") == source.replace("v2 = 2\n", "v2 = 20\n").replace("v5 = 5\n", "v5 = 50\n")
    assert by_path["pos.py"].status == "failed" and "Change 1 of 2" in by_path["pos.py"].suggestion
