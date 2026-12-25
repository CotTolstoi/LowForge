"""Allowlisted host operations available to the isolated REPL."""
from __future__ import annotations

import contextlib
import json
import socketserver
import threading
from pathlib import Path
from typing import Any, cast

from .. import lsp, mcp
from ..workspace import safe
from .blob_store import BlobStore
from .ingress import admit
from .wire import encode, read_frame


class HostRpcServer:
    def __init__(self, path: Path, workspace: Path, servers: list[dict[str, Any]],
                 language_servers: dict[str, Any], blobs: BlobStore):
        self.path = path
        self.workspace = workspace
        self.servers = servers
        self.language_servers = language_servers
        self.blobs = blobs
        self.server: socketserver.ThreadingUnixStreamServer | None = None

    def _find_tools(self) -> list[tuple[str, dict[str, Any]]]:
        tools: list[tuple[str, dict[str, Any]]] = []
        for server in self.servers:
            if not server.get("enabled", True):
                continue
            with mcp.Client(server, self.workspace) as client:
                tools.extend((server["name"], tool) for tool in
                             mcp.visible_tools(client.list_tools(), server["allowed_tools"], 50000))
        return tools

    def _lsp(self, op: str, args: dict[str, Any]) -> Any:
        if op == "lsp.diagnostics":
            paths = args.get("paths")
            if paths is None:
                paths = [name for name in self.workspace.rglob("*.py") if name.is_file()]
                paths = [str(path.relative_to(self.workspace)) for path in paths[:40]]
            if not isinstance(paths, list) or len(paths) > 40:
                raise ValueError("Diagnostics expects up to 40 workspace paths")
            return [item for path in paths for item in self._diagnostics(path)]
        path = args["path"]
        line, col = args["line"], args["col"]
        if type(line) is not int or line < 1 or type(col) is not int or col < 0:
            raise ValueError("LSP positions use a one-based line and zero-based column")
        return self._query(path, "references" if op == "lsp.refs" else "definition",
                           line=line, character=col).get("locations")

    def _query(self, path: str, operation: str, **options: Any) -> dict[str, Any]:
        source = safe(self.workspace, path)
        suffix = source.suffix.lower()
        language = "python" if suffix == ".py" else "typescript" if suffix in {".js", ".jsx", ".ts", ".tsx"} else ""
        command = self.language_servers.get(language)
        if not command or not source.is_file():
            return {}
        return cast(dict[str, Any], lsp.query(command, self.workspace, source, operation, language,
                                              raw=True, **options))

    def _diagnostics(self, path: str) -> list[dict[str, Any]]:
        rows = self._query(path, "document_symbols").get("diagnostics", [])
        return [{"path": path, "severity": row["severity"], "range": row.get("range"),
                "message": str(row.get("message", ""))[:500]} for row in rows
                if isinstance(row, dict) and row.get("severity") in (1, 2)]

    def dispatch(self, op: str, args: dict[str, Any], turn: str) -> Any:
        if op in {"lsp.diagnostics", "lsp.refs", "lsp.definition"}:
            return self._lsp(op, args)
        if op == "mcp.search":
            query, limit = args["query"], args.get("limit", 5)
            if not isinstance(query, str) or len(query) > 200 or type(limit) is not int or not 1 <= limit <= 20:
                raise ValueError("Invalid MCP search")
            terms = query.casefold().split()
            return [{"name": f'{server}/{tool["name"]}', "description": tool["description"]}
                    for server, tool in self._find_tools()
                    if all(term in (tool["name"] + " " + tool["description"]).casefold() for term in terms)][:limit]
        if op in {"mcp.describe", "mcp.call"}:
            name = args["tool_name"]
            server, _, tool_name = name.partition("/")
            if not server or not tool_name:
                raise ValueError("Use the exact server/tool name returned by lf.mcp.search")
            if op == "mcp.describe":
                for server_name, tool in self._find_tools():
                    if server_name == server and tool["name"] == tool_name:
                        return tool
                raise ValueError("MCP tool is unavailable or not allowed")
            value = mcp.call(self.servers, self.workspace, server, tool_name, args["arguments"], raw=True)
            text = json.dumps(value, ensure_ascii=False, allow_nan=False)
            prepared = admit(text, self.blobs, kind="mcp", turn_id=turn)
            return value if prepared.blob_id is None else {"blob_id": prepared.blob_id, "preview": prepared.text}
        raise ValueError("Host RPC operation is not allowed")

    def start(self) -> None:
        path = self.path
        path.unlink(missing_ok=True)
        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(3)
                request: dict[str, Any] = {}
                try:
                    request = read_frame(self.rfile)
                    result = owner.dispatch(request["op"], request["args"], str(request.get("turn_id", "")))
                    frame = encode({"req_id": request.get("req_id"), "result": result})
                except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
                    frame = encode({"req_id": request.get("req_id"), "error": type(error).__name__})
                with contextlib.suppress(OSError):  # the sandbox stopped waiting while this process was suspended
                    self.wfile.write(frame)

        self.server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
        self.server.daemon_threads = True  # close() must not wait for an idle client connection
        path.chmod(0o600)
        threading.Thread(target=self.server.serve_forever, daemon=True, name="lf-host-rpc").start()

    def close(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.path.unlink(missing_ok=True)
