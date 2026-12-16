"""Tiny helpers shared by verify_cp5/verify_cp6: HTTP, env loading, evidence logging."""

from __future__ import annotations

import datetime as dt
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULTS: list[tuple[bool, str]] = []


def load_env() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in (".env", ".litellm-keys.env"):
        path = ROOT / name
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
    return out


def http(method: str, url: str, body: Any = None, headers: dict[str, str] | None = None, timeout: int = 60) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read().decode(), exc.code
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def check(ok: bool, label: str) -> None:
    RESULTS.append((ok, label))
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")


def finish(evidence_name: str) -> None:
    passed = sum(1 for ok, _ in RESULTS if ok)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"# {evidence_name} @ {stamp}", *[f"{'PASS' if ok else 'FAIL'} {label}" for ok, label in RESULTS], f"RESULT {passed}/{len(RESULTS)}"]
    (ROOT / "evidence").mkdir(exist_ok=True)
    (ROOT / "evidence" / evidence_name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{passed}/{len(RESULTS)} checks passed -> evidence/{evidence_name}")
    sys.exit(0 if passed == len(RESULTS) else 1)
