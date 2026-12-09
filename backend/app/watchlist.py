from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .providers import BrokerError, fetch_finnhub_quote, finite_number

FINNHUB_BASE_URL = "https://finnhub.io/api/v1"
QUOTE_TTL_SECONDS = 30.0
METADATA_TTL_SECONDS = 6 * 3600.0
STALE_GRACE_SECONDS = 7 * 24 * 3600.0
ALLOWED_SEARCH_TYPES = {"Common Stock", "ADR", "ETP", ""}
CACHE_DB_PATH = Path(__file__).resolve().parent.parent / ".cache" / "watchlist.db"

_cache: dict[str, tuple[float, Any]] = {}
_refreshing_symbols: set[str] = set()
_background_tasks: set[asyncio.Task[None]] = set()


def _db_connect() -> sqlite3.Connection:
    CACHE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CACHE_DB_PATH, timeout=5.0)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS watchlist_cache ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL, "
        "expires_at REAL NOT NULL)"
    )
    return conn


def _cache_get_entry(key: str, *, allow_stale: bool = False) -> tuple[Any, bool] | None:
    now = time.time()
    entry = _cache.get(key)
    if entry is not None:
        expires_at, value = entry
        if now < expires_at:
            return value, False
        if allow_stale and now < expires_at + STALE_GRACE_SECONDS:
            return value, True
        _cache.pop(key, None)

    try:
        with closing(_db_connect()) as conn:
            row = conn.execute(
                "SELECT value, expires_at FROM watchlist_cache WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        raw_value, expires_at = row
        if now >= expires_at and not (
            allow_stale and now < expires_at + STALE_GRACE_SECONDS
        ):
            return None
        value = json.loads(raw_value)
        _cache[key] = (expires_at, value)
        return value, now >= expires_at
    except (sqlite3.Error, ValueError, OSError):
        return None


def _cache_get(key: str) -> Any | None:
    hit = _cache_get_entry(key, allow_stale=False)
    return hit[0] if hit is not None else None


def _cache_set(key: str, value: Any, ttl: float) -> Any:
    expires_at = time.time() + ttl
    _cache[key] = (expires_at, value)
    try:
        serialized = json.dumps(value, ensure_ascii=True)
        with closing(_db_connect()) as conn:
            conn.execute(
                "INSERT INTO watchlist_cache (key, value, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "expires_at = excluded.expires_at",
                (key, serialized, expires_at),
            )
            conn.commit()
    except (sqlite3.Error, TypeError, ValueError, OSError):
        pass
    return value


def clear_watchlist_cache() -> None:
    _cache.clear()
    _refreshing_symbols.clear()
    try:
        if CACHE_DB_PATH.exists():
            with closing(_db_connect()) as conn:
                conn.execute("DELETE FROM watchlist_cache")
                conn.commit()
    except (sqlite3.Error, OSError):
        pass


def _as_int(value: Any) -> int:
    num = finite_number(value)
    return int(round(num)) if num is not None and num >= 0 else 0


def compute_consensus(ratings: dict[str, Any] | None) -> str | None:
    if not ratings:
        return None
    sb = _as_int(ratings.get("strong_buy"))
    b = _as_int(ratings.get("buy"))
    h = _as_int(ratings.get("hold"))
    s = _as_int(ratings.get("sell"))
    ss = _as_int(ratings.get("strong_sell"))
    total = sb + b + h + s + ss
    if total == 0:
        return None
    score = (5 * sb + 4 * b + 3 * h + 2 * s + 1 * ss) / total
    if score >= 4.5:
        return "Strong Buy"
    if score >= 3.5:
        return "Buy"
    if score >= 2.5:
        return "Hold"
    if score >= 1.5:
        return "Sell"
    return "Strong Sell"


def _yahoo_snapshot(symbol: str) -> dict[str, Any]:
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    try:
        info = dict(ticker.info or {})
    except Exception:
        info = {}

    price = finite_number(info.get("regularMarketPrice")) or finite_number(
        info.get("currentPrice")
    )
    prev_close = finite_number(info.get("regularMarketPreviousClose")) or finite_number(
        info.get("previousClose")
    )
    currency = info.get("currency") if isinstance(info.get("currency"), str) else None
    exchange = info.get("exchange") if isinstance(info.get("exchange"), str) else None

    if price is None:
        try:
            fast = ticker.fast_info
            price = finite_number(getattr(fast, "last_price", None))
            if prev_close is None:
                prev_close = finite_number(getattr(fast, "previous_close", None))
            if currency is None:
                fast_curr = getattr(fast, "currency", None)
                if isinstance(fast_curr, str) and fast_curr:
                    currency = fast_curr
        except Exception:
            pass

    change = finite_number(info.get("regularMarketChange"))
    change_pct = finite_number(info.get("regularMarketChangePercent"))
    if change is None and price is not None and prev_close and prev_close > 0:
        change = price - prev_close
    if change_pct is None and change is not None and prev_close and prev_close > 0:
        change_pct = (change / prev_close) * 100

    market_time = finite_number(info.get("regularMarketTime"))
    observed_at = (
        datetime.fromtimestamp(market_time, timezone.utc).isoformat()
        if market_time is not None and market_time > 0
        else None
    )

    target_mean = finite_number(info.get("targetMeanPrice"))
    target_high = finite_number(info.get("targetHighPrice"))
    target_low = finite_number(info.get("targetLowPrice"))
    price_target = (
        {"mean": target_mean, "high": target_high, "low": target_low}
        if target_mean is not None and target_mean > 0
        else None
    )

    analyst_num = finite_number(info.get("numberOfAnalystOpinions"))
    analyst_count = int(analyst_num) if analyst_num is not None and analyst_num > 0 else None

    ratings = None
    try:
        rec = ticker.recommendations
        if rec is not None and not rec.empty:
            row = rec.iloc[0]
            period_val = row.get("period") if hasattr(row, "get") else None
            ratings = {
                "strong_buy": _as_int(row.get("strongBuy") if hasattr(row, "get") else 0),
                "buy": _as_int(row.get("buy") if hasattr(row, "get") else 0),
                "hold": _as_int(row.get("hold") if hasattr(row, "get") else 0),
                "sell": _as_int(row.get("sell") if hasattr(row, "get") else 0),
                "strong_sell": _as_int(row.get("strongSell") if hasattr(row, "get") else 0),
                "period": str(period_val) if period_val is not None else "0m",
            }
    except Exception:
        ratings = None

    raw_name = info.get("longName") or info.get("shortName")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None

    return {
        "name": name,
        "exchange": exchange,
        "currency": currency,
        "price": price,
        "change": change,
        "change_pct": change_pct,
        "observed_at": observed_at,
        "price_target": price_target,
        "analyst_count": analyst_count,
        "ratings": ratings,
    }


async def _get_yahoo_cached(symbol: str, ttl: float) -> dict[str, Any]:
    cache_key = f"yahoo:{symbol}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        snapshot = await asyncio.to_thread(_yahoo_snapshot, symbol)
    except Exception as exc:
        raise BrokerError(f"Could not load market data for {symbol}.") from exc
    return _cache_set(cache_key, snapshot, ttl)


async def _finnhub_get(
    client: httpx.AsyncClient,
    path: str,
    api_key: str,
    **params: Any,
) -> Any:
    try:
        response = await client.get(
            f"{FINNHUB_BASE_URL}/{path}",
            params={**params, "token": api_key},
        )
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        raise BrokerError(
            f"Finnhub returned HTTP {exc.response.status_code} for {path}."
        ) from exc
    except (httpx.RequestError, ValueError) as exc:
        raise BrokerError(f"Finnhub request failed for {path}.") from exc


async def _get_finnhub_quote_cached(
    symbol: str,
    api_key: str,
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    cache_key = f"fh_quote:{symbol}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    quote = await fetch_finnhub_quote(symbol, api_key, client=client)
    return _cache_set(cache_key, quote, QUOTE_TTL_SECONDS)


async def _get_finnhub_profile_cached(
    symbol: str,
    api_key: str,
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    cache_key = f"fh_profile:{symbol}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        payload = await _finnhub_get(client, "stock/profile2", api_key, symbol=symbol)
    except BrokerError:
        return {}
    profile = payload if isinstance(payload, dict) else {}
    return _cache_set(cache_key, profile, METADATA_TTL_SECONDS)


async def _get_finnhub_ratings_cached(
    symbol: str,
    api_key: str,
    client: httpx.AsyncClient,
) -> dict[str, Any] | None:
    cache_key = f"fh_rec:{symbol}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        payload = await _finnhub_get(
            client, "stock/recommendation", api_key, symbol=symbol
        )
    except BrokerError:
        return None
    if not isinstance(payload, list) or not payload:
        return _cache_set(cache_key, None, METADATA_TTL_SECONDS)
    latest = payload[0]
    if not isinstance(latest, dict):
        return _cache_set(cache_key, None, METADATA_TTL_SECONDS)
    ratings = {
        "strong_buy": _as_int(latest.get("strongBuy")),
        "buy": _as_int(latest.get("buy")),
        "hold": _as_int(latest.get("hold")),
        "sell": _as_int(latest.get("sell")),
        "strong_sell": _as_int(latest.get("strongSell")),
        "period": latest.get("period") if isinstance(latest.get("period"), str) else None,
    }
    return _cache_set(cache_key, ratings, METADATA_TTL_SECONDS)


def _apply_target_sanity(
    price: float | None,
    price_target: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, float | None]:
    if not price_target or price is None or price <= 0:
        return None, None
    mean = finite_number(price_target.get("mean"))
    if mean is None or mean <= 0:
        return None, None
    upside = ((mean - price) / price) * 100
    if abs(upside) > 90:
        return None, None
    return price_target, round(upside, 2)


def _ratings_total(ratings: dict[str, Any] | None) -> int | None:
    if not ratings:
        return None
    total = (
        _as_int(ratings.get("strong_buy"))
        + _as_int(ratings.get("buy"))
        + _as_int(ratings.get("hold"))
        + _as_int(ratings.get("sell"))
        + _as_int(ratings.get("strong_sell"))
    )
    return total if total > 0 else None


def _unavailable_item(symbol: str, error: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "name": None,
        "exchange": None,
        "currency": None,
        "price": None,
        "change": None,
        "change_pct": None,
        "observed_at": None,
        "price_target": None,
        "upside_pct": None,
        "analyst_count": None,
        "ratings": None,
        "consensus": None,
        "status": "unavailable",
        "error": error,
    }


async def _fetch_us_item(
    symbol: str,
    finnhub_key: str,
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    quote_task = _get_finnhub_quote_cached(symbol, finnhub_key, client)
    profile_task = _get_finnhub_profile_cached(symbol, finnhub_key, client)
    yahoo_task = _get_yahoo_cached(symbol, METADATA_TTL_SECONDS)

    quote, profile, yahoo_result = await asyncio.gather(
        quote_task,
        profile_task,
        yahoo_task,
        return_exceptions=True,
    )

    if isinstance(quote, Exception):
        raise quote

    profile_dict = profile if isinstance(profile, dict) else {}
    yahoo_dict = yahoo_result if isinstance(yahoo_result, dict) else {}

    yahoo_ratings = (
        yahoo_dict.get("ratings") if isinstance(yahoo_dict.get("ratings"), dict) else None
    )
    if _ratings_total(yahoo_ratings):
        ratings_dict = yahoo_ratings
    else:
        fh_ratings = await _get_finnhub_ratings_cached(symbol, finnhub_key, client)
        ratings_dict = fh_ratings if isinstance(fh_ratings, dict) else None

    price = finite_number(quote.get("current_price"))
    raw_target = yahoo_dict.get("price_target") if isinstance(yahoo_dict, dict) else None
    price_target, upside_pct = _apply_target_sanity(price, raw_target)

    analyst_count = _ratings_total(ratings_dict) or yahoo_dict.get("analyst_count")

    name = profile_dict.get("name") or yahoo_dict.get("name")
    exchange = profile_dict.get("exchange") or yahoo_dict.get("exchange")
    currency = profile_dict.get("currency") or quote.get("currency") or "USD"

    return {
        "symbol": symbol,
        "name": name,
        "exchange": exchange,
        "currency": currency,
        "price": price,
        "change": finite_number(quote.get("change")),
        "change_pct": finite_number(quote.get("change_pct")),
        "observed_at": quote.get("observed_at"),
        "price_target": price_target,
        "upside_pct": upside_pct,
        "analyst_count": analyst_count,
        "ratings": ratings_dict,
        "consensus": compute_consensus(ratings_dict),
        "status": "available" if price is not None else "unavailable",
    }


async def _fetch_non_us_item(symbol: str) -> dict[str, Any]:
    yahoo = await _get_yahoo_cached(symbol, QUOTE_TTL_SECONDS)
    price = finite_number(yahoo.get("price"))
    if price is None:
        raise BrokerError(f"No market price available for {symbol}.")

    ratings = yahoo.get("ratings") if isinstance(yahoo.get("ratings"), dict) else None
    price_target, upside_pct = _apply_target_sanity(price, yahoo.get("price_target"))
    analyst_count = _ratings_total(ratings) or yahoo.get("analyst_count")

    return {
        "symbol": symbol,
        "name": yahoo.get("name"),
        "exchange": yahoo.get("exchange"),
        "currency": yahoo.get("currency"),
        "price": price,
        "change": finite_number(yahoo.get("change")),
        "change_pct": finite_number(yahoo.get("change_pct")),
        "observed_at": yahoo.get("observed_at"),
        "price_target": price_target,
        "upside_pct": upside_pct,
        "analyst_count": analyst_count,
        "ratings": ratings,
        "consensus": compute_consensus(ratings),
        "status": "available",
    }


async def _fetch_live_item(
    symbol: str,
    finnhub_key: str,
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    try:
        if "." in symbol:
            item = await _fetch_non_us_item(symbol)
        else:
            item = await _fetch_us_item(symbol, finnhub_key, client)
    except Exception as exc:
        return _unavailable_item(symbol, str(exc) or f"Data unavailable for {symbol}.")

    if item.get("status") == "available":
        _cache_set(f"item:{symbol}", item, QUOTE_TTL_SECONDS)
    return item


async def _revalidate_symbols(symbols: list[str], finnhub_key: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await asyncio.gather(
                *(_fetch_live_item(symbol, finnhub_key, client) for symbol in symbols)
            )
    finally:
        for symbol in symbols:
            _refreshing_symbols.discard(symbol)


async def get_watchlist(symbols: list[str], finnhub_key: str) -> list[dict[str, Any]]:
    cached_items: dict[str, dict[str, Any]] = {}
    missing_symbols: list[str] = []
    stale_symbols: list[str] = []

    for symbol in symbols:
        hit = _cache_get_entry(f"item:{symbol}", allow_stale=True)
        if hit is not None:
            item, is_stale = hit
            cached_items[symbol] = item
            if is_stale and symbol not in _refreshing_symbols:
                stale_symbols.append(symbol)
        else:
            missing_symbols.append(symbol)

    if stale_symbols:
        for symbol in stale_symbols:
            _refreshing_symbols.add(symbol)
        task = asyncio.create_task(_revalidate_symbols(stale_symbols, finnhub_key))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    if missing_symbols:
        async with httpx.AsyncClient(timeout=10.0) as client:
            fetched = await asyncio.gather(
                *(
                    _fetch_live_item(symbol, finnhub_key, client)
                    for symbol in missing_symbols
                )
            )
        for symbol, item in zip(missing_symbols, fetched):
            cached_items[symbol] = item

    return [cached_items[symbol] for symbol in symbols]


def _yahoo_fundamentals(symbol: str) -> dict[str, Any]:
    import yfinance as yf

    info = dict(yf.Ticker(symbol).info or {})
    raw_name = info.get("longName") or info.get("shortName")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None

    rev_growth = finite_number(info.get("revenueGrowth"))
    profit_margin = finite_number(info.get("profitMargins"))
    operating_margin = finite_number(info.get("operatingMargins"))
    div_yield = finite_number(info.get("dividendYield"))
    summary = info.get("longBusinessSummary")

    return {
        "symbol": symbol,
        "name": name,
        "sector": info.get("sector") if isinstance(info.get("sector"), str) else None,
        "industry": info.get("industry") if isinstance(info.get("industry"), str) else None,
        "currency": info.get("currency") if isinstance(info.get("currency"), str) else None,
        "market_cap": finite_number(info.get("marketCap")),
        "trailing_pe": finite_number(info.get("trailingPE")),
        "forward_pe": finite_number(info.get("forwardPE")),
        "total_revenue": finite_number(info.get("totalRevenue")),
        "revenue_growth_pct": round(rev_growth * 100, 2) if rev_growth is not None else None,
        "profit_margin_pct": round(profit_margin * 100, 2) if profit_margin is not None else None,
        "operating_margin_pct": round(operating_margin * 100, 2) if operating_margin is not None else None,
        "free_cash_flow": finite_number(info.get("freeCashflow")),
        "fifty_two_week_high": finite_number(info.get("fiftyTwoWeekHigh")),
        "fifty_two_week_low": finite_number(info.get("fiftyTwoWeekLow")),
        "dividend_yield_pct": round(div_yield * 100, 2) if div_yield is not None else None,
        "beta": finite_number(info.get("beta")),
        "business_summary": summary.strip()[:400] if isinstance(summary, str) and summary.strip() else None,
    }


async def get_company_fundamentals(symbol: str) -> dict[str, Any]:
    normalized = symbol.strip().upper()
    cache_key = f"fundamentals:{normalized}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        data = await asyncio.to_thread(_yahoo_fundamentals, normalized)
    except Exception as exc:
        raise BrokerError(f"Could not load fundamentals for {normalized}.") from exc
    return _cache_set(cache_key, data, METADATA_TTL_SECONDS)


async def search_symbols(q: str, finnhub_key: str) -> list[dict[str, Any]]:
    if not finnhub_key:
        raise BrokerError(
            "Symbol search requires FINNHUB_API_KEY in the backend .env file."
        )
    async with httpx.AsyncClient(timeout=10.0) as client:
        payload = await _finnhub_get(client, "search", finnhub_key, q=q)

    if not isinstance(payload, dict) or not isinstance(payload.get("result"), list):
        return []

    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload["result"]:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        description = item.get("description")
        sec_type = item.get("type") if isinstance(item.get("type"), str) else ""
        if not isinstance(symbol, str) or not symbol.strip():
            continue
        if sec_type not in ALLOWED_SEARCH_TYPES:
            continue
        normalized = symbol.strip().upper()
        if normalized in seen:
            continue
        seen.add(normalized)
        results.append(
            {
                "symbol": normalized,
                "description": description.strip()
                if isinstance(description, str)
                else "",
                "type": sec_type,
            }
        )
        if len(results) >= 10:
            break
    return results
