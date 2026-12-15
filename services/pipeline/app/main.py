"""FastAPI application for the CP3 Lakehouse pipeline service (port 28116)."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from app.cdc_steps import CDCPipeline, ContractViolationError, KafkaFetcher, ServingPublisher
from app.config import Settings, get_settings
from app.docs_steps import DocsPipeline, EmbedFunc
from app.lineage import LineageEmitter
from app.metrics import PIPELINE_STEPS_TOTAL
from app.storage import LakeStorage


ALL_TABLES = [
    "bronze/cdc",
    "bronze/documents",
    "silver/accounts",
    "silver/orders",
    "silver/credit_requests",
    "silver/documents",
    "gold/account_facts",
    "gold/region_summary",
]


class StepRequest(BaseModel):
    airflow_run_id: str | None = None


def create_app(
    settings: Settings | None = None,
    storage: LakeStorage | None = None,
    kafka_fetcher: KafkaFetcher | None = None,
    serving_publisher: ServingPublisher | None = None,
    embed_func: EmbedFunc | None = None,
    qdrant_client: Any | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    lake = storage or LakeStorage(cfg)
    lineage = LineageEmitter(lake)
    cdc = CDCPipeline(
        settings=cfg,
        storage=lake,
        lineage=lineage,
        kafka_fetcher=kafka_fetcher,
        serving_publisher=serving_publisher,
    )
    docs = DocsPipeline(
        settings=cfg,
        storage=lake,
        lineage=lineage,
        embed_func=embed_func,
        qdrant_client=qdrant_client,
    )

    step_handlers = {
        "bronze": cdc.step_bronze,
        "silver": cdc.step_silver,
        "contract": cdc.step_contract,
        "gold": cdc.step_gold,
        "publish": cdc.step_publish,
        "docs_bronze": docs.step_docs_bronze,
        "docs_silver": docs.step_docs_silver,
        "docs_contract": docs.step_docs_contract,
        "docs_embed": docs.step_docs_embed,
    }

    app = FastAPI(title="Vin Day28 Lakehouse Pipeline", version="1.0.0")

    def require_bearer(authorization: str | None = Header(default=None)) -> None:
        if not cfg.pipeline_token:
            raise HTTPException(status_code=500, detail="PIPELINE_TOKEN is not configured")
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        provided = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(provided, cfg.pipeline_token):
            raise HTTPException(status_code=401, detail="Invalid pipeline token")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/steps/{step}", dependencies=[Depends(require_bearer)])
    def run_step(step: str, body: StepRequest | None = None) -> JSONResponse:
        handler = step_handlers.get(step)
        if handler is None:
            raise HTTPException(status_code=404, detail=f"Unknown pipeline step: {step}")

        run_id = (
            body.airflow_run_id
            if body and body.airflow_run_id
            else f"manual_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        )
        try:
            result = handler(run_id)
            PIPELINE_STEPS_TOTAL.labels(step=step, outcome="success").inc()
            return JSONResponse(status_code=200, content=result)
        except ContractViolationError as exc:
            PIPELINE_STEPS_TOTAL.labels(step=step, outcome="contract_violation").inc()
            return JSONResponse(status_code=422, content=exc.payload)
        except Exception as exc:
            PIPELINE_STEPS_TOTAL.labels(step=step, outcome="error").inc()
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/publication", dependencies=[Depends(require_bearer)])
    def get_publication() -> dict[str, Any]:
        manifest = lake.get_json("manifests/latest.json")
        if manifest is None:
            raise HTTPException(status_code=404, detail="No Gold publication yet")
        return manifest

    @app.get("/facts/{account_id}", dependencies=[Depends(require_bearer)])
    def get_account_facts(account_id: str) -> dict[str, Any]:
        manifest = lake.get_json("manifests/latest.json")
        if manifest is None:
            raise HTTPException(status_code=404, detail="No Gold publication yet")
        published_version = int(manifest["gold_version"])
        table, version = lake.read_delta_arrow("gold/account_facts", version=published_version)
        for row in table.to_pylist():
            if row["account_id"] == account_id:
                return {**row, "gold_version": version, "published_at": manifest.get("published_at")}
        raise HTTPException(status_code=404, detail=f"Account {account_id} not found in Gold version {version}")

    @app.get("/gold/region_summary", dependencies=[Depends(require_bearer)])
    def get_region_summary() -> dict[str, Any]:
        manifest = lake.get_json("manifests/latest.json")
        if manifest is None:
            raise HTTPException(status_code=404, detail="No Gold publication yet")
        if not lake.table_exists("gold/region_summary"):
            raise HTTPException(status_code=404, detail="gold/region_summary not found")
        table, region_version = lake.read_delta_arrow("gold/region_summary")
        return {
            "gold_version": int(manifest["gold_version"]),
            "region_summary_version": region_version,
            "published_at": manifest.get("published_at"),
            "rows": table.to_pylist(),
        }

    @app.get("/tables", dependencies=[Depends(require_bearer)])
    def get_tables() -> dict[str, Any]:
        return {
            "tables": {name: lake.get_table_info(name) for name in ALL_TABLES},
            "publication": lake.get_json("manifests/latest.json"),
        }

    @app.get("/lineage/events", dependencies=[Depends(require_bearer)])
    def get_lineage_events(limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
        events = lineage.list_events(limit=limit)
        return {"count": len(events), "events": events}

    return app


app = create_app()
