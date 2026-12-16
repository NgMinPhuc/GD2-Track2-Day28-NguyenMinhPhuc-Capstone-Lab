"""Minimal MCP streamable-HTTP client: initialize -> initialized -> tools/call, with the session id.

The MCP servers are stateful (they reject tools/call without Mcp-Session-Id), so callers must handshake first.
Auth: the caller's bearer JWT is forwarded; each server re-verifies it.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

PROTOCOL_VERSION = "2025-03-26"


class McpHttpError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def _headers(token: str, session_id: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if session_id:
        h["Mcp-Session-Id"] = session_id
        h["MCP-Protocol-Version"] = PROTOCOL_VERSION
    return h


def _parse(resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code in (401, 403):
        raise McpHttpError("forbidden", resp.status_code)
    if resp.status_code >= 400:
        raise McpHttpError(f"HTTP {resp.status_code}: {resp.text[:200]}", resp.status_code)
    if "text/event-stream" in resp.headers.get("content-type", ""):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise McpHttpError("empty event stream")
    return resp.json()


def _init_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "initialize",
        "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "day28-client", "version": "1.0"}},
    }


def _call_payload(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "tools/call", "params": {"name": tool, "arguments": args}}


_INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _unwrap(data: dict[str, Any], tool: str) -> Any:
    if "error" in data:
        raise McpHttpError(str(data["error"].get("message", "MCP error"))[:300])
    result = data.get("result", {})
    if result.get("isError"):
        text = " ".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
        low = text.lower()
        if "403" in text or "not permitted" in low or "forbidden" in low:
            raise McpHttpError("forbidden", 403)
        raise McpHttpError(text[:300] or f"{tool} failed")
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    text = " ".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
    try:
        return json.loads(text)
    except ValueError:
        return text


async def call_tool(url: str, token: str, tool: str, args: dict[str, Any], timeout: float = 30.0) -> Any:
    async with httpx.AsyncClient(timeout=timeout) as c:
        init = await c.post(url, json=_init_payload(), headers=_headers(token))
        _parse(init)
        sid = init.headers.get("mcp-session-id")
        await c.post(url, json=_INITIALIZED, headers=_headers(token, sid))
        resp = await c.post(url, json=_call_payload(tool, args), headers=_headers(token, sid))
        return _unwrap(_parse(resp), tool)


def call_tool_sync(url: str, token: str, tool: str, args: dict[str, Any], timeout: float = 30.0) -> Any:
    with httpx.Client(timeout=timeout) as c:
        init = c.post(url, json=_init_payload(), headers=_headers(token))
        _parse(init)
        sid = init.headers.get("mcp-session-id")
        c.post(url, json=_INITIALIZED, headers=_headers(token, sid))
        resp = c.post(url, json=_call_payload(tool, args), headers=_headers(token, sid))
        return _unwrap(_parse(resp), tool)
