#!/usr/bin/env python3
"""CP6 handover checks: Prometheus targets, SLO rules, Grafana dashboard, Langfuse. Needs the stack up."""

from __future__ import annotations

import base64

from _verify_common import check, finish, http, load_env

PROM, GRAFANA, LANGFUSE = "http://127.0.0.1:28106", "http://127.0.0.1:28105", "http://127.0.0.1:28109"


def main() -> None:
    env = load_env()
    status, body = http("GET", f"{PROM}/api/v1/targets")
    targets = body["data"]["activeTargets"] if status == 200 else []
    up = [t for t in targets if t["health"] == "up"]
    down = sorted(t["labels"]["job"] for t in targets if t["health"] != "up")
    check(len(targets) == 10 and len(up) == 10, f"Prometheus targets up {len(up)}/{len(targets)} (down: {down})")
    status, body = http("GET", f"{PROM}/api/v1/rules")
    names = {r["name"] for g in body["data"]["groups"] for r in g["rules"]} if status == 200 else set()
    for alert in ("ChatAvailabilityLow", "ChatLatencyP95High", "PipelineStalled", "PipelineErrors", "ScrapeDown"):
        check(alert in names, f"alert rule {alert} loaded")
    auth = {"Authorization": "Basic " + base64.b64encode(f"admin:{env['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()}
    status, dash = http("GET", f"{GRAFANA}/api/dashboards/uid/day28-overview", headers=auth)
    panels = len(dash["dashboard"]["panels"]) if status == 200 else 0
    check(panels >= 12, f"Grafana dashboard has {panels} panels (>= 12)")
    check(http("GET", f"{LANGFUSE}/api/public/health")[0] == 200, "Langfuse healthy")
    finish("cp6-observability.txt")


if __name__ == "__main__":
    main()
