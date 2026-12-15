from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.mcp_data.app.server import (
    TOOL_ROLES,
    DataService,
    create_app,
)
from services.shared.auth import AuthError, issue_token
from services.shared.metrics import MCP_CALLS_COUNTER, TOOL_DENIED_COUNTER

TEST_SECRET = "test-secret-key-at-least-32-bytes-long!!"


class StubBackend:
    """In-memory stub for Postgres and Pipeline HTTP calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def query_db(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        self.calls.append(("db", sql, params))
        if "crm.accounts" in sql:
            return [
                {
                    "id": "C-1001",
                    "display_name": "Cong ty A",
                    "region": "Ha Noi",
                    "segment": "sme",
                    "status": "active",
                    "credit_vnd": 200_000_000,
                }
            ]
        if "erp.orders" in sql:
            return [
                {
                    "id": "O-2001",
                    "account_id": "C-1001",
                    "amount_vnd": 50_000_000,
                    "status": "confirmed",
                }
            ]
        return []

    def get_pipeline(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append(("pipeline", path, params))
        if path == "/publication":
            return {"gold_version": 7, "published_at": "2026-12-15T00:00:00Z"}
        if path == "/facts/C-1001":
            return {"account_id": "C-1001", "confirmed_total_vnd": 50_000_000, "gold_version": 7}
        if path == "/gold/region_summary":
            return {"rows": [{"region": "Ha Noi", "accounts": 10}]}
        if path == "/lineage/events":
            return {"events": [{"job": "silver_to_gold", "rowCount": 200}]}
        return {}


def _service() -> tuple[DataService, StubBackend]:
    backend = StubBackend()
    svc = DataService(
        query_db=backend.query_db,
        get_pipeline=backend.get_pipeline,
        jwt_secret=TEST_SECRET,
    )
    return svc, backend


def test_viewer_denied_read_erp_and_increments_metric() -> None:
    svc, _ = _service()
    viewer_tok = issue_token("viewer-1", "viewer", ttl=60, secret=TEST_SECRET)
    before = TOOL_DENIED_COUNTER.labels(tool="read_erp", role="viewer")._value.get()

    with pytest.raises(AuthError) as exc_info:
        svc.read_erp(auth_header=f"Bearer {viewer_tok}", account_id="C-1001")

    after = TOOL_DENIED_COUNTER.labels(tool="read_erp", role="viewer")._value.get()
    assert exc_info.value.status_code == 403
    assert after == before + 1


def test_research_denied_read_crm_and_read_erp() -> None:
    svc, _ = _service()
    research_tok = issue_token("research-agent", "research", ttl=60, secret=TEST_SECRET)

    for fn in (svc.read_crm, svc.read_erp, svc.query_gold, svc.get_lineage):
        with pytest.raises(AuthError) as exc_info:
            fn(auth_header=f"Bearer {research_tok}")
        assert exc_info.value.status_code == 403

    # describe_dataset is allowed for research
    res = svc.describe_dataset(auth_header=f"Bearer {research_tok}", name="crm.accounts")
    assert "datasets" in res


def test_analyst_read_erp_validates_kind_and_returns_rows() -> None:
    svc, _ = _service()
    analyst_tok = issue_token("analyst-1", "analyst", ttl=60, secret=TEST_SECRET)

    with pytest.raises(ValueError, match="kind"):
        svc.read_erp(auth_header=f"Bearer {analyst_tok}", kind="invalid")

    before_ok = MCP_CALLS_COUNTER.labels(
        server="mcp-data", tool="read_erp", outcome="ok"
    )._value.get()
    res = svc.read_erp(auth_header=f"Bearer {analyst_tok}", account_id="C-1001", kind="orders")
    after_ok = MCP_CALLS_COUNTER.labels(
        server="mcp-data", tool="read_erp", outcome="ok"
    )._value.get()

    assert res["kind"] == "orders"
    assert len(res["rows"]) == 1
    assert after_ok == before_ok + 1


def test_query_gold_always_attaches_gold_version() -> None:
    svc, _ = _service()
    viewer_tok = issue_token("viewer-1", "viewer", ttl=60, secret=TEST_SECRET)

    res = svc.query_gold(
        auth_header=f"Bearer {viewer_tok}",
        view="region_summary",
    )
    assert res["gold_version"] == 7
    assert "rows" in res

    with pytest.raises(ValueError, match="view"):
        svc.query_gold(auth_header=f"Bearer {viewer_tok}", view="unknown_view")


def test_tool_roles_match_spec() -> None:
    assert TOOL_ROLES["describe_dataset"] == {"viewer", "analyst", "admin", "research"}
    assert TOOL_ROLES["read_crm"] == {"viewer", "analyst", "admin"}
    assert TOOL_ROLES["read_erp"] == {"analyst", "admin"}
    assert TOOL_ROLES["query_gold"] == {"viewer", "analyst", "admin"}
    assert TOOL_ROLES["get_lineage"] == {"viewer", "analyst", "admin"}


def test_health_and_metrics_endpoints() -> None:
    from fastapi.testclient import TestClient

    svc, _ = _service()
    app = create_app(service=svc)
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "day28_agent_tool_denied_total" in metrics.text
