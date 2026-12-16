from __future__ import annotations

from typing import Any

from services.shared.mcp_http import McpHttpError, call_tool

from .config import MCP_TOOL_SERVER, mcp_url


class ToolError(Exception):
    """A backend tool returned an error (message is safe to show the model)."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


async def call_mcp_tool(tool: str, args: dict[str, Any], token: str, client: Any = None) -> Any:
    """Call a tool on the right MCP server, forwarding the caller's JWT (each server re-verifies it)."""
    clean = {k: v for k, v in args.items() if v is not None}
    try:
        return await call_tool(mcp_url(MCP_TOOL_SERVER[tool]), token, tool, clean)
    except McpHttpError as exc:
        if exc.status_code in (401, 403):
            raise ToolError(f"TỪ CHỐI: không đủ quyền gọi {tool}", exc.status_code) from exc
        raise ToolError(f"Công cụ {tool} lỗi: {exc}"[:300]) from exc
