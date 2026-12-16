from __future__ import annotations

from typing import Any

import httpx
from langchain_core.tools import StructuredTool
from langgraph.types import interrupt

from services.shared.metrics import TOOL_DENIED_COUNTER

from .config import TOOL_ROLES, env
from .hitl import build_interrupt, make_idempotency_key, validate_credit_args
from .mcp_client import ToolError, call_mcp_tool


class RunContext:
    """Per-request state shared by tools (caller identity + audit of what happened)."""

    def __init__(self, token: str, role: str, thread_key: str) -> None:
        self.token = token
        self.role = role
        self.thread_key = thread_key
        self.tool_calls: list[str] = []
        self.denied: list[str] = []


def _fmt(result: Any) -> str:
    import json

    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)[:6000]


async def _mcp(ctx: RunContext, name: str, **args: Any) -> str:
    ctx.tool_calls.append(name)
    try:
        return _fmt(await call_mcp_tool(name, args, ctx.token))
    except ToolError as exc:
        if exc.status_code in (401, 403):
            ctx.denied.append(name)
            TOOL_DENIED_COUNTER.labels(tool=name, role=ctx.role).inc()
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return f"LỖI công cụ {name}: {str(exc)[:200]}"


async def run_python_impl(ctx: RunContext, code: str) -> str:
    ctx.tool_calls.append("run_python")
    url = env("SANDBOX_URL", "http://sandbox-runner:28117").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(f"{url}/run", json={"code": code}, headers={"Authorization": f"Bearer {env('SANDBOX_TOKEN')}"})
        if resp.status_code != 200:
            return f"LỖI sandbox HTTP {resp.status_code}"
        d = resp.json()
        return (
            f"exit_code={d['exit_code']} timed_out={d['timed_out']} runtime={d['runtime']}\n"
            f"stdout:\n{d['stdout']}\nstderr:\n{d['stderr']}"
        )
    except Exception as exc:  # noqa: BLE001
        return f"LỖI sandbox: {str(exc)[:200]}"


async def ask_research_impl(ctx: RunContext, question: str) -> str:
    ctx.tool_calls.append("ask_research_agent")
    url = env("RESEARCH_AGENT_URL", "http://research-agent:28111").rstrip("/")
    payload = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "message/send",
        "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": question}]}},
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(f"{url}/", json=payload, headers={"Authorization": f"Bearer {env('A2A_TOKEN')}"})
        if resp.status_code != 200:
            return f"LỖI research-agent HTTP {resp.status_code}"
        result = resp.json().get("result", {})
        state = result.get("status", {}).get("state")
        if state != "completed":
            return f"research-agent thất bại: {result.get('status', {}).get('message', state)}"
        parts: list[str] = []
        for art in result.get("artifacts", []):
            for p in art.get("parts", []):
                parts.append(p.get("text") or str(p.get("data", "")))
        return "\n".join(parts)
    except Exception as exc:  # noqa: BLE001
        return f"LỖI research-agent: {str(exc)[:200]}"


async def create_credit_impl(ctx: RunContext, account_id: str, requested_vnd: int, reason: str) -> str:
    bad = validate_credit_args(account_id, requested_vnd, reason)
    if bad:
        return f"THAM SỐ KHÔNG HỢP LỆ: {bad}"
    decision = interrupt(build_interrupt(account_id, requested_vnd, reason))
    if not (isinstance(decision, dict) and decision.get("approved")):
        return "Người duyệt đã từ chối, không ghi gì vào ERP."
    key = make_idempotency_key(ctx.thread_key, account_id, requested_vnd, reason)
    return await _mcp(
        ctx,
        "create_credit_request",
        account_id=account_id.strip(),
        requested_vnd=requested_vnd,
        reason=reason.strip(),
        idempotency_key=key,
    )


def _denied_tool(ctx: RunContext, name: str, description: str, schema_fn: Any) -> StructuredTool:
    async def refuse(**_: Any) -> str:
        ctx.tool_calls.append(name)
        ctx.denied.append(name)
        TOOL_DENIED_COUNTER.labels(tool=name, role=ctx.role).inc()
        return f"TỪ CHỐI: vai trò '{ctx.role}' không được dùng công cụ {name}."

    return StructuredTool.from_function(coroutine=refuse, name=name, description=description, args_schema=schema_fn)


def build_tools(ctx: RunContext) -> list[StructuredTool]:
    from pydantic import BaseModel, Field

    class DescribeArgs(BaseModel):
        name: str | None = Field(default=None, description="Tên dataset (bỏ trống để liệt kê)")

    class CrmArgs(BaseModel):
        account_id: str | None = Field(default=None, description="Mã khách C-<số>")
        region: str | None = None
        segment: str | None = None
        limit: int = 20

    class ErpArgs(BaseModel):
        account_id: str | None = None
        kind: str = Field(default="orders", description="orders hoặc credit_requests")
        status: str | None = None
        limit: int = 20

    class GoldArgs(BaseModel):
        view: str = Field(default="account_facts", description="account_facts hoặc region_summary")
        account_id: str | None = None

    class LineageArgs(BaseModel):
        limit: int = 20

    class SearchArgs(BaseModel):
        query: str
        top_k: int = 4
        category: str | None = None

    class DocArgs(BaseModel):
        doc_id: str

    class CreditArgs(BaseModel):
        account_id: str = Field(description="Mã khách dạng C-<số>, người dùng phải nêu rõ")
        requested_vnd: int = Field(description="Số tiền VND, > 0, người dùng phải nêu rõ")
        reason: str = Field(description="Lý do, người dùng phải nêu rõ")

    class CodeArgs(BaseModel):
        code: str = Field(description="Mã Python chạy trong sandbox không có mạng")

    class ResearchArgs(BaseModel):
        question: str

    def mcp_tool(name: str, desc: str, schema: Any) -> StructuredTool:
        async def fn(**kwargs: Any) -> str:
            return await _mcp(ctx, name, **kwargs)

        return StructuredTool.from_function(coroutine=fn, name=name, description=desc, args_schema=schema)

    async def run_python(code: str) -> str:
        return await run_python_impl(ctx, code)

    async def ask_research_agent(question: str) -> str:
        return await ask_research_impl(ctx, question)

    async def create_credit_request(account_id: str, requested_vnd: int, reason: str) -> str:
        return await create_credit_impl(ctx, account_id, requested_vnd, reason)

    specs: list[tuple[str, str, Any, Any]] = [
        ("describe_dataset", "Mô tả các dataset/bảng có sẵn.", DescribeArgs, None),
        ("read_crm", "Đọc CRM: tên, vùng, phân khúc, hạn mức tín dụng của khách.", CrmArgs, None),
        ("read_erp", "Đọc ERP: đơn hàng hoặc yêu cầu hạn mức. Chỉ analyst/admin.", ErpArgs, None),
        ("query_gold", "Truy vấn Gold (doanh thu xác nhận...). Kết quả kèm gold_version.", GoldArgs, None),
        ("get_lineage", "Xem lineage/phiên bản dữ liệu Gold gần đây.", LineageArgs, None),
        ("search_documents", "Tìm tài liệu chính sách (lọc theo vai trò).", SearchArgs, None),
        ("get_document", "Đọc một tài liệu theo doc_id.", DocArgs, None),
        ("create_credit_request", "Tạo yêu cầu nâng hạn mức (cần người duyệt). Chỉ gọi khi người dùng nêu rõ mã khách, số tiền, lý do.", CreditArgs, create_credit_request),
        ("run_python", "Chạy Python trong sandbox cô lập, không có mạng.", CodeArgs, run_python),
        ("ask_research_agent", "Nhờ research agent (A2A) tìm và tóm tắt chính sách. Chỉ để nghiên cứu, không ghi dữ liệu.", ResearchArgs, ask_research_agent),
    ]
    tools: list[StructuredTool] = []
    for name, desc, schema, coroutine in specs:
        if ctx.role not in TOOL_ROLES[name]:
            tools.append(_denied_tool(ctx, name, desc, schema))
        elif coroutine is not None:
            tools.append(StructuredTool.from_function(coroutine=coroutine, name=name, description=desc, args_schema=schema))
        else:
            tools.append(mcp_tool(name, desc, schema))
    return tools
