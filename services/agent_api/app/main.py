from __future__ import annotations

import contextlib
import hmac
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel

from services.shared.auth import (
    AuthError,
    Claims,
    extract_bearer_token,
    issue_token,
    verify_token,
)

from . import tracing
from .agent import default_model, run_turn
from .config import MCP_TOOL_SERVER, TOOL_ROLES, env
from .mcp_client import ToolError, call_mcp_tool
from .tools import RunContext, run_python_impl

CHATS = Counter("day28_agent_chats_total", "Agent chats", ["outcome"])
CHAT_SECONDS = Histogram("day28_agent_chat_seconds", "Agent chat latency", buckets=(1, 2, 5, 10, 20, 30, 60, 120))


class LoginReq(BaseModel):
    username: str
    password: str


class ChatReq(BaseModel):
    message: str
    thread_id: str | None = None


class ResumeReq(BaseModel):
    thread_id: str
    approve: bool


class ToolCallReq(BaseModel):
    tool: str
    args: dict[str, Any] = {}


def _short(names: list[str]) -> list[str]:
    return [n.split("-", 1)[-1] for n in names]


def create_app(model: Any = None, checkpointer: Any = None) -> FastAPI:
    state: dict[str, Any] = {"model": model, "cp": checkpointer, "cm": None}

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if state["cp"] is None:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            cm = AsyncPostgresSaver.from_conn_string(env("AGENT_STATE_DATABASE_URL"))
            state["cp"] = await cm.__aenter__()
            state["cm"] = cm
            await state["cp"].setup()
        if state["model"] is None:
            state["model"] = default_model()
        yield
        if state["cm"] is not None:
            await state["cm"].__aexit__(None, None, None)

    app = FastAPI(title="agent-api", lifespan=lifespan)

    def principal(authorization: str | None = Header(default=None)) -> tuple[Claims, str]:
        try:
            token = extract_bearer_token(authorization)
            return verify_token(token), token
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/auth/login")
    def login(req: LoginReq) -> dict[str, str]:
        users = {"analyst": env("ANALYST_PASSWORD"), "viewer": env("VIEWER_PASSWORD")}
        expected = users.get(req.username)
        if not expected or not hmac.compare_digest(req.password.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="Sai tài khoản hoặc mật khẩu")
        return {"access_token": issue_token(req.username, req.username), "token_type": "bearer", "role": req.username}

    async def _chat(claims: Claims, token: str, thread_id: str, message: str | None, resume: dict[str, Any] | None) -> dict[str, Any]:
        thread_key = f"{claims.sub}:{thread_id}"
        ctx = RunContext(token=token, role=claims.role, thread_key=thread_key)
        started = time.monotonic()
        try:
            with tracing.chat_trace(claims.sub, thread_key, message or "(resume)") as callbacks:
                out = await run_turn(ctx, state["model"], state["cp"], thread_key, message, resume, callbacks)
            CHATS.labels(outcome="ok").inc()
        except Exception as exc:
            CHATS.labels(outcome="error").inc()
            raise HTTPException(status_code=502, detail=f"Agent lỗi: {str(exc)[:200]}") from exc
        finally:
            CHAT_SECONDS.observe(time.monotonic() - started)
        return {"thread_id": thread_id, "tool_calls": _short(ctx.tool_calls), "denied_tools": sorted(set(ctx.denied)), **out}

    @app.post("/chat")
    async def chat(req: ChatReq, who: tuple[Claims, str] = Depends(principal)) -> dict[str, Any]:
        claims, token = who
        if not req.message.strip():
            raise HTTPException(status_code=422, detail="message rỗng")
        return await _chat(claims, token, req.thread_id or uuid.uuid4().hex[:12], req.message, None)

    @app.post("/chat/resume")
    async def resume(req: ResumeReq, who: tuple[Claims, str] = Depends(principal)) -> dict[str, Any]:
        claims, token = who
        if claims.role not in {"analyst", "admin"}:
            raise HTTPException(status_code=403, detail="Chỉ analyst/admin được duyệt")
        return await _chat(claims, token, req.thread_id, None, {"approved": req.approve, "by": claims.sub})

    @app.get("/threads/{thread_id}")
    async def thread(thread_id: str, who: tuple[Claims, str] = Depends(principal)) -> dict[str, Any]:
        claims, _ = who
        cfg = {"configurable": {"thread_id": f"{claims.sub}:{thread_id}"}}
        tup = await state["cp"].aget_tuple(cfg)
        if tup is None:
            raise HTTPException(status_code=404, detail="Không có thread")
        msgs = tup.checkpoint.get("channel_values", {}).get("messages", [])
        last = [{"type": getattr(m, "type", "?"), "content": str(getattr(m, "content", ""))[:200]} for m in msgs[-6:]]
        return {"thread_id": thread_id, "messages": len(msgs), "checkpoint_id": tup.checkpoint["id"], "last": last}

    @app.post("/tools/call")
    async def tools_call(req: ToolCallReq, who: tuple[Claims, str] = Depends(principal)) -> dict[str, Any]:
        claims, token = who
        if req.tool not in TOOL_ROLES or req.tool == "ask_research_agent":
            raise HTTPException(status_code=404, detail="Tool lạ")
        if claims.role not in TOOL_ROLES[req.tool]:
            raise HTTPException(status_code=403, detail="Thiếu quyền")
        if req.tool == "run_python":
            return {"tool": req.tool, "result": await run_python_impl(RunContext(token, claims.role, "direct"), str(req.args.get("code", "")))}
        if req.tool not in MCP_TOOL_SERVER:
            raise HTTPException(status_code=404, detail="Tool lạ")
        try:
            return {"tool": req.tool, "result": await call_mcp_tool(req.tool, req.args, token)}
        except ToolError as exc:
            raise HTTPException(status_code=exc.status_code if exc.status_code in (401, 403) else 502, detail=str(exc)) from exc

    @app.get("/sandbox/probe")
    async def probe(who: tuple[Claims, str] = Depends(principal)) -> dict[str, Any]:
        import httpx

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(env("SANDBOX_URL", "http://sandbox-runner:28117").rstrip("/") + "/probe", headers={"Authorization": f"Bearer {env('SANDBOX_TOKEN')}"})
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail="sandbox lỗi")
        return resp.json()

    return app


app = create_app()
