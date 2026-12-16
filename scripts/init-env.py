#!/usr/bin/env python3
"""Generate .env with random secrets (>= 32 hex chars) idempotently.

Reads variable names from .env.example, preserves any existing values in .env,
and fills missing secret values using secrets.token_hex(16) (32 chars >= 24).
LLM_API_KEY and LLM_MODEL are intentionally left for .llm.env (not populated here).
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = ROOT / ".env.example"
ENV_FILE = ROOT / ".env"

# Keys that belong in .llm.env (user-supplied) rather than auto-generated in .env
LLM_ONLY_KEYS = {"LLM_API_KEY", "LLM_MODEL", "LITELLM_CONFIG"}


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip()
    return values


def generate_secret(key: str) -> str:
    token = secrets.token_hex(16)  # 32 hex characters (>= 24)
    if key == "LANGFUSE_ENCRYPTION_KEY":
        return secrets.token_hex(32)  # Langfuse requires exactly 64 hex chars
    if key == "LANGFUSE_PUBLIC_KEY":
        return f"pk-lf-{token}"
    if key == "LANGFUSE_SECRET_KEY":
        return f"sk-lf-{token}"
    if key == "LITELLM_MASTER_KEY":
        return f"sk-{token}"
    return token


def main() -> None:
    if not ENV_EXAMPLE.exists():
        raise SystemExit(f"Missing {ENV_EXAMPLE}")

    existing = parse_env(ENV_FILE)
    example_lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()

    out_lines: list[str] = []
    generated_count = 0

    for raw_line in example_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out_lines.append(raw_line)
            continue

        key, _ = stripped.split("=", 1)
        key = key.strip()
        if key in LLM_ONLY_KEYS:
            # Keep blank in .env; real values live in .llm.env
            val = existing.get(key, "")
            out_lines.append(f"{key}={val}")
            continue

        if existing.get(key):
            out_lines.append(f"{key}={existing[key]}")
        else:
            out_lines.append(f"{key}={generate_secret(key)}")
            generated_count += 1

    ENV_FILE.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    # Best-effort chmod 600 on POSIX
    if os.name != "nt":
        os.chmod(ENV_FILE, stat.S_IRUSR | stat.S_IWUSR)

    print(f"[init-env] Wrote {ENV_FILE} (generated {generated_count} new secrets, preserved {len(existing)} existing).")
    llm_env = ROOT / ".llm.env"
    if not llm_env.exists():
        print("[init-env] Note: .llm.env not found. Create .llm.env with LLM_API_KEY and LLM_MODEL before testing alias 'llm'.")


if __name__ == "__main__":
    main()
