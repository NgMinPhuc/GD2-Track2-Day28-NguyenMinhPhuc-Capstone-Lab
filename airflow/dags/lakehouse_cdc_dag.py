"""Airflow DAG 1: CDC Lakehouse pipeline (Bronze -> Silver -> Contract -> Gold -> Publish).

Schedule: every minute, max_active_runs=1.
Contract violations (HTTP 422) fail immediately without retry so Gold is never published.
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
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 422:
            # Never retry on data contract violations
            raise AirflowFailException(f"Step '{step}' failed data contract (HTTP 422): {body}") from exc
        raise AirflowException(f"Step '{step}' HTTP {exc.code}: {body}") from exc


def cdc_to_bronze(**context) -> bool:
    result = call_pipeline_step("bronze", **context)
    return bool(result.get("changed", False))


default_args = {
    "owner": "vin-day28-data",
    "depends_on_past": False,
    "retries": 2,
    "retry_delay": timedelta(seconds=15),
}

with DAG(
    dag_id="lakehouse_cdc_pipeline",
    description="CDC Kafka -> Bronze -> Silver -> ODCS Contract -> Gold -> Publish (every minute)",
    default_args=default_args,
    start_date=datetime(2026, 1, 1),
    schedule="* * * * *",
    catchup=False,
    max_active_runs=1,
    tags=["cp3", "lakehouse", "cdc"],
) as dag:
    t_bronze = ShortCircuitOperator(
        task_id="cdc_to_bronze",
        python_callable=cdc_to_bronze,
    )

    t_silver = PythonOperator(
        task_id="bronze_to_silver",
        python_callable=call_pipeline_step,
        op_kwargs={"step": "silver"},
    )

    t_contract = PythonOperator(
        task_id="contract_check",
        python_callable=call_pipeline_step,
        op_kwargs={"step": "contract"},
        retries=0,
    )

    t_gold = PythonOperator(
        task_id="silver_to_gold",
        python_callable=call_pipeline_step,
        op_kwargs={"step": "gold"},
    )

    t_publish = PythonOperator(
        task_id="publish",
        python_callable=call_pipeline_step,
        op_kwargs={"step": "publish"},
    )

    t_bronze >> t_silver >> t_contract >> t_gold >> t_publish
