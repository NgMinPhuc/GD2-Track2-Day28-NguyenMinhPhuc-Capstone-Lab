from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.agent_api.app import tools as tools_mod
from services.agent_api.app.hitl import make_idempotency_key, validate_credit_args
from services.agent_api.app.main import create_app
from services.shared.auth import issue_token

SECRET = "test-secret-key-at-least-32-bytes-long!!"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("ANALYST_PASSWORD", "pw-analyst")
    monkeypatch.setenv("VIEWER_PASSWORD", "pw-viewer")


class ScriptedModel(BaseChatModel):
    """Replays scripted AIMessages in order; ignores bound tools."""

    script: list[AIMessage]
    idx: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        msg = self.script[min(self.idx, len(self.script) - 1)]
        self.idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])


def call(name: str, args: dict[str, Any], cid: str = "c1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": cid}])


def hdr(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(role, role)}"}


def make_client(script: list[AIMessage]) -> TestClient:
    return TestClient(create_app(model=ScriptedModel(script=script), checkpointer=InMemorySaver()))


def test_validate_and_key_stability() -> None:
    assert validate_credit_args("C-1001", 1000, "mở rộng") is None
    assert validate_credit_args("X-1", 1000, "r")
    assert validate_credit_args("C-1", 0, "r")
    assert validate_credit_args("C-1", 5, "N/A")
    k1 = make_idempotency_key("analyst:t1", "C-1", 10, "Mở  rộng")
    assert k1 == make_idempotency_key("analyst:t1", "C-1", 10, "mở rộng")
    assert k1 != make_idempotency_key("analyst:t1", "C-1", 11, "mở rộng")
    assert 8 <= len(k1) <= 80


def test_login_and_resume_requires_analyst() -> None:
    c = make_client([AIMessage(content="ok")])
    assert c.post("/auth/login", json={"username": "analyst", "password": "bad"}).status_code == 401
    ok = c.post("/auth/login", json={"username": "viewer", "password": "pw-viewer"})
    assert ok.status_code == 200 and ok.json()["role"] == "viewer"
    r = c.post("/chat/resume", json={"thread_id": "t", "approve": True}, headers=hdr("viewer"))
    assert r.status_code == 403
    assert c.post("/chat", json={"message": "hi"}).status_code == 401


def test_hitl_approve_writes_once_with_stable_key(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_mcp(tool: str, args: dict[str, Any], token: str, client: Any = None) -> Any:
        sent.append({"tool": tool, **args})
        return {"request_id": "R-1", "status": "submitted", "created": True}

    monkeypatch.setattr(tools_mod, "call_mcp_tool", fake_mcp)
    args = {"account_id": "C-1001", "requested_vnd": 50_000_000, "reason": "mở rộng kinh doanh"}
    c = make_client([call("create_credit_request", args), AIMessage(content="Đã tạo R-1")])
    r = c.post("/chat", json={"message": "tạo", "thread_id": "t1"}, headers=hdr("analyst"))
    body = r.json()
    assert body["status"] == "approval_required" and body["interrupt"]["account_id"] == "C-1001"
    assert sent == []  # nothing written before approval
    assert c.post("/chat/resume", json={"thread_id": "t1", "approve": True}, headers=hdr("viewer")).status_code == 403
    r2 = c.post("/chat/resume", json={"thread_id": "t1", "approve": True}, headers=hdr("analyst")).json()
    assert r2["status"] == "done" and "R-1" in r2["answer"]
    assert len(sent) == 1 and sent[0]["idempotency_key"] == make_idempotency_key("analyst:t1", "C-1001", 50_000_000, "mở rộng kinh doanh")
    t = c.get("/threads/t1", headers=hdr("analyst"))
    assert t.status_code == 200 and t.json()["messages"] >= 3
    assert c.get("/threads/t1", headers=hdr("admin")).status_code == 404  # not someone else's thread


def test_hitl_reject_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []

    async def fake_mcp(*a: Any, **k: Any) -> Any:
        sent.append(a)
        return {}

    monkeypatch.setattr(tools_mod, "call_mcp_tool", fake_mcp)
    args = {"account_id": "C-1001", "requested_vnd": 1000, "reason": "r"}
    c = make_client([call("create_credit_request", args), AIMessage(content="Đã hủy")])
    c.post("/chat", json={"message": "tạo", "thread_id": "t2"}, headers=hdr("analyst"))
    r = c.post("/chat/resume", json={"thread_id": "t2", "approve": False}, headers=hdr("analyst")).json()
    assert r["status"] == "done" and sent == []


def test_invalid_args_do_not_interrupt() -> None:
    args = {"account_id": "N/A", "requested_vnd": 0, "reason": "x"}
    c = make_client([call("create_credit_request", args), AIMessage(content="Thiếu thông tin")])
    r = c.post("/chat", json={"message": "nhờ research", "thread_id": "t3"}, headers=hdr("analyst")).json()
    assert r["status"] == "done"


def test_viewer_denied_tools_are_refused_not_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("backend must not be called for denied tools")

    monkeypatch.setattr(tools_mod, "call_mcp_tool", boom)
    c = make_client([call("read_erp", {"account_id": "C-1"}), AIMessage(content="Bạn không có quyền")])
    r = c.post("/chat", json={"message": "đơn hàng", "thread_id": "t4"}, headers=hdr("viewer")).json()
    assert r["status"] == "done" and "read_erp" in r["denied_tools"] and "read_erp" in r["tool_calls"]


def test_tools_call_rbac() -> None:
    c = make_client([AIMessage(content="x")])
    assert c.post("/tools/call", json={"tool": "read_erp", "args": {}}, headers=hdr("viewer")).status_code == 403
    assert c.post("/tools/call", json={"tool": "nope", "args": {}}, headers=hdr("viewer")).status_code == 404


def test_empty_answer_triggers_one_synthesis_retry() -> None:
    c = make_client([AIMessage(content=""), AIMessage(content="Tổng hợp xong")])
    r = c.post("/chat", json={"message": "hi", "thread_id": "t5"}, headers=hdr("analyst")).json()
    assert r["answer"] == "Tổng hợp xong"
