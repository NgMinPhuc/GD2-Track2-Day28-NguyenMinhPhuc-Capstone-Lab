from __future__ import annotations

from contextlib import asynccontextmanager
import os
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
from fastapi import FastAPI, Response
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from qdrant_client import QdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

from services.shared.auth import AuthError, Claims
from services.shared.metrics import (
    MCP_CALLS_COUNTER,
    TOOL_DENIED_COUNTER,
    authorize_mcp_call,
)

SERVER_NAME = "mcp-knowledge"
EMBEDDING_DIM = 384
COLLECTION_NAME = os.environ.get("QDRANT_DOCS_COLLECTION", "docs")

TOOL_ROLES: dict[str, set[str]] = {
    "search_documents": {"viewer", "analyst", "admin", "research"},
    "get_document": {"viewer", "analyst", "admin", "research"},
}

ROLE_HIERARCHY: dict[str, list[str]] = {
    "viewer": ["viewer"],
    "research": ["viewer"],
    "analyst": ["viewer", "analyst"],
    "admin": ["viewer", "analyst", "admin"],
}


def allowed_min_roles(role: str) -> list[str]:
    """Return all document min_role values visible to the caller's role."""
    if role not in ROLE_HIERARCHY:
        raise AuthError(403, f"Unknown role: {role}")
    return list(ROLE_HIERARCHY[role])


def _default_qdrant_client() -> QdrantClient:
    return QdrantClient(
        url=os.environ.get("QDRANT_URL", "http://qdrant:6333"),
        api_key=os.environ.get("QDRANT_API_KEY"),
    )


def _default_embed(text: str) -> list[float]:
    base_url = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
    api_key = os.environ.get("LITELLM_API_KEY", "")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            f"{base_url}/v1/embeddings",
            json={"model": "embed", "input": text},
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
    return list(data["data"][0]["embedding"])


class KnowledgeService:
    """Qdrant-backed policy search and retrieval with query-level role filtering."""

    def __init__(
        self,
        qdrant_client: Any | None = None,
        embed_fn: Callable[[str], list[float]] | None = None,
        jwt_secret: str | None = None,
        collection_name: str = COLLECTION_NAME,
    ) -> None:
        self._qdrant = qdrant_client
        self._embed_fn = embed_fn or _default_embed
        self._jwt_secret = jwt_secret
        self._collection = collection_name

    def _get_qdrant(self) -> Any:
        if self._qdrant is None:
            self._qdrant = _default_qdrant_client()
        return self._qdrant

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

    def search_documents(
        self,
        auth_header: str | None,
        query: str,
        top_k: int = 5,
        category: str | None = None,
    ) -> dict[str, Any]:
        claims = self._authorize(auth_header, "search_documents")
        if not query or not query.strip():
            raise ValueError("query must be non-empty")
        if not 1 <= top_k <= 20:
            raise ValueError("top_k must be between 1 and 20")

        vector = self._embed_fn(query)
        if len(vector) != EMBEDDING_DIM:
            raise ValueError(f"Expected {EMBEDDING_DIM}-dim embedding, got {len(vector)}")

        must_conditions: list[FieldCondition] = [
            FieldCondition(
                key="min_role",
                match=MatchAny(any=allowed_min_roles(claims.role)),
            )
        ]
        if category:
            must_conditions.append(
                FieldCondition(key="category", match=MatchValue(value=category))
            )

        response = self._get_qdrant().query_points(
            collection_name=self._collection,
            query=vector,
            query_filter=Filter(must=must_conditions),
            limit=top_k,
            with_payload=True,
        )
        hits = [
            {**(point.payload or {}), "score": getattr(point, "score", None)}
            for point in response.points
        ]
        MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="search_documents", outcome="ok").inc()
        return {"hits": hits, "count": len(hits)}

    def get_document(self, auth_header: str | None, doc_id: str) -> dict[str, Any]:
        claims = self._authorize(auth_header, "get_document")
        if not doc_id or not doc_id.strip():
            raise ValueError("doc_id must be non-empty")

        qdrant = self._get_qdrant()
        points, _ = qdrant.scroll(
            collection_name=self._collection,
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="doc_id", match=MatchValue(value=doc_id)),
                    FieldCondition(
                        key="min_role",
                        match=MatchAny(any=allowed_min_roles(claims.role)),
                    ),
                ]
            ),
            limit=1,
            with_payload=True,
        )
        if points:
            MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="get_document", outcome="ok").inc()
            return dict(points[0].payload or {})

        unfiltered, _ = qdrant.scroll(
            collection_name=self._collection,
            scroll_filter=Filter(
                must=[FieldCondition(key="doc_id", match=MatchValue(value=doc_id))]
            ),
            limit=1,
            with_payload=True,
        )
        if unfiltered:
            TOOL_DENIED_COUNTER.labels(tool="get_document", role=claims.role).inc()
            MCP_CALLS_COUNTER.labels(server=SERVER_NAME, tool="get_document", outcome="denied").inc()
            raise AuthError(403, f"Role '{claims.role}' is not permitted to read {doc_id}")

        raise ValueError(f"Document not found: {doc_id}")


def _extract_auth_header(ctx: Context | None) -> str | None:
    if ctx is None:
        return None
    req = getattr(getattr(ctx, "request_context", None), "request", None)
    headers = getattr(req, "headers", None)
    if headers is None:
        return None
    return headers.get("authorization") or headers.get("Authorization")


def build_mcp_server(service: KnowledgeService) -> MCPServer:
    """Register search_documents and get_document on MCPServer."""
    mcp = MCPServer(SERVER_NAME)

    @mcp.tool()
    def search_documents(
        query: str,
        top_k: int = 5,
        category: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Semantic search over internal policy documents filtered by caller min_role in Qdrant. Roles: viewer, analyst, admin, research."""
        return service.search_documents(
            _extract_auth_header(ctx),
            query=query,
            top_k=top_k,
            category=category,
        )

    @mcp.tool()
    def get_document(doc_id: str, ctx: Context | None = None) -> dict[str, Any]:
        """Fetch a policy document by doc_id, enforcing caller min_role. Roles: viewer, analyst, admin, research."""
        return service.get_document(_extract_auth_header(ctx), doc_id=doc_id)

    return mcp


def create_app(service: KnowledgeService | None = None) -> FastAPI:
    """Create the FastAPI application exposing /health, /metrics, and /mcp."""
    svc = service or KnowledgeService()
    mcp = build_mcp_server(svc)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="mcp-knowledge", lifespan=lifespan)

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
