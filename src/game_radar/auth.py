"""Admin session authentication (scrypt + HMAC-SHA256 HttpOnly Cookie) and Sync Token guard."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from fastapi import Cookie, HTTPException, Request

COOKIE_NAME = "admin_session"
SESSION_TTL_SECONDS = 12 * 60 * 60  # 12 hours


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def hash_password(password: str) -> str:
    """Hash a plaintext password using stdlib scrypt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return f"scrypt${_b64encode(salt)}${_b64encode(derived)}"


def verify_password(password: str, encoded_hash: str) -> bool:
    """Verify a password against a scrypt$<salt>$<hash> string in constant time."""
    try:
        algorithm, salt_b64, hash_b64 = encoded_hash.split("$", 2)
        if algorithm != "scrypt":
            return False
        salt = _b64decode(salt_b64)
        expected = _b64decode(hash_b64)
    except Exception:
        return False

    actual = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=len(expected),
    )
    return hmac.compare_digest(actual, expected)


def _get_session_secret() -> bytes:
    secret = os.getenv("SESSION_SECRET") or ""
    if not secret:
        raise HTTPException(status_code=500, detail="伺服器尚未設定 SESSION_SECRET")
    return secret.encode("utf-8")


def create_session_token() -> str:
    """Issue a signed 12-hour admin session token."""
    now = int(time.time())
    payload = {"role": "admin", "iat": now, "exp": now + SESSION_TTL_SECONDS}
    payload_b64 = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(_get_session_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64encode(signature)}"


def is_valid_session(token: str | None) -> bool:
    """Validate HMAC signature and expiration of an admin session token."""
    if not token or "." not in token:
        return False
    secret_str = os.getenv("SESSION_SECRET") or ""
    if not secret_str:
        return False

    payload_b64, signature_b64 = token.rsplit(".", 1)
    expected_sig = hmac.new(
        secret_str.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()

    try:
        actual_sig = _b64decode(signature_b64)
        if not hmac.compare_digest(actual_sig, expected_sig):
            return False
        payload = json.loads(_b64decode(payload_b64))
    except Exception:
        return False

    return payload.get("role") == "admin" and int(payload.get("exp", 0)) > int(time.time())


def _check_csrf_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    allowed_origin = (os.getenv("ALLOWED_ORIGIN") or "").rstrip("/")
    if allowed_origin and origin and origin.rstrip("/") != allowed_origin:
        raise HTTPException(status_code=403, detail="來源不允許")


def require_admin(
    request: Request,
    admin_session: str | None = Cookie(default=None),
) -> None:
    """FastAPI dependency enforcing admin authentication and Origin check."""
    if not is_valid_session(admin_session):
        raise HTTPException(status_code=401, detail="需要管理員登入")
    _check_csrf_origin(request)


def require_admin_or_sync_token(
    request: Request,
    admin_session: str | None = Cookie(default=None),
) -> None:
    """Allow either logged-in admin cookie OR valid X-Sync-Token / Vercel CRON_SECRET."""
    if is_valid_session(admin_session):
        _check_csrf_origin(request)
        return

    sync_token = os.getenv("SYNC_TOKEN") or ""
    header_token = request.headers.get("x-sync-token") or ""
    if sync_token and header_token and hmac.compare_digest(header_token, sync_token):
        return

    cron_secret = os.getenv("CRON_SECRET") or ""
    auth_header = request.headers.get("authorization") or ""
    if cron_secret and auth_header.startswith("Bearer "):
        bearer_val = auth_header[7:].strip()
        if hmac.compare_digest(bearer_val, cron_secret):
            return

    raise HTTPException(status_code=401, detail="需要管理員登入或有效的同步密鑰")
