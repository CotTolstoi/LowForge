"""Session-local storage for complete tool output."""
from __future__ import annotations

import json
import builtins
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


class BlobStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS blobs (
                blob_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, turn_id TEXT NOT NULL,
                char_len INTEGER NOT NULL, line_count INTEGER NOT NULL,
                meta_json TEXT NOT NULL, content TEXT NOT NULL)""")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _id(value: int) -> str:
        return f"b{value:02d}"

    def put(self, content: str, *, kind: str, turn_id: str,
            meta: dict[str, Any] | None = None) -> str:
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "INSERT INTO blobs(kind,turn_id,char_len,line_count,meta_json,content) VALUES (?,?,?,?,?,?)",
                (kind, turn_id, len(content), len(content.splitlines()), json.dumps(meta or {}), content),
            )
            row_id = cursor.lastrowid
            if row_id is None:
                raise RuntimeError("SQLite did not assign a blob ID")
            return self._id(row_id)

    def list(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT blob_id,kind,turn_id,char_len,line_count,meta_json FROM blobs ORDER BY blob_id")
            return [{"blob_id": self._id(i), "kind": kind, "turn_id": turn,
                     "char_len": chars, "line_count": lines, "meta": json.loads(meta)}
                    for i, kind, turn, chars, lines, meta in rows]

    def ids_for_turn(self, turn_id: str) -> builtins.list[str]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT blob_id FROM blobs WHERE turn_id=? ORDER BY blob_id", (turn_id,))
            return [self._id(row[0]) for row in rows]

    def _content(self, blob_id: str) -> str:
        if not re.fullmatch(r"b[0-9]{2,18}", blob_id):
            raise ValueError("Invalid blob ID")
        with closing(self._connect()) as db:
            row = db.execute("SELECT content FROM blobs WHERE blob_id=?", (int(blob_id[1:]),)).fetchone()
        if row is None:
            raise KeyError(blob_id)
        return str(row[0])

    def slice(self, blob_id: str, start_line: int = 1, end_line: int = 100) -> str:
        if start_line < 1 or end_line < start_line:
            raise ValueError("Expected a positive, ordered line range")
        return "\n".join(self._content(blob_id).splitlines()[start_line - 1:end_line])

    def grep(self, blob_id: str, pattern: str, ctx: int = 2,
             max_hits: int = 30) -> builtins.list[dict[str, Any]]:
        if not 0 <= ctx <= 20 or not 1 <= max_hits <= 100:
            raise ValueError("Invalid grep limits")
        regex = re.compile(pattern)
        lines = self._content(blob_id).splitlines()
        hits = []
        for index, line in enumerate(lines):
            if regex.search(line):
                start = max(0, index - ctx)
                hits.append({"line": index + 1, "start_line": start + 1,
                             "text": "\n".join(lines[start:index + ctx + 1])})
                if len(hits) == max_hits:
                    break
        return hits

    def json(self, blob_id: str) -> Any:
        return json.loads(self._content(blob_id))
