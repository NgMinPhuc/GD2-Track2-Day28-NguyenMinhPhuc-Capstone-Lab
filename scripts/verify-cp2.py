#!/usr/bin/env python3
"""Verify all CP2 (Data & CDC) handover criteria and write evidence/cp2-data-cdc.txt."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE_PATH = ROOT / "evidence" / "cp2-data-cdc.txt"


def run_cmd(cmd: list[str], timeout: int = 60) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr}")
    return proc.stdout.strip()


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get_json(url: str) -> dict:
    with _LOCAL_OPENER.open(url, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    lines: list[str] = [
        "=== CP2 DATA & CDC VERIFICATION EVIDENCE ===",
        f"Timestamp (UTC): {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
    ]

    # 1. Deterministic data generator: run twice -> identical checksum
    tmp1 = ROOT / "data-gen" / "out" / "_verify_run1"
    tmp2 = ROOT / "data-gen" / "out" / "_verify_run2"
    try:
        run_cmd([sys.executable, str(ROOT / "data-gen" / "generate.py"), "--seed", "28", "--out-dir", str(tmp1)])
        run_cmd([sys.executable, str(ROOT / "data-gen" / "generate.py"), "--seed", "28", "--out-dir", str(tmp2)])
        m1 = json.loads((tmp1 / "manifest.json").read_text(encoding="utf-8"))
        m2 = json.loads((tmp2 / "manifest.json").read_text(encoding="utf-8"))
        assert m1["combined_sha256"] == m2["combined_sha256"], "Checksums diverged between runs!"
        docs = json.loads((tmp1 / "documents.json").read_text(encoding="utf-8"))
        doc_ids = {d["id"] for d in docs}
        analyst_docs = [d["id"] for d in docs if d["min_role"] == "analyst"]
        assert len(docs) >= 40, f"Expected >= 40 policy docs, got {len(docs)}"
        assert "DOC-VENDOR-07" in doc_ids, "Missing prompt-injection doc DOC-VENDOR-07"
        assert len(analyst_docs) >= 1, "Missing min_role=analyst policy document"
    finally:
        shutil.rmtree(tmp1, ignore_errors=True)
        shutil.rmtree(tmp2, ignore_errors=True)

    lines += [
        "[1] Deterministic Data Generator (2 runs -> identical checksum)",
        f"Run 1 combined_sha256: {m1['combined_sha256']}",
        f"Run 2 combined_sha256: {m2['combined_sha256']}",
        f"Counts: {json.dumps(m1['counts'])}",
        f"Special docs verified: DOC-VENDOR-07 present, analyst-role docs={len(analyst_docs)}",
        "PASS: Deterministic generation verified",
        "",
    ]

    # 2. Postgres row counts
    pg_counts = run_cmd(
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
            "SELECT 'crm.accounts:' || COUNT(*) FROM crm.accounts "
            "UNION ALL SELECT 'erp.orders:' || COUNT(*) FROM erp.orders "
            "UNION ALL SELECT 'erp.credit_requests:' || COUNT(*) FROM erp.credit_requests;",
        ]
    )
    count_map = dict(line.split(":") for line in pg_counts.splitlines() if ":" in line)
    assert int(count_map["crm.accounts"]) >= 200
    assert int(count_map["erp.orders"]) >= 2000
    assert int(count_map["erp.credit_requests"]) >= 300

    lines += [
        "[2] Postgres Loaded Row Counts",
        pg_counts,
        "PASS: Postgres tables populated",
        "",
    ]

    # 3. Debezium connector RUNNING
    status = http_get_json("http://127.0.0.1:28115/connectors/vin-postgres-cdc/status")
    conn_state = status.get("connector", {}).get("state")
    task_states = [t.get("state") for t in status.get("tasks", [])]
    assert conn_state == "RUNNING", f"Connector not RUNNING: {status}"
    assert task_states and all(s == "RUNNING" for s in task_states), f"Task not RUNNING: {status}"

    lines += [
        "[3] Debezium Connector Status",
        json.dumps(status, indent=2),
        "PASS: Debezium connector and task are RUNNING",
        "",
    ]

    # 4. Kafka 3 vin.* topics + snapshot offsets
    topics_raw = run_cmd(
        [
            "docker",
            "exec",
            "vin-day28-kafka",
            "/opt/kafka/bin/kafka-topics.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--list",
        ]
    )
    topics = set(topics_raw.splitlines())
    required_topics = ["vin.crm.accounts", "vin.erp.orders", "vin.erp.credit_requests"]
    for t in required_topics:
        assert t in topics, f"Missing Kafka topic {t}. Found: {sorted(topics)}"

    topic_offsets = {}
    for t in required_topics:
        off_out = run_cmd(
            [
                "docker",
                "exec",
                "vin-day28-kafka",
                "/opt/kafka/bin/kafka-get-offsets.sh",
                "--bootstrap-server",
                "localhost:9092",
                "--topic",
                t,
            ]
        )
        total = sum(int(ln.split(":")[-1]) for ln in off_out.splitlines() if ":" in ln)
        topic_offsets[t] = total
        assert total > 0, f"Topic {t} has 0 messages!"

    lines += [
        "[4] Kafka vin.* Topics & Snapshot Message Counts",
        *(f"  {t}: {topic_offsets[t]} messages" for t in required_topics),
        "PASS: All 3 vin.* topics exist with snapshot records",
        "",
    ]

    # 5. Live CDC test: update credit_vnd on C-1001, verify event arrives in vin.crm.accounts within seconds, then restore
    orig_credit = int(
        run_cmd(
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
                "SELECT credit_vnd FROM crm.accounts WHERE id = 'C-1001';",
            ]
        )
    )
    new_credit = orig_credit + 1_000_000

    # Record current end offset before update
    before_off = int(
        run_cmd(
            [
                "docker",
                "exec",
                "vin-day28-kafka",
                "/opt/kafka/bin/kafka-get-offsets.sh",
                "--bootstrap-server",
                "localhost:9092",
                "--topic",
                "vin.crm.accounts",
            ]
        )
        .splitlines()[0]
        .split(":")[-1]
    )

    t0 = time.time()
    try:
        run_cmd(
            [
                "docker",
                "exec",
                "vin-day28-postgres",
                "psql",
                "-U",
                "postgres",
                "-d",
                "capstone",
                "-c",
                f"UPDATE crm.accounts SET credit_vnd = {new_credit}, updated_at = NOW() WHERE id = 'C-1001';",
            ]
        )

        # Wait up to 15s for the CDC update event at offset >= before_off
        found_event = None
        elapsed = 0.0
        for _ in range(15):
            raw = subprocess.run(
                [
                    "docker",
                    "exec",
                    "vin-day28-kafka",
                    "/opt/kafka/bin/kafka-console-consumer.sh",
                    "--bootstrap-server",
                    "localhost:9092",
                    "--topic",
                    "vin.crm.accounts",
                    "--partition",
                    "0",
                    "--offset",
                    str(before_off),
                    "--max-messages",
                    "1",
                    "--timeout-ms",
                    "3000",
                ],
                capture_output=True,
                text=True,
            )
            for line in raw.stdout.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                ev = json.loads(line)
                after = ev.get("after") or {}
                if ev.get("op") == "u" and after.get("id") == "C-1001" and after.get("credit_vnd") == new_credit:
                    found_event = ev
                    elapsed = time.time() - t0
                    break
            if found_event is not None:
                break
            time.sleep(1)

        assert found_event is not None, "Did not observe credit_vnd UPDATE event in vin.crm.accounts within 15s"
    finally:
        # Always restore C-1001 to its original deterministic credit_vnd
        run_cmd(
            [
                "docker",
                "exec",
                "vin-day28-postgres",
                "psql",
                "-U",
                "postgres",
                "-d",
                "capstone",
                "-c",
                f"UPDATE crm.accounts SET credit_vnd = {orig_credit} WHERE id = 'C-1001';",
            ]
        )

    lines += [
        "[5] Live CDC Verification (UPDATE crm.accounts.credit_vnd -> Kafka vin.crm.accounts)",
        f"Updated C-1001 credit_vnd: {orig_credit} -> {new_credit} (and restored after check)",
        f"Observed CDC event in {elapsed:.2f}s at offset {before_off}:",
        f"  op={found_event.get('op')}, before.credit_vnd={found_event.get('before', {}).get('credit_vnd')}, "
        f"after.credit_vnd={found_event.get('after', {}).get('credit_vnd')}",
        "PASS: Live CDC event observed in vin.crm.accounts within seconds",
        "",
        "=== CP2 VERIFICATION COMPLETE ===",
    ]

    output = "\n".join(lines) + "\n"
    EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE_PATH.write_text(output, encoding="utf-8")
    print(output)
    print(f"[verify-cp2] Saved evidence to {EVIDENCE_PATH}")


if __name__ == "__main__":
    main()
