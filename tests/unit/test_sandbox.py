from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.sandbox_runner.app.main import container_options, create_app, outcome_of


class FakeRunner:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result

    def run(self, code: str) -> dict[str, Any]:
        return self.result

    def probe(self) -> dict[str, Any]:
        return {"kernel": "6.x", "runtime": "runc"}


OK = {"exit_code": 0, "timed_out": False, "stdout": "5\n", "stderr": "", "oom_killed": False, "runtime": "runc", "seconds": 0.1}


def test_bearer_required_and_constant_time_paths() -> None:
    c = TestClient(create_app(FakeRunner(OK), token="tok"))
    assert c.post("/run", json={"code": "print(1)"}).status_code == 401
    assert c.post("/run", json={"code": "print(1)"}, headers={"Authorization": "Bearer bad"}).status_code == 401
    r = c.post("/run", json={"code": "print(1)"}, headers={"Authorization": "Bearer tok"})
    assert r.status_code == 200 and r.json()["stdout"] == "5\n"
    assert c.get("/health").status_code == 200 and c.get("/metrics").status_code == 200


def test_code_length_bounds() -> None:
    c = TestClient(create_app(FakeRunner(OK), token="tok"))
    h = {"Authorization": "Bearer tok"}
    assert c.post("/run", json={"code": ""}, headers=h).status_code == 422
    assert c.post("/run", json={"code": "x" * 8001}, headers=h).status_code == 422


def test_outcomes() -> None:
    assert outcome_of(OK) == "ok"
    assert outcome_of({**OK, "exit_code": 1}) == "error"
    assert outcome_of({**OK, "exit_code": 137, "timed_out": True}) == "timeout"


def test_container_isolation_options() -> None:
    o = container_options("print(1)", "runsc")
    assert o["network_mode"] == "none" and o["read_only"] is True and o["cap_drop"] == ["ALL"]
    assert "no-new-privileges" in o["security_opt"] and o["user"] == "65534" and o["runtime"] == "runsc"
    assert o["command"][:3] == ["python", "-I", "-c"] and "noexec" in o["tmpfs"]["/tmp"]
    assert "runtime" not in container_options("x", None)
