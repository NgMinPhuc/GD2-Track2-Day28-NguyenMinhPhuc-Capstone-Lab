from __future__ import annotations

import contextlib
import hmac
import os
import time
from typing import Any, Protocol

from fastapi import FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import BaseModel, Field

SANDBOX_RUNS = Counter("day28_sandbox_runs_total", "Sandbox runs", ["outcome"])

IMAGE = os.environ.get("SANDBOX_IMAGE", "python:3.12-alpine")
TIMEOUT = float(os.environ.get("SANDBOX_TIMEOUT", "10"))
MEM_LIMIT = os.environ.get("SANDBOX_MEM_LIMIT", "128m")
PIDS_LIMIT = int(os.environ.get("SANDBOX_PIDS_LIMIT", "64"))
NANO_CPUS = int(float(os.environ.get("SANDBOX_CPUS", "0.5")) * 1_000_000_000)
STDOUT_MAX, STDERR_MAX = 4000, 2000


class RunRequest(BaseModel):
    code: str = Field(min_length=1, max_length=8000)


class Runner(Protocol):
    def run(self, code: str) -> dict[str, Any]: ...

    def probe(self) -> dict[str, Any]: ...


def container_options(code: str, runtime: str | None) -> dict[str, Any]:
    """Fixed, caller-independent isolation options for every run (no network, RO fs, no caps)."""
    opts: dict[str, Any] = {
        "image": IMAGE,
        "command": ["python", "-I", "-c", code],
        "network_mode": "none",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "pids_limit": PIDS_LIMIT,
        "mem_limit": MEM_LIMIT,
        "memswap_limit": MEM_LIMIT,
        "nano_cpus": NANO_CPUS,
        "user": "65534",
        "tmpfs": {"/tmp": "rw,noexec,nosuid,size=16m"},
        "detach": True,
    }
    if runtime:
        opts["runtime"] = runtime
    return opts


class DockerRunner:
    """Runs each snippet in a throwaway container; the container is always removed."""

    def __init__(self) -> None:
        import docker

        self._client = docker.from_env()

    def _runtime(self) -> str | None:
        try:
            runtimes = self._client.info().get("Runtimes", {})
        except Exception:  # noqa: BLE001
            return None
        return "runsc" if "runsc" in runtimes else None

    def _ensure_image(self) -> None:
        import docker

        try:
            self._client.images.get(IMAGE)
        except docker.errors.ImageNotFound:
            self._client.images.pull(IMAGE)

    def run(self, code: str) -> dict[str, Any]:
        start = time.monotonic()
        self._ensure_image()
        runtime = self._runtime()
        container = self._client.containers.create(**{k: v for k, v in container_options(code, runtime).items() if k != "detach"})
        timed_out = False
        try:
            container.start()
            try:
                result = container.wait(timeout=TIMEOUT)
                exit_code = int(result.get("StatusCode", -1))
            except Exception:  # noqa: BLE001
                timed_out = True
                exit_code = 137
                with contextlib.suppress(Exception):
                    container.kill()
            stdout = container.logs(stdout=True, stderr=False).decode("utf-8", "replace")
            stderr = container.logs(stdout=False, stderr=True).decode("utf-8", "replace")
            container.reload()
            state = container.attrs.get("State", {})
            used_runtime = container.attrs.get("HostConfig", {}).get("Runtime") or "runc"
            return {
                "exit_code": exit_code,
                "timed_out": timed_out,
                "stdout": stdout[:STDOUT_MAX],
                "stderr": stderr[:STDERR_MAX],
                "oom_killed": bool(state.get("OOMKilled", False)),
                "runtime": used_runtime,
                "seconds": round(time.monotonic() - start, 3),
            }
        finally:
            with contextlib.suppress(Exception):
                container.remove(force=True)

    def probe(self) -> dict[str, Any]:
        out = self.run("import platform;print(platform.release())")
        return {"kernel": out["stdout"].strip(), "runtime": out["runtime"]}


def outcome_of(result: dict[str, Any]) -> str:
    if result.get("timed_out"):
        return "timeout"
    return "ok" if result.get("exit_code") == 0 else "error"


def create_app(runner: Runner | None = None, token: str | None = None) -> FastAPI:
    app = FastAPI(title="sandbox-runner")
    state: dict[str, Any] = {"runner": runner}
    expected = token if token is not None else os.environ.get("SANDBOX_TOKEN", "")

    def get_runner() -> Runner:
        if state["runner"] is None:
            state["runner"] = DockerRunner()
        return state["runner"]

    def check(authorization: str | None) -> None:
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        if not expected or not hmac.compare_digest(provided.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="Unauthorized")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/run")
    def run(req: RunRequest, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        result = get_runner().run(req.code)
        SANDBOX_RUNS.labels(outcome=outcome_of(result)).inc()
        return result

    @app.get("/probe")
    def probe(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        return get_runner().probe()

    return app


app = create_app()
