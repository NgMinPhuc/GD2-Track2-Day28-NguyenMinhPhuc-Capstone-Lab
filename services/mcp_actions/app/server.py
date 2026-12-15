from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import os
from collections.abc import AsyncIterator
from typing import Any, Protocol

import psycopg
from fastapi import FastAPI, Response
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg.rows import dict_row

from services.shared.auth import AuthError, Claims
from services.shared.metrics import MCP_CALLS_COUNTER, authorize_mcp_call

SERVER_NAME = "mcp-actions"
MAX_REQUESTED_VND = 5_000_000_000

TOOL_ROLES: dict[str, set[str]] = {
    "create_credit_request": {"analyst", "admin"},
}


def derive_request_id(idempotency_key: str) -> str:
    """Derive a deterministic R-<num> identifier from idempotency_key."""
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    num = int(digest[:10], 16) % 1_000_000_000
    return f"R-{num}"


class CreditStore(Protocol):
    def account_exists(self, account_id: str) -> bool: ...

    def insert_credit_request_idempotent(
        self,
        request_id: str,
        account_id: str,
        requested_vnd: int,
        reason: str,
        idempotency_key: str,
    ) -> tuple[dict[str, Any], bool]: ...


class PostgresCreditStore:
    """Postgres persistence for erp.credit_requests using agent_app role."""

    def __init__(self, dsn: str | None = None) -> None:
        self._dsn = dsn

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        dsn = self._dsn or os.environ["DATABASE_URL"]
        return psycopg.connect(dsn, row_factory=dict_row)

    def account_exists(self, account_id: str) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM crm.accounts WHERE id = %s", (account_id,))
                return cur.fetchone() is not None

    def insert_credit_request_idempotent(
        self,
        request_id: str,
        account_id: str,
        requested_vnd: int,
        reason: str,
        idempotency_key: str,
    ) -> tuple[dict[str, Any], bool]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO erp.credit_requests
                        (id, account_id, requested_vnd, reason, status, idempotency_key, updated_at)
                    VALUES
                        (%s, %s, %s, %s, 'submitted', %s, NOW())
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING id, status
                    """,
                    (request_id, account_id, requested_vnd, reason, idempotency_key),
                )
                inserted = cur.fetchone()
                if inserted is not None:
                    conn.commit()
                    return dict(inserted), True

                cur.execute(
                    "SELECT id, status FROM erp.credit_requests WHERE idempotency_key = %s",
                    (idempotency_key,),
                )
                existing = cur.fetchone()
                if existing is None:
                    raise RuntimeError("Idempotent lookup failed after conflict")
                return dict(existing), False


class ActionsService:
    """Idempotent ERP write actions with strict JWT RBAC and input validation."""

    def __init__(
        self,
        store: CreditStore | None = None,
        jwt_secret: str | None = None,
    ) -> None:
        self._store = store or PostgresCreditStore()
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

    def create_credit_request(
        self,
        auth_header: str | None,
        account_id: str,
        requested_vnd: int,
        reason: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._authorize(auth_header, "create_credit_request")

        if not account_id or not account_id.strip():
            raise ValueError("account_id must be non-empty")
        if not 0 < requested_vnd <= MAX_REQUESTED_VND:
            raise ValueError(f"requested_vnd must be between 1 and {MAX_REQUESTED_VND}")
        if not reason or not reason.strip():
            raise ValueError("reason must be non-empty")
        if not 8 <= len(idempotency_key) <= 80:
            raise ValueError("idempotency_key length must be between 8 and 80 characters")

        if not self._store.account_exists(account_id):
            MCP_CALLS_COUNTER.labels(
                server=SERVER_NAME, tool="create_credit_request", outcome="error"
            ).inc()
            raise ValueError(f"Account not found: {account_id}")

        request_id = derive_request_id(idempotency_key)
        row, created = self._store.insert_credit_request_idempotent(
            request_id=request_id,
            account_id=account_id,
            requested_vnd=requested_vnd,
            reason=reason.strip(),
            idempotency_key=idempotency_key,
        )
        MCP_CALLS_COUNTER.labels(
            server=SERVER_NAME, tool="create_credit_request", outcome="ok"
        ).inc()
        return {
            "request_id": row["id"],
            "status": row["status"],
            "created": created,
            "idempotent_replay": not created,
        }


def _extract_auth_header(ctx: Context | None) -> str | None:
    if ctx is None:
        return None
    req = getattr(getattr(ctx, "request_context", None), "request", None)
    headers = getattr(req, "headers", None)
    if headers is None:
        return None
    return headers.get("authorization") or headers.get("Authorization")


def build_mcp_server(service: ActionsService) -> MCPServer:
    """Register create_credit_request on MCPServer."""
    mcp = MCPServer(SERVER_NAME)

    @mcp.tool()
    def create_credit_request(
        account_id: str,
        requested_vnd: int,
        reason: str,
        idempotency_key: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create an idempotent credit limit increase request in erp.credit_requests. Roles: analyst, admin only."""
        return service.create_credit_request(
            _extract_auth_header(ctx),
            account_id=account_id,
            requested_vnd=requested_vnd,
            reason=reason,
            idempotency_key=idempotency_key,
        )

    return mcp


def create_app(service: ActionsService | None = None) -> FastAPI:
    """Create the FastAPI application exposing /health, /metrics, and /mcp."""
    svc = service or ActionsService()
    mcp = build_mcp_server(svc)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="mcp-actions", lifespan=lifespan)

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
