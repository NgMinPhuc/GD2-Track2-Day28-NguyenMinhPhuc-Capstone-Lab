from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.shared.auth import AuthError, Claims, issue_token
from services.shared.metrics import (
    A2A_TASKS_COUNTER,
    MCP_CALLS_COUNTER,
    TOOL_DENIED_COUNTER,
    authorize_mcp_call,
)

TEST_SECRET = "test-secret-key-at-least-32-bytes-long!!"


def test_authorize_mcp_call_allows_permitted_role() -> None:
    token = issue_token(sub="analyst-1", role="analyst", ttl=60, secret=TEST_SECRET)
    claims = authorize_mcp_call(
        auth_header=f"Bearer {token}",
        tool="read_erp",
        allowed_roles={"analyst", "admin"},
        secret=TEST_SECRET,
    )

    assert isinstance(claims, Claims)
    assert claims.sub == "analyst-1"
    assert claims.role == "analyst"


def test_authorize_mcp_call_denies_role_and_increments_metric() -> None:
    token = issue_token(sub="viewer-1", role="viewer", ttl=60, secret=TEST_SECRET)
    before = TOOL_DENIED_COUNTER.labels(tool="read_erp", role="viewer")._value.get()

    with pytest.raises(AuthError) as exc_info:
        authorize_mcp_call(
            auth_header=f"Bearer {token}",
            tool="read_erp",
            allowed_roles={"analyst", "admin"},
            secret=TEST_SECRET,
        )

    after = TOOL_DENIED_COUNTER.labels(tool="read_erp", role="viewer")._value.get()
    assert exc_info.value.status_code == 403
    assert after == before + 1


def test_authorize_mcp_call_rejects_missing_header_without_role_metric_crash() -> None:
    with pytest.raises(AuthError) as exc_info:
        authorize_mcp_call(
            auth_header=None,
            tool="read_crm",
            allowed_roles={"viewer", "analyst", "admin"},
            secret=TEST_SECRET,
        )
    assert exc_info.value.status_code == 401


def test_mcp_and_a2a_counters_accept_expected_labels() -> None:
    MCP_CALLS_COUNTER.labels(server="mcp-data", tool="read_crm", outcome="ok").inc()
    A2A_TASKS_COUNTER.labels(outcome="completed").inc()
    assert MCP_CALLS_COUNTER.labels(server="mcp-data", tool="read_crm", outcome="ok")._value.get() >= 1
    assert A2A_TASKS_COUNTER.labels(outcome="completed")._value.get() >= 1
