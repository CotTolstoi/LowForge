"""Capture raw replies from a real LowForge Docker REPL on a disposable fixture."""
from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from router.repl.ingress import SOFT_LIMIT_CHARS
from router.repl.session import Session


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="lowforge-repl:1.6-wsl")
    parser.add_argument("--skills", type=Path, required=True)
    parser.add_argument("--raw-output", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="lf-runtime-proof-") as temp:
        root = Path(temp)
        workspace = root / "work"
        workspace.mkdir()
        (workspace / "test_fixture.py").write_text(
            "def common_failure():\n"
            "    assert False, 'shared failure'\n\n"
            "def test_one():\n    common_failure()\n\n"
            "def test_two():\n    common_failure()\n",
            encoding="utf-8",
        )
        session = Session(workspace, root / "repl", args.image, args.skills, [], {}, 10)
        responses = {}
        try:
            session.start()
            session.sandbox_ready()
            commands = [
                "lf.skills.list()",
                'len(lf.skills.load("monolith_refactor"))',
                'lf.skills.load("../etc/passwd")',
                'print("x" * 6000)',
                'from pathlib import Path; Path("/workspace/proof-write.txt").write_text("probe")',
                "lf.test.run()",
            ]
            for code in commands:
                responses[code] = session.container.request("exec", code=code, workspace_rev="proof-rev")
            overflow = responses[commands[3]]
            with closing(sqlite3.connect(session.blobs.path)) as db:
                stored = db.execute("SELECT blob_id, kind, char_len, content FROM blobs WHERE blob_id=1").fetchone()
            stdout = overflow["stdout"]
            assert stored is not None and stored == (1, "stdout", 6001, ("x" * 6000) + "\n")
            overflow_evidence = {
                "db": session.blobs.path.name, "blob_id": overflow["blobs_created"][0],
                "sqlite_kind": stored[1], "sqlite_char_len": stored[2],
                "returned_stdout_chars": len(stdout), "soft_limit_chars": SOFT_LIMIT_CHARS,
                "marker": stdout.splitlines()[1],
            }
            assert overflow_evidence["blob_id"] == "b01" and len(stdout) <= SOFT_LIMIT_CHARS
            assert responses[commands[2]]["error"]["type"] == "ValueError"
            write_error = responses[commands[4]]["error"]
            assert write_error["type"] == "OSError" and "Read-only file system" in write_error["message"]
            assert not (workspace / "proof-write.txt").exists()
            digest = responses[commands[5]]["test_digests"][0]
            assert digest["failed"] == 2 and digest["errors"] == 0
            assert len(digest["failure_groups"]) == 1 and digest["failure_groups"][0]["count"] == 2
            args.raw_output.write_text(json.dumps({"responses": responses, "overflow_evidence": overflow_evidence,
                                                   "workspace_file_exists": False}, indent=2), encoding="utf-8")
            for code in commands:
                reply = responses[code]
                print(code)
                if code == commands[3]:
                    print(json.dumps(overflow_evidence))
                elif reply["error"]:
                    print(json.dumps({k: reply["error"][k] for k in ("type", "message")}))
                elif "test_digests" in reply:
                    print(json.dumps(reply["test_digests"][0], indent=2))
                else:
                    print(reply["stdout"], end="")
            print("workspace_file_exists=false")
        finally:
            session.close()


if __name__ == "__main__":
    main()
