from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import jwt
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.shared.auth import (
    ALLOWED_ROLES,
    ISSUER,
    AuthError,
    Claims,
    extract_bearer_token,
    issue_token,
    require_role,
    verify_token,
)

TEST_SECRET = "test-secret-key-at-least-32-bytes-long!!"


def _b64url(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@pytest.mark.parametrize("role", sorted(ALLOWED_ROLES))
def test_issue_and_verify_round_trip(role: str) -> None:
    token = issue_token(sub="user-1", role=role, ttl=120, secret=TEST_SECRET)
    claims = verify_token(token, secret=TEST_SECRET)

    assert isinstance(claims, Claims)
    assert claims.sub == "user-1"
    assert claims.role == role
    assert claims.iss == ISSUER
    assert claims.exp - claims.iat == 120


def test_issue_token_rejects_unknown_role() -> None:
    with pytest.raises(AuthError) as exc_info:
        issue_token(sub="user-1", role="superuser", ttl=60, secret=TEST_SECRET)
    assert exc_info.value.status_code == 403


def test_verify_token_rejects_alg_none() -> None:
    now = int(time.time())
    header = _b64url({"alg": "none", "typ": "JWT"})
    payload = _b64url(
        {"iss": ISSUER, "sub": "attacker", "role": "admin", "iat": now, "exp": now + 300}
    )
    unsigned_token = f"{header}.{payload}."

    with pytest.raises(AuthError) as exc_info:
        verify_token(unsigned_token, secret=TEST_SECRET)
    assert exc_info.value.status_code == 401


def test_verify_token_rejects_expired_token() -> None:
    now = int(time.time())
    expired = jwt.encode(
        {"iss": ISSUER, "sub": "user-1", "role": "analyst", "iat": now - 120, "exp": now - 10},
        TEST_SECRET,
        algorithm="HS256",
    )

    with pytest.raises(AuthError) as exc_info:
        verify_token(expired, secret=TEST_SECRET)
    assert exc_info.value.status_code == 401


def test_verify_token_rejects_wrong_issuer() -> None:
    now = int(time.time())
    wrong_iss = jwt.encode(
        {"iss": "other-issuer", "sub": "user-1", "role": "analyst", "iat": now, "exp": now + 60},
        TEST_SECRET,
        algorithm="HS256",
    )

    with pytest.raises(AuthError) as exc_info:
        verify_token(wrong_iss, secret=TEST_SECRET)
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize("missing_claim", ["sub", "role", "exp", "iat"])
def test_verify_token_rejects_missing_required_claims(missing_claim: str) -> None:
    now = int(time.time())
    payload = {"iss": ISSUER, "sub": "user-1", "role": "viewer", "iat": now, "exp": now + 60}
    del payload[missing_claim]
    token = jwt.encode(payload, TEST_SECRET, algorithm="HS256")

    with pytest.raises(AuthError) as exc_info:
        verify_token(token, secret=TEST_SECRET)
    assert exc_info.value.status_code == 401


def test_verify_token_rejects_unknown_role_in_valid_signature() -> None:
    now = int(time.time())
    token = jwt.encode(
        {"iss": ISSUER, "sub": "user-1", "role": "superuser", "iat": now, "exp": now + 60},
        TEST_SECRET,
        algorithm="HS256",
    )

    with pytest.raises(AuthError) as exc_info:
        verify_token(token, secret=TEST_SECRET)
    assert exc_info.value.status_code == 403


def test_verify_token_rejects_wrong_secret() -> None:
    token = issue_token(sub="user-1", role="viewer", ttl=60, secret=TEST_SECRET)

    with pytest.raises(AuthError) as exc_info:
        verify_token(token, secret="wrong-secret-key-at-least-32-bytes!!")
    assert exc_info.value.status_code == 401


def test_extract_bearer_token_valid_and_invalid() -> None:
    assert extract_bearer_token("Bearer tok123") == "tok123"
    assert extract_bearer_token("bearer tok123") == "tok123"

    for bad in (None, "", "Basic abc", "Bearer", "Bearer   ", "Token abc"):
        with pytest.raises(AuthError) as exc_info:
            extract_bearer_token(bad)
        assert exc_info.value.status_code == 401


def test_require_role_allows_and_denies() -> None:
    claims = Claims(sub="u1", role="viewer", iss=ISSUER, iat=100, exp=200)
    require_role(claims, {"viewer", "analyst"})

    with pytest.raises(AuthError) as exc_info:
        require_role(claims, {"analyst", "admin"})
    assert exc_info.value.status_code == 403


def test_env_secret_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", TEST_SECRET)
    token = issue_token(sub="env-user", role="analyst", ttl=60)
    claims = verify_token(token)
    assert claims.sub == "env-user"
    assert claims.role == "analyst"
