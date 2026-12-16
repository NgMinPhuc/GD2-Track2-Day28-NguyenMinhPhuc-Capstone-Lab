from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from typing import Any


def enabled() -> bool:
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


@contextlib.contextmanager
def chat_trace(user: str, session_id: str, message: str) -> Iterator[list[Any]]:
    """One 'agent-chat' trace per turn; yields LangChain callbacks (CHAT/TOOL spans). No-op if Langfuse is off."""
    if not enabled():
        yield []
        return
    try:
        from langfuse import get_client
        from langfuse.langchain import CallbackHandler
    except ImportError:
        yield []
        return
    client = get_client()
    with client.start_as_current_span(name="agent-chat", input={"message": message[:500]}) as span:
        span.update_trace(name="agent-chat", user_id=user, session_id=session_id)
        yield [CallbackHandler()]
    client.flush()
