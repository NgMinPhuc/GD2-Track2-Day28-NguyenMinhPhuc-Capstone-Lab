#!/usr/bin/env python3
"""Wait for CP1/CP2 services to become ready (handles one-shot containers cleanly)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def wait_http(name: str, url: str, headers: dict[str, str] | None = None, timeout: int = 180) -> None:
    deadline = time.time() + timeout
    last_err = ""
    while time.time() < deadline:
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with _LOCAL_OPENER.open(req, timeout=5) as resp:
                if 200 <= resp.status < 300:
                    print(f"[wait] {name}: ready (HTTP {resp.status})")
                    return
        except Exception as exc:
            last_err = str(exc)
        time.sleep(2)
    print(f"[wait] ERROR: {name} not ready after {timeout}s ({last_err})", file=sys.stderr)
    raise SystemExit(1)


def wait_container_health(container: str, timeout: int = 240) -> None:
    deadline = time.time() + timeout
    last_state = ""
    while time.time() < deadline:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", container],
            capture_output=True,
            text=True,
        )
        state = proc.stdout.strip()
        last_state = state or proc.stderr.strip()
        if state == "healthy":
            print(f"[wait] {container}: healthy")
            return
        time.sleep(3)
    print(f"[wait] ERROR: {container} not healthy after {timeout}s (last={last_state})", file=sys.stderr)
    raise SystemExit(1)


def wait_oneshot_exit_zero(container: str, timeout: int = 120) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", container],
            capture_output=True,
            text=True,
        )
        parts = proc.stdout.strip().split()
        if len(parts) == 2 and parts[0] == "exited":
            if parts[1] == "0":
                print(f"[wait] {container}: exited 0")
                return
            print(f"[wait] ERROR: {container} exited with code {parts[1]}", file=sys.stderr)
            raise SystemExit(1)
        time.sleep(2)
    print(f"[wait] ERROR: {container} did not finish within {timeout}s", file=sys.stderr)
    raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=["core", "data", "agents", "obs", "all"], default="all")
    args = parser.parse_args()

    env = load_env(ROOT / ".env")
    qdrant_key = os.environ.get("QDRANT_API_KEY") or env.get("QDRANT_API_KEY", "")

    if args.stage in ("core", "all"):
        wait_container_health("vin-day28-postgres", timeout=120)
        wait_container_health("vin-day28-minio", timeout=120)
        wait_oneshot_exit_zero("vin-day28-minio-init", timeout=90)
        wait_http("qdrant", "http://127.0.0.1:28107/collections", headers={"api-key": qdrant_key}, timeout=90)
        wait_container_health("vin-day28-vllm-embedding", timeout=300)
        wait_container_health("vin-day28-litellm", timeout=180)
        wait_http("litellm", "http://127.0.0.1:28108/health/liveliness", timeout=120)
        wait_container_health("vin-day28-kafka", timeout=120)

    if args.stage in ("data", "all"):
        wait_container_health("vin-day28-connect", timeout=180)
        wait_http("debezium-connect", "http://127.0.0.1:28115/connectors", timeout=120)
        wait_oneshot_exit_zero("vin-day28-register-cdc", timeout=120)

    if args.stage == "agents":
        for name, port in (("mcp-data", 28112), ("mcp-knowledge", 28113), ("mcp-actions", 28114), ("research-agent", 28111), ("agent-api", 28101)):
            wait_http(name, f"http://127.0.0.1:{port}/health", timeout=180)

    if args.stage == "obs":
        wait_http("prometheus", "http://127.0.0.1:28106/-/ready", timeout=120)
        wait_http("grafana", "http://127.0.0.1:28105/api/health", timeout=120)
        wait_http("langfuse", "http://127.0.0.1:28109/api/public/health", timeout=300)


if __name__ == "__main__":
    main()
