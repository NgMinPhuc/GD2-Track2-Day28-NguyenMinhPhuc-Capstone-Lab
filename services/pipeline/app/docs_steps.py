"""CP3 Policy Documents -> Delta Lake -> Qdrant ingestion steps."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable

import duckdb
import httpx
import pyarrow as pa
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

from app.cdc_steps import ContractViolationError
from app.config import Settings
from app.lineage import LineageEmitter
from app.metrics import PIPELINE_CONTRACT_FAILURES_TOTAL
from app.storage import LakeStorage


DOC_ID_PATTERN = re.compile(r"^DOC-[A-Z0-9_-]+$")
VALID_MIN_ROLES = {"viewer", "analyst", "admin"}
VALID_CATEGORIES = {"credit", "order", "data", "ops", "privacy", "agent", "vendor"}

BRONZE_DOCS_SCHEMA = pa.schema(
    [
        ("doc_id", pa.string()),
        ("title", pa.string()),
        ("category", pa.string()),
        ("min_role", pa.string()),
        ("content", pa.string()),
        ("revision", pa.string()),
        ("ingested_at", pa.string()),
    ]
)

SILVER_DOCS_SCHEMA = pa.schema(
    [
        ("doc_id", pa.string()),
        ("title", pa.string()),
        ("category", pa.string()),
        ("min_role", pa.string()),
        ("content", pa.string()),
        ("revision", pa.string()),
    ]
)

EmbedFunc = Callable[[list[str]], list[list[float]]]


def doc_point_id(doc_id: str) -> int:
    """Deterministic positive 60-bit integer point ID derived from doc_id."""
    return int(hashlib.sha256(doc_id.encode("utf-8")).hexdigest()[:15], 16)


def load_source_documents(source_path: str) -> list[dict[str, Any]]:
    path = Path(source_path)
    if not path.exists():
        raise FileNotFoundError(f"Documents source path not found: {source_path}")

    docs: list[dict[str, Any]] = []
    if path.is_file():
        files = [path]
    else:
        files = sorted(p for p in path.rglob("*.json") if p.is_file())

    for fp in files:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            docs.extend(raw)
        elif isinstance(raw, dict):
            if "documents" in raw and isinstance(raw["documents"], list):
                docs.extend(raw["documents"])
            else:
                docs.append(raw)

    normalized: list[dict[str, Any]] = []
    for item in docs:
        doc_id = str(item.get("doc_id") or item.get("id") or "").strip()
        normalized.append(
            {
                "doc_id": doc_id,
                "title": str(item.get("title") or "").strip(),
                "category": str(item.get("category") or "").strip(),
                "min_role": str(item.get("min_role") or "").strip(),
                "content": str(item.get("content") or "").strip(),
            }
        )
    normalized.sort(key=lambda d: d["doc_id"])
    return normalized


def compute_revision(docs: list[dict[str, Any]]) -> str:
    canonical = json.dumps(docs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _default_embed_func(settings: Settings) -> EmbedFunc:
    def embed_texts(texts: list[str]) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        if settings.litellm_api_key:
            headers["Authorization"] = f"Bearer {settings.litellm_api_key}"
        resp = httpx.post(
            f"{settings.litellm_url}/v1/embeddings",
            headers=headers,
            json={"model": settings.embed_model, "input": texts},
            timeout=60.0,
        )
        resp.raise_for_status()
        body = resp.json()
        data = sorted(body["data"], key=lambda item: item.get("index", 0))
        vectors = [item["embedding"] for item in data]
        for vec in vectors:
            if len(vec) != settings.embed_dim:
                raise ValueError(
                    f"Embedding dimension mismatch: expected {settings.embed_dim}, got {len(vec)}"
                )
        return vectors

    return embed_texts


def _default_qdrant_client(settings: Settings) -> QdrantClient:
    return QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key or None,
        timeout=30.0,
    )


class DocsPipeline:
    """Implements the 4-step policy documents pipeline into Qdrant."""

    def __init__(
        self,
        settings: Settings,
        storage: LakeStorage,
        lineage: LineageEmitter,
        embed_func: EmbedFunc | None = None,
        qdrant_client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.lineage = lineage
        self.embed_func = embed_func or _default_embed_func(settings)
        self._qdrant_client = qdrant_client

    @property
    def qdrant(self) -> Any:
        if self._qdrant_client is None:
            self._qdrant_client = _default_qdrant_client(self.settings)
        return self._qdrant_client

    def step_docs_bronze(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="docs_bronze",
            event_type="START",
            run_id=run_id,
            inputs=[self.settings.docs_source_dir],
        )
        try:
            docs = load_source_documents(self.settings.docs_source_dir)
            revision = compute_revision(docs)

            if self.storage.table_exists("bronze/documents"):
                existing_tbl, _ = self.storage.read_delta_arrow("bronze/documents")
                if existing_tbl.num_rows > 0:
                    existing_revs = set(existing_tbl.column("revision").to_pylist())
                    if revision in existing_revs:
                        self.lineage.emit(
                            job_name="docs_bronze",
                            event_type="COMPLETE",
                            run_id=run_id,
                            inputs=[self.settings.docs_source_dir],
                            outputs=[{"name": "bronze/documents", "rowCount": 0}],
                            extra={"changed": False, "revision": revision},
                        )
                        return {"changed": False, "revision": revision, "rows": 0}

            ingested_at = datetime.now(timezone.utc).isoformat()
            rows = [
                {
                    **doc,
                    "revision": revision,
                    "ingested_at": ingested_at,
                }
                for doc in docs
            ]
            version = self.storage.write_delta(
                "bronze/documents",
                pa.Table.from_pylist(rows, schema=BRONZE_DOCS_SCHEMA),
                mode="append",
            )
            self.lineage.emit(
                job_name="docs_bronze",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=[self.settings.docs_source_dir],
                outputs=[{"name": "bronze/documents", "rowCount": len(rows), "version": version}],
                extra={"changed": True, "revision": revision},
            )
            return {"changed": True, "revision": revision, "rows": len(rows), "version": version}
        except Exception as exc:
            self.lineage.emit(
                job_name="docs_bronze",
                event_type="FAIL",
                run_id=run_id,
                inputs=[self.settings.docs_source_dir],
                error_message=str(exc),
            )
            raise

    def step_docs_silver(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="docs_silver",
            event_type="START",
            run_id=run_id,
            inputs=["bronze/documents"],
        )
        try:
            bronze_tbl, _ = self.storage.read_delta_arrow("bronze/documents")
            con = duckdb.connect(":memory:")
            try:
                con.register("bronze_documents", bronze_tbl)
                # Keep only documents from the latest ingested revision batch, deduplicated by doc_id
                silver_tbl = con.execute(
                    """
                    WITH latest_rev AS (
                        SELECT revision
                        FROM bronze_documents
                        ORDER BY ingested_at DESC
                        LIMIT 1
                    ),
                    ranked AS (
                        SELECT
                            b.doc_id,
                            b.title,
                            b.category,
                            b.min_role,
                            b.content,
                            b.revision,
                            ROW_NUMBER() OVER (PARTITION BY b.doc_id ORDER BY b.ingested_at DESC) AS rn
                        FROM bronze_documents b
                        JOIN latest_rev l ON b.revision = l.revision
                    )
                    SELECT doc_id, title, category, min_role, content, revision
                    FROM ranked
                    WHERE rn = 1
                    ORDER BY doc_id
                    """
                ).fetch_arrow_table()
            finally:
                con.close()

            rows = silver_tbl.to_pylist()
            version = self.storage.write_delta(
                "silver/documents",
                pa.Table.from_pylist(rows, schema=SILVER_DOCS_SCHEMA),
                mode="overwrite",
            )
            self.lineage.emit(
                job_name="docs_silver",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=["bronze/documents"],
                outputs=[{"name": "silver/documents", "rowCount": len(rows), "version": version}],
            )
            return {"changed": True, "rows": len(rows), "version": version}
        except Exception as exc:
            self.lineage.emit(
                job_name="docs_silver",
                event_type="FAIL",
                run_id=run_id,
                inputs=["bronze/documents"],
                error_message=str(exc),
            )
            raise

    def step_docs_contract(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="docs_contract",
            event_type="START",
            run_id=run_id,
            inputs=["silver/documents"],
        )
        try:
            silver_tbl, _ = self.storage.read_delta_arrow("silver/documents")
            docs = silver_tbl.to_pylist()

            failed: list[dict[str, Any]] = []
            if len(docs) == 0:
                failed.append({"check": "docs_not_empty", "violations": 1, "samples": []})

            seen_ids: set[str] = set()
            bad_id = []
            dup_id = []
            empty_title = []
            empty_content = []
            bad_role = []
            bad_category = []

            for doc in docs:
                did = doc["doc_id"]
                if not DOC_ID_PATTERN.match(did):
                    bad_id.append(did)
                if did in seen_ids:
                    dup_id.append(did)
                seen_ids.add(did)
                if not doc["title"].strip():
                    empty_title.append(did)
                if not doc["content"].strip():
                    empty_content.append(did)
                if doc["min_role"] not in VALID_MIN_ROLES:
                    bad_role.append({"doc_id": did, "min_role": doc["min_role"]})
                if doc["category"] not in VALID_CATEGORIES:
                    bad_category.append({"doc_id": did, "category": doc["category"]})

            checks = [
                ("docs_id_format", bad_id),
                ("docs_unique_id", dup_id),
                ("docs_title_non_empty", empty_title),
                ("docs_content_non_empty", empty_content),
                ("docs_valid_min_role", bad_role),
                ("docs_valid_category", bad_category),
            ]
            for name, bad_items in checks:
                if bad_items:
                    PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="docs_contract", check=name).inc()
                    failed.append({"check": name, "violations": len(bad_items), "samples": bad_items[:10]})

            checked_at = datetime.now(timezone.utc).isoformat()
            report = {
                "run_id": run_id,
                "checked_at": checked_at,
                "ok": len(failed) == 0,
                "total_docs": len(docs),
                "failed": failed,
            }
            report_path = self.storage.put_json(f"contracts/docs_{run_id}.json", report)

            if failed:
                quarantine_path = self.storage.put_json(
                    f"quarantine/docs/{run_id}.json",
                    {"run_id": run_id, "quarantined_at": checked_at, "failed": failed},
                )
                self.lineage.emit(
                    job_name="docs_contract",
                    event_type="FAIL",
                    run_id=run_id,
                    inputs=["silver/documents"],
                    error_message=f"Docs contract failed on {len(failed)} check(s)",
                    extra={"report_path": report_path, "quarantine_path": quarantine_path},
                )
                raise ContractViolationError(
                    {
                        "message": f"Documents contract failed on {len(failed)} check(s)",
                        "failed": failed,
                        "report_path": report_path,
                        "quarantine_path": quarantine_path,
                    }
                )

            self.lineage.emit(
                job_name="docs_contract",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=["silver/documents"],
                outputs=[{"name": "contracts/docs_report", "rowCount": len(docs)}],
            )
            return {"ok": True, "changed": True, "docs": len(docs), "report_path": report_path}
        except ContractViolationError:
            raise
        except Exception as exc:
            self.lineage.emit(
                job_name="docs_contract",
                event_type="FAIL",
                run_id=run_id,
                inputs=["silver/documents"],
                error_message=str(exc),
            )
            raise

    def _ensure_collection(self) -> None:
        collection = self.settings.qdrant_collection
        if not self.qdrant.collection_exists(collection):
            self.qdrant.create_collection(
                collection_name=collection,
                vectors_config=qmodels.VectorParams(
                    size=self.settings.embed_dim,
                    distance=qmodels.Distance.COSINE,
                ),
            )
        for field_name in ("doc_id", "category", "min_role"):
            self.qdrant.create_payload_index(
                collection_name=collection,
                field_name=field_name,
                field_schema=qmodels.PayloadSchemaType.KEYWORD,
            )

    def step_docs_embed(self, run_id: str) -> dict[str, Any]:
        self.lineage.emit(
            job_name="docs_embed",
            event_type="START",
            run_id=run_id,
            inputs=["silver/documents"],
        )
        try:
            silver_tbl, _ = self.storage.read_delta_arrow("silver/documents")
            docs = silver_tbl.to_pylist()
            self._ensure_collection()

            collection = self.settings.qdrant_collection
            batch_size = max(1, self.settings.embed_batch_size)
            points: list[qmodels.PointStruct] = []
            active_ids: set[int] = set()

            for start in range(0, len(docs), batch_size):
                chunk = docs[start : start + batch_size]
                texts = [f"{d['title']}\n\n{d['content']}" for d in chunk]
                vectors = self.embed_func(texts)
                if len(vectors) != len(chunk):
                    raise ValueError(f"Expected {len(chunk)} embeddings, got {len(vectors)}")
                for doc, vec in zip(chunk, vectors):
                    if len(vec) != self.settings.embed_dim:
                        raise ValueError(
                            f"Embedding dimension mismatch for {doc['doc_id']}: expected {self.settings.embed_dim}, got {len(vec)}"
                        )
                    pid = doc_point_id(doc["doc_id"])
                    active_ids.add(pid)
                    points.append(
                        qmodels.PointStruct(
                            id=pid,
                            vector=vec,
                            payload={
                                "doc_id": doc["doc_id"],
                                "title": doc["title"],
                                "category": doc["category"],
                                "min_role": doc["min_role"],
                                "content": doc["content"],
                                "revision": doc["revision"],
                            },
                        )
                    )

            if points:
                self.qdrant.upsert(collection_name=collection, points=points, wait=True)

            # Remove stale Qdrant points not in current Silver documents
            stale_ids: list[int] = []
            offset = None
            while True:
                scrolled, next_offset = self.qdrant.scroll(
                    collection_name=collection,
                    limit=256,
                    offset=offset,
                    with_payload=False,
                    with_vectors=False,
                )
                for pt in scrolled:
                    if pt.id not in active_ids:
                        stale_ids.append(pt.id)
                if next_offset is None:
                    break
                offset = next_offset

            if stale_ids:
                self.qdrant.delete(
                    collection_name=collection,
                    points_selector=qmodels.PointIdsList(points=stale_ids),
                    wait=True,
                )

            self.lineage.emit(
                job_name="docs_embed",
                event_type="COMPLETE",
                run_id=run_id,
                inputs=["silver/documents"],
                outputs=[{"name": f"qdrant/{collection}", "rowCount": len(points)}],
                extra={"upserted": len(points), "deleted": len(stale_ids)},
            )
            return {
                "changed": True,
                "collection": collection,
                "upserted": len(points),
                "deleted": len(stale_ids),
                "embed_dim": self.settings.embed_dim,
            }
        except Exception as exc:
            self.lineage.emit(
                job_name="docs_embed",
                event_type="FAIL",
                run_id=run_id,
                inputs=["silver/documents"],
                error_message=str(exc),
            )
            raise
