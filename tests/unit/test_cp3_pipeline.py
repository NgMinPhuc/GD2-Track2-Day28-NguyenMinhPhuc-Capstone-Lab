"""Comprehensive unit & invariant tests for CP3 (Lakehouse + Airflow + Qdrant docs).

Runs against real DuckDB + real Delta Lake (local temp directory) with mocked
Kafka, Postgres serving publisher, LiteLLM embed, and Qdrant client.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PIPELINE_DIR = REPO_ROOT / "services" / "pipeline"
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from app.cdc_steps import RawKafkaRecord  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402


TOKEN = "test-pipeline-secret-token-1234567890"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _cdc_msg(topic: str, offset: int, key_id: str, op: str, after: dict[str, Any] | None) -> RawKafkaRecord:
    payload = {
        "op": op,
        "after": after,
        "before": None,
        "source": {"ts_ms": int(time.time() * 1000)},
    }
    return RawKafkaRecord(
        topic=topic,
        partition=0,
        offset=offset,
        key=json.dumps({"id": key_id}).encode("utf-8"),
        value=json.dumps({"payload": payload}).encode("utf-8"),
    )


class FakeKafkaStream:
    def __init__(self) -> None:
        self.records: list[RawKafkaRecord] = []

    def add(self, rec: RawKafkaRecord) -> None:
        self.records.append(rec)

    def fetch(self, last_offsets: dict[tuple[str, int], int]) -> list[RawKafkaRecord]:
        return [r for r in self.records if r.offset > last_offsets.get((r.topic, r.partition), -1)]


class FakeServingStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.gold_version: int | None = None

    def publish(self, rows: list[dict[str, Any]], gold_version: int, published_at: str) -> None:
        self.rows = {r["account_id"]: {**r, "gold_version": gold_version, "published_at": published_at} for r in rows}
        self.gold_version = gold_version


class FakeQdrant:
    def __init__(self) -> None:
        self.collections: dict[str, dict[str, Any]] = {}
        self.indexes: dict[str, set[str]] = {}
        self.points: dict[str, dict[int, dict[str, Any]]] = {}

    def collection_exists(self, collection_name: str) -> bool:
        return collection_name in self.collections

    def create_collection(self, collection_name: str, vectors_config: Any) -> None:
        self.collections[collection_name] = {
            "size": vectors_config.size,
            "distance": str(vectors_config.distance),
        }
        self.indexes[collection_name] = set()
        self.points[collection_name] = {}

    def create_payload_index(self, collection_name: str, field_name: str, field_schema: Any) -> None:
        self.indexes.setdefault(collection_name, set()).add(field_name)

    def upsert(self, collection_name: str, points: list[Any], wait: bool = True) -> None:
        bucket = self.points.setdefault(collection_name, {})
        for pt in points:
            bucket[int(pt.id)] = {"vector": list(pt.vector), "payload": dict(pt.payload)}

    def scroll(
        self,
        collection_name: str,
        limit: int = 256,
        offset: Any = None,
        with_payload: bool = False,
        with_vectors: bool = False,
    ) -> tuple[list[Any], None]:
        pts = [SimpleNamespace(id=pid) for pid in self.points.get(collection_name, {})]
        return pts, None

    def delete(self, collection_name: str, points_selector: Any, wait: bool = True) -> None:
        bucket = self.points.get(collection_name, {})
        for pid in points_selector.points:
            bucket.pop(int(pid), None)


def _deterministic_embed(texts: list[str]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for text in texts:
        low = text.lower()
        vec = [0.0] * 384
        # Simple semantic-like bucket encoding for local testing
        if "hạn mức" in low or "phê duyệt" in low:
            vec[0] = 1.0
        else:
            vec[1] = 1.0
        vectors.append(vec)
    return vectors


def _build_test_client(tmp_path: Path):
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    sample_docs = [
        {
            "id": "DOC-CREDIT-01",
            "title": "Quy trình phê duyệt hạn mức tín dụng",
            "category": "credit",
            "min_role": "viewer",
            "content": "Trưởng phòng tín dụng hoặc vai trò analyst/admin được phê duyệt nâng hạn mức theo trần phân khúc.",
        },
        {
            "id": "DOC-CREDIT-02",
            "title": "Biểu phí nội bộ phân tích",
            "category": "credit",
            "min_role": "analyst",
            "content": "Tài liệu nội bộ dành cho analyst trở lên.",
        },
    ]
    (docs_dir / "policies.json").write_text(json.dumps(sample_docs, ensure_ascii=False), encoding="utf-8")

    kafka = FakeKafkaStream()
    serving = FakeServingStore()
    qdrant = FakeQdrant()

    settings = Settings(
        pipeline_token=TOKEN,
        lake_base_uri=str(tmp_path / "lake"),
        contract_path=str(REPO_ROOT / "contracts" / "silver_contract.yaml"),
        docs_source_dir=str(docs_dir),
    )
    app = create_app(
        settings=settings,
        kafka_fetcher=kafka.fetch,
        serving_publisher=serving.publish,
        embed_func=_deterministic_embed,
        qdrant_client=qdrant,
    )
    return TestClient(app), kafka, serving, qdrant, docs_dir, tmp_path / "lake"


def _seed_valid_cdc(kafka: FakeKafkaStream) -> None:
    kafka.add(
        _cdc_msg(
            "vin.crm.accounts",
            0,
            "C-1001",
            "r",
            {
                "id": "C-1001",
                "display_name": "Công ty TNHH Văn Phòng Phẩm An Phát",
                "region": "Ha Noi",
                "segment": "sme",
                "status": "active",
                "credit_vnd": 200_000_000,
                "updated_at": "2026-12-15T08:00:00Z",
            },
        )
    )
    kafka.add(
        _cdc_msg(
            "vin.crm.accounts",
            1,
            "C-1002",
            "r",
            {
                "id": "C-1002",
                "display_name": "Công ty Cổ phần Thiết Bị Minh Long",
                "region": "TP HCM",
                "segment": "mid",
                "status": "active",
                "credit_vnd": 1_000_000_000,
                "updated_at": "2026-12-15T08:00:00Z",
            },
        )
    )
    kafka.add(
        _cdc_msg(
            "vin.erp.orders",
            0,
            "O-2001",
            "r",
            {
                "id": "O-2001",
                "account_id": "C-1001",
                "amount_vnd": 50_000_000,
                "status": "confirmed",
                "updated_at": "2026-12-15T08:05:00Z",
            },
        )
    )
    kafka.add(
        _cdc_msg(
            "vin.erp.orders",
            1,
            "O-2002",
            "r",
            {
                "id": "O-2002",
                "account_id": "C-1001",
                "amount_vnd": 30_000_000,
                "status": "paid",
                "updated_at": "2026-12-15T08:06:00Z",
            },
        )
    )
    kafka.add(
        _cdc_msg(
            "vin.erp.orders",
            2,
            "O-2003",
            "r",
            {
                "id": "O-2003",
                "account_id": "C-1001",
                "amount_vnd": 99_000_000,
                "status": "draft",
                "updated_at": "2026-12-15T08:07:00Z",
            },
        )
    )
    kafka.add(
        _cdc_msg(
            "vin.erp.credit_requests",
            0,
            "R-3001",
            "r",
            {
                "id": "R-3001",
                "account_id": "C-1001",
                "requested_vnd": 300_000_000,
                "reason": "Mở rộng chi nhánh",
                "status": "submitted",
                "idempotency_key": "req-key-00000001",
                "updated_at": "2026-12-15T08:10:00Z",
            },
        )
    )


def _run_full_cdc(client: TestClient, run_id: str) -> dict[str, Any]:
    out = {}
    for step in ("bronze", "silver", "contract", "gold", "publish"):
        resp = client.post(f"/steps/{step}", headers=HEADERS, json={"airflow_run_id": run_id})
        assert resp.status_code == 200, f"Step {step} failed: {resp.status_code} {resp.text}"
        out[step] = resp.json()
    return out


def test_auth_and_health(tmp_path: Path) -> None:
    client, _, _, _, _, _ = _build_test_client(tmp_path)
    assert client.get("/health").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert client.post("/steps/bronze").status_code == 401
    assert client.post("/steps/bronze", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_cdc_invariants_update_replay_contract_delete(tmp_path: Path) -> None:
    client, kafka, serving, _, _, lake_dir = _build_test_client(tmp_path)
    _seed_valid_cdc(kafka)

    # 1. Initial 5-step run
    res1 = _run_full_cdc(client, "run_001")
    assert res1["bronze"]["changed"] is True
    assert res1["bronze"]["rows"] == 6
    v0 = res1["publish"]["gold_version"]

    fact = client.get("/facts/C-1001", headers=HEADERS).json()
    assert fact["credit_vnd"] == 200_000_000
    assert fact["confirmed_order_count"] == 2  # confirmed + paid (draft excluded)
    assert fact["confirmed_total_vnd"] == 80_000_000
    assert fact["open_credit_requests"] == 1
    assert fact["gold_version"] == v0
    assert serving.rows["C-1001"]["gold_version"] == v0

    # 2. Replay idempotency: running bronze twice with no new events -> changed=False, same row count
    bronze_rows_before = client.get("/tables", headers=HEADERS).json()["tables"]["bronze/cdc"]["rows"]
    replay = client.post("/steps/bronze", headers=HEADERS, json={"airflow_run_id": "run_replay"})
    assert replay.status_code == 200
    assert replay.json()["changed"] is False
    bronze_rows_after = client.get("/tables", headers=HEADERS).json()["tables"]["bronze/cdc"]["rows"]
    assert bronze_rows_after == bronze_rows_before

    # 3. Source update -> gold_version increases & GET /facts/C-1001 changes
    kafka.add(
        _cdc_msg(
            "vin.crm.accounts",
            2,
            "C-1001",
            "u",
            {
                "id": "C-1001",
                "display_name": "Công ty TNHH Văn Phòng Phẩm An Phát",
                "region": "Ha Noi",
                "segment": "sme",
                "status": "active",
                "credit_vnd": 350_000_000,
                "updated_at": "2026-12-15T09:00:00Z",
            },
        )
    )
    res2 = _run_full_cdc(client, "run_002")
    v1 = res2["publish"]["gold_version"]
    assert v1 > v0
    assert client.get("/facts/C-1001", headers=HEADERS).json()["credit_vnd"] == 350_000_000

    # 4. Contract violation: credit_vnd exceeds SME cap (400M) -> HTTP 422, quarantine written, Gold UNCHANGED
    kafka.add(
        _cdc_msg(
            "vin.crm.accounts",
            3,
            "C-1001",
            "u",
            {
                "id": "C-1001",
                "display_name": "Công ty TNHH Văn Phòng Phẩm An Phát",
                "region": "Ha Noi",
                "segment": "sme",
                "status": "active",
                "credit_vnd": 950_000_000,
                "updated_at": "2026-12-15T09:05:00Z",
            },
        )
    )
    assert client.post("/steps/bronze", headers=HEADERS, json={"airflow_run_id": "run_bad"}).status_code == 200
    assert client.post("/steps/silver", headers=HEADERS, json={"airflow_run_id": "run_bad"}).status_code == 200
    bad_contract = client.post("/steps/contract", headers=HEADERS, json={"airflow_run_id": "run_bad"})
    assert bad_contract.status_code == 422
    failed_checks = [f["check"] for f in bad_contract.json()["failed"]]
    assert "accounts_credit_segment_cap" in failed_checks
    assert (lake_dir / "quarantine" / "contract" / "run_bad.json").exists()

    # Published Gold MUST remain at v1 with 350_000_000
    assert client.get("/publication", headers=HEADERS).json()["gold_version"] == v1
    assert client.get("/facts/C-1001", headers=HEADERS).json()["credit_vnd"] == 350_000_000

    # Fix credit_vnd back under cap -> contract green -> Gold advances to v2
    kafka.add(
        _cdc_msg(
            "vin.crm.accounts",
            4,
            "C-1001",
            "u",
            {
                "id": "C-1001",
                "display_name": "Công ty TNHH Văn Phòng Phẩm An Phát",
                "region": "Ha Noi",
                "segment": "sme",
                "status": "active",
                "credit_vnd": 380_000_000,
                "updated_at": "2026-12-15T09:10:00Z",
            },
        )
    )
    res3 = _run_full_cdc(client, "run_fixed")
    v2 = res3["publish"]["gold_version"]
    assert v2 > v1
    assert client.get("/facts/C-1001", headers=HEADERS).json()["credit_vnd"] == 380_000_000

    # 5. Delete propagation: delete C-1002 -> disappears from Gold and serving
    kafka.add(_cdc_msg("vin.crm.accounts", 5, "C-1002", "d", None))
    _run_full_cdc(client, "run_delete")
    assert client.get("/facts/C-1002", headers=HEADERS).status_code == 404
    assert "C-1002" not in serving.rows

    # Lineage and Prometheus metrics present
    lineage = client.get("/lineage/events?limit=10", headers=HEADERS).json()
    assert lineage["count"] >= 5
    metrics_text = client.get("/metrics").text
    for m in (
        "day28_pipeline_steps_total",
        "day28_pipeline_gold_version",
        "day28_pipeline_published_seconds",
        "day28_pipeline_cdc_delay_seconds",
    ):
        assert m in metrics_text


def test_bronze_quarantines_invalid_envelope(tmp_path: Path) -> None:
    client, kafka, _, _, _, lake_dir = _build_test_client(tmp_path)
    kafka.add(
        RawKafkaRecord(
            topic="vin.crm.accounts",
            partition=0,
            offset=0,
            key=b'{"id":"BAD-ID"}',
            value=b'{"payload":{"op":"c","after":{"id":"BAD-ID"}}}',
        )
    )
    resp = client.post("/steps/bronze", headers=HEADERS, json={"airflow_run_id": "run_bad_env"})
    assert resp.status_code == 200
    assert resp.json()["changed"] is False
    assert resp.json()["quarantined"] == 1
    assert (lake_dir / "quarantine" / "bronze" / "run_bad_env_0.json").exists()


def test_docs_to_qdrant_pipeline_and_idempotency(tmp_path: Path) -> None:
    client, _, _, qdrant, docs_dir, _ = _build_test_client(tmp_path)

    for step in ("docs_bronze", "docs_silver", "docs_contract", "docs_embed"):
        resp = client.post(f"/steps/{step}", headers=HEADERS, json={"airflow_run_id": "docs_run_1"})
        assert resp.status_code == 200, f"{step} failed: {resp.text}"

    assert qdrant.collections["docs"]["size"] == 384
    assert {"doc_id", "category", "min_role"}.issubset(qdrant.indexes["docs"])
    assert len(qdrant.points["docs"]) == 2

    # Replay docs_bronze with same content -> changed=False
    again = client.post("/steps/docs_bronze", headers=HEADERS, json={"airflow_run_id": "docs_run_2"})
    assert again.status_code == 200
    assert again.json()["changed"] is False

    # Semantic search check: query vector matches DOC-CREDIT-01
    q_vec = _deterministic_embed(["Ai được phê duyệt hạn mức tín dụng?"])[0]
    scored = sorted(
        qdrant.points["docs"].values(),
        key=lambda pt: sum(a * b for a, b in zip(q_vec, pt["vector"])),
        reverse=True,
    )
    assert scored[0]["payload"]["doc_id"] == "DOC-CREDIT-01"

    # Removing a doc from source deletes stale point in Qdrant
    (docs_dir / "policies.json").write_text(
        json.dumps(
            [
                {
                    "id": "DOC-CREDIT-01",
                    "title": "Quy trình phê duyệt hạn mức tín dụng",
                    "category": "credit",
                    "min_role": "viewer",
                    "content": "Nội dung đã cập nhật.",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for step in ("docs_bronze", "docs_silver", "docs_contract", "docs_embed"):
        resp = client.post(f"/steps/{step}", headers=HEADERS, json={"airflow_run_id": "docs_run_3"})
        assert resp.status_code == 200
    assert len(qdrant.points["docs"]) == 1


def test_contract_yaml_dags_and_compose_compliance() -> None:
    # 1. ODCS contract has >= 15 SQL checks
    contract = yaml.safe_load((REPO_ROOT / "contracts" / "silver_contract.yaml").read_text(encoding="utf-8"))
    total_checks = sum(len(ds.get("checks", [])) for ds in contract.get("datasets", []))
    assert total_checks >= 15

    # 2. Both Airflow DAG files are valid Python syntax and enforce no-retry on 422
    for dag_name in ("lakehouse_cdc_dag.py", "docs_qdrant_dag.py"):
        src = (REPO_ROOT / "airflow" / "dags" / dag_name).read_text(encoding="utf-8")
        ast.parse(src)
        assert "AirflowFailException" in src
        assert "retries=0" in src
        assert "ShortCircuitOperator" in src
        assert "max_active_runs=1" in src

    # 3. docker-compose.yml CP3 services bind strictly to 127.0.0.1 and set mem_limit
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for svc_name in ("pipeline", "airflow-init", "airflow-webserver", "airflow-scheduler"):
        assert svc_name in compose["services"], f"Missing CP3 service {svc_name}"
        svc = compose["services"][svc_name]
        assert "mem_limit" in svc, f"{svc_name} missing mem_limit"
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{svc_name} port not bound to 127.0.0.1: {port}"
