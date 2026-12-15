from __future__ import annotations

from contextlib import asynccontextmanager
import os
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import psycopg
from fastapi import FastAPI, Response
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg.rows import dict_row

from services.shared.auth import AuthError, Claims
from services.shared.metrics import MCP_CALLS_COUNTER, authorize_mcp_call

SERVER_NAME = "mcp-data"

TOOL_ROLES: dict[str, set[str]] = {
    "describe_dataset": {"viewer", "analyst", "admin", "research"},
    "read_crm": {"viewer", "analyst", "admin"},
    "read_erp": {"analyst", "admin"},
    "query_gold": {"viewer", "analyst", "admin"},
    "get_lineage": {"viewer", "analyst", "admin"},
}

DATASETS: dict[str, dict[str, Any]] = {
    "crm.accounts": {
        "layer": "source",
        "columns": ["id", "display_name", "region", "segment", "status", "credit_vnd", "updated_at"],
    },
    "erp.orders": {
        "layer": "source",
        "columns": ["id", "account_id", "amount_vnd", "status", "updated_at"],
    },
    "erp.credit_requests": {
        "layer": "source",
        "columns": ["id", "account_id", "requested_vnd", "reason", "status", "idempotency_key", "updated_at"],
    },
    "gold.account_facts": {
        "layer": "gold",
        "columns": ["account_id", "credit_vnd", "confirmed_orders", "confirmed_total_vnd", "open_requests", "gold_version"],
    },
    "gold.region_summary": {
        "layer": "gold",
        "columns": ["region", "accounts", "confirmed_total_vnd", "gold_version"],
    },
}


def _default_query_db(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    dsn = os.environ["DATABASE_URL"]
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())


def _default_get_pipeline(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    base_url = os.environ.get("PIPELINE_URL", "http://pipeline:28116").rstrip("/")
    token = os.environ.get("PIPELINE_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(f"{base_url}{path}", params=params, headers=headers)
        resp.raise_for_status()
        return resp.json()


class DataService:
    """Read-only data tool implementations with per-call JWT RBAC."""

    def __init__(
        self,
        query_db: Callable[[str, tuple[Any, ...]], list[dict[str, Any]]] | None = None,
        get_pipeline: Callable[[str, dict[str, Any] | None], dict[str, Any]] | None = None,
        jwt_secret: str | None = None,
    ) -> None:
        self._query_db = query_db or _default_query_db
        self._get_pipeline = get_pipeline or _default_get_pipeline
        self._jwt_secret = jwt_secret

    def _authorize(self, auth_header: str | None, tool: str) -> Claims:
        try:
            return authorize_mcp_call(
                auth_header=auth_header,
                tool=tool,
                allowed_roles=TOOL_ROLES[tool],
                secret=self._jwt_secret,
            )
        except AuthError:
            MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool=tool, outcome="denied").inc()
            raise

    def describe_dataset(
        self, auth_header: str | None, name: str | None = None
    ) -> dict[str, Any]:
        self._authorize(auth_header, "describe_dataset")
        if name is not None:
            if name not in DATASETS:
                MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="describe_dataset", outcome="error").inc()
                raise ValueError(f"Unknown dataset: {name}")
            result = {"datasets": {name: DATASETS[name]}}
        else:
            result = {"datasets": DATASETS}
        MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="describe_dataset", outcome="ok").inc()
        return result

    def read_crm(
        self,
        auth_header: str | None,
        account_id: str | None = None,
        region: str | None = None,
        segment: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        self._authorize(auth_header, "read_crm")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")

        clauses: list[str] = []
        params: list[Any] = []
        if account_id:
            clauses.append("id = %s")
            params.append(account_id)
        if region:
            clauses.append("region = %s")
            params.append(region)
        if segment:
            clauses.append("segment = %s")
            params.append(segment)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT id, display_name, region, segment, status, credit_vnd, updated_at "
            f"FROM crm.accounts {where_sql} ORDER BY id LIMIT %s"
        )
        params.append(limit)
        rows = self._query_db(sql, tuple(params))
        MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="read_crm", outcome="ok").inc()
        return {"rows": rows, "count": len(rows)}

    def read_erp(
        self,
        auth_header: str | None,
        account_id: str | None = None,
        kind: str = "orders",
        status: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        self._authorize(auth_header, "read_erp")
        if kind not in {"orders", "credit_requests"}:
            raise ValueError("kind must be 'orders' or 'credit_requests'")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")

        table = "erp.orders" if kind == "orders" else "erp.credit_requests"
        cols = (
            "id, account_id, amount_vnd, status, updated_at"
            if kind == "orders"
            else "id, account_id, requested_vnd, reason, status, idempotency_key, updated_at"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if account_id:
            clauses.append("account_id = %s")
            params.append(account_id)
        if status:
            clauses.append("status = %s")
            params.append(status)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT {cols} FROM {table} {where_sql} ORDER BY updated_at DESC LIMIT %s"
        params.append(limit)
        rows = self._query_db(sql, tuple(params))
        MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="read_erp", outcome="ok").inc()
        return {"kind": kind, "rows": rows, "count": len(rows)}

    def query_gold(
        self,
        auth_header: str | None,
        view: str = "account_facts",
        account_id: str | None = None,
    ) -> dict[str, Any]:
        self._authorize(auth_header, "query_gold")
        if view not in {"account_facts", "region_summary"}:
            raise ValueError("view must be 'account_facts' or 'region_summary'")

        pub = self._get_pipeline("/publication", None)
        gold_version = pub.get("gold_version")

        if view == "account_facts":
            if not account_id:
                raise ValueError("account_id is required when view='account_facts'")
            data = self._get_pipeline(f"/facts/{account_id}", None)
        else:
            data = self._get_pipeline("/gold/region_summary", None)

        data.setdefault("gold_version", gold_version)
        MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="query_gold", outcome="ok").inc()
        return data

    def get_lineage(self, auth_header: str | None, limit: int = 20) -> dict[str, Any]:
        self._authorize(auth_header, "get_lineage")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        data = self._get_pipeline("/lineage/events", {"limit": limit})
        MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="get_lineage", outcome="ok").inc()
        return data


def _extract_auth_header(ctx: Context | None) -> str | None:
    if ctx is None:
        return None
    req = getattr(getattr(ctx, "request_context", None), "request", None)
    headers = getattr(req, "headers", None)
    if headers is None:
        return None
    return headers.get("authorization") or headers.get("Authorization")


def build_mcp_server(service: DataService) -> MCPServer:
    """Register the 5 read-only data tools on MCPServer."""
    mcp = MCPServer(SERVER_NAME)

    @mcp.tool()
    def describe_dataset(name: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
        """Describe available CRM, ERP, and Gold datasets. Roles: viewer, analyst, admin, research."""
        return service.describe_dataset(_extract_auth_header(ctx), name=name)

    @mcp.tool()
    def read_crm(
        account_id: str | None = None,
        region: str | None = None,
        segment: str | None = None,
        limit: int = 20,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read customer account records from crm.accounts. Roles: viewer, analyst, admin."""
        return service.read_crm(
            _extract_auth_header(ctx),
            account_id=account_id,
            region=region,
            segment=segment,
            limit=limit,
        )

    @mcp.tool()
    def read_erp(
        account_id: str | None = None,
        kind: str = "orders",
        status: str | None = None,
        limit: int = 20,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read ERP orders or credit_requests from Postgres. Roles: analyst, admin only (viewer denied)."""
        return service.read_erp(
            _extract_auth_header(ctx),
            account_id=account_id,
            kind=kind,
            status=status,
            limit=limit,
        )

    @mcp.tool()
    def query_gold(
        view: str = "account_facts",
        account_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Query published Gold lakehouse facts or region summary (always includes gold_version). Roles: viewer, analyst, admin."""
        return service.query_gold(_extract_auth_header(ctx), view=view, account_id=account_id)

    @mcp.tool()
    def get_lineage(limit: int = 20, ctx: Context | None = None) -> dict[str, Any]:
        """Fetch recent OpenLineage pipeline run events. Roles: viewer, analyst, admin."""
        return service.get_lineage(_extract_auth_header(ctx), limit=limit)

    return mcp


def create_app(service: DataService | None = None) -> FastAPI:
    """Create the FastAPI application exposing /health, /metrics, and /mcp."""
    svc = service or DataService()
    mcp = build_mcp_server(svc)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="mcp-data", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    app.mount(
        "/",
        mcp.streamable_http_app(
            json_response=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        ),
    )
    return app


app = create_app()
