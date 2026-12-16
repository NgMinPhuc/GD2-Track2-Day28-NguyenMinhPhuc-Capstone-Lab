from __future__ import annotations

import hashlib
import re
from typing import Any

ACCOUNT_RE = re.compile(r"^C-\d+$")


def validate_credit_args(account_id: str, requested_vnd: int, reason: str) -> str | None:
    """Return an error string for bad args, else None. Runs BEFORE asking a human."""
    if not isinstance(account_id, str) or not ACCOUNT_RE.match(account_id.strip()):
        return "account_id phải có dạng C-<số>"
    if not isinstance(requested_vnd, int) or isinstance(requested_vnd, bool) or requested_vnd <= 0:
        return "requested_vnd phải là số nguyên dương"
    if not isinstance(reason, str) or not reason.strip() or reason.strip().upper() in {"N/A", "NA", "NONE"}:
        return "thiếu lý do hợp lệ"
    return None


def make_idempotency_key(thread_key: str, account_id: str, requested_vnd: int, reason: str) -> str:
    """Stable per INTENT (not per call): same thread+account+amount+reason -> same key."""
    raw = f"{thread_key}|{account_id.strip()}|{int(requested_vnd)}|{' '.join(reason.split()).lower()}"
    return "idem-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def build_interrupt(account_id: str, requested_vnd: int, reason: str) -> dict[str, Any]:
    return {
        "action": "create_credit_request",
        "account_id": account_id.strip(),
        "requested_vnd": requested_vnd,
        "reason": reason.strip(),
        "message": f"Duyệt tạo yêu cầu nâng hạn mức {requested_vnd:,} VND cho {account_id.strip()}?",
    }
