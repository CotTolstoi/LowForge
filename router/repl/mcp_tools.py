"""Progressive disclosure of the host's allowlisted MCP tools."""
from typing import Any, cast

from .lsp_tools import Rpc


class McpTools:
    def __init__(self, rpc: Rpc):
        self.rpc = rpc

    def search(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        return cast(list[dict[str, str]], self.rpc.call("mcp.search", query=query, limit=limit))

    def describe(self, tool_name: str) -> dict[str, Any]:
        return cast(dict[str, Any], self.rpc.call("mcp.describe", tool_name=tool_name))

    def call(self, tool_name: str, **kwargs: Any) -> Any:
        return self.rpc.call("mcp.call", tool_name=tool_name, arguments=kwargs)
