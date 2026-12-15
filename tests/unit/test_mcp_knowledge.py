from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.mcp_knowledge.app.server import (
    TOOL_ROLES,
    KnowledgeService,
    allowed_min_roles,
    create_app,
)
from services.shared.auth import AuthError, issue_token
from services.shared.metrics import MCP_CALLS_COUNTER, TOOL_DENIED_COUNTER

TEST_SECRET = "test-secret-key-at-least-32-bytes-long!!"


class StubQdrant:
    """In-memory stub capturing Qdrant query_points and scroll calls."""

    def __init__(self) -> None:
        self.last_filter: Filter | None = None
        self.last_limit: int | None = None
        self.docs_by_id: dict[str, dict[str, Any]] = {
            "DOC-CREDIT-01": {
                "doc_id": "DOC-CREDIT-01",
                "title": "Chinh sach han muc",
                "category": "credit",
                "min_role": "viewer",
                "content": "Tran han muc sme 400 trieu.",
            },
            "DOC-INTERNAL-02": {
                "doc_id": "DOC-INTERNAL-02",
                "title": "Quy trinh tham dinh noi bo",
                "category": "credit",
                "min_role": "analyst",
                "content": "Chi analyst va admin duoc xem.",
            },
        }

    def query_points(
        self,
        collection_name: str,
        query: list[float],
        query_filter: Filter,
        limit: int,
        with_payload: bool = True,
    ) -> SimpleNamespace:
        self.last_filter = query_filter
        self.last_limit = limit
        allowed_roles = set()
        for cond in query_filter.must or []:
            if isinstance(cond, FieldCondition) and cond.key == "min_role":
                if isinstance(cond.match, MatchAny):
                    allowed_roles = set(cond.match.any)

        points = [
            SimpleNamespace(id=idx + 1, score=0.95 - idx * 0.1, payload=payload)
            for idx, payload in enumerate(self.docs_by_id.values())
            if payload["min_role"] in allowed_roles
        ][:limit]
        return SimpleNamespace(points=points)

    def scroll(
        self,
        collection_name: str,
        scroll_filter: Filter,
        limit: int = 1,
        with_payload: bool = True,
    ) -> tuple[list[SimpleNamespace], None]:
        self.last_filter = scroll_filter
        doc_id = None
        allowed_roles: set[str] | None = None
        for cond in scroll_filter.must or []:
            if isinstance(cond, FieldCondition) and cond.key == "doc_id":
                if isinstance(cond.match, MatchValue):
                    doc_id = str(cond.match.value)
            if isinstance(cond, FieldCondition) and cond.key == "min_role":
                if isinstance(cond.match, MatchAny):
                    allowed_roles = set(cond.match.any)

        if doc_id and doc_id in self.docs_by_id:
            payload = self.docs_by_id[doc_id]
            if allowed_roles is None or payload["min_role"] in allowed_roles:
                return [SimpleNamespace(id=1, payload=payload)], None
        return [], None


def _stub_embed(text: str) -> list[float]:
    return [0.01] * 384


def _service() -> tuple[KnowledgeService, StubQdrant]:
    qdrant = StubQdrant()
    svc = KnowledgeService(
        qdrant_client=qdrant,
        embed_fn=_stub_embed,
        jwt_secret=TEST_SECRET,
    )
    return svc, qdrant


def _extract_min_role_values(qfilter: Filter | None) -> list[str]:
    assert qfilter is not None
    for cond in qfilter.must or []:
        if isinstance(cond, FieldCondition) and cond.key == "min_role":
            if isinstance(cond.match, MatchAny):
                return list(cond.match.any)
    raise AssertionError("min_role FieldCondition not found in Qdrant Filter")


@pytest.mark.parametrize(
    ("role", "expected_min_roles"),
    [
        ("viewer", ["viewer"]),
        ("research", ["viewer"]),
        ("analyst", ["viewer", "analyst"]),
        ("admin", ["viewer", "analyst", "admin"]),
    ],
)
def test_search_documents_enforces_qdrant_min_role_filter(
    role: str, expected_min_roles: list[str]
) -> None:
    svc, qdrant = _service()
    tok = issue_token(f"{role}-1", role, ttl=60, secret=TEST_SECRET)

    res = svc.search_documents(
        auth_header=f"Bearer {tok}",
        query="han muc tin dung",
        top_k=5,
        category="credit",
    )

    assert _extract_min_role_values(qdrant.last_filter) == expected_min_roles
    assert any(
        isinstance(c, FieldCondition)
        and c.key == "category"
        and isinstance(c.match, MatchValue)
        and c.match.value == "credit"
        for c in (qdrant.last_filter.must or [])
    )
    assert all(hit["min_role"] in expected_min_roles for hit in res["hits"])


def test_get_document_denies_viewer_for_analyst_doc() -> None:
    svc, _ = _service()
    viewer_tok = issue_token("viewer-1", "viewer", ttl=60, secret=TEST_SECRET)
    before = TOOL_DENIED_COUNTER.labels(tool="get_document", role="viewer")._value.get()

    with pytest.raises(AuthError) as exc_info:
        svc.get_document(auth_header=f"Bearer {viewer_tok}", doc_id="DOC-INTERNAL-02")

    after = TOOL_DENIED_COUNTER.labels(tool="get_document", role="viewer")._value.get()
    assert exc_info.value.status_code == 403
    assert after == before + 1


def test_search_documents_validates_top_k_and_embedding_dim() -> None:
    svc, _ = _service()
    viewer_tok = issue_token("viewer-1", "viewer", ttl=60, secret=TEST_SECRET)

    with pytest.raises(ValueError, match="top_k"):
        svc.search_documents(auth_header=f"Bearer {viewer_tok}", query="test", top_k=0)

    with pytest.raises(ValueError, match="top_k"):
        svc.search_documents(auth_header=f"Bearer {viewer_tok}", query="test", top_k=21)

    bad_svc = KnowledgeService(
        qdrant_client=StubQdrant(),
        embed_fn=lambda _: [0.1] * 128,
        jwt_secret=TEST_SECRET,
    )
    with pytest.raises(ValueError, match="384"):
        bad_svc.search_documents(auth_header=f"Bearer {viewer_tok}", query="test", top_k=3)


def test_tool_roles_and_metrics_counter() -> None:
    assert TOOL_ROLES["search_documents"] == {"viewer", "analyst", "admin", "research"}
    assert TOOL_ROLES["get_document"] == {"viewer", "analyst", "admin", "research"}
    assert allowed_min_roles("analyst") == ["viewer", "analyst"]

    svc, _ = _service()
    analyst_tok = issue_token("analyst-1", "analyst", ttl=60, secret=TEST_SECRET)
    before = MCP_CALLS_COUNTER.labels(
        server="mcp-knowledge", tool="get_document", outcome="ok"
    )._value.get()
    doc = svc.get_document(auth_header=f"Bearer {analyst_tok}", doc_id="DOC-INTERNAL-02")
    after = MCP_CALLS_COUNTER.labels(
        server="mcp-knowledge", tool="get_document", outcome="ok"
    )._value.get()

    assert doc["doc_id"] == "DOC-INTERNAL-02"
    assert after == before + 1


def test_health_and_metrics_endpoints() -> None:
    from fastapi.testclient import TestClient

    svc, _ = _service()
    app = create_app(service=svc)
    client = TestClient(app)

    assert client.get("/health").json() == {"status": "ok"}
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "day28_mcp_calls_total" in metrics.text
