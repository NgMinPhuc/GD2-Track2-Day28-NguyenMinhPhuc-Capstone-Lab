"""Airflow DAG 2: Policy Documents -> Delta Lake -> Qdrant `docs` (every 10 minutes).

Uses LiteLLM alias `embed` (vllm-embedding, 384-dim) via the pipeline HTTP API.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import urllib.error
import urllib.request

from airflow import DAG
from airflow.exceptions import AirflowException, AirflowFailException
from airflow.operators.python import PythonOperator, ShortCircuitOperator


PIPELINE_URL = os.getenv("PIPELINE_URL", "http://pipeline:28116").rstrip("/")
PIPELINE_TOKEN = os.getenv("PIPELINE_TOKEN", "")


def call_pipeline_step(step: str, **context) -> dict:
    run_id = context.get("run_id", "manual")
    url = f"{PIPELINE_URL}/steps/{step}"
    payload = json.dumps({"airflow_run_id": run_id}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {PIPELINE_TOKEN}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 422:
            raise AirflowFailException(f"Step '{step}' failed docs contract (HTTP 422): {body}") from exc
        raise AirflowException(f"Step '{step}' HTTP {exc.code}: {body}") from exc


def docs_bronze_check(**context) -> bool:
    result = call_pipeline_step("docs_bronze", **context)
    return bool(result.get("changed", False))


default_args = {
    "owner": "vin-day28-data",
    "depends_on_past": False,
    "retries": 2,
    "retry_delay": timedelta(seconds=30),
}

with DAG(
    dag_id="docs_to_qdrant_pipeline",
    description="Policy JSON -> Bronze -> Silver -> Contract -> LiteLLM embed -> Qdrant docs",
    default_args=default_args,
    start_date=datetime(2026, 1, 1),
    schedule="*/10 * * * *",
    catchup=False,
    max_active_runs=1,
    tags=["cp3", "documents", "qdrant"],
) as dag:
    t_docs_bronze = ShortCircuitOperator(
        task_id="docs_bronze",
        python_callable=docs_bronze_check,
    )

    t_docs_silver = PythonOperator(
        task_id="docs_silver",
        python_callable=call_pipeline_step,
        op_kwargs={"step": "docs_silver"},
    )

    t_docs_contract = PythonOperator(
        task_id="docs_contract",
        python_callable=call_pipeline_step,
        op_kwargs={"step": "docs_contract"},
        retries=0,
    )

    t_docs_embed = PythonOperator(
        task_id="docs_embed",
        python_callable=call_pipeline_step,
        op_kwargs={"step": "docs_embed"},
    )

    t_docs_bronze >> t_docs_silver >> t_docs_contract >> t_docs_embed
