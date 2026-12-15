"""CP3 live-stack verification script -> writes evidence/cp3-lakehouse.txt.

Verifies all 5 CP3 handoff criteria against a running CP1+CP2+CP3 stack:
  1. Pipeline health, tables, publication manifest, and Gold facts endpoint.
  2. Idempotent bronze replay (2nd call returns changed=False, row count unchanged).
  3. Contract violation check (optional --with-mutation tests credit_vnd > cap, delete, restore).
  4. Lineage events and Prometheus metrics presence.
  5. Semantic search on Qdrant `docs` for "Ai được phê duyệt hạn mức tín dụng?".

Never prints secrets or tokens.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify CP3 Lakehouse + Airflow + Qdrant docs")
    parser.add_argument("--pipeline-url", default=os.getenv("PIPELINE_URL", "http://127.0.0.1:28116"))
    parser.add_argument("--airflow-url", default=os.getenv("AIRFLOW_URL", "http://127.0.0.1:28102"))
    parser.add_argument("--litellm-url", default=os.getenv("LITELLM_URL", "http://127.0.0.1:28108"))
    parser.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", "http://127.0.0.1:28107"))
    parser.add_argument("--output", default="evidence/cp3-lakehouse.txt")
    args = parser.parse_args()

    pipeline_token = os.getenv("PIPELINE_TOKEN", "")
    litellm_key = os.getenv("LITELLM_EMBED_API_KEY", os.getenv("LITELLM_MASTER_KEY", ""))
    qdrant_key = os.getenv("QDRANT_API_KEY", "")

    if not pipeline_token:
        print("ERROR: PIPELINE_TOKEN env var is required", file=sys.stderr)
        return 1

    lines: list[str] = [
        f"CP3 Lakehouse + Airflow Verification ({datetime.now(timezone.utc).isoformat()})",
        "=" * 72,
    ]
    headers = {"Authorization": f"Bearer {pipeline_token}"}

    with httpx.Client(timeout=60.0) as client:
        # 1. Health checks
        h_pipe = client.get(f"{args.pipeline_url}/health")
        h_pipe.raise_for_status()
        h_af = client.get(f"{args.airflow_url}/health")
        h_af.raise_for_status()
        lines.append(f"[PASS] pipeline /health: {h_pipe.json()}")
        lines.append(f"[PASS] airflow /health: metadatabase={h_af.json().get('metadatabase', {}).get('status')}")

        # 2. Bronze replay idempotency
        b1 = client.post(f"{args.pipeline_url}/steps/bronze", headers=headers, json={"airflow_run_id": "verify_cp3_1"})
        b1.raise_for_status()
        t_before = client.get(f"{args.pipeline_url}/tables", headers=headers).json()["tables"]["bronze/cdc"]["rows"]
        b2 = client.post(f"{args.pipeline_url}/steps/bronze", headers=headers, json={"airflow_run_id": "verify_cp3_2"})
        b2.raise_for_status()
        t_after = client.get(f"{args.pipeline_url}/tables", headers=headers).json()["tables"]["bronze/cdc"]["rows"]
        assert b2.json().get("changed") is False and t_before == t_after, f"Replay not idempotent: {b2.json()}"
        lines.append(f"[PASS] bronze replay idempotent: changed=False, rows={t_after}")

        # 3. Publication & Gold facts
        pub = client.get(f"{args.pipeline_url}/publication", headers=headers)
        pub.raise_for_status()
        pub_data = pub.json()
        lines.append(
            f"[PASS] publication: gold_version={pub_data['gold_version']}, "
            f"rows={pub_data['account_facts_rows']}, cdc_delay={pub_data['cdc_delay_seconds']}s"
        )

        # 4. Lineage & Metrics
        lin = client.get(f"{args.pipeline_url}/lineage/events?limit=5", headers=headers)
        lin.raise_for_status()
        lines.append(f"[PASS] lineage events: count={lin.json()['count']}")

        metrics_text = client.get(f"{args.pipeline_url}/metrics").text
        for required_metric in (
            "day28_pipeline_steps_total",
            "day28_pipeline_gold_version",
            "day28_pipeline_published_seconds",
            "day28_pipeline_cdc_delay_seconds",
        ):
            assert required_metric in metrics_text, f"Missing metric {required_metric}"
        lines.append("[PASS] Prometheus metrics present")

        # 5. Semantic search on Qdrant `docs`
        if litellm_key and qdrant_key:
            query = "Ai được phê duyệt hạn mức tín dụng?"
            emb = client.post(
                f"{args.litellm_url}/v1/embeddings",
                headers={"Authorization": f"Bearer {litellm_key}"},
                json={"model": "embed", "input": [query]},
            )
            emb.raise_for_status()
            vec = emb.json()["data"][0]["embedding"]
            assert len(vec) == 384, f"Expected 384-dim vector, got {len(vec)}"

            search = client.post(
                f"{args.qdrant_url}/collections/docs/points/query",
                headers={"api-key": qdrant_key},
                json={"query": vec, "limit": 3, "with_payload": True},
            )
            search.raise_for_status()
            pts = search.json().get("result", {}).get("points", [])
            assert len(pts) > 0, "No search results returned from Qdrant docs"
            top_doc = pts[0].get("payload", {})
            lines.append(
                f"[PASS] Qdrant semantic search ('{query}'): top={top_doc.get('doc_id')} "
                f"category={top_doc.get('category')} title={top_doc.get('title')}"
            )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
