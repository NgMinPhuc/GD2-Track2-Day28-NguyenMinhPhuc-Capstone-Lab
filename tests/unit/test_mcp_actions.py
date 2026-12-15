from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.mcp_actions.app.server import (
    TOOL_ROLES,
    ActionsService,
    create_app,
    derive_request_id,
)
from services.shared.auth import AuthError, issue_token
from services.shared.metrics import MCP_CALLS_COUNTER, TOOL_DENIED_COUNTER

TEST_SECRET = "test-secret-key-at-least-32-bytes-long!!"


class StubCreditStore:
    """In-memory transactional store simulating crm.accounts and erp.credit_requests."""

    def __init__(self) -> None:
        self.accounts = {"C-1001", "C-1002"}
        self.requests_by_key: dict[str, dict[str, Any]] = {}

    def account_exists(self, account_id: str) -> bool:
        return account_id in self.accounts

    def insert_credit_request_idempotent(
        self,
        request_id: str,
        account_id: str,
        requested_vnd: int,
        reason: str,
        idempotency_key: str,
    ) -> tuple[dict[str, Any], bool]:
        if idempotency_key in self.requests_by_key:
            return dict(self.requests_by_key[idempotency_key]), False

        row = {
            "id": request_id,
            "account_id": account_id,
            "requested_vnd": requested_vnd,
            "reason": reason,
            "status": "submitted",
            "idempotency_key": idempotency_key,
        }
        self.requests_by_key[idempotency_key] = row
        return dict(row), True


def _service() -> tuple[ActionsService, StubCreditStore]:
    store = StubCreditStore()
    svc = ActionsService(store=store, jwt_secret=TEST_SECRET)
    return svc, store


@pytest.mark.parametrize("role", ["viewer", "research"])
def test_mcp_actions_denies_unauthorized_roles_and_increments_metric(role: str) -> None:
    svc, store = _service()
    tok = issue_token(f"{role}-1", role, ttl=60, secret=TEST_SECRET)
    before = TOOL_DENIED_COUNTER.labels(tool="create_credit_request", role=role)._value.get()

    with pytest.raises(AuthError) as exc_info:
        svc.create_credit_request(
            auth_header=f"Bearer {tok}",
            account_id="C-1001",
            requested_vnd=100_000_000,
            reason="Tang han muc quy 4",
            idempotency_key="req-key-0001",
        )

    after = TOOL_DENIED_COUNTER.labels(tool="create_credit_request", role=role)._value.get()
    assert exc_info.value.status_code == 403
    assert after == before + 1
    assert len(store.requests_by_key) == 0


def test_mcp_actions_rejects_missing_auth_header() -> None:
    svc, _ = _service()
    with pytest.raises(AuthError) as exc_info:
        svc.create_credit_request(
            auth_header=None,
            account_id="C-1001",
            requested_vnd=100_000_000,
            reason="Tang han muc",
            idempotency_key="req-key-0002",
        )
    assert exc_info.value.status_code == 401


def test_create_credit_request_validates_inputs_and_account_existence() -> None:
    svc, _ = _service()
    analyst_tok = issue_token("analyst-1", "analyst", ttl=60, secret=TEST_SECRET)
    hdr = f"Bearer {analyst_tok}"

    with pytest.raises(ValueError, match="requested_vnd"):
        svc.create_credit_request(hdr, "C-1001", 0, "Ly do", "req-key-0003")

    with pytest.raises(ValueError, match="requested_vnd"):
        svc.create_credit_request(hdr, "C-1001", 5_000_000_001, "Ly do", "req-key-0004")

    with pytest.raises(ValueError, match="idempotency_key"):
        svc.create_credit_request(hdr, "C-1001", 50_000_000, "Ly do", "short")

    with pytest.raises(ValueError, match="idempotency_key"):
        svc.create_credit_request(hdr, "C-1001", 50_000_000, "Ly do", "k" * 81)

    with pytest.raises(ValueError, match="C-9999"):
        svc.create_credit_request(hdr, "C-9999", 50_000_000, "Ly do", "req-key-0005")


def test_create_credit_request_is_idempotent_single_row() -> None:
    svc, store = _service()
    analyst_tok = issue_token("analyst-1", "analyst", ttl=60, secret=TEST_SECRET)
    hdr = f"Bearer {analyst_tok}"
    key = "idem-key-2026-0001"

    before_ok = MCP_CALLS_COUNTER.labels(
        server="mcp-actions", tool="create_credit_request", outcome="ok"
    )._value.get()

    first = svc.create_credit_request(hdr, "C-1001", 150_000_000, "Mo rong don hang", key)
    second = svc.create_credit_request(hdr, "C-1001", 150_000_000, "Mo rong don hang", key)

    after_ok = MCP_CALLS_COUNTER.labels(
        server="mcp-actions", tool="create_credit_request", outcome="ok"
    )._value.get()

    assert first["request_id"] == derive_request_id(key)
    assert first["request_id"].startswith("R-")
    assert first["status"] == "submitted"
    assert first["created"] is True
    assert first["idempotent_replay"] is False

    assert second["request_id"] == first["request_id"]
    assert second["created"] is False
    assert second["idempotent_replay"] is True
    assert len(store.requests_by_key) == 1
    assert after_ok == before_ok + 2


def test_tool_roles_and_health_metrics() -> None:
    from fastapi.testclient import TestClient

    assert TOOL_ROLES["create_credit_request"] == {"analyst", "admin"}
    svc, _ = _service()
    app = create_app(service=svc)
    client = TestClient(app)

    assert client.get("/health").json() == {"status": "ok"}
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "day28_mcp_calls_total" in metrics.text
