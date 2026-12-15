from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_cp4_compose_binds_localhost_and_sets_mem_limits() -> None:
    compose_path = ROOT / "docker-compose.cp4.yml"
    assert compose_path.is_file(), "docker-compose.cp4.yml must exist"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    expected_ports = {
        "research-agent": "127.0.0.1:28111:28111",
        "mcp-data": "127.0.0.1:28112:28112",
        "mcp-knowledge": "127.0.0.1:28113:28113",
        "mcp-actions": "127.0.0.1:28114:28114",
    }
    services = data.get("services", {})
    for name, port_mapping in expected_ports.items():
        assert name in services, f"Missing service {name}"
        svc = services[name]
        assert svc.get("mem_limit") == "384m"
        assert port_mapping in (svc.get("ports") or [])
        assert "healthcheck" in svc


def test_litellm_mcp_servers_config_forwards_jwt_for_all_three_servers() -> None:
    cfg_path = ROOT / "infra" / "litellm" / "mcp_servers.yaml"
    assert cfg_path.is_file(), "infra/litellm/mcp_servers.yaml must exist"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))

    mcp_servers = data.get("mcp_servers", {})
    assert set(mcp_servers.keys()) == {"mcp_data", "mcp_knowledge", "mcp_actions"}

    expected_urls = {
        "mcp_data": "http://mcp-data:28112/mcp",
        "mcp_knowledge": "http://mcp-knowledge:28113/mcp",
        "mcp_actions": "http://mcp-actions:28114/mcp",
    }
    for key, url in expected_urls.items():
        entry = mcp_servers[key]
        assert entry["url"] == url
        assert entry["transport"] == "http"
        assert entry.get("auth_type") == "bearer_token" or "Authorization" in (
            entry.get("extra_headers") or []
        )
