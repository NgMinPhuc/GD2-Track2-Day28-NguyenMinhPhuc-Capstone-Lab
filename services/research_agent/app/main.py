from __future__ import annotations

import hmac
import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from services.shared.auth import extract_bearer_token, issue_token
from services.shared.metrics import A2A_TASKS_COUNTER

AGENT_CARD: dict[str, Any] = {
    "name": "research-agent",
    "description": "Policy research A2A agent that retrieves internal documents via mcp-knowledge and summarizes in Vietnamese with [DOC-...] citations.",
    "url": os.environ.get("RESEARCH_AGENT_URL", "http://research-agent:28111"),
    "version": "1.0.0",
    "capabilities": {"streaming": False, "pushNotifications": False},
    "skills": [
        {
            "id": "policy-research",
            "name": "Policy Research",
            "description": "Search and summarize Vietnamese internal policy documents with citations.",
        }
    ],
}


def _default_search(query: str, bearer_token: str) -> list[dict[str, Any]]:
    mcp_url = os.environ.get("MCP_KNOWLEDGE_URL", "http://mcp-knowledge:28113/mcp")
    payload = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "tools/call",
        "params": {
            "name": "search_documents",
            "arguments": {"query": query, "top_k": 4},
        },
    }
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json, text/event-stream",
    }
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(mcp_url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    result = data.get("result", {})
    structured = result.get("structuredContent") or {}
    return list(structured.get("hits", []))


def _default_llm(prompt: str) -> str:
    base_url = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
    api_key = os.environ.get("LITELLM_API_KEY", "")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            f"{base_url}/v1/chat/completions",
            json={
                "model": "llm",
                "temperature": 0,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Ban la tro ly nghien cuu chinh sach noi bo. "
                            "Chi su dung thong tin trong tai lieu duoc cung cap, tra loi bang tieng Viet toi da 5 cau, "
                            "va bat buoc trich dan ma tai lieu dang [DOC-...]."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
            },
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
    return str(data["choices"][0]["message"]["content"]).strip()


class ResearchAgentService:
    """A2A policy research service with constant-time bearer auth and short-lived research JWT."""

    def __init__(
        self,
        search_fn: Callable[[str, str], list[dict[str, Any]]] | None = None,
        llm_fn: Callable[[str], str] | None = None,
        a2a_token: str | None = None,
        jwt_secret: str | None = None,
    ) -> None:
        self._search_fn = search_fn or _default_search
        self._llm_fn = llm_fn or _default_llm
        self._a2a_token = a2a_token if a2a_token is not None else os.environ.get("A2A_TOKEN", "")
        self._jwt_secret = jwt_secret

    def verify_a2a_bearer(self, auth_header: str | None) -> bool:
        if not self._a2a_token:
            return False
        try:
            provided = extract_bearer_token(auth_header)
        except Exception:
            return False
        return hmac.compare_digest(provided, self._a2a_token)

    def execute(self, question: str) -> dict[str, Any]:
        task_id = str(uuid.uuid4())
        if not question or not question.strip():
            A2A_TASKS_COUNTER.labels(outcome="failed").inc()
            return {
                "id": task_id,
                "status": {"state": "failed", "message": "Empty research question"},
                "artifacts": [],
            }

        try:
            research_jwt = issue_token(
                sub="research-agent",
                role="research",
                ttl=120,
                secret=self._jwt_secret,
            )
            hits = self._search_fn(question.strip(), research_jwt)
            doc_ids = [str(h.get("doc_id")) for h in hits if h.get("doc_id")]
            context_text = "\n\n".join(
                f"[{h.get('doc_id', 'DOC-UNKNOWN')}] {h.get('title', '')}: {h.get('content', '')}"
                for h in hits
            )
            prompt = f"Cau hoi: {question.strip()}\n\nTai lieu tham khao:\n{context_text}"
            answer = self._llm_fn(prompt)

            A2A_TASKS_COUNTER.labels(outcome="completed").inc()
            return {
                "id": task_id,
                "status": {"state": "completed"},
                "artifacts": [
                    {"name": "answer", "parts": [{"kind": "text", "text": answer}]},
                    {"name": "sources", "parts": [{"kind": "data", "data": {"sources": doc_ids}}]},
                ],
            }
        except Exception as exc:
            A2A_TASKS_COUNTER.labels(outcome="failed").inc()
            return {
                "id": task_id,
                "status": {"state": "failed", "message": str(exc)[:200]},
                "artifacts": [],
            }


def _extract_question(params: dict[str, Any]) -> str:
    message = params.get("message") or {}
    parts = message.get("parts") or []
    texts = [str(p.get("text", "")) for p in parts if p.get("kind") == "text" or "text" in p]
    return " ".join(t for t in texts if t).strip()


def create_app(service: ResearchAgentService | None = None) -> FastAPI:
    """Create FastAPI app for research-agent A2A protocol."""
    svc = service or ResearchAgentService()
    app = FastAPI(title="research-agent")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/.well-known/agent-card.json")
    def agent_card() -> dict[str, Any]:
        return AGENT_CARD

    @app.post("/")
    async def handle_jsonrpc(request: Request) -> JSONResponse:
        auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
        if not svc.verify_a2a_bearer(auth_header):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

        body = await request.json()
        rpc_id = body.get("id")
        params = body.get("params") or {}
        question = _extract_question(params)
        result = svc.execute(question)
        return JSONResponse(
            status_code=200,
            content={"jsonrpc": "2.0", "id": rpc_id, "result": result},
        )

    return app


app = create_app()
