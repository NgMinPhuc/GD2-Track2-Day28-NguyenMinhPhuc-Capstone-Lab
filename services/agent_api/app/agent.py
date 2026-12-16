from __future__ import annotations

from typing import Any

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from .config import env
from .prompt import SYSTEM_PROMPT
from .tools import RunContext, build_tools


def default_model() -> Any:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model="llm",
        base_url=env("LITELLM_URL", "http://litellm:4000").rstrip("/") + "/v1",
        api_key=env("LITELLM_API_KEY") or env("LITELLM_AGENT_API_KEY", "none"),
        temperature=0,
        max_tokens=int(env("AGENT_MAX_TOKENS", "4096")),
        timeout=90,
    )


def build_agent(ctx: RunContext, model: Any, checkpointer: Any) -> Any:
    return create_agent(model=model, tools=build_tools(ctx), system_prompt=SYSTEM_PROMPT, checkpointer=checkpointer)


def _final_text(result: dict[str, Any]) -> str:
    for msg in reversed(result.get("messages", [])):
        if isinstance(msg, AIMessage) and not msg.tool_calls:
            content = msg.content
            if isinstance(content, list):
                content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
            return str(content).strip()
    return ""


def _interrupt_payload(result: dict[str, Any]) -> dict[str, Any] | None:
    items = result.get("__interrupt__")
    if not items:
        return None
    first = items[0]
    return dict(getattr(first, "value", first))


async def run_turn(
    ctx: RunContext,
    model: Any,
    checkpointer: Any,
    thread_key: str,
    message: str | None = None,
    resume: dict[str, Any] | None = None,
    callbacks: list[Any] | None = None,
) -> dict[str, Any]:
    agent = build_agent(ctx, model, checkpointer)
    config = {"configurable": {"thread_id": thread_key}, "callbacks": callbacks or [], "recursion_limit": 40}
    payload: Any = Command(resume=resume) if resume is not None else {"messages": [HumanMessage(content=message or "")]}
    result = await agent.ainvoke(payload, config)
    pending = _interrupt_payload(result)
    if pending:
        return {"status": "approval_required", "answer": "", "interrupt": pending}
    answer = _final_text(result)
    if not answer:  # model burned its budget on hidden reasoning: ask once for a synthesis
        result = await agent.ainvoke(
            {"messages": [HumanMessage(content="Hãy tổng hợp câu trả lời cuối cùng cho người dùng dựa trên kết quả công cụ ở trên.")]},
            config,
        )
        answer = _final_text(result)
    return {"status": "done", "answer": answer}
