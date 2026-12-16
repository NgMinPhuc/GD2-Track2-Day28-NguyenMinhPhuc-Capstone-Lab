from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
API = os.environ.get("AGENT_API_URL", "http://127.0.0.1:28101")


def _env() -> dict[str, str]:
    out: dict[str, str] = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return {**out, **os.environ}


class Client:
    def __init__(self, role: str, password: str) -> None:
        self.http = httpx.Client(base_url=API, timeout=180.0, trust_env=False)
        r = self.http.post("/auth/login", json={"username": role, "password": password})
        assert r.status_code == 200, f"login {role}: {r.status_code} {r.text}"
        self.headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    def chat(self, message: str, thread_id: str | None = None) -> dict[str, Any]:
        r = self.http.post("/chat", json={"message": message, "thread_id": thread_id or uuid.uuid4().hex[:10]}, headers=self.headers)
        assert r.status_code == 200, r.text
        return r.json()

    def resume(self, thread_id: str, approve: bool) -> httpx.Response:
        return self.http.post("/chat/resume", json={"thread_id": thread_id, "approve": approve}, headers=self.headers)

    def tool(self, tool: str, **args: Any) -> Any:
        r = self.http.post("/tools/call", json={"tool": tool, "args": args}, headers=self.headers)
        assert r.status_code == 200, f"{tool}: {r.status_code} {r.text}"
        return r.json()["result"]

    def threads(self, thread_id: str) -> httpx.Response:
        return self.http.get(f"/threads/{thread_id}", headers=self.headers)


@pytest.fixture(scope="session")
def analyst() -> Client:
    return Client("analyst", _env()["ANALYST_PASSWORD"])


@pytest.fixture(scope="session")
def viewer() -> Client:
    return Client("viewer", _env()["VIEWER_PASSWORD"])


@pytest.fixture(scope="session")
def account(analyst: Client) -> dict[str, Any]:
    """An active account picked at runtime (no hardcoded IDs)."""
    rows = analyst.tool("read_crm", limit=50)["rows"]
    active = [r for r in rows if r["status"] == "active"] or rows
    return active[0]


def find_key(obj: Any, key: str) -> Any:
    """First value of `key` anywhere inside nested JSON."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            hit = find_key(v, key)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = find_key(v, key)
            if hit is not None:
                return hit
    return None


def dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def credit_rows(client: Client, account_id: str) -> list[dict[str, Any]]:
    return client.tool("read_erp", account_id=account_id, kind="credit_requests", limit=100)["rows"]
