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


def _mcp_handshake(client: TestClient) -> str:
    headers = {"Accept": "application/json, text/event-stream"}
    init = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "cp4-test", "version": "1.0"},
            },
        },
        headers=headers,
    )
    assert init.status_code == 200
    sid = init.headers["mcp-session-id"]
    client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={**headers, "mcp-session-id": sid},
    )
    return sid


def test_cp4_handover_criteria_over_real_mcp_http() -> None:
    """Verify tools/list, direct MCP RBAC denial, and idempotency over /mcp HTTP."""
    headers = {"Accept": "application/json, text/event-stream"}

    class MemStore:
        def __init__(self) -> None:
            self.accounts = {"C-1001"}
            self.rows: dict[str, dict[str, Any]] = {}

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
            if idempotency_key in self.rows:
                return dict(self.rows[idempotency_key]), False
            row = {"id": request_id, "status": "submitted"}
            self.rows[idempotency_key] = row
            return dict(row), True

    data_app = create_data_app(
        DataService(
            query_db=lambda s, p: [],
            get_pipeline=lambda p, q=None: {"gold_version": 1},
            jwt_secret=TEST_SECRET,
        )
    )
    knowledge_app = create_knowledge_app(
        KnowledgeService(
            qdrant_client=object(),
            embed_fn=lambda _: [0.0] * 384,
            jwt_secret=TEST_SECRET,
        )
    )
    store = MemStore()
    actions_app = create_actions_app(ActionsService(store=store, jwt_secret=TEST_SECRET))

    # 1. tools/list across all 3 MCP servers returns all 8 tools
    discovered_tools: set[str] = set()
    with (
        TestClient(data_app) as data_client,
        TestClient(knowledge_app) as knowledge_client,
        TestClient(actions_app) as actions_client,
    ):
        for client in (data_client, knowledge_client, actions_client):
            sid = _mcp_handshake(client)
            resp = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers={**headers, "mcp-session-id": sid},
            )
            assert resp.status_code == 200
            for tool in resp.json()["result"]["tools"]:
                discovered_tools.add(tool["name"])

        assert discovered_tools == {
            "describe_dataset",
            "read_crm",
            "read_erp",
            "query_gold",
            "get_lineage",
            "search_documents",
            "get_document",
            "create_credit_request",
        }

        # 2. viewer calling read_erp directly at mcp-data /mcp is denied
        viewer_tok = issue_token("viewer-1", "viewer", ttl=60, secret=TEST_SECRET)
        sid = _mcp_handshake(data_client)
        denied = data_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "read_erp", "arguments": {"account_id": "C-1001"}},
            },
            headers={**headers, "mcp-session-id": sid, "Authorization": f"Bearer {viewer_tok}"},
        )
        assert denied.status_code == 200
        assert denied.json()["result"]["isError"] is True

        # 3. create_credit_request called twice with same key over /mcp produces 1 row
        analyst_tok = issue_token("analyst-1", "analyst", ttl=60, secret=TEST_SECRET)
        sid = _mcp_handshake(actions_client)
        call_payload = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "create_credit_request",
                "arguments": {
                    "account_id": "C-1001",
                    "requested_vnd": 100_000_000,
                    "reason": "Tang han muc",
                    "idempotency_key": "idem-http-key-001",
                },
            },
        }
        r1 = actions_client.post(
            "/mcp",
            json=call_payload,
            headers={**headers, "mcp-session-id": sid, "Authorization": f"Bearer {analyst_tok}"},
        )
        r2 = actions_client.post(
            "/mcp",
            json=call_payload,
            headers={**headers, "mcp-session-id": sid, "Authorization": f"Bearer {analyst_tok}"},
        )
        c1 = r1.json()["result"]["structuredContent"]
        c2 = r2.json()["result"]["structuredContent"]
        assert c1["created"] is True
        assert c1["idempotent_replay"] is False
        assert c2["created"] is False
        assert c2["idempotent_replay"] is True
        assert c1["request_id"] == c2["request_id"]
        assert len(store.rows) == 1

