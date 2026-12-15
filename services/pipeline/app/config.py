"""Configuration for the CP3 Lakehouse pipeline service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _split_csv(raw: str, default: list[str]) -> list[str]:
    if not raw.strip():
        return default
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class Settings:
    pipeline_token: str = field(default_factory=lambda: os.getenv("PIPELINE_TOKEN", ""))
    lake_base_uri: str = field(default_factory=lambda: os.getenv("LAKE_BASE_URI", "s3://lake"))
    minio_endpoint: str = field(default_factory=lambda: os.getenv("MINIO_ENDPOINT", "http://minio:9000"))
    minio_access_key: str = field(default_factory=lambda: os.getenv("MINIO_ROOT_USER", os.getenv("MINIO_ACCESS_KEY", "minioadmin")))
    minio_secret_key: str = field(default_factory=lambda: os.getenv("MINIO_ROOT_PASSWORD", os.getenv("MINIO_SECRET_KEY", "")))
    minio_region: str = field(default_factory=lambda: os.getenv("AWS_REGION", "us-east-1"))
    lake_bucket: str = field(default_factory=lambda: os.getenv("LAKE_BUCKET", "lake"))

    kafka_bootstrap_servers: str = field(default_factory=lambda: os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"))
    cdc_topics: list[str] = field(
        default_factory=lambda: _split_csv(
            os.getenv("CDC_TOPICS", ""),
            ["vin.crm.accounts", "vin.erp.orders", "vin.erp.credit_requests"],
        )
    )
    kafka_poll_timeout_ms: int = field(default_factory=lambda: int(os.getenv("KAFKA_POLL_TIMEOUT_MS", "2000")))
    kafka_max_batch: int = field(default_factory=lambda: int(os.getenv("KAFKA_MAX_BATCH", "20000")))

    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", ""))

    litellm_url: str = field(default_factory=lambda: os.getenv("LITELLM_URL", "http://litellm:4000").rstrip("/"))
    litellm_api_key: str = field(
        default_factory=lambda: (
            os.getenv("LITELLM_PIPELINE_KEY")
            or os.getenv("LITELLM_EMBED_API_KEY")
            or os.getenv("LITELLM_API_KEY")
            or os.getenv("LITELLM_MASTER_KEY", "")
        )
    )
    embed_model: str = field(default_factory=lambda: os.getenv("EMBED_MODEL", "embed"))
    embed_dim: int = field(default_factory=lambda: int(os.getenv("EMBED_DIM", "384")))
    embed_batch_size: int = field(default_factory=lambda: int(os.getenv("EMBED_BATCH_SIZE", "16")))

    qdrant_url: str = field(default_factory=lambda: os.getenv("QDRANT_URL", "http://qdrant:6333").rstrip("/"))
    qdrant_api_key: str = field(default_factory=lambda: os.getenv("QDRANT_API_KEY", ""))
    qdrant_collection: str = field(default_factory=lambda: os.getenv("QDRANT_COLLECTION", "docs"))

    docs_source_dir: str = field(default_factory=lambda: os.getenv("DOCS_SOURCE_DIR", "/data/docs"))
    contract_path: str = field(default_factory=lambda: os.getenv("CONTRACT_PATH", "/app/contracts/silver_contract.yaml"))
    confirmed_order_statuses: list[str] = field(
        default_factory=lambda: _split_csv(os.getenv("CONFIRMED_ORDER_STATUSES", ""), ["confirmed", "paid"])
    )


def get_settings() -> Settings:
    return Settings()
