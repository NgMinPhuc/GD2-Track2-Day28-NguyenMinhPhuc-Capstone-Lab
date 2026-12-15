#!/usr/bin/env python3
"""Bootstrap LiteLLM virtual keys with per-service budgets idempotently.

Creates virtual keys for agent-api, research-agent, pipeline, and mcp-knowledge
and stores them in .litellm-keys.env (gitignored).
"""

from __future__ import annotations

import json
import os
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
KEYS_FILE = ROOT / ".litellm-keys.env"
LITELLM_URL = os.environ.get("LITELLM_URL", "http://127.0.0.1:28108")

SERVICE_KEYS = [
    {
        "env_var": "LITELLM_AGENT_API_KEY",
        "key_alias": "day28-agent-api",
        "max_budget": 1.0,
        "models": ["llm", "embed"],
    },
    {
        "env_var": "LITELLM_RESEARCH_AGENT_KEY",
        "key_alias": "day28-research-agent",
        "max_budget": 0.5,
        "models": ["llm", "embed"],
    },
    {
        "env_var": "LITELLM_PIPELINE_KEY",
        "key_alias": "day28-pipeline",
        "max_budget": 0.5,
        "models": ["embed"],
    },
    {
        "env_var": "LITELLM_MCP_KNOWLEDGE_KEY",
        "key_alias": "day28-mcp-knowledge",
        "max_budget": 0.5,
        "models": ["embed"],
    },
]


def load_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(method: str, url: str, token: str, payload: dict | None = None) -> tuple[int, dict]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _LOCAL_OPENER.open(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return exc.code, parsed


def key_is_valid(master_key: str, virtual_key: str) -> bool:
    if not virtual_key:
        return False
    status, _ = http_json("GET", f"{LITELLM_URL}/key/info?key={virtual_key}", master_key)
    return status == 200


def main() -> None:
    env = load_env(ENV_FILE)
    master_key = os.environ.get("LITELLM_MASTER_KEY") or env.get("LITELLM_MASTER_KEY", "")
    if not master_key:
        print("[litellm-keys] LITELLM_MASTER_KEY not found in .env", file=sys.stderr)
        raise SystemExit(1)

    existing = load_env(KEYS_FILE)
    result: dict[str, str] = {}

    for spec in SERVICE_KEYS:
        env_var = spec["env_var"]
        current = existing.get(env_var, "")
        if key_is_valid(master_key, current):
            print(f"[litellm-keys] Preserved valid key for {spec['key_alias']} ({env_var}).")
            result[env_var] = current
            continue

        # Delete stale alias if it exists in DB from a previous run
        http_json("POST", f"{LITELLM_URL}/key/delete", master_key, {"key_aliases": [spec["key_alias"]]})

        payload = {
            "key_alias": spec["key_alias"],
            "max_budget": spec["max_budget"],
            "models": spec["models"],
            "metadata": {"service": spec["key_alias"], "project": "vin-day28"},
        }
        status, resp = http_json("POST", f"{LITELLM_URL}/key/generate", master_key, payload)
        if status != 200 or "key" not in resp:
            print(f"[litellm-keys] Failed to create {spec['key_alias']}: HTTP {status} {resp}", file=sys.stderr)
            raise SystemExit(1)

        result[env_var] = resp["key"]
        print(
            f"[litellm-keys] Created virtual key for {spec['key_alias']} "
            f"(budget=${spec['max_budget']}, models={spec['models']})."
        )

    lines = [
        "# Auto-generated LiteLLM virtual keys (DO NOT COMMIT)",
        *(f"{k}={v}" for k, v in result.items()),
    ]
    KEYS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(KEYS_FILE, stat.S_IRUSR | stat.S_IWUSR)
    print(f"[litellm-keys] Saved {len(result)} virtual keys to {KEYS_FILE}.")


if __name__ == "__main__":
    main()
