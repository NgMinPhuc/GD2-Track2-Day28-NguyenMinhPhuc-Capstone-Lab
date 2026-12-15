from __future__ import annotations

import os
import time
from collections.abc import Iterable
from dataclasses import dataclass

import jwt

ISSUER = "vin-day28"
ALGORITHM = "HS256"
ALLOWED_ROLES: frozenset[str] = frozenset({"viewer", "analyst", "admin", "research"})


class AuthError(Exception):
    """Authentication or authorization failure with an HTTP-aligned status code."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Claims:
    """Verified JWT claims for vin-day28 services."""

    sub: str
    role: str
    iss: str
    iat: int
    exp: int


def _resolve_secret(secret: str | None) -> str:
    resolved = secret if secret is not None else os.environ.get("JWT_SECRET", "")
    if not resolved:
        raise AuthError(500, "JWT_SECRET is not configured")
    return resolved


def issue_token(
    sub: str,
    role: str,
    ttl: int = 3600,
    secret: str | None = None,
) -> str:
    """Issue an HS256 JWT signed for the vin-day28 issuer."""
    if not sub or not sub.strip():
        raise AuthError(400, "Token subject (sub) must be non-empty")
    if role not in ALLOWED_ROLES:
        raise AuthError(403, f"Unknown role: {role}")
    if ttl <= 0:
        raise AuthError(400, "Token ttl must be positive")

    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "sub": sub,
        "role": role,
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(payload, _resolve_secret(secret), algorithm=ALGORITHM)


def verify_token(token: str, secret: str | None = None) -> Claims:
    """Verify an HS256 JWT, enforcing issuer, required claims, and role allowlist."""
    if not token or not token.strip():
        raise AuthError(401, "Missing bearer token")

    try:
        decoded = jwt.decode(
            token,
            _resolve_secret(secret),
            algorithms=[ALGORITHM],
            issuer=ISSUER,
            options={"require": ["exp", "sub", "role", "iat"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError(401, "Token has expired") from exc
    except jwt.PyJWTError as exc:
        raise AuthError(401, "Invalid token") from exc

    sub = decoded.get("sub")
    role = decoded.get("role")
    if not isinstance(sub, str) or not sub.strip():
        raise AuthError(401, "Invalid subject claim")
    if not isinstance(role, str) or role not in ALLOWED_ROLES:
        raise AuthError(403, f"Forbidden role: {role}")

    return Claims(
        sub=sub,
        role=role,
        iss=str(decoded["iss"]),
        iat=int(decoded["iat"]),
        exp=int(decoded["exp"]),
    )


def extract_bearer_token(authorization_header: str | None) -> str:
    """Extract the raw token from an Authorization: Bearer <token> header."""
    if not authorization_header:
        raise AuthError(401, "Missing Authorization header")

    parts = authorization_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthError(401, "Invalid Authorization header format")
    return parts[1].strip()


def require_role(claims: Claims, allowed_roles: Iterable[str]) -> None:
    """Ensure verified claims hold one of the permitted roles."""
    if claims.role not in set(allowed_roles):
        raise AuthError(403, f"Role '{claims.role}' is not permitted")
