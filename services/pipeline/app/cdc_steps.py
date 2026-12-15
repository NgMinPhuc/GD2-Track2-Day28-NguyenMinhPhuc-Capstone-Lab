"""CP3 CDC Lakehouse steps: bronze -> silver -> contract -> gold -> publish."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import time
from typing import Any, Callable

import duckdb
from kafka import KafkaConsumer, TopicPartition
import psycopg
import pyarrow as pa
import yaml

from app.config import Settings
from app.lineage import LineageEmitter
from app.metrics import (
    PIPELINE_CDC_DELAY_SECONDS,
    PIPELINE_CONTRACT_FAILURES_TOTAL,
    PIPELINE_GOLD_VERSION,
    PIPELINE_PUBLISHED_SECONDS,
)
from app.storage import LakeStorage


TOPIC_ID_PATTERNS: dict[str, re.Pattern[str]] = {
    "vin.crm.accounts": re.compile(r"^C-\d+$"),
    "vin.erp.orders": re.compile(r"^O-\d+$"),
    "vin.erp.credit_requests": re.compile(r"^R-\d+$"),
}

VALID_OPS = {"c", "r", "u", "d"}

BRONZE_CDC_SCHEMA = pa.schema(
    [
        ("topic", pa.string()),
        ("partition_id", pa.int32()),
        ("offset_id", pa.int64()),
        ("key_id", pa.string()),
        ("op", pa.string()),
        ("after_json", pa.string()),
        ("source_ms", pa.int64()),
        ("ingested_at", pa.string()),
    ]
)

SILVER_ACCOUNTS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("display_name", pa.string()),
        ("region", pa.string()),
        ("segment", pa.string()),
        ("status", pa.string()),
        ("credit_vnd", pa.int64()),
        ("updated_at", pa.string()),
    ]
)

SILVER_ORDERS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("account_id", pa.string()),
        ("amount_vnd", pa.int64()),
        ("status", pa.string()),
        ("updated_at", pa.string()),
    ]
)

SILVER_CREDIT_REQUESTS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("account_id", pa.string()),
        ("requested_vnd", pa.int64()),
        ("reason", pa.string()),
        ("status", pa.string()),
        ("idempotency_key", pa.string()),
        ("updated_at", pa.string()),
    ]
)


class ContractViolationError(Exception):
    """Raised when Silver data violates the ODCS data contract (HTTP 422)."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(payload.get("message", "Data contract violation"))
        self.payload = payload


@dataclass
class RawKafkaRecord:
    topic: str
    partition: int
    offset: int
    key: bytes | None
    value: bytes | None


KafkaFetcher = Callable[[dict[tuple[str, int], int]], list[RawKafkaRecord]]
ServingPublisher = Callable[[list[dict[str, Any]], int, str], None]


def _normalize_timestamp(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        # Debezium Postgres timestamps can be microseconds or milliseconds since epoch
        ts = float(val)
        if ts > 1e14:
            ts /= 1_000_000.0
        elif ts > 1e11:
            ts /= 1_000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return str(val)


def _extract_key_id(raw_key: bytes | None, payload: dict[str, Any] | None) -> str | None:
    if raw_key:
        try:
            decoded = raw_key.decode("utf-8").strip()
            parsed = json.loads(decoded)
            if isinstance(parsed, dict):
                inner = parsed.get("payload", parsed)
                if isinstance(inner, dict) and inner.get("id") is not None:
                    return str(inner["id"])
            elif isinstance(parsed, str) and parsed:
                return parsed
        except (UnicodeDecodeError, json.JSONDecodeError):
            text = raw_key.decode("utf-8", errors="ignore").strip()
            if text:
                return text

    if isinstance(payload, dict):
        for side in ("after", "before"):
            obj = payload.get(side)
            if isinstance(obj, dict) and obj.get("id") is not None:
                return str(obj["id"])
    return None


def _default_kafka_fetcher(settings: Settings) -> KafkaFetcher:
    def fetch(last_offsets: dict[tuple[str, int], int]) -> list[RawKafkaRecord]:
        consumer = KafkaConsumer(
            bootstrap_servers=[s.strip() for s in settings.kafka_bootstrap_servers.split(",") if s.strip()],
            enable_auto_commit=False,
            consumer_timeout_ms=settings.kafka_poll_timeout_ms,
        )
        try:
            records: list[RawKafkaRecord] = []
            assigned: list[TopicPartition] = []
            for topic in settings.cdc_topics:
                partitions = consumer.partitions_for_topic(topic)
                if not partitions:
                    continue
                for p in sorted(partitions):
                    assigned.append(TopicPartition(topic, p))

            if not assigned:
                return []

            consumer.assign(assigned)
            end_offsets = consumer.end_offsets(assigned)
            targets: dict[TopicPartition, int] = {}
            for tp in assigned:
                last_seen = last_offsets.get((tp.topic, tp.partition), -1)
                start_offset = last_seen + 1
                end_offset = end_offsets.get(tp, 0)
                if start_offset < end_offset:
                    consumer.seek(tp, start_offset)
                    targets[tp] = end_offset

            if not targets:
                return []

            deadline = time.monotonic() + max(settings.kafka_poll_timeout_ms / 1000.0, 2.0) * 3
            while targets and len(records) < settings.kafka_max_batch and time.monotonic() < deadline:
                polled = consumer.poll(timeout_ms=settings.kafka_poll_timeout_ms, max_records=min(2000, settings.kafka_max_batch - len(records)))
                if not polled:
                    break
                for tp, msgs in polled.items():
                    for msg in msgs:
                        records.append(
                            RawKafkaRecord(
                                topic=msg.topic,
                                partition=msg.partition,
                                offset=msg.offset,
                                key=msg.key,
                                value=msg.value,
                            )
                        )
                        if msg.offset + 1 >= targets.get(tp, 0):
                            targets.pop(tp, None)
                        if len(records) >= settings.kafka_max_batch:
                            break
            return records
        finally:
            consumer.close()

    return fetch


def _default_serving_publisher(settings: Settings) -> ServingPublisher:
    def publish_to_postgres(rows: list[dict[str, Any]], gold_version: int, published_at: str) -> None:
        if not settings.database_url:
            raise RuntimeError("DATABASE_URL is not configured for serving.account_features publish")

        with psycopg.connect(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS serving.account_features (
                        account_id TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL,
                        region TEXT NOT NULL,
                        segment TEXT NOT NULL,
                        status TEXT NOT NULL,
                        credit_vnd BIGINT NOT NULL,
                        confirmed_order_count INTEGER NOT NULL,
                        confirmed_total_vnd BIGINT NOT NULL,
                        open_credit_requests INTEGER NOT NULL,
                        gold_version INTEGER NOT NULL,
                        published_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
                account_ids = [r["account_id"] for r in rows]
                if account_ids:
                    cur.execute(
                        "DELETE FROM serving.account_features WHERE NOT (account_id = ANY(%s))",
                        (account_ids,),
                    )
                else:
                    cur.execute("DELETE FROM serving.account_features")

                if rows:
                    cur.executemany(
                        """
                        INSERT INTO serving.account_features (
                            account_id, display_name, region, segment, status,
                            credit_vnd, confirmed_order_count, confirmed_total_vnd,
                            open_credit_requests, gold_version, published_at
                        ) VALUES (
                            %(account_id)s, %(display_name)s, %(region)s, %(segment)s, %(status)s,
                            %(credit_vnd)s, %(confirmed_order_count)s, %(confirmed_total_vnd)s,
                            %(open_credit_requests)s, %(gold_version)s, %(published_at)s
                        )
                        ON CONFLICT (account_id) DO UPDATE SET
                            display_name = EXCLUDED.display_name,
                            region = EXCLUDED.region,
                            segment = EXCLUDED.segment,
                            status = EXCLUDED.status,
                            credit_vnd = EXCLUDED.credit_vnd,
                            confirmed_order_count = EXCLUDED.confirmed_order_count,
                            confirmed_total_vnd = EXCLUDED.confirmed_total_vnd,
                            open_credit_requests = EXCLUDED.open_credit_requests,
                            gold_version = EXCLUDED.gold_version,
                            published_at = EXCLUDED.published_at
                        """,
                        [
                            {
                                **r,
                                "gold_version": gold_version,
                                "published_at": published_at,
                            }
                            for r in rows
                        ],
                    )
            conn.commit()

    return publish_to_postgres


class CDCPipeline:
    """Implements the 5-step Lakehouse CDC pipeline."""

    def __init__(
        self,
        settings: Settings,
        storage: LakeStorage,
        lineage: LineageEmitter,
        kafka_fetcher: KafkaFetcher | None = None,
        serving_publisher: ServingPublisher | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.lineage = lineage
        self.kafka_fetcher = kafka_fetcher or _default_kafka_fetcher(settings)
        self.serving_publisher = serving_publisher or _default_serving_publisher(settings)

    def _get_last_offsets(self) -> dict[tuple[str, int], int]:
        if not self.storage.table_exists("bronze/cdc"):
            return {}
        table, _ = self.storage.read_delta_arrow("bronze/cdc")
        if table.num_rows == 0:
            return {}
        con = duckdb.connect(":memory:")
        try:
            con.register("bronze_cdc", table)
            rows = con.execute(
                "SELECT topic, partition_id, MAX(offset_id) AS max_offset FROM bronze_cdc GROUP BY topic, partition_id"
            ).fetchall()
            return {(str(t), int(p)): int(o) for t, p, o in rows}
        finally:
            con.close()

    def step_bronze(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="cdc_to_bronze",
            event_type="START",
            run_id=run_id,
            inputs=self.settings.cdc_topics,
        )
        try:
            last_offsets = self._get_last_offsets()
            raw_records = self.kafka_fetcher(last_offsets)
            ingested_at = datetime.now(timezone.utc).isoformat()
            valid_rows: list[dict[str, Any]] = []
            quarantined = 0

            for idx, rec in enumerate(raw_records):
                # Enforce idempotency even if a custom fetcher returns older offsets
                if rec.offset <= last_offsets.get((rec.topic, rec.partition), -1):
                    continue

                pattern = TOPIC_ID_PATTERNS.get(rec.topic)
                if pattern is None:
                    quarantined += 1
                    PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="bronze", check="unknown_topic").inc()
                    self.storage.put_json(
                        f"quarantine/bronze/{run_id}_{idx}.json",
                        {"reason": "unknown_topic", "topic": rec.topic, "offset": rec.offset},
                    )
                    continue

                # Kafka tombstone (null value) represents a delete marker
                if rec.value is None:
                    key_id = _extract_key_id(rec.key, None)
                    if not key_id or not pattern.match(key_id):
                        quarantined += 1
                        PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="bronze", check="envelope").inc()
                        self.storage.put_json(
                            f"quarantine/bronze/{run_id}_{idx}.json",
                            {"reason": "invalid_tombstone_key", "topic": rec.topic, "offset": rec.offset, "key_id": key_id},
                        )
                        continue
                    valid_rows.append(
                        {
                            "topic": rec.topic,
                            "partition_id": rec.partition,
                            "offset_id": rec.offset,
                            "key_id": key_id,
                            "op": "d",
                            "after_json": None,
                            "source_ms": int(time.time() * 1000),
                            "ingested_at": ingested_at,
                        }
                    )
                    continue

                try:
                    raw_obj = json.loads(rec.value.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    quarantined += 1
                    PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="bronze", check="envelope").inc()
                    self.storage.put_json(
                        f"quarantine/bronze/{run_id}_{idx}.json",
                        {"reason": f"invalid_json: {exc}", "topic": rec.topic, "offset": rec.offset},
                    )
                    continue

                payload = raw_obj.get("payload", raw_obj) if isinstance(raw_obj, dict) else None
                if not isinstance(payload, dict):
                    quarantined += 1
                    PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="bronze", check="envelope").inc()
                    self.storage.put_json(
                        f"quarantine/bronze/{run_id}_{idx}.json",
                        {"reason": "non_object_payload", "topic": rec.topic, "offset": rec.offset},
                    )
                    continue

                op = payload.get("op")
                key_id = _extract_key_id(rec.key, payload)
                after = payload.get("after")
                source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
                source_ms = int(source.get("ts_ms") or payload.get("ts_ms") or int(time.time() * 1000))

                if op not in VALID_OPS or not key_id or not pattern.match(key_id):
                    quarantined += 1
                    PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="bronze", check="envelope").inc()
                    self.storage.put_json(
                        f"quarantine/bronze/{run_id}_{idx}.json",
                        {
                            "reason": "invalid_op_or_key_id",
                            "topic": rec.topic,
                            "offset": rec.offset,
                            "op": op,
                            "key_id": key_id,
                        },
                    )
                    continue

                if op != "d" and not isinstance(after, dict):
                    quarantined += 1
                    PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="bronze", check="envelope").inc()
                    self.storage.put_json(
                        f"quarantine/bronze/{run_id}_{idx}.json",
                        {"reason": "missing_after_payload", "topic": rec.topic, "offset": rec.offset, "key_id": key_id},
                    )
                    continue

                valid_rows.append(
                    {
                        "topic": rec.topic,
                        "partition_id": rec.partition,
                        "offset_id": rec.offset,
                        "key_id": key_id,
                        "op": op,
                        "after_json": json.dumps(after, ensure_ascii=False) if isinstance(after, dict) else None,
                        "source_ms": source_ms,
                        "ingested_at": ingested_at,
                    }
                )

            if not valid_rows:
                self.lineage.emit(
                    job_name="cdc_to_bronze",
                    event_type="COMPLETE",
                    run_id=run_id,
                    inputs=self.settings.cdc_topics,
                    outputs=[{"name": "bronze/cdc", "rowCount": 0}],
                    extra={"changed": False, "quarantined": quarantined},
                )
                return {"changed": False, "rows": 0, "quarantined": quarantined}

            arrow_table = pa.Table.from_pylist(valid_rows, schema=BRONZE_CDC_SCHEMA)
            bronze_version = self.storage.write_delta("bronze/cdc", arrow_table, mode="append")
            self.lineage.emit(
                job_name="cdc_to_bronze",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=self.settings.cdc_topics,
                outputs=[{"name": "bronze/cdc", "rowCount": len(valid_rows), "version": bronze_version}],
                extra={"changed": True, "quarantined": quarantined},
            )
            return {
                "changed": True,
                "rows": len(valid_rows),
                "quarantined": quarantined,
                "bronze_version": bronze_version,
            }
        except Exception as exc:
            self.lineage.emit(
                job_name="cdc_to_bronze",
                event_type="FAIL",
                run_id=run_id,
                inputs=self.settings.cdc_topics,
                error_message=str(exc),
            )
            raise

    def step_silver(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="bronze_to_silver",
            event_type="START",
            run_id=run_id,
            inputs=["bronze/cdc"],
        )
        try:
            if not self.storage.table_exists("bronze/cdc"):
                raise RuntimeError("bronze/cdc table does not exist yet")

            bronze_table, _ = self.storage.read_delta_arrow("bronze/cdc")
            con = duckdb.connect(":memory:")
            try:
                con.register("bronze_cdc", bronze_table)

                def latest_active_json(topic: str) -> list[dict[str, Any]]:
                    rows = con.execute(
                        """
                        WITH ranked AS (
                            SELECT
                                key_id,
                                op,
                                after_json,
                                ROW_NUMBER() OVER (
                                    PARTITION BY key_id
                                    ORDER BY offset_id DESC, source_ms DESC
                                ) AS rn
                            FROM bronze_cdc
                            WHERE topic = ?
                        )
                        SELECT after_json
                        FROM ranked
                        WHERE rn = 1 AND op <> 'd' AND after_json IS NOT NULL
                        """,
                        [topic],
                    ).fetchall()
                    return [json.loads(r[0]) for r in rows]

                accounts_raw = latest_active_json("vin.crm.accounts")
                orders_raw = latest_active_json("vin.erp.orders")
                credits_raw = latest_active_json("vin.erp.credit_requests")
            finally:
                con.close()

            accounts_rows = [
                {
                    "id": str(r["id"]),
                    "display_name": str(r.get("display_name") or ""),
                    "region": str(r.get("region") or ""),
                    "segment": str(r.get("segment") or ""),
                    "status": str(r.get("status") or ""),
                    "credit_vnd": int(r.get("credit_vnd", 0)),
                    "updated_at": _normalize_timestamp(r.get("updated_at")),
                }
                for r in accounts_raw
            ]
            orders_rows = [
                {
                    "id": str(r["id"]),
                    "account_id": str(r.get("account_id") or ""),
                    "amount_vnd": int(r.get("amount_vnd", 0)),
                    "status": str(r.get("status") or ""),
                    "updated_at": _normalize_timestamp(r.get("updated_at")),
                }
                for r in orders_raw
            ]
            credits_rows = [
                {
                    "id": str(r["id"]),
                    "account_id": str(r.get("account_id") or ""),
                    "requested_vnd": int(r.get("requested_vnd", 0)),
                    "reason": str(r.get("reason") or ""),
                    "status": str(r.get("status") or ""),
                    "idempotency_key": str(r.get("idempotency_key") or ""),
                    "updated_at": _normalize_timestamp(r.get("updated_at")),
                }
                for r in credits_raw
            ]

            v_acc = self.storage.write_delta(
                "silver/accounts",
                pa.Table.from_pylist(accounts_rows, schema=SILVER_ACCOUNTS_SCHEMA),
                mode="overwrite",
            )
            v_ord = self.storage.write_delta(
                "silver/orders",
                pa.Table.from_pylist(orders_rows, schema=SILVER_ORDERS_SCHEMA),
                mode="overwrite",
            )
            v_cr = self.storage.write_delta(
                "silver/credit_requests",
                pa.Table.from_pylist(credits_rows, schema=SILVER_CREDIT_REQUESTS_SCHEMA),
                mode="overwrite",
            )

            outputs = [
                {"name": "silver/accounts", "rowCount": len(accounts_rows), "version": v_acc},
                {"name": "silver/orders", "rowCount": len(orders_rows), "version": v_ord},
                {"name": "silver/credit_requests", "rowCount": len(credits_rows), "version": v_cr},
            ]
            self.lineage.emit(
                job_name="bronze_to_silver",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=["bronze/cdc"],
                outputs=outputs,
            )
            return {
                "changed": True,
                "tables": {
                    "silver/accounts": {"version": v_acc, "rows": len(accounts_rows)},
                    "silver/orders": {"version": v_ord, "rows": len(orders_rows)},
                    "silver/credit_requests": {"version": v_cr, "rows": len(credits_rows)},
                },
            }
        except Exception as exc:
            self.lineage.emit(
                job_name="bronze_to_silver",
                event_type="FAIL",
                run_id=run_id,
                inputs=["bronze/cdc"],
                error_message=str(exc),
            )
            raise

    def step_contract(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="contract_check",
            event_type="START",
            run_id=run_id,
            inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
        )
        try:
            with open(self.settings.contract_path, "r", encoding="utf-8") as fh:
                contract = yaml.safe_load(fh)

            acc_tbl, _ = self.storage.read_delta_arrow("silver/accounts")
            ord_tbl, _ = self.storage.read_delta_arrow("silver/orders")
            cr_tbl, _ = self.storage.read_delta_arrow("silver/credit_requests")

            con = duckdb.connect(":memory:")
            try:
                con.register("silver_accounts", acc_tbl)
                con.register("silver_orders", ord_tbl)
                con.register("silver_credit_requests", cr_tbl)

                check_results: list[dict[str, Any]] = []
                failed: list[dict[str, Any]] = []

                for ds in contract.get("datasets", []):
                    ds_name = ds["name"]
                    for check in ds.get("checks", []):
                        check_name = check["name"]
                        sql = check["sql"]
                        violations = int(con.execute(sql).fetchone()[0])
                        entry: dict[str, Any] = {
                            "dataset": ds_name,
                            "check": check_name,
                            "description": check.get("description", ""),
                            "violations": violations,
                            "passed": violations == 0,
                        }
                        if violations > 0:
                            PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="contract", check=check_name).inc()
                            sample_sql = check.get("sample_sql")
                            if sample_sql:
                                cur = con.execute(sample_sql)
                                cols = [d[0] for d in cur.description]
                                entry["samples"] = [dict(zip(cols, row)) for row in cur.fetchmany(10)]
                            failed.append(entry)
                        check_results.append(entry)
            finally:
                con.close()

            checked_at = datetime.now(timezone.utc).isoformat()
            report = {
                "run_id": run_id,
                "checked_at": checked_at,
                "contract_name": contract.get("name", "silver_contract"),
                "contract_version": contract.get("version", "1.0.0"),
                "ok": len(failed) == 0,
                "total_checks": len(check_results),
                "failed_count": len(failed),
                "results": check_results,
            }
            report_path = self.storage.put_json(f"contracts/{run_id}.json", report)

            if failed:
                quarantine_path = self.storage.put_json(
                    f"quarantine/contract/{run_id}.json",
                    {
                        "run_id": run_id,
                        "quarantined_at": checked_at,
                        "report_path": report_path,
                        "failed": failed,
                    },
                )
                self.lineage.emit(
                    job_name="contract_check",
                    event_type="FAIL",
                    run_id=run_id,
                    inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
                    error_message=f"Contract failed on {len(failed)} check(s): {[f['check'] for f in failed]}",
                    extra={"report_path": report_path, "quarantine_path": quarantine_path},
                )
                raise ContractViolationError(
                    {
                        "message": f"Data contract failed on {len(failed)} check(s)",
                        "failed": failed,
                        "report_path": report_path,
                        "quarantine_path": quarantine_path,
                    }
                )

            self.lineage.emit(
                job_name="contract_check",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
                outputs=[{"name": "contracts/report", "rowCount": len(check_results)}],
                extra={"report_path": report_path},
            )
            return {
                "ok": True,
                "changed": True,
                "checks": len(check_results),
                "report_path": report_path,
            }
        except ContractViolationError:
            raise
        except Exception as exc:
            self.lineage.emit(
                job_name="contract_check",
                event_type="FAIL",
                run_id=run_id,
                inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
                error_message=str(exc),
            )
            raise

    def step_gold(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="silver_to_gold",
            event_type="START",
            run_id=run_id,
            inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
        )
        try:
            acc_tbl, _ = self.storage.read_delta_arrow("silver/accounts")
            ord_tbl, _ = self.storage.read_delta_arrow("silver/orders")
            cr_tbl, _ = self.storage.read_delta_arrow("silver/credit_requests")

            statuses_sql = ", ".join(f"'{s}'" for s in self.settings.confirmed_order_statuses)
            con = duckdb.connect(":memory:")
            try:
                con.register("silver_accounts", acc_tbl)
                con.register("silver_orders", ord_tbl)
                con.register("silver_credit_requests", cr_tbl)

                account_facts_tbl = con.execute(
                    f"""
                    WITH ord_agg AS (
                        SELECT
                            account_id,
                            COUNT(*)::INTEGER AS confirmed_order_count,
                            COALESCE(SUM(amount_vnd), 0)::BIGINT AS confirmed_total_vnd
                        FROM silver_orders
                        WHERE status IN ({statuses_sql})
                        GROUP BY account_id
                    ),
                    cr_agg AS (
                        SELECT
                            account_id,
                            COUNT(*)::INTEGER AS open_credit_requests
                        FROM silver_credit_requests
                        WHERE status = 'submitted'
                        GROUP BY account_id
                    )
                    SELECT
                        a.id AS account_id,
                        a.display_name,
                        a.region,
                        a.segment,
                        a.status,
                        a.credit_vnd::BIGINT AS credit_vnd,
                        COALESCE(o.confirmed_order_count, 0)::INTEGER AS confirmed_order_count,
                        COALESCE(o.confirmed_total_vnd, 0)::BIGINT AS confirmed_total_vnd,
                        COALESCE(c.open_credit_requests, 0)::INTEGER AS open_credit_requests,
                        a.updated_at
                    FROM silver_accounts a
                    LEFT JOIN ord_agg o ON a.id = o.account_id
                    LEFT JOIN cr_agg c ON a.id = c.account_id
                    ORDER BY a.id
                    """
                ).fetch_arrow_table()

                con.register("gold_account_facts", account_facts_tbl)
                region_summary_tbl = con.execute(
                    """
                    SELECT
                        region,
                        COUNT(*)::INTEGER AS account_count,
                        COALESCE(SUM(credit_vnd), 0)::BIGINT AS total_credit_vnd,
                        COALESCE(SUM(confirmed_order_count), 0)::INTEGER AS confirmed_order_count,
                        COALESCE(SUM(confirmed_total_vnd), 0)::BIGINT AS confirmed_total_vnd,
                        COALESCE(SUM(open_credit_requests), 0)::INTEGER AS open_credit_requests
                    FROM gold_account_facts
                    GROUP BY region
                    ORDER BY region
                    """
                ).fetch_arrow_table()
            finally:
                con.close()

            gold_version = self.storage.write_delta("gold/account_facts", account_facts_tbl, mode="overwrite")
            region_version = self.storage.write_delta("gold/region_summary", region_summary_tbl, mode="overwrite")

            self.lineage.emit(
                job_name="silver_to_gold",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
                outputs=[
                    {"name": "gold/account_facts", "rowCount": account_facts_tbl.num_rows, "version": gold_version},
                    {"name": "gold/region_summary", "rowCount": region_summary_tbl.num_rows, "version": region_version},
                ],
            )
            return {
                "changed": True,
                "gold_version": gold_version,
                "account_facts_rows": int(account_facts_tbl.num_rows),
                "region_summary_rows": int(region_summary_tbl.num_rows),
            }
        except Exception as exc:
            self.lineage.emit(
                job_name="silver_to_gold",
                event_type="FAIL",
                run_id=run_id,
                inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
                error_message=str(exc),
            )
            raise

    def step_publish(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="publish_gold",
            event_type="START",
            run_id=run_id,
            inputs=["gold/account_facts", "gold/region_summary"],
        )
        try:
            facts_tbl, gold_version = self.storage.read_delta_arrow("gold/account_facts")
            rows = facts_tbl.to_pylist()
            now = datetime.now(timezone.utc)
            now_iso = now.isoformat()
            now_epoch = now.timestamp()

            cdc_delay = 0.0
            if self.storage.table_exists("bronze/cdc"):
                bronze_tbl, _ = self.storage.read_delta_arrow("bronze/cdc")
                if bronze_tbl.num_rows > 0:
                    con = duckdb.connect(":memory:")
                    try:
                        con.register("bronze_cdc", bronze_tbl)
                        max_ms = con.execute("SELECT MAX(source_ms) FROM bronze_cdc").fetchone()[0]
                        if max_ms is not None:
                            cdc_delay = max(0.0, now_epoch - (float(max_ms) / 1000.0))
                    finally:
                        con.close()

            self.serving_publisher(rows, gold_version, now_iso)

            manifest = {
                "gold_version": gold_version,
                "published_at": now_iso,
                "published_epoch": now_epoch,
                "cdc_delay_seconds": round(cdc_delay, 3),
                "account_facts_rows": len(rows),
                "confirmed_order_statuses": self.settings.confirmed_order_statuses,
                "run_id": run_id,
            }
            self.storage.put_json("manifests/latest.json", manifest)

            PIPELINE_GOLD_VERSION.set(gold_version)
            PIPELINE_PUBLISHED_SECONDS.set(now_epoch)
            PIPELINE_CDC_DELAY_SECONDS.set(cdc_delay)

            self.lineage.emit(
                job_name="publish_gold",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=["gold/account_facts", "gold/region_summary"],
                outputs=[
                    {"name": "serving.account_features", "rowCount": len(rows), "version": gold_version},
                    {"name": "manifests/latest.json", "rowCount": 1, "version": gold_version},
                ],
            )
            return {
                "changed": True,
                "gold_version": gold_version,
                "published_at": now_iso,
                "cdc_delay_seconds": round(cdc_delay, 3),
                "rows": len(rows),
            }
        except Exception as exc:
            self.lineage.emit(
                job_name="publish_gold",
                event_type="FAIL",
                run_id=run_id,
                inputs=["gold/account_facts", "gold/region_summary"],
                error_message=str(exc),
            )
            raise
