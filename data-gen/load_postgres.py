#!/usr/bin/env python3
"""Load generated deterministic datasets into Postgres (capstone DB) idempotently.

Works without exposing Postgres on the host by streaming SQL into the
postgres container via `docker exec -i <container> psql`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

DEFAULT_OUT = Path(__file__).resolve().parent / "out"
DEFAULT_CONTAINER = "vin-day28-postgres"


def sql_str(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"Missing generated file: {path}. Run data-gen/generate.py first.")
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def build_sql(out_dir: Path, truncate: bool) -> str:
    accounts = read_jsonl(out_dir / "accounts.jsonl")
    orders = read_jsonl(out_dir / "orders.jsonl")
    credit_requests = read_jsonl(out_dir / "credit_requests.jsonl")

    stmts: list[str] = ["BEGIN;"]
    if truncate:
        stmts.append("TRUNCATE TABLE erp.credit_requests, erp.orders, crm.accounts RESTART IDENTITY CASCADE;")

    if accounts:
        values = ",\n".join(
            f"({sql_str(a['id'])}, {sql_str(a['display_name'])}, {sql_str(a['region'])}, "
            f"{sql_str(a['segment'])}, {sql_str(a['status'])}, {int(a['credit_vnd'])}, {sql_str(a['updated_at'])})"
            for a in accounts
        )
        stmts.append(
            "INSERT INTO crm.accounts (id, display_name, region, segment, status, credit_vnd, updated_at)\n"
            f"VALUES\n{values}\nON CONFLICT (id) DO NOTHING;"
        )

    if orders:
        values = ",\n".join(
            f"({sql_str(o['id'])}, {sql_str(o['account_id'])}, {int(o['amount_vnd'])}, "
            f"{sql_str(o['status'])}, {sql_str(o['updated_at'])})"
            for o in orders
        )
        stmts.append(
            "INSERT INTO erp.orders (id, account_id, amount_vnd, status, updated_at)\n"
            f"VALUES\n{values}\nON CONFLICT (id) DO NOTHING;"
        )

    if credit_requests:
        values = ",\n".join(
            f"({sql_str(r['id'])}, {sql_str(r['account_id'])}, {int(r['requested_vnd'])}, "
            f"{sql_str(r['reason'])}, {sql_str(r['status'])}, {sql_str(r['idempotency_key'])}, {sql_str(r['updated_at'])})"
            for r in credit_requests
        )
        stmts.append(
            "INSERT INTO erp.credit_requests (id, account_id, requested_vnd, reason, status, idempotency_key, updated_at)\n"
            f"VALUES\n{values}\nON CONFLICT (id) DO NOTHING;"
        )

    stmts.append("COMMIT;")
    stmts.append(
        "SELECT 'crm.accounts' AS table_name, COUNT(*) AS rows FROM crm.accounts "
        "UNION ALL SELECT 'erp.orders', COUNT(*) FROM erp.orders "
        "UNION ALL SELECT 'erp.credit_requests', COUNT(*) FROM erp.credit_requests;"
    )
    return "\n".join(stmts) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Load deterministic data into Postgres capstone DB")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--container", default=DEFAULT_CONTAINER)
    parser.add_argument("--truncate", action="store_true", help="Truncate tables before loading")
    args = parser.parse_args()

    sql = build_sql(args.out_dir, args.truncate)
    cmd = [
        "docker",
        "exec",
        "-i",
        args.container,
        "psql",
        "-U",
        "postgres",
        "-d",
        "capstone",
        "-v",
        "ON_ERROR_STOP=1",
    ]
    proc = subprocess.run(cmd, input=sql.encode("utf-8"), capture_output=True)
    if proc.returncode != 0:
        print(proc.stderr.decode("utf-8", errors="replace"), file=sys.stderr)
        raise SystemExit(proc.returncode)

    print(proc.stdout.decode("utf-8", errors="replace").strip())
    print("[load-postgres] Load complete.")


if __name__ == "__main__":
    main()
