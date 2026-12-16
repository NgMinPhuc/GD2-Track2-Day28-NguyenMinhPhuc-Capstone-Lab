#!/usr/bin/env python3
"""CP5 handover checks: agent-api auth/RBAC, sandbox isolation. Needs the stack up (make up)."""

from __future__ import annotations

from _verify_common import check, finish, http, load_env

API = "http://127.0.0.1:28101"


def login(user: str, pw: str) -> dict[str, str]:
    status, body = http("POST", f"{API}/auth/login", {"username": user, "password": pw})
    assert status == 200, f"login {user} failed: {status}"
    return {"Authorization": f"Bearer {body['access_token']}"}


def main() -> None:
    env = load_env()
    check(http("GET", f"{API}/health")[0] == 200, "agent-api /health")
    check(http("POST", f"{API}/auth/login", {"username": "analyst", "password": "wrong"})[0] == 401, "login with wrong password -> 401")
    analyst, viewer = login("analyst", env["ANALYST_PASSWORD"]), login("viewer", env["VIEWER_PASSWORD"])
    check(http("POST", f"{API}/chat", {"message": "x"})[0] == 401, "/chat without token -> 401")
    check(http("POST", f"{API}/chat/resume", {"thread_id": "t", "approve": True}, viewer)[0] == 403, "viewer /chat/resume -> 403")
    check(http("POST", f"{API}/tools/call", {"tool": "read_erp", "args": {}}, viewer)[0] == 403, "viewer read_erp via /tools/call -> 403")
    check(http("POST", f"{API}/tools/call", {"tool": "no_such_tool", "args": {}}, analyst)[0] == 404, "unknown tool -> 404")
    status, probe = http("GET", f"{API}/sandbox/probe", headers=analyst)
    check(status == 200 and "runtime" in probe, f"sandbox probe reports runtime ({probe})")
    code = "import urllib.request\ntry:\n  urllib.request.urlopen('http://example.com', timeout=3); print('NET-OK')\nexcept Exception as e: print('NET-BLOCKED')"
    status, res = http("POST", f"{API}/tools/call", {"tool": "run_python", "args": {"code": code}}, analyst)
    check(status == 200 and "NET-BLOCKED" in str(res) and "NET-OK" not in str(res), "sandbox has no network")
    finish("cp5-agent.txt")


if __name__ == "__main__":
    main()
