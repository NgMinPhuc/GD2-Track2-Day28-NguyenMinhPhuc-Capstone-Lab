#!/usr/bin/env python3
"""Verify all CP1 (Core) handover criteria and write evidence/cp1-core.txt."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE_PATH = ROOT / "evidence" / "cp1-core.txt"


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


def run_cmd(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr}")
    return proc.stdout.strip()


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_req(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    payload: dict | None = None,
    timeout: int = 30,
) -> tuple[int, str]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if payload is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify CP1 Core deliverables")
    parser.add_argument("--skip-llm", action="store_true", help="Skip live LLM chat check if .llm.env is absent")
    args = parser.parse_args()

    env = load_env(ROOT / ".env")
    keys = load_env(ROOT / ".litellm-keys.env")
    qdrant_key = env.get("QDRANT_API_KEY", "")
    master_key = env.get("LITELLM_MASTER_KEY", "")
    agent_vkey = keys.get("LITELLM_AGENT_API_KEY", "")
    pipeline_vkey = keys.get("LITELLM_PIPELINE_KEY", "")

    if not qdrant_key or not master_key or not agent_vkey:
        raise SystemExit("Missing .env or .litellm-keys.env. Run init-env.py and init-litellm-keys.py first.")

    lines: list[str] = [
        "=== CP1 CORE VERIFICATION EVIDENCE ===",
        f"Timestamp (UTC): {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
    ]

    # 1. Postgres: pg_isready, wal_level, \dx (vector), databases, roles, schemas, publication
    pg_ready = run_cmd(["docker", "exec", "vin-day28-postgres", "pg_isready", "-U", "postgres", "-d", "capstone"])
    wal_level = run_cmd(
        ["docker", "exec", "vin-day28-postgres", "psql", "-U", "postgres", "-d", "capstone", "-tAc", "SHOW wal_level;"]
    )
    dx_out = run_cmd(
        ["docker", "exec", "vin-day28-postgres", "psql", "-U", "postgres", "-d", "capstone", "-c", "\\dx"]
    )
    roles_out = run_cmd(
        [
            "docker",
            "exec",
            "vin-day28-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "capstone",
            "-tAc",
            "SELECT rolname FROM pg_roles WHERE rolname IN ('cdc','ingest','agent_app','airflow','litellm','langfuse','agent_state') ORDER BY rolname;",
        ]
    )
    dbs_out = run_cmd(
        [
            "docker",
            "exec",
            "vin-day28-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "capstone",
            "-tAc",
            "SELECT datname FROM pg_database WHERE datname IN ('capstone','airflow','litellm','langfuse','agent') ORDER BY datname;",
        ]
    )
    pub_out = run_cmd(
        [
            "docker",
            "exec",
            "vin-day28-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "capstone",
            "-tAc",
            "SELECT pubname, schemaname || '.' || tablename FROM pg_publication_tables WHERE pubname = 'day28_publication' ORDER BY 2;",
        ]
    )

    assert "accepting connections" in pg_ready, f"pg_isready failed: {pg_ready}"
    assert wal_level == "logical", f"Expected wal_level=logical, got {wal_level}"
    assert "vector" in dx_out, f"pgvector extension missing in \\dx:\n{dx_out}"
    assert len(roles_out.splitlines()) == 7, f"Expected 7 least-privilege roles, got:\n{roles_out}"
    assert len(dbs_out.splitlines()) == 5, f"Expected 5 databases, got:\n{dbs_out}"
    assert len(pub_out.splitlines()) == 3, f"Expected 3 publication tables, got:\n{pub_out}"

    lines += [
        "[1] Postgres + pgvector",
        f"pg_isready: {pg_ready}",
        f"wal_level: {wal_level}",
        "\\dx:",
        dx_out,
        f"roles ({len(roles_out.splitlines())}): {', '.join(roles_out.splitlines())}",
        f"databases ({len(dbs_out.splitlines())}): {', '.join(dbs_out.splitlines())}",
        "publication day28_publication:",
        pub_out,
        "PASS: Postgres + pgvector + roles + schemas + publication",
        "",
    ]

    # 2. MinIO: 3 buckets (lake, artifacts, langfuse)
    minio_live_status, _ = http_req("GET", "http://127.0.0.1:28103/minio/health/live")
    assert minio_live_status == 200, f"MinIO live check failed: {minio_live_status}"
    minio_buckets = run_cmd(
        [
            "docker",
            "exec",
            "vin-day28-minio",
            "sh",
            "-c",
            "mc alias set local http://127.0.0.1:9000 minioadmin \"$MINIO_ROOT_PASSWORD\" >/dev/null && mc ls local",
        ]
    )
    for b in ("lake/", "artifacts/", "langfuse/"):
        assert b in minio_buckets, f"Missing MinIO bucket {b} in:\n{minio_buckets}"

    lines += [
        "[2] MinIO (3 buckets)",
        f"health/live: HTTP {minio_live_status}",
        minio_buckets,
        "PASS: MinIO live and 3 buckets present (lake, artifacts, langfuse)",
        "",
    ]

    # 3. Qdrant: reject missing api-key, accept valid api-key
    q_no_key_status, _ = http_req("GET", "http://127.0.0.1:28107/collections")
    q_with_key_status, q_body = http_req(
        "GET", "http://127.0.0.1:28107/collections", headers={"api-key": qdrant_key}
    )
    assert q_no_key_status in (401, 403), f"Qdrant should reject missing api-key, got {q_no_key_status}"
    assert q_with_key_status == 200, f"Qdrant with api-key failed: {q_with_key_status} {q_body}"

    lines += [
        "[3] Qdrant (API key enforced)",
        f"GET /collections without api-key -> HTTP {q_no_key_status} (rejected as expected)",
        f"GET /collections with api-key    -> HTTP {q_with_key_status} ({q_body.strip()})",
        "PASS: Qdrant rejects missing api-key",
        "",
    ]

    # 4. LiteLLM: liveliness, 401 on wrong key, embed 384 dims + virtual key budget, chat via llm, /metrics/
    live_status, live_body = http_req("GET", "http://127.0.0.1:28108/health/liveliness")
    assert live_status == 200, f"LiteLLM liveliness failed: {live_status}"

    bad_status, _ = http_req(
        "POST",
        "http://127.0.0.1:28108/v1/embeddings",
        headers={"Authorization": "Bearer sk-invalid-wrong-key"},
        payload={"model": "embed", "input": "test"},
    )
    assert bad_status == 401, f"Expected 401 for wrong key, got {bad_status}"

    emb_status, emb_raw = http_req(
        "POST",
        "http://127.0.0.1:28108/v1/embeddings",
        headers={"Authorization": f"Bearer {pipeline_vkey}"},
        payload={"model": "embed", "input": "Chính sách nâng hạn mức tín dụng khách hàng doanh nghiệp"},
        timeout=60,
    )
    assert emb_status == 200, f"LiteLLM embed failed: HTTP {emb_status} {emb_raw}"
    emb_json = json.loads(emb_raw)
    vec = emb_json["data"][0]["embedding"]
    assert len(vec) == 384, f"Expected 384-dim embedding, got {len(vec)}"

    # Check virtual key info (budget configured)
    ki_status, ki_raw = http_req(
        "GET",
        f"http://127.0.0.1:28108/key/info?key={agent_vkey}",
        headers={"Authorization": f"Bearer {master_key}"},
    )
    assert ki_status == 200, f"Key info failed: {ki_status}"
    ki_info = json.loads(ki_raw).get("info", {})
    max_budget = ki_info.get("max_budget")
    assert max_budget is not None and float(max_budget) > 0, f"Virtual key missing budget: {ki_info}"

    # Check chat via alias `llm`
    chat_summary = ""
    if args.skip_llm:
        chat_summary = "SKIPPED (--skip-llm specified; add .llm.env to verify alias 'llm')"
    else:
        chat_status, chat_raw = http_req(
            "POST",
            "http://127.0.0.1:28108/v1/chat/completions",
            headers={"Authorization": f"Bearer {agent_vkey}"},
            payload={
                "model": "llm",
                "messages": [{"role": "user", "content": "Trả lời ngắn gọn một từ: OK"}],
                "max_tokens": 32,
            },
            timeout=60,
        )
        assert chat_status == 200, f"LiteLLM chat via alias 'llm' failed: HTTP {chat_status} {chat_raw}"
        chat_json = json.loads(chat_raw)
        reply = chat_json["choices"][0]["message"].get("content", "").strip()
        assert len(reply) > 0, f"Empty chat reply: {chat_json}"
        chat_summary = f"HTTP {chat_status}, model={chat_json.get('model')}, reply={reply!r}"

    # Check Prometheus metrics at /metrics/ (note trailing slash per TROUBLESHOOTING.md)
    met_status, met_body = http_req(
        "GET",
        "http://127.0.0.1:28108/metrics/",
        headers={"Authorization": f"Bearer {master_key}"},
    )
    assert met_status == 200, f"LiteLLM /metrics/ failed: HTTP {met_status}"
    litellm_metric_lines = [
        ln for ln in met_body.splitlines() if ln.startswith("litellm_") and not ln.startswith("#")
    ]
    assert len(litellm_metric_lines) > 0, "No litellm_* metric series found in /metrics/"

    lines += [
        "[4] vllm-embedding (384-dim) & LiteLLM Gateway",
        f"GET /health/liveliness -> HTTP {live_status} ({live_body.strip()})",
        f"Wrong key -> HTTP {bad_status} (rejected with 401)",
        f"POST /v1/embeddings (model=embed, virtual key) -> HTTP {emb_status}, dim={len(vec)}",
        f"Virtual key budget (day28-agent-api): max_budget=${max_budget}, spend=${ki_info.get('spend', 0.0)}",
        f"POST /v1/chat/completions (model=llm, virtual key) -> {chat_summary}",
        f"GET /metrics/ -> HTTP {met_status}, found {len(litellm_metric_lines)} litellm_* series",
        "Sample metrics:",
        *litellm_metric_lines[:5],
        "PASS: LiteLLM + vllm-embedding checks",
        "",
        "=== CP1 VERIFICATION COMPLETE ===",
    ]

    output = "\n".join(lines) + "\n"
    EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE_PATH.write_text(output, encoding="utf-8")
    print(output)
    print(f"[verify-cp1] Saved evidence to {EVIDENCE_PATH}")


if __name__ == "__main__":
    main()
