from __future__ import annotations

from collections.abc import Iterable

from prometheus_client import Counter

from services.shared.auth import (
    AuthError,
    Claims,
    extract_bearer_token,
    require_role,
    verify_token,
)

TOOL_DENIED_COUNTER = Counter(
    "day28_agent_tool_denied_total",
    "Total number of tool calls denied by RBAC",
    ["tool", "role"],
)

MCP_CALLS_COUNTER = Counter(
    "day28_mcp_calls_total",
    "Total number of MCP tool calls",
    ["server", "tool", "outcome"],
)

A2A_TASKS_COUNTER = Counter(
    "day28_a2a_tasks_total",
    "Total number of A2A research-agent tasks",
    ["outcome"],
)


def authorize_mcp_call(
    auth_header: str | None,
    tool: str,
    allowed_roles: Iterable[str],
    secret: str | None = None,
) -> Claims:
    """Verify bearer JWT and enforce tool RBAC, counting denied calls."""
    token = extract_bearer_token(auth_header)
    claims = verify_token(token, secret=secret)
    try:
        require_role(claims, allowed_roles)
    except AuthError:
        TOOL_DENIED_COUNTER.labels(tool=tool, role=claims.role).inc()
        raise
    return claims
