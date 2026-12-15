from __future__ import annotations

import hmac
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.mcp_actions.app.server import ActionsService
from services.mcp_actions.app.server import create_app as create_actions_app
from services.mcp_data.app.server import DataService
from services.mcp_data.app.server import create_app as create_data_app
from services.mcp_knowledge.app.server import KnowledgeService
from services.mcp_knowledge.app.server import create_app as create_knowledge_app
from services.research_agent.app.main import ResearchAgentService, create_app as create_a2a_app
from services.shared.auth import AuthError, issue_token, verify_token

TEST_SECRET = "test-secret-key-at-least-32-bytes-long!!"
TEST_A2A_TOKEN = "a2a-secret-token-for-tests-only"


def test_every_mcp_server_independently_rejects_missing_or_unauthorized_jwt() -> None:
    """Ensure no MCP server relies on upstream agent-api authentication."""
    viewer_tok = issue_token("viewer-1", "viewer", ttl=60, secret=TEST_SECRET)
    research_tok = issue_token("research-1", "research", ttl=60, secret=TEST_SECRET)

    data_svc = DataService(
        query_db=lambda sql, params: [],
        get_pipeline=lambda path, params=None: {"gold_version": 1},
        jwt_secret=TEST_SECRET,
    )
    knowledge_svc = KnowledgeService(
        qdrant_client=object(),
        embed_fn=lambda _: [0.0] * 384,
        jwt_secret=TEST_SECRET,
    )
    actions_svc = ActionsService(store=object(), jwt_secret=TEST_SECRET)

    # 1. Missing Authorization header -> 401 on all 3 MCP servers
    with pytest.raises(AuthError) as e1:
        data_svc.read_crm(auth_header=None)
    assert e1.value.status_code == 401

    with pytest.raises(AuthError) as e2:
        knowledge_svc.search_documents(auth_header=None, query="han muc")
    assert e2.value.status_code == 401

    with pytest.raises(AuthError) as e3:
        actions_svc.create_credit_request(
            auth_header=None,
            account_id="C-1001",
            requested_vnd=10_000_000,
            reason="Test",
            idempotency_key="idem-key-1234",
        )
    assert e3.value.status_code == 401

    # 2. Direct viewer/research RBAC enforcement on mcp-data and mcp-actions
    with pytest.raises(AuthError) as e4:
        data_svc.read_erp(auth_header=f"Bearer {viewer_tok}")
    assert e4.value.status_code == 403

    with pytest.raises(AuthError) as e5:
        data_svc.read_crm(auth_header=f"Bearer {research_tok}")
    assert e5.value.status_code == 403

    with pytest.raises(AuthError) as e6:
        actions_svc.create_credit_request(
            auth_header=f"Bearer {viewer_tok}",
            account_id="C-1001",
            requested_vnd=10_000_000,
            reason="Test",
            idempotency_key="idem-key-1234",
        )
    assert e6.value.status_code == 403

    # 3. Every MCP server exposes /health and /metrics ASGI endpoints
    for app in (
        create_data_app(data_svc),
        create_knowledge_app(knowledge_svc),
        create_actions_app(actions_svc),
    ):
        client = TestClient(app)
        assert client.get("/health").status_code == 200
        assert client.get("/metrics").status_code == 200


def test_a2a_agent_card_is_public_and_post_requires_bearer_token() -> None:
    captured_tokens: list[str] = []

    def stub_search(query: str, bearer_token: str) -> list[dict[str, Any]]:
        captured_tokens.append(bearer_token)
        claims = verify_token(bearer_token, secret=TEST_SECRET)
        assert claims.role == "research"
        assert claims.exp - claims.iat <= 120
        return [
            {
                "doc_id": "DOC-CREDIT-01",
                "title": "Tran han muc",
                "content": "SME toi da 400 trieu VND.",
            }
        ]

    def stub_llm(prompt: str) -> str:
        return "Theo [DOC-CREDIT-01], han muc toi da cho SME la 400 trieu VND."

    svc = ResearchAgentService(
        search_fn=stub_search,
        llm_fn=stub_llm,
        a2a_token=TEST_A2A_TOKEN,
        jwt_secret=TEST_SECRET,
    )
    app = create_a2a_app(service=svc)
    client = TestClient(app)

    # Public agent card (no token)
    card_resp = client.get("/.well-known/agent-card.json")
    assert card_resp.status_code == 200
    card = card_resp.json()
    assert card["name"] == "research-agent"
    assert any(s["id"] == "policy-research" for s in card["skills"])

    # Public /health and /metrics
    assert client.get("/health").status_code == 200
    assert client.get("/metrics").status_code == 200

    # POST / without token -> 401
    rpc_body = {
        "jsonrpc": "2.0",
        "id": "req-1",
        "method": "message/send",
        "params": {"message": {"parts": [{"kind": "text", "text": "Tran han muc SME?"}]}},
    }
    unauth = client.post("/", json=rpc_body)
    assert unauth.status_code == 401

    # POST / with wrong token -> 401
    bad_auth = client.post("/", json=rpc_body, headers={"Authorization": "Bearer wrong"})
    assert bad_auth.status_code == 401

    # POST / with valid A2A_TOKEN -> completed task with answer & sources artifacts
    ok_resp = client.post(
        "/",
        json=rpc_body,
        headers={"Authorization": f"Bearer {TEST_A2A_TOKEN}"},
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    task = body["result"]
    assert task["status"]["state"] == "completed"
    artifacts = {a["name"]: a for a in task["artifacts"]}
    assert "[DOC-CREDIT-01]" in artifacts["answer"]["parts"][0]["text"]
    assert "DOC-CREDIT-01" in artifacts["sources"]["parts"][0]["data"]["sources"]
    assert len(captured_tokens) == 1
    assert hmac.compare_digest(svc._a2a_token, TEST_A2A_TOKEN)


def test_a2a_returns_failed_state_on_downstream_error() -> None:
    def failing_search(query: str, bearer_token: str) -> list[dict[str, Any]]:
        raise RuntimeError("Qdrant unavailable")

    svc = ResearchAgentService(
        search_fn=failing_search,
        llm_fn=lambda _: "unused",
        a2a_token=TEST_A2A_TOKEN,
        jwt_secret=TEST_SECRET,
    )
    app = create_a2a_app(service=svc)
    client = TestClient(app)

    rpc_body = {
        "jsonrpc": "2.0",
        "id": "req-2",
        "method": "message/send",
        "params": {"message": {"parts": [{"kind": "text", "text": "Tran han muc?"}]}},
    }
    resp = client.post(
        "/",
        json=rpc_body,
        headers={"Authorization": f"Bearer {TEST_A2A_TOKEN}"},
    )
    assert resp.status_code == 200
    task = resp.json()["result"]
    assert task["status"]["state"] == "failed"
    assert "Qdrant unavailable" in task["status"]["message"]
