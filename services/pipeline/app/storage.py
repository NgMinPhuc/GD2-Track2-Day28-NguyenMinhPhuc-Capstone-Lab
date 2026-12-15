"""Unified Delta Lake + JSON object storage abstraction (MinIO S3 or local filesystem)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError
from deltalake import DeltaTable, write_deltalake
from deltalake.exceptions import TableNotFoundError
import pyarrow as pa

from app.config import Settings


class LakeStorage:
    """Reads/writes Delta tables and JSON metadata artifacts in MinIO (s3://) or local disk."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_uri = settings.lake_base_uri.rstrip("/")
        self.is_s3 = self.base_uri.startswith("s3://")
        self._s3_client: Any = None
        if not self.is_s3:
            Path(self.base_uri).mkdir(parents=True, exist_ok=True)

    @property
    def s3_client(self) -> Any:
        if self._s3_client is None:
            self._s3_client = boto3.client(
                "s3",
                endpoint_url=self.settings.minio_endpoint,
                aws_access_key_id=self.settings.minio_access_key,
                aws_secret_access_key=self.settings.minio_secret_key,
                region_name=self.settings.minio_region,
            )
        return self._s3_client

    def storage_options(self) -> dict[str, str] | None:
        if not self.is_s3:
            return None
        return {
            "AWS_ENDPOINT_URL": self.settings.minio_endpoint,
            "AWS_ACCESS_KEY_ID": self.settings.minio_access_key,
            "AWS_SECRET_ACCESS_KEY": self.settings.minio_secret_key,
            "AWS_REGION": self.settings.minio_region,
            "AWS_ALLOW_HTTP": "true",
            "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
        }

    def table_uri(self, rel_path: str) -> str:
        rel = rel_path.strip("/")
        if self.is_s3:
            return f"{self.base_uri}/{rel}"
        return str(Path(self.base_uri) / rel)

    def _s3_bucket_and_key(self, rel_key: str) -> tuple[str, str]:
        stripped = self.base_uri.removeprefix("s3://")
        parts = stripped.split("/", 1)
        bucket = parts[0]
        prefix = parts[1].strip("/") if len(parts) > 1 else ""
        key = f"{prefix}/{rel_key.lstrip('/')}" if prefix else rel_key.lstrip("/")
        return bucket, key

    def table_exists(self, rel_path: str) -> bool:
        try:
            DeltaTable(self.table_uri(rel_path), storage_options=self.storage_options())
            return True
        except TableNotFoundError:
            return False

    def read_delta_arrow(self, rel_path: str, version: int | None = None) -> tuple[pa.Table, int]:
        kwargs: dict[str, Any] = {"storage_options": self.storage_options()}
        if version is not None:
            kwargs["version"] = version
        dt = DeltaTable(self.table_uri(rel_path), **kwargs)
        return dt.to_pyarrow_table(), int(dt.version())

    def write_delta(self, rel_path: str, table: pa.Table, mode: str = "overwrite") -> int:
        uri = self.table_uri(rel_path)
        if not self.is_s3:
            Path(uri).mkdir(parents=True, exist_ok=True)
        write_kwargs: dict[str, Any] = {
            "mode": mode,
            "storage_options": self.storage_options(),
        }
        if mode == "overwrite":
            write_kwargs["schema_mode"] = "overwrite"
        write_deltalake(uri, table, **write_kwargs)
        dt = DeltaTable(uri, storage_options=self.storage_options())
        return int(dt.version())

    def get_table_info(self, rel_path: str) -> dict[str, Any]:
        if not self.table_exists(rel_path):
            return {"exists": False, "version": None, "rows": 0}
        table, version = self.read_delta_arrow(rel_path)
        return {"exists": True, "version": version, "rows": int(table.num_rows)}

    def put_json(self, rel_key: str, payload: dict[str, Any]) -> str:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        if self.is_s3:
            bucket, key = self._s3_bucket_and_key(rel_key)
            self.s3_client.put_object(
                Bucket=bucket,
                Key=key,
                Body=body,
                ContentType="application/json",
            )
            return f"s3://{bucket}/{key}"
        target = Path(self.base_uri) / rel_key.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        return str(target)

    def get_json(self, rel_key: str) -> dict[str, Any] | None:
        if self.is_s3:
            bucket, key = self._s3_bucket_and_key(rel_key)
            try:
                resp = self.s3_client.get_object(Bucket=bucket, Key=key)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code in {"NoSuchKey", "404", "NotFound"}:
                    return None
                raise
            return json.loads(resp["Body"].read().decode("utf-8"))
        target = Path(self.base_uri) / rel_key.lstrip("/")
        if not target.exists():
            return None
        return json.loads(target.read_text(encoding="utf-8"))

    def list_json(self, prefix: str, limit: int = 20) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if self.is_s3:
            bucket, key_prefix = self._s3_bucket_and_key(prefix)
            keys: list[str] = []
            paginator = self.s3_client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket, Prefix=key_prefix):
                for obj in page.get("Contents", []):
                    if obj["Key"].endswith(".json"):
                        keys.append(obj["Key"])
            for key in sorted(keys, reverse=True)[:limit]:
                resp = self.s3_client.get_object(Bucket=bucket, Key=key)
                results.append(json.loads(resp["Body"].read().decode("utf-8")))
            return results

        root = Path(self.base_uri) / prefix.lstrip("/")
        if not root.exists():
            return []
        files = sorted(root.rglob("*.json"), key=lambda p: p.as_posix(), reverse=True)
        for path in files[:limit]:
            results.append(json.loads(path.read_text(encoding="utf-8")))
        return results
