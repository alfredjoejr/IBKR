from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from .auth import AuthenticatedUser

DEFAULT_WATCHLIST_SYMBOLS = [
    "NVDA",
    "NFLX",
    "MSFT",
    "IBKR",
    "GOOGL",
    "GOOG",
    "AVGO",
    "AAPL",
    "AZN",
    "HSBA.L",
]
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")


class WatchlistStoreError(RuntimeError):
    pass


def _supabase_rest_headers(user: AuthenticatedUser) -> tuple[str, dict[str, str]] | None:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip()
    if not url or not anon_key or not user.access_token:
        return None
    return (
        f"{url}/rest/v1/user_watchlists",
        {
            "apikey": anon_key,
            "Authorization": f"Bearer {user.access_token}",
            "Content-Type": "application/json",
        },
    )


def _sanitize_symbols(raw_symbols: Any) -> list[str]:
    if not isinstance(raw_symbols, list):
        return list(DEFAULT_WATCHLIST_SYMBOLS)
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_symbols:
        if not isinstance(item, str):
            continue
        sym = item.strip().upper()
        if sym and SYMBOL_PATTERN.fullmatch(sym) and sym not in seen:
            seen.add(sym)
            cleaned.append(sym)
            if len(cleaned) >= 30:
                break
    return cleaned


async def get_user_watchlist_symbols(user: AuthenticatedUser) -> list[str]:
    cfg = _supabase_rest_headers(user)
    if cfg is None:
        return list(DEFAULT_WATCHLIST_SYMBOLS)
    endpoint, headers = cfg
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(
                endpoint,
                params={"user_id": f"eq.{user.id}", "select": "symbols"},
                headers=headers,
            )
        if response.status_code != 200:
            return list(DEFAULT_WATCHLIST_SYMBOLS)
        rows = response.json()
        if not isinstance(rows, list) or not rows:
            return list(DEFAULT_WATCHLIST_SYMBOLS)
        return _sanitize_symbols(rows[0].get("symbols"))
    except (httpx.RequestError, ValueError):
        return list(DEFAULT_WATCHLIST_SYMBOLS)


async def save_user_watchlist_symbols(
    user: AuthenticatedUser,
    symbols: list[str],
) -> list[str]:
    sanitized = _sanitize_symbols(symbols)
    cfg = _supabase_rest_headers(user)
    if cfg is None:
        return sanitized
    endpoint, headers = cfg
    payload = {
        "user_id": user.id,
        "symbols": sanitized,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(
                endpoint,
                params={"on_conflict": "user_id"},
                headers={
                    **headers,
                    "Prefer": "resolution=merge-duplicates,return=representation",
                },
                json=payload,
            )
    except httpx.RequestError as exc:
        raise WatchlistStoreError("Could not save watchlist symbols to Supabase.") from exc

    if response.status_code not in {200, 201, 204}:
        raise WatchlistStoreError(
            f"Watchlist save failed with HTTP {response.status_code}."
        )
    if response.status_code in {200, 201}:
        try:
            rows = response.json()
            if isinstance(rows, list) and rows:
                return _sanitize_symbols(rows[0].get("symbols"))
        except ValueError:
            pass
    return sanitized
