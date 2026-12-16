from __future__ import annotations

import os

# Role permission matrix (docs/API-SPEC.md). run_python/describe_dataset etc. open to all auth'd users.
TOOL_ROLES: dict[str, set[str]] = {
    "describe_dataset": {"viewer", "analyst", "admin"},
    "read_crm": {"viewer", "analyst", "admin"},
    "read_erp": {"analyst", "admin"},
    "query_gold": {"viewer", "analyst", "admin"},
    "get_lineage": {"viewer", "analyst", "admin"},
    "search_documents": {"viewer", "analyst", "admin"},
    "get_document": {"viewer", "analyst", "admin"},
    "create_credit_request": {"analyst", "admin"},
    "run_python": {"viewer", "analyst", "admin"},
    "ask_research_agent": {"analyst", "admin"},
}

MCP_TOOL_SERVER: dict[str, str] = {
    "describe_dataset": "data",
    "read_crm": "data",
    "read_erp": "data",
    "query_gold": "data",
    "get_lineage": "data",
    "search_documents": "knowledge",
    "get_document": "knowledge",
    "create_credit_request": "actions",
}


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def mcp_url(server: str) -> str:
    defaults = {
        "data": "http://mcp-data:28112/mcp",
        "knowledge": "http://mcp-knowledge:28113/mcp",
        "actions": "http://mcp-actions:28114/mcp",
    }
    return env(f"MCP_{server.upper()}_URL", defaults[server])
