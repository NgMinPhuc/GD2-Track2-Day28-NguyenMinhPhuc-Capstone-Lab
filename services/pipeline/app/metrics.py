"""Prometheus metrics for the CP3 Lakehouse pipeline service."""

from __future__ import annotations

from prometheus_client import Counter, Gauge

PIPELINE_STEPS_TOTAL = Counter(
    "day28_pipeline_steps_total",
    "Total pipeline step executions by step and outcome",
    ["step", "outcome"],
)

PIPELINE_GOLD_VERSION = Gauge(
    "day28_pipeline_gold_version",
    "Latest published Delta version of gold/account_facts",
)

PIPELINE_PUBLISHED_SECONDS = Gauge(
    "day28_pipeline_published_seconds",
    "Unix timestamp of the latest successful Gold publication",
)

PIPELINE_CDC_DELAY_SECONDS = Gauge(
    "day28_pipeline_cdc_delay_seconds",
    "Measured CDC lag in seconds between latest source event and publish time",
)

PIPELINE_CONTRACT_FAILURES_TOTAL = Counter(
    "day28_pipeline_contract_failures_total",
    "Total contract or envelope validation failures",
    ["stage", "check"],
)
