from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass

import httpx
from fastapi import Header, HTTPException

TOKEN_CACHE_TTL_SECONDS = 60.0
_token_cache: dict[str, tuple[float, tuple[str, str, bool]]] = {}


@dataclass(frozen=True)
class AuthenticatedUser:
    id: str
    email: str
    access_token: str


def clear_auth_cache() -> None:
    _token_cache.clear()


def _allowed_emails() -> set[str]:
    raw = os.getenv("ALLOWED_EMAILS", "")
    return {
        item.strip().lower()
        for item in raw.split(",")
        if item.strip()
    }


def _supabase_config() -> tuple[str, str]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip()
    if not url or not anon_key:
        raise HTTPException(
            status_code=503,
            detail="Authentication is not configured. Set SUPABASE_URL and SUPABASE_ANON_KEY.",
        )
    return url, anon_key


async def _verify_supabase_token(
    token: str,
    supabase_url: str,
    anon_key: str,
) -> tuple[str, str, bool]:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    cached = _token_cache.get(digest)
    if cached is not None:
        expires_at, user_tuple = cached
        if now < expires_at:
            return user_tuple
        _token_cache.pop(digest, None)

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(
                f"{supabase_url}/auth/v1/user",
                headers={
                    "apikey": anon_key,
                    "Authorization": f"Bearer {token}",
                },
            )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=503,
            detail="Authentication service is temporarily unavailable.",
        ) from exc

    if response.status_code != 200:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired session.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication response.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    user_id = payload.get("id") if isinstance(payload, dict) else None
    email = payload.get("email") if isinstance(payload, dict) else None
    if not isinstance(user_id, str) or not user_id or not isinstance(email, str) or not email:
        raise HTTPException(
            status_code=401,
            detail="Invalid user session.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    email_verified = bool(
        payload.get("email_confirmed_at") or payload.get("confirmed_at")
    )
    user_tuple = (user_id, email.strip().lower(), email_verified)
    _token_cache[digest] = (now + TOKEN_CACHE_TTL_SECONDS, user_tuple)
    return user_tuple


async def require_authenticated_user(
    authorization: str | None = Header(default=None),
) -> AuthenticatedUser:
    supabase_url, anon_key = _supabase_config()
    allowed = _allowed_emails()
    if not allowed:
        raise HTTPException(
            status_code=503,
            detail="Access allowlist is not configured. Set ALLOWED_EMAILS.",
        )

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = authorization[7:].strip()
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id, email, email_verified = await _verify_supabase_token(
        token, supabase_url, anon_key
    )
    if not email_verified:
        raise HTTPException(
            status_code=403,
            detail="Email verification required before accessing this application.",
        )
    if email not in allowed:
        raise HTTPException(
            status_code=403,
            detail="Access is restricted to authorized accounts.",
        )

    return AuthenticatedUser(id=user_id, email=email, access_token=token)
