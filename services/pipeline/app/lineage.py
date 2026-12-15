"""OpenLineage RunEvent emitter and reader stored in Lakehouse storage."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
import uuid

from app.storage import LakeStorage


def _safe_token(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)[:80] or "manual"


class LineageEmitter:
    """Writes OpenLineage START/COMPLETE/FAIL events to lineage/YYYYMMDD/*.json."""

    NAMESPACE = "vin-day28"
    PRODUCER = "https://github.com/vin-day28/pipeline"

    def __init__(self, storage: LakeStorage) -> None:
        self.storage = storage

    def emit(
        self,
        *,
        job_name: str,
        event_type: str,
        run_id: str,
        inputs: list[str] | None = None,
        outputs: list[dict[str, Any]] | None = None,
        error_message: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> str:
        now = datetime.now(timezone.utc)
        day = now.strftime("%Y%m%d")
        ts = now.strftime("%Y%m%dT%H%M%S%fZ")
        ol_run_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{job_name}:{run_id}"))

        run_facets: dict[str, Any] = {"airflowRun": {"airflowRunId": run_id}}
        if error_message:
            run_facets["errorMessage"] = {
                "_producer": self.PRODUCER,
                "message": error_message,
                "programmingLanguage": "python",
            }
        if extra:
            run_facets["pipelineDetails"] = extra

        formatted_outputs: list[dict[str, Any]] = []
        for out in outputs or []:
            facets: dict[str, Any] = {}
            if "rowCount" in out:
                facets["outputStatistics"] = {
                    "_producer": self.PRODUCER,
                    "rowCount": int(out["rowCount"]),
                }
            if "version" in out and out["version"] is not None:
                facets["version"] = {
                    "_producer": self.PRODUCER,
                    "datasetVersion": str(out["version"]),
                }
            formatted_outputs.append(
                {
                    "namespace": self.NAMESPACE,
                    "name": out["name"],
                    "facets": facets,
                }
            )

        event = {
            "eventType": event_type,
            "eventTime": now.isoformat(),
            "run": {"runId": ol_run_id, "facets": run_facets},
            "job": {"namespace": self.NAMESPACE, "name": job_name},
            "inputs": [{"namespace": self.NAMESPACE, "name": name} for name in (inputs or [])],
            "outputs": formatted_outputs,
            "producer": self.PRODUCER,
            "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent",
        }
        rel_key = f"lineage/{day}/{ts}_{_safe_token(run_id)}_{_safe_token(job_name)}_{event_type}.json"
        return self.storage.put_json(rel_key, event)

    def list_events(self, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 200))
        return self.storage.list_json("lineage", limit=bounded)
