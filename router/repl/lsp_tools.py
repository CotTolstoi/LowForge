"""Container-side client for permitted LSP operations."""
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from .wire import exchange


class Rpc:
    def __init__(self, path: Path):
        self.path = path
        self.turn_id = ""

    def call(self, op: str, **args: Any) -> Any:
        response = exchange(self.path, {"req_id": uuid4().hex, "turn_id": self.turn_id,
                                        "op": op, "args": args}, timeout=25)
        if response.get("error"):
            raise RuntimeError(f"Host RPC failed for {op}: {response['error']}")
        return response["result"]


class LspTools:
    def __init__(self, rpc: Rpc):
        self.rpc = rpc

    def diagnostics(self, paths: list[str] | None = None) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self.rpc.call("lsp.diagnostics", paths=paths))

    def refs(self, path: str, line: int, col: int) -> Any:
        return self.rpc.call("lsp.refs", path=path, line=line, col=col)

    def definition(self, path: str, line: int, col: int) -> Any:
        return self.rpc.call("lsp.definition", path=path, line=line, col=col)
