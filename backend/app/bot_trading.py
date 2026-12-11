from __future__ import annotations

import asyncio
import copy
import logging
import math
import os
import re
import time
from collections import deque
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
from typing import Any, Awaitable, Callable, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .auth import AuthenticatedUser
from .providers import BrokerError, fetch_finnhub_quote

logger = logging.getLogger(__name__)

BOT_SYMBOL = "MSFT"
_BOT_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
BOT_ORDER_REF_PREFIX = "GF-BOT-"
PAPER_PORTS = {7497, 4002}
MAX_QUOTE_AGE_SECONDS = 90
STOP_TIMEOUT_SECONDS = 10
ORDER_CANCEL_TIMEOUT_SECONDS = 5
ORDER_FILL_TIMEOUT_SECONDS = 20
MAX_ACTIVITY_ITEMS = 100
MAX_ORDERS_TO_CANCEL = 20
PERSISTENCE_PAUSE_REASON = (
    "User-scoped bot state persistence is unavailable; trading is paused."
)
US_EASTERN = ZoneInfo("America/New_York")


def _observed_holiday(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        last_day = date(year, 12, 31)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _easter_sunday(year: int) -> date:
    """Compute Gregorian Easter Sunday using Meeus/Jones/Butcher."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _us_market_holidays(year: int) -> set[date]:
    holidays = {
        _observed_holiday(date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),  # MLK Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed_holiday(date(year, 6, 19)),  # Juneteenth
        _observed_holiday(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving Day
        _observed_holiday(date(year, 12, 25)),  # Christmas Day
    }
    return holidays


def _is_us_market_holiday(day: date) -> bool:
    return day in _us_market_holidays(day.year) or day in _us_market_holidays(day.year + 1)


def is_us_regular_trading_hours(now: datetime | None = None) -> bool:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        current = current.replace(tzinfo=timezone.utc)
    eastern = current.astimezone(US_EASTERN)
    if eastern.weekday() >= 5 or _is_us_market_holiday(eastern.date()):
        return False
    return dt_time(9, 30) <= eastern.time() < dt_time(16, 0)


def _compute_share_quantity(
    budget: Decimal,
    limit_price: Decimal,
    *,
    allow_fractional: bool,
) -> Decimal:
    if not budget.is_finite() or not limit_price.is_finite() or budget <= 0 or limit_price <= 0:
        return Decimal("0")
    if allow_fractional:
        return (budget / limit_price).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    return Decimal(int(budget // limit_price))


def _normalize_bot_symbol(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("Symbol must be a valid US stock ticker.")
    symbol = raw.strip().upper()
    if not _BOT_SYMBOL_PATTERN.fullmatch(symbol):
        raise ValueError("Symbol must be a valid US stock ticker (e.g. MSFT, AAPL).")
    return symbol


def _validate_cent_decimal(value: Decimal, field_name: str) -> Decimal:
    if not value.is_finite() or value != value.quantize(Decimal("0.01")):
        raise ValueError(f"{field_name} must be a finite dollar amount with cent precision.")
    return value


class BotConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(default=BOT_SYMBOL)
    strategy: Literal["trend", "grid"] = "trend"
    budget: Decimal = Field(default=Decimal("25"), ge=Decimal("5"), le=Decimal("5000"))
    poll_interval_seconds: int = Field(default=30, ge=10, le=120)
    cache_ttl_seconds: int = Field(default=10, ge=2, le=30)
    trend_window: int = Field(default=5, ge=5, le=20)
    grid_mode: Literal["auto", "manual"] = "auto"
    grid_levels: int = Field(default=6, ge=3, le=20)
    lower_price: Decimal | None = Field(default=None, gt=Decimal("0"))
    upper_price: Decimal | None = Field(default=None, gt=Decimal("0"))
    stop_loss_price: Decimal | None = Field(default=None, gt=Decimal("0"))
    stop_loss_flatten: bool = True
    above_spot_mode: Literal["dip_only", "seed_once"] = "dip_only"
    allow_fractional_shares: bool = False

    @field_validator("symbol")
    @classmethod
    def symbol_is_valid_ticker(cls, value: str) -> str:
        return _normalize_bot_symbol(value)

    @field_validator("budget")
    @classmethod
    def budget_has_cent_precision(cls, value: Decimal) -> Decimal:
        return _validate_cent_decimal(value, "Budget")

    @field_validator("lower_price", "upper_price", "stop_loss_price")
    @classmethod
    def optional_prices_have_cent_precision(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        return _validate_cent_decimal(value, "Price")

    @model_validator(mode="after")
    def validate_grid_bounds(self) -> BotConfiguration:
        if self.strategy == "trend" and self.budget > Decimal("1000"):
            raise ValueError("Trend strategy budget must be at most $1,000.")
        if self.strategy == "grid" and self.grid_mode == "manual":
            if self.lower_price is None or self.upper_price is None:
                raise ValueError("Manual grid mode requires both lower and upper prices.")
        if self.lower_price is not None and self.upper_price is not None:
            if self.lower_price >= self.upper_price:
                raise ValueError("Lower grid price must be strictly below upper grid price.")
        if self.stop_loss_price is not None and self.lower_price is not None:
            if self.stop_loss_price >= self.lower_price:
                raise ValueError("Hard stop-loss price must be strictly below the lower grid price.")
        return self


def build_grid_levels(
    lower_price: Decimal,
    upper_price: Decimal,
    grid_levels: int,
) -> list[Decimal]:
    if not lower_price.is_finite() or not upper_price.is_finite():
        raise ValueError("Grid bounds must be finite numbers.")
    if lower_price <= 0 or upper_price <= lower_price:
        raise ValueError("Grid upper price must exceed lower price.")
    if grid_levels < 3 or grid_levels > 20:
        raise ValueError("Grid levels must be between 3 and 20.")

    step = (upper_price - lower_price) / Decimal(grid_levels - 1)
    levels = [lower_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)]
    for index in range(1, grid_levels - 1):
        rung = (lower_price + step * Decimal(index)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        levels.append(rung)
    levels.append(upper_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    unique = sorted(set(levels))
    if len(unique) < 2:
        raise ValueError("Grid price range is too narrow for the requested levels.")
    return unique


def compute_atr_grid(
    highs: list[Decimal],
    lows: list[Decimal],
    closes: list[Decimal],
    current_price: Decimal,
    grid_levels: int = 6,
) -> dict[str, Any]:
    if not (len(highs) == len(lows) == len(closes)) or len(closes) < 2:
        raise ValueError("At least 2 OHLC bars are required to compute ATR grid bounds.")
    if not current_price.is_finite() or current_price <= 0:
        raise ValueError("Current price must be positive.")

    true_ranges: list[Decimal] = []
    for i in range(1, len(closes)):
        high = highs[i]
        low = lows[i]
        prev_close = closes[i - 1]
        if not (high.is_finite() and low.is_finite() and prev_close.is_finite()):
            continue
        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close),
        )
        if tr >= 0:
            true_ranges.append(tr)
    if not true_ranges:
        raise ValueError("Unable to compute true range from historical bars.")

    window = true_ranges[-14:]
    atr_14 = (sum(window, Decimal(0)) / Decimal(len(window))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    half_band = min(
        max(atr_14 * Decimal("2.5"), current_price * Decimal("0.03")),
        current_price * Decimal("0.20"),
    )
    lower_price = max(
        Decimal("0.01"),
        (current_price - half_band).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
    )
    upper_price = (current_price + half_band).quantize(Decimal("0.01"), rounding=ROUND_UP)
    if upper_price <= lower_price:
        upper_price = lower_price + Decimal("0.01")

    grid_step = ((upper_price - lower_price) / Decimal(grid_levels - 1)).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )
    buffer = max(grid_step, atr_14, Decimal("0.01"))
    stop_loss_price = max(
        Decimal("0.01"),
        (lower_price - buffer).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
    )
    if lower_price > Decimal("0.01") and stop_loss_price >= lower_price:
        stop_loss_price = lower_price - Decimal("0.01")

    levels = build_grid_levels(lower_price, upper_price, grid_levels)
    return {
        "current_price": current_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "atr_14": atr_14,
        "lower_price": lower_price,
        "upper_price": upper_price,
        "grid_step": grid_step,
        "stop_loss_price": stop_loss_price,
        "grid_levels": len(levels),
        "levels": levels,
    }


def _yahoo_ohlc_bars(symbol: str) -> list[tuple[Decimal, Decimal, Decimal]]:
    import yfinance as yf

    history = yf.Ticker(symbol).history(period="1mo", interval="1d")
    if history is None or history.empty:
        return []
    bars: list[tuple[Decimal, Decimal, Decimal]] = []
    for _, row in history.iterrows():
        raw_high = row.get("High") if hasattr(row, "get") else None
        raw_low = row.get("Low") if hasattr(row, "get") else None
        raw_close = row.get("Close") if hasattr(row, "get") else None
        try:
            high = Decimal(str(raw_high))
            low = Decimal(str(raw_low))
            close = Decimal(str(raw_close))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if (
            high.is_finite()
            and low.is_finite()
            and close.is_finite()
            and high > 0
            and low > 0
            and close > 0
        ):
            bars.append((high, low, close))
    return bars


async def preview_auto_grid(
    symbol: str,
    grid_levels: int = 6,
    history_fetcher: Callable[[str], list[tuple[Decimal, Decimal, Decimal]]] | None = None,
) -> dict[str, Any]:
    normalized = _normalize_bot_symbol(symbol)
    if grid_levels < 3 or grid_levels > 20:
        raise ValueError("Grid levels must be between 3 and 20.")
    bars = await asyncio.to_thread(history_fetcher or _yahoo_ohlc_bars, normalized)
    if len(bars) < 2:
        raise BrokerError(
            f"Insufficient historical price bars to calculate volatility grid for {normalized}."
        )
    highs = [bar[0] for bar in bars]
    lows = [bar[1] for bar in bars]
    closes = [bar[2] for bar in bars]
    try:
        grid = compute_atr_grid(highs, lows, closes, closes[-1], grid_levels=grid_levels)
    except ValueError as exc:
        raise BrokerError(str(exc)) from exc
    return {
        "symbol": normalized,
        "source": "Yahoo Finance",
        "current_price": str(grid["current_price"]),
        "atr_14": str(grid["atr_14"]),
        "lower_price": str(grid["lower_price"]),
        "upper_price": str(grid["upper_price"]),
        "grid_step": str(grid["grid_step"]),
        "stop_loss_price": str(grid["stop_loss_price"]),
        "grid_levels": grid["grid_levels"],
        "levels": [str(level) for level in grid["levels"]],
    }


class BotStoreError(RuntimeError):
    pass


class BotOwnershipError(RuntimeError):
    pass


class BotSafetyError(BrokerError):
    pass


def trend_signal(prices: list[float] | list[Decimal], window: int = 5) -> str:
    if window < 5 or len(prices) < window:
        return "hold"
    values: list[Decimal] = []
    try:
        for raw in prices[-window:]:
            price = Decimal(str(raw))
            if not price.is_finite() or price <= 0:
                return "hold"
            values.append(price)
    except (ValueError, ArithmeticError):
        return "hold"

    half = window // 2
    prior = sum(values[:half], Decimal(0)) / half
    recent_values = values[-half:]
    recent = sum(recent_values, Decimal(0)) / len(recent_values)
    return "buy" if recent > prior and values[-1] > prior else "hold"


def is_fresh_quote(
    quote: dict[str, Any],
    *,
    now: datetime | None = None,
    max_age_seconds: int = MAX_QUOTE_AGE_SECONDS,
) -> bool:
    observed_at = quote.get("observed_at")
    if not isinstance(observed_at, str) or not observed_at.strip():
        return False
    try:
        observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if observed.tzinfo is None or observed.utcoffset() is None:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        return False
    age = (current.astimezone(timezone.utc) - observed.astimezone(timezone.utc)).total_seconds()
    return -5 <= age <= max_age_seconds


class QuoteCache:
    """Single-flight quote cache; source timestamps remain the freshness authority."""

    def __init__(
        self,
        fetcher: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> None:
        self._fetcher = fetcher
        self._lock = asyncio.Lock()
        self._cached: dict[str, dict[str, Any]] = {}
        self._loaded_at: dict[str, float] = {}
        self._inflight: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def get(
        self,
        symbol: str,
        *,
        ttl_seconds: int,
        max_age_seconds: int = MAX_QUOTE_AGE_SECONDS,
    ) -> dict[str, Any]:
        normalized = symbol.upper()
        async with self._lock:
            cached = self._cached.get(normalized)
            loaded_at = self._loaded_at.get(normalized)
            if (
                cached is not None
                and loaded_at is not None
                and time.monotonic() - loaded_at <= ttl_seconds
                and is_fresh_quote(cached, max_age_seconds=max_age_seconds)
            ):
                return copy.deepcopy(cached)

            task = self._inflight.get(normalized)
            if task is None or task.done():
                task = asyncio.create_task(self._fetcher(normalized))
                task.add_done_callback(self._consume_fetch_result)
                self._inflight[normalized] = task

        try:
            quote = await asyncio.shield(task)
        finally:
            if task.done():
                async with self._lock:
                    if self._inflight.get(normalized) is task:
                        self._inflight.pop(normalized, None)

        if not isinstance(quote, dict):
            raise BrokerError("Finnhub returned an invalid quote payload.")
        async with self._lock:
            self._cached[normalized] = copy.deepcopy(quote)
            self._loaded_at[normalized] = time.monotonic()
        return copy.deepcopy(quote)

    @staticmethod
    def _consume_fetch_result(task: asyncio.Task[dict[str, Any]]) -> None:
        if not task.cancelled():
            task.exception()


class SupabaseBotStateStore:
    def _request_config(
        self, access_token: str
    ) -> tuple[str, dict[str, str]]:
        url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip()
        if not url or not anon_key or not access_token:
            raise BotStoreError("User-scoped bot state storage is not configured.")
        return (
            f"{url}/rest/v1/user_bot_states",
            {
                "apikey": anon_key,
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )

    async def save(
        self,
        user_id: str,
        access_token: str,
        snapshot: dict[str, Any],
    ) -> None:
        endpoint, headers = self._request_config(access_token)
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                response = await client.post(
                    endpoint,
                    params={"on_conflict": "user_id"},
                    headers={
                        **headers,
                        "Prefer": "resolution=merge-duplicates,return=minimal",
                    },
                    json={
                        "user_id": user_id,
                        "state": snapshot,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
        except httpx.RequestError as exc:
            raise BotStoreError("Could not save user-scoped bot state.") from exc
        if response.status_code not in {200, 201, 204}:
            raise BotStoreError(
                f"User-scoped bot state save failed with HTTP {response.status_code}."
            )

    async def load(
        self,
        user_id: str,
        access_token: str,
    ) -> dict[str, Any] | None:
        endpoint, headers = self._request_config(access_token)
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                response = await client.get(
                    endpoint,
                    params={
                        "user_id": f"eq.{user_id}",
                        "select": "state",
                        "limit": "1",
                    },
                    headers=headers,
                )
        except httpx.RequestError as exc:
            raise BotStoreError("Could not load user-scoped bot state.") from exc
        if response.status_code != 200:
            raise BotStoreError(
                f"User-scoped bot state load failed with HTTP {response.status_code}."
            )
        try:
            rows = response.json()
        except ValueError as exc:
            raise BotStoreError("User-scoped bot state response was invalid.") from exc
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            return None
        state = rows[0].get("state")
        return copy.deepcopy(state) if isinstance(state, dict) else None


class IBKRExecutionSession:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        client_id: int,
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self.ib: Any | None = None
        self.account: str | None = None
        self.last_fill_price: Decimal | None = None

    async def connect(self) -> None:
        if os.getenv("IBKR_MODE", "paper").strip().lower() != "paper":
            raise BotSafetyError("IBKR_MODE must be paper; bot orders are disabled.")
        if self.port not in PAPER_PORTS:
            raise BotSafetyError(
                "The bot only supports paper ports 7497 (TWS) and 4002 (Gateway)."
            )
        if not 1 <= self.client_id <= 2_147_483_647:
            raise BotSafetyError("IBKR bot client ID is outside the supported range.")

        try:
            from ib_async import IB
        except ImportError as exc:
            raise BrokerError("IBKR support is unavailable. Install backend requirements.") from exc

        ib = IB()
        self.ib = ib
        try:
            await asyncio.wait_for(
                ib.connectAsync(
                    self.host,
                    self.port,
                    clientId=self.client_id,
                    timeout=5,
                    readonly=False,
                ),
                timeout=8,
            )
            accounts = ib.managedAccounts()
            paper_accounts = [
                account for account in accounts if isinstance(account, str) and account.startswith("DU")
            ]
            if len(paper_accounts) != 1:
                raise BotSafetyError(
                    "IBKR must report exactly one DU paper account; select one account "
                    "before enabling bot orders."
                )
            self.account = paper_accounts[0]
        except BaseException:
            self._disconnect()
            raise

    def _require_ib(self) -> Any:
        if not self.is_connected() or not self.account:
            raise BrokerError("The IBKR paper connection is not active.")
        return self.ib

    def is_connected(self) -> bool:
        return self.ib is not None and bool(self.ib.isConnected())

    def _is_bot_order(self, trade: Any) -> bool:
        order = getattr(trade, "order", None)
        return bool(
            order
            and getattr(order, "clientId", None) == self.client_id
            and getattr(order, "account", None) == self.account
            and isinstance(getattr(order, "orderRef", None), str)
            and order.orderRef.startswith(BOT_ORDER_REF_PREFIX)
        )

    async def positions(self) -> list[dict[str, Any]]:
        ib = self._require_ib()
        await ib.reqPositionsAsync()
        result: list[dict[str, Any]] = []
        for position in ib.positions():
            contract = position.contract
            result.append(
                {
                    "symbol": str(contract.symbol).upper(),
                    "quantity": Decimal(str(position.position)),
                    "sec_type": str(contract.secType),
                    "account": str(position.account),
                }
            )
        return result

    async def bot_orders(self) -> list[Any]:
        ib = self._require_ib()
        await ib.reqOpenOrdersAsync()
        return [trade for trade in ib.openTrades() if self._is_bot_order(trade)]

    async def cancel_bot_orders(self) -> None:
        orders = await self.bot_orders()
        if len(orders) > MAX_ORDERS_TO_CANCEL:
            raise BotSafetyError(
                "Too many bot-owned open orders to verify safely; trading is paused."
            )
        for trade in orders:
            await self._cancel_trade(trade)

    async def _wait_for_terminal(self, trade: Any, timeout: float) -> str:
        terminal = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}

        async def wait() -> str:
            while True:
                status = str(trade.orderStatus.status)
                if status in terminal:
                    return status
                await asyncio.sleep(0.1)

        try:
            return await asyncio.wait_for(wait(), timeout=timeout)
        except TimeoutError as exc:
            raise BotSafetyError(
                "IBKR did not confirm an order's final status before timeout."
            ) from exc

    async def _cancel_trade(self, trade: Any) -> str:
        if not self._is_bot_order(trade):
            raise BotSafetyError("Refusing to cancel an order not owned by this bot.")
        current_status = str(trade.orderStatus.status)
        if current_status in {"Filled", "Cancelled", "ApiCancelled", "Inactive"}:
            return current_status
        ib = self._require_ib()
        if current_status != "PendingCancel":
            ib.cancelOrder(trade.order)
        status = await self._wait_for_terminal(
            trade,
            timeout=ORDER_CANCEL_TIMEOUT_SECONDS,
        )
        if status not in {"Cancelled", "ApiCancelled", "Filled"}:
            raise BotSafetyError("IBKR cancellation was not confirmed.")
        return status

    async def place_order(
        self,
        side: Literal["BUY", "SELL"],
        symbol: str,
        quantity: Decimal,
        limit_price: Decimal,
        order_ref: str,
    ) -> str:
        ib = self._require_ib()
        self.last_fill_price = None
        if side not in {"BUY", "SELL"}:
            raise BotSafetyError("Order side must be BUY or SELL.")
        normalized_symbol = _normalize_bot_symbol(symbol)
        if not order_ref.startswith(BOT_ORDER_REF_PREFIX) or len(order_ref) > 32:
            raise BotSafetyError("Order reference is outside this bot's safe scope.")
        if not quantity.is_finite() or quantity <= 0:
            raise BotSafetyError("Refusing an invalid share quantity.")
        if not limit_price.is_finite() or limit_price <= 0:
            raise BotSafetyError("Refusing an invalid limit price.")
        try:
            from ib_async import LimitOrder, Stock
        except ImportError as exc:
            raise BrokerError("IBKR support is unavailable. Install backend requirements.") from exc

        contract = Stock(normalized_symbol, "SMART", "USD")
        qualified = await ib.qualifyContractsAsync(contract)
        if not qualified:
            raise BrokerError(f"IBKR could not qualify the {normalized_symbol} contract.")
        order = LimitOrder(side, float(quantity), float(limit_price))
        order.account = self.account
        order.orderRef = order_ref
        order.tif = "DAY"
        order.outsideRth = False
        try:
            trade = ib.placeOrder(qualified[0], order)
        except Exception as exc:
            raise BotSafetyError(
                "IBKR did not confirm whether the bot order was accepted; trading is halted."
            ) from exc
        try:
            status = await self._wait_for_terminal(
                trade,
                timeout=ORDER_FILL_TIMEOUT_SECONDS,
            )
            if status == "Filled":
                self._record_avg_fill_price(trade)
            return status
        except BotSafetyError:
            if not self._is_bot_order(trade):
                raise
            status = await self._cancel_trade(trade)
            if status == "Filled":
                self._record_avg_fill_price(trade)
                return status
            raise BrokerError(
                "Order fill timed out; cancellation was confirmed and no retry was made."
            )

    def _record_avg_fill_price(self, trade: Any) -> None:
        raw_avg = getattr(getattr(trade, "orderStatus", None), "avgFillPrice", None)
        if raw_avg is None:
            return
        try:
            avg_fill = Decimal(str(raw_avg))
        except (InvalidOperation, ValueError, TypeError):
            return
        if avg_fill.is_finite() and avg_fill > 0:
            self.last_fill_price = avg_fill.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    async def place_buy(
        self,
        quantity: Decimal,
        limit_price: Decimal,
        order_ref: str,
        *,
        symbol: str = BOT_SYMBOL,
    ) -> str:
        return await self.place_order("BUY", symbol, quantity, limit_price, order_ref)

    def _disconnect(self) -> None:
        ib, self.ib = self.ib, None
        self.account = None
        if ib is not None:
            try:
                ib.disconnect()
            except Exception:
                pass

    async def close(self) -> None:
        try:
            if self.ib is not None:
                await self.cancel_bot_orders()
        finally:
            self._disconnect()


def _default_quote_fetcher(symbol: str) -> Awaitable[dict[str, Any]]:
    return fetch_finnhub_quote(symbol, os.getenv("FINNHUB_API_KEY", "").strip())


class PaperBotManager:
    def __init__(
        self,
        *,
        quote_fetcher: Callable[[str], Awaitable[dict[str, Any]]] = _default_quote_fetcher,
        grid_preview_fetcher: Callable[[str, int], Awaitable[dict[str, Any]]] = preview_auto_grid,
        rth_checker: Callable[[], bool] = is_us_regular_trading_hours,
        state_store: SupabaseBotStateStore | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._persist_lock = asyncio.Lock()
        self._evaluation_lock = asyncio.Lock()
        self._quote_fetcher = quote_fetcher
        self._grid_preview_fetcher = grid_preview_fetcher
        self._rth_checker = rth_checker
        self._quote_cache = QuoteCache(quote_fetcher)
        self._state_store = state_store or SupabaseBotStateStore()
        self._state: dict[str, Any] = self._initial_state()
        self._activity: deque[dict[str, str]] = deque(maxlen=MAX_ACTIVITY_ITEMS)
        self._listeners: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._owner_id: str | None = None
        self._access_token: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._session: IBKRExecutionSession | Any | None = None
        self._settings = BotConfiguration()
        self._prices: deque[float] = deque(maxlen=20)
        self._last_source_timestamp: str | None = None
        self._order_ref = ""
        self._pause_reason: str | None = None
        self._stop_loss_triggered = False
        self._unknown_stop = False
        self._grid_seeded = False
        self._rth_waiting = False
        self._last_persisted_at = 0.0

    @staticmethod
    def _initial_state() -> dict[str, Any]:
        return {
            "state": "stopped",
            "symbol": BOT_SYMBOL,
            "strategy": "trend",
            "budget": "25.00",
            "poll_interval_seconds": 30,
            "cache_ttl_seconds": 10,
            "trend_window": 5,
            "grid_mode": "auto",
            "grid_levels": 6,
            "lower_price": None,
            "upper_price": None,
            "stop_loss_price": None,
            "stop_loss_flatten": True,
            "above_spot_mode": "dip_only",
            "allow_fractional_shares": False,
            "market_hours_open": None,
            "last_price": None,
            "realized_pnl": "0.00",
            "bot_held_quantity": "0",
            "grid_rungs": [],
            "started_at": None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "last_evaluation_at": None,
            "last_quote_observed_at": None,
            "quote_provider": "Finnhub",
            "last_error": None,
            "metrics": {
                "evaluations": 0,
                "fresh_quotes": 0,
                "quote_errors": 0,
                "manual_position_blocks": 0,
                "order_attempts": 0,
                "order_errors": 0,
                "grid_buys": 0,
                "grid_sells": 0,
                "stop_loss_triggers": 0,
                "last_latency_ms": None,
            },
            "persistence_status": "pending",
            "activity": [],
        }

    def _log(self, event: str, **fields: Any) -> None:
        logger.info(
            "paper_bot_event",
            extra={"event": event, "symbol": self._settings.symbol, **fields},
        )

    async def snapshot(self) -> dict[str, Any]:
        async with self._lock:
            result = copy.deepcopy(self._state)
            result["activity"] = list(self._activity)
            return result

    def _activity_locked(self, event: str) -> None:
        self._activity.append(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "event": event[:120],
            }
        )
        self._state["activity"] = list(self._activity)
        self._state["updated_at"] = datetime.now(timezone.utc).isoformat()

    async def _publish(self, *, persist: bool = False) -> bool:
        if persist:
            async with self._persist_lock:
                return await self._publish_snapshot(persist=True)
        return await self._publish_snapshot(persist=False)

    async def _publish_snapshot(self, *, persist: bool) -> bool:
        persisted = not persist
        async with self._lock:
            self._state["updated_at"] = datetime.now(timezone.utc).isoformat()
            owner_id = self._owner_id
            token = self._access_token
            snapshot = copy.deepcopy(self._state)
            snapshot["activity"] = list(self._activity)
            listeners = list(self._listeners.get(owner_id or "", set()))

        if persist and owner_id and token:
            try:
                await self._state_store.save(owner_id, token, snapshot)
            except BotStoreError as exc:
                persisted = False
                self._log("state_persistence_failed", error_type=type(exc).__name__)
                async with self._lock:
                    self._state["persistence_status"] = "unavailable"
            else:
                persisted = True
                async with self._lock:
                    self._state["persistence_status"] = "saved"
                    self._last_persisted_at = time.monotonic()
                    if self._pause_reason == PERSISTENCE_PAUSE_REASON:
                        self._pause_reason = None
                        self._state["last_error"] = None
                        if self._state["state"] == "paused":
                            self._state["state"] = "running"
                snapshot["persistence_status"] = "saved"

        async with self._lock:
            snapshot = copy.deepcopy(self._state)
            snapshot["activity"] = list(self._activity)
            listeners = list(self._listeners.get(self._owner_id or "", set()))
        for queue in listeners:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(copy.deepcopy(snapshot))
            except asyncio.QueueFull:
                pass
        return persisted

    async def status_for(self, user: AuthenticatedUser) -> dict[str, Any]:
        async with self._lock:
            if self._owner_id == user.id:
                self._access_token = user.access_token
                return copy.deepcopy(self._state) | {"activity": list(self._activity)}
        try:
            persisted = await self._state_store.load(user.id, user.access_token)
        except BotStoreError as exc:
            self._log("state_load_failed", error_type=type(exc).__name__)
            state = self._initial_state()
            state["persistence_status"] = "unavailable"
            return state
        if persisted is None:
            return self._initial_state()
        persisted = self._sanitize_persisted_state(persisted)
        if persisted.get("state") in {
            "starting",
            "running",
            "paused",
            "degraded",
            "stopping",
            "stopping_unknown",
        }:
            persisted["state"] = "unknown"
            persisted["last_error"] = (
                "The previous process state cannot be confirmed. Starting again will "
                "first reconcile only this bot's paper orders."
            )
        return persisted

    @staticmethod
    def _build_rungs(
        lower_price: Decimal,
        upper_price: Decimal,
        grid_levels: int,
        *,
        spot_price: Decimal | None = None,
        above_spot_mode: Literal["dip_only", "seed_once"] = "dip_only",
    ) -> list[dict[str, Any]]:
        levels = build_grid_levels(lower_price, upper_price, grid_levels)
        rungs: list[dict[str, Any]] = []
        for idx, level in enumerate(levels):
            is_top = idx == len(levels) - 1
            if is_top:
                status = "sell_only"
            elif spot_price is not None and above_spot_mode == "dip_only" and level > spot_price:
                status = "above_spot"
            else:
                status = "waiting_buy"
            rungs.append(
                {
                    "index": idx,
                    "price": str(level),
                    "status": status,
                    "filled_quantity": "0",
                    "entry_price": None,
                    "target_sell_price": None if is_top else str(levels[idx + 1]),
                }
            )
        return rungs

    def _sanitize_persisted_state(self, raw: dict[str, Any]) -> dict[str, Any]:
        state = self._initial_state()
        allowed_states = {
            "stopped",
            "starting",
            "running",
            "paused",
            "degraded",
            "stopping",
            "stopping_unknown",
            "unknown",
        }
        persisted_state = raw.get("state")
        state["state"] = (
            persisted_state if persisted_state in allowed_states else "unknown"
        )
        try:
            config = BotConfiguration.model_validate(
                {
                    "symbol": raw.get("symbol", BOT_SYMBOL),
                    "strategy": raw.get("strategy", "trend"),
                    "budget": raw.get("budget", "25"),
                    "poll_interval_seconds": raw.get("poll_interval_seconds", 30),
                    "cache_ttl_seconds": raw.get("cache_ttl_seconds", 10),
                    "trend_window": raw.get("trend_window", 5),
                    "grid_mode": raw.get("grid_mode", "auto"),
                    "grid_levels": raw.get("grid_levels", 6),
                    "lower_price": raw.get("lower_price"),
                    "upper_price": raw.get("upper_price"),
                    "stop_loss_price": raw.get("stop_loss_price"),
                    "stop_loss_flatten": raw.get("stop_loss_flatten", True),
                    "above_spot_mode": raw.get("above_spot_mode", "dip_only"),
                    "allow_fractional_shares": raw.get("allow_fractional_shares", False),
                }
            )
        except (TypeError, ValueError):
            config = BotConfiguration()
        state.update(
            {
                "symbol": config.symbol,
                "strategy": config.strategy,
                "budget": str(config.budget),
                "poll_interval_seconds": config.poll_interval_seconds,
                "cache_ttl_seconds": config.cache_ttl_seconds,
                "trend_window": config.trend_window,
                "grid_mode": config.grid_mode,
                "grid_levels": config.grid_levels,
                "lower_price": str(config.lower_price) if config.lower_price is not None else None,
                "upper_price": str(config.upper_price) if config.upper_price is not None else None,
                "stop_loss_price": (
                    str(config.stop_loss_price) if config.stop_loss_price is not None else None
                ),
                "stop_loss_flatten": config.stop_loss_flatten,
                "above_spot_mode": config.above_spot_mode,
                "allow_fractional_shares": config.allow_fractional_shares,
                "quote_provider": "Finnhub",
                "persistence_status": "loaded",
            }
        )
        for field in (
            "started_at",
            "updated_at",
            "last_evaluation_at",
            "last_quote_observed_at",
        ):
            value = raw.get(field)
            if isinstance(value, str) and len(value) <= 64:
                state[field] = value
        for dec_field in ("last_price", "realized_pnl", "bot_held_quantity"):
            value = raw.get(dec_field)
            if isinstance(value, str) and len(value) <= 32:
                try:
                    parsed = Decimal(value)
                except (InvalidOperation, ValueError):
                    continue
                if parsed.is_finite():
                    state[dec_field] = value
        raw_rungs = raw.get("grid_rungs")
        if isinstance(raw_rungs, list):
            sanitized_rungs: list[dict[str, Any]] = []
            for item in raw_rungs[:20]:
                if not isinstance(item, dict):
                    continue
                rung_status = item.get("status")
                if rung_status not in {"waiting_buy", "above_spot", "holding", "sell_only"}:
                    continue
                try:
                    rung_idx = int(item.get("index", len(sanitized_rungs)))
                    rung_price = str(Decimal(str(item.get("price"))))
                    filled_qty = str(Decimal(str(item.get("filled_quantity", "0"))))
                except (InvalidOperation, ValueError, TypeError):
                    continue
                entry_price = item.get("entry_price")
                target_sell = item.get("target_sell_price")
                sanitized_rungs.append(
                    {
                        "index": rung_idx,
                        "price": rung_price,
                        "status": rung_status,
                        "filled_quantity": filled_qty,
                        "entry_price": str(entry_price)[:24] if entry_price is not None else None,
                        "target_sell_price": (
                            str(target_sell)[:24] if target_sell is not None else None
                        ),
                    }
                )
            state["grid_rungs"] = sanitized_rungs
        last_error = raw.get("last_error")
        if isinstance(last_error, str):
            state["last_error"] = last_error[:500]

        raw_metrics = raw.get("metrics")
        if isinstance(raw_metrics, dict):
            for name in (
                "evaluations",
                "fresh_quotes",
                "quote_errors",
                "manual_position_blocks",
                "order_attempts",
                "order_errors",
                "grid_buys",
                "grid_sells",
                "stop_loss_triggers",
            ):
                value = raw_metrics.get(name)
                if isinstance(value, int) and not isinstance(value, bool):
                    state["metrics"][name] = max(0, min(value, 2_147_483_647))
            latency = raw_metrics.get("last_latency_ms")
            if (
                isinstance(latency, (int, float))
                and not isinstance(latency, bool)
                and math.isfinite(latency)
            ):
                state["metrics"]["last_latency_ms"] = max(
                    0,
                    min(latency, 3_600_000),
                )

        activity = raw.get("activity")
        if isinstance(activity, list):
            state["activity"] = [
                {
                    "at": item["at"][:64],
                    "event": item["event"][:120],
                }
                for item in activity[-MAX_ACTIVITY_ITEMS:]
                if isinstance(item, dict)
                and isinstance(item.get("at"), str)
                and isinstance(item.get("event"), str)
            ]
        return state

    async def stream(self, user: AuthenticatedUser):
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        async with self._lock:
            self._listeners.setdefault(user.id, set()).add(queue)
        try:
            yield await self.status_for(user)
            while True:
                try:
                    snapshot = await asyncio.wait_for(queue.get(), timeout=15)
                    yield snapshot
                except TimeoutError:
                    yield {"event": "heartbeat", "at": datetime.now(timezone.utc).isoformat()}
        finally:
            async with self._lock:
                listeners = self._listeners.get(user.id)
                if listeners is not None:
                    listeners.discard(queue)
                    if not listeners:
                        self._listeners.pop(user.id, None)

    async def start(
        self,
        user: AuthenticatedUser,
        settings: BotConfiguration,
    ) -> dict[str, Any]:
        self._make_session()
        async with self._lock:
            if self._task is not None and not self._task.done():
                if self._owner_id != user.id:
                    raise BotOwnershipError("The bot is already owned by another user.")
                return copy.deepcopy(self._state) | {"activity": list(self._activity)}

        resolved_lower: Decimal | None = settings.lower_price
        resolved_upper: Decimal | None = settings.upper_price
        resolved_stop: Decimal | None = settings.stop_loss_price
        resolved_spot: Decimal | None = None
        grid_rungs: list[dict[str, Any]] = []
        resolved_grid_levels = settings.grid_levels
        if settings.strategy == "grid":
            if (
                settings.grid_mode == "auto"
                or resolved_lower is None
                or resolved_upper is None
            ):
                preview = await self._grid_preview_fetcher(
                    settings.symbol,
                    settings.grid_levels,
                )
                resolved_lower = Decimal(str(preview["lower_price"]))
                resolved_upper = Decimal(str(preview["upper_price"]))
                raw_spot = preview.get("current_price")
                if raw_spot is not None:
                    resolved_spot = Decimal(str(raw_spot))
                if resolved_stop is None or resolved_stop >= resolved_lower:
                    resolved_stop = Decimal(str(preview["stop_loss_price"]))
            elif resolved_stop is None:
                step = (
                    (resolved_upper - resolved_lower) / Decimal(settings.grid_levels - 1)
                ).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                resolved_stop = max(
                    Decimal("0.01"),
                    (resolved_lower - max(step, Decimal("0.50"))).quantize(
                        Decimal("0.01"), rounding=ROUND_DOWN
                    ),
                )
            grid_rungs = self._build_rungs(
                resolved_lower,
                resolved_upper,
                settings.grid_levels,
                spot_price=resolved_spot,
                above_spot_mode=settings.above_spot_mode,
            )
            resolved_grid_levels = len(grid_rungs)
            if not settings.allow_fractional_shares and resolved_spot is not None:
                buy_rung_count = max(1, len(grid_rungs) - 1)
                per_level_budget = (settings.budget / Decimal(buy_rung_count)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                )
                if per_level_budget < resolved_spot:
                    raise BotSafetyError(
                        f"Per-rung budget (${per_level_budget}) cannot buy 1 whole share of "
                        f"{settings.symbol} (~${resolved_spot}). Increase budget, reduce grid "
                        "levels, or enable fractional shares."
                    )

        effective_settings = settings.model_copy(
            update={
                "grid_levels": resolved_grid_levels,
                "lower_price": resolved_lower,
                "upper_price": resolved_upper,
                "stop_loss_price": resolved_stop,
            }
        )

        async with self._lock:
            if self._task is not None and not self._task.done():
                if self._owner_id != user.id:
                    raise BotOwnershipError("The bot is already owned by another user.")
                return copy.deepcopy(self._state) | {"activity": list(self._activity)}

            order_ref = f"{BOT_ORDER_REF_PREFIX}{uuid4().hex[:20]}"
            next_state = self._initial_state()
            next_state.update(
                {
                    "state": "starting",
                    "symbol": effective_settings.symbol,
                    "strategy": effective_settings.strategy,
                    "budget": str(effective_settings.budget),
                    "poll_interval_seconds": effective_settings.poll_interval_seconds,
                    "cache_ttl_seconds": effective_settings.cache_ttl_seconds,
                    "trend_window": effective_settings.trend_window,
                    "grid_mode": effective_settings.grid_mode,
                    "grid_levels": effective_settings.grid_levels,
                    "lower_price": str(resolved_lower) if resolved_lower is not None else None,
                    "upper_price": str(resolved_upper) if resolved_upper is not None else None,
                    "stop_loss_price": str(resolved_stop) if resolved_stop is not None else None,
                    "stop_loss_flatten": effective_settings.stop_loss_flatten,
                    "above_spot_mode": effective_settings.above_spot_mode,
                    "allow_fractional_shares": effective_settings.allow_fractional_shares,
                    "grid_rungs": grid_rungs,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "persistence_status": "saved",
                }
            )
            started_activity = {
                "at": datetime.now(timezone.utc).isoformat(),
                "event": (
                    f"Paper {effective_settings.strategy} bot start requested for "
                    f"{effective_settings.symbol}."
                ),
            }
            next_state["activity"] = [started_activity]
            try:
                await self._state_store.save(
                    user.id,
                    user.access_token,
                    copy.deepcopy(next_state),
                )
            except BotStoreError as exc:
                self._log("start_rejected_persistence_unavailable")
                raise BotStoreError(
                    "Paper bot start requires working user-scoped Supabase state storage."
                ) from exc

            self._owner_id = user.id
            self._access_token = user.access_token
            self._settings = effective_settings
            self._quote_cache = QuoteCache(self._quote_fetcher)
            self._prices.clear()
            self._last_source_timestamp = None
            self._pause_reason = None
            self._stop_loss_triggered = False
            self._order_ref = order_ref
            self._stop_event = asyncio.Event()
            self._state = next_state
            self._activity = deque([started_activity], maxlen=MAX_ACTIVITY_ITEMS)
            self._unknown_stop = False
            self._grid_seeded = False
            self._rth_waiting = False
            self._last_persisted_at = time.monotonic()
            self._task = asyncio.create_task(self._run())
            snapshot = copy.deepcopy(self._state) | {"activity": list(self._activity)}
        self._log("start_requested", budget=str(effective_settings.budget))
        await self._publish()
        return snapshot

    async def stop(self, user: AuthenticatedUser) -> dict[str, Any]:
        async with self._lock:
            task = self._task
            if task is None or task.done():
                if self._owner_id not in {None, user.id}:
                    raise BotOwnershipError("The bot is owned by another user.")
                if self._state["state"] == "stopped":
                    return copy.deepcopy(self._state) | {"activity": list(self._activity)}
                if self._unknown_stop:
                    return copy.deepcopy(self._state) | {"activity": list(self._activity)}
                return copy.deepcopy(self._state) | {"activity": list(self._activity)}
            if self._owner_id != user.id:
                raise BotOwnershipError("The bot is owned by another user.")
            if self._state["state"] not in {"stopping", "stopping_unknown"}:
                self._state["state"] = "stopping"
                self._activity_locked("Paper bot stop requested.")
                if self._stop_event is not None:
                    self._stop_event.set()
                task.cancel()
                should_publish = True
            else:
                should_publish = False
        if should_publish:
            await self._publish(persist=True)

        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=STOP_TIMEOUT_SECONDS)
        except TimeoutError:
            changed = False
            async with self._lock:
                if not self._unknown_stop:
                    changed = True
                    self._unknown_stop = True
                    self._state["state"] = "stopping_unknown"
                    self._state["last_error"] = (
                        "IBKR order cancellation or shutdown could not be confirmed before "
                        "the stop deadline. No further orders will be submitted."
                    )
                    self._activity_locked("Stop timed out; broker state is unknown.")
            self._log("stop_timed_out")
            if changed:
                await self._publish(persist=True)
        except asyncio.CancelledError:
            changed = False
            async with self._lock:
                if not self._unknown_stop:
                    changed = True
                    self._unknown_stop = True
                    self._state["state"] = "stopping_unknown"
                    self._state["last_error"] = (
                        "The bot task ended before cleanup could be confirmed. "
                        "Broker state is unknown; no new orders will be submitted."
                    )
                    self._activity_locked("Bot task ended before cleanup confirmation.")
            if changed:
                await self._publish(persist=True)
        return await self.snapshot()

    async def shutdown(self) -> None:
        async with self._lock:
            task = self._task
            if task is None or task.done():
                return
            if self._state["state"] not in {"stopping", "stopping_unknown"}:
                if self._stop_event is not None:
                    self._stop_event.set()
                task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=STOP_TIMEOUT_SECONDS)
        except (TimeoutError, asyncio.CancelledError):
            async with self._lock:
                self._unknown_stop = True
                self._state["state"] = "stopping_unknown"
                self._state["last_error"] = (
                    "Application shutdown could not confirm bot order cancellation."
                )
            await self._publish(persist=True)

    def _make_session(self) -> IBKRExecutionSession:
        mode = os.getenv("IBKR_MODE", "paper").strip().lower()
        if mode != "paper":
            raise BotSafetyError("IBKR_MODE must be paper; bot orders are disabled.")
        try:
            port = int(os.getenv("IBKR_PORT", "7497"))
            client_id = int(os.getenv("IBKR_BOT_CLIENT_ID", "29"))
            portfolio_client_id = int(os.getenv("IBKR_CLIENT_ID", "19"))
        except ValueError as exc:
            raise BotSafetyError("IBKR paper port and bot client ID must be integers.") from exc
        if port not in PAPER_PORTS:
            raise BotSafetyError("The bot only supports paper ports 7497 and 4002.")
        if not 1 <= client_id <= 2_147_483_647:
            raise BotSafetyError("IBKR_BOT_CLIENT_ID is outside the supported range.")
        if client_id == portfolio_client_id:
            raise BotSafetyError(
                "IBKR_BOT_CLIENT_ID must be distinct from the portfolio read-only client."
            )
        return IBKRExecutionSession(
            host=os.getenv("IBKR_HOST", "127.0.0.1"),
            port=port,
            client_id=client_id,
        )

    async def _run(self) -> None:
        session: IBKRExecutionSession | Any | None = None
        reconciled = False
        safe_to_stop = True
        try:
            while self._stop_event is not None and not self._stop_event.is_set():
                try:
                    if session is None or not session.is_connected():
                        if session is not None:
                            try:
                                await session.close()
                            except Exception:
                                safe_to_stop = False
                            session = None
                            self._session = None
                            reconciled = False
                        session = self._make_session()
                        self._session = session
                        await session.connect()
                        try:
                            await session.cancel_bot_orders()
                        except Exception as exc:
                            safe_to_stop = False
                            await self._set_failure(
                                "Could not reconcile bot-owned IBKR orders; trading is blocked.",
                                unknown=True,
                            )
                            self._log(
                                "orphan_order_reconciliation_failed",
                                error_type=type(exc).__name__,
                            )
                            break
                        reconciled = True
                        safe_to_stop = True
                        async with self._lock:
                            self._unknown_stop = False
                            self._state["state"] = "running"
                            self._state["last_error"] = None
                            self._activity_locked(
                                "Paper connection verified; owned orphan orders reconciled."
                            )
                        await self._publish(persist=True)
                    await self.evaluate_once()
                except asyncio.CancelledError:
                    raise
                except BotSafetyError as exc:
                    safe_to_stop = False
                    await self._set_failure(str(exc), unknown=True)
                    break
                except BrokerError as exc:
                    if not reconciled:
                        safe_to_stop = False
                        await self._set_failure(str(exc), unknown=True)
                        session = None
                        self._session = None
                    else:
                        await self._set_failure(
                            str(exc),
                            quote_error="Finnhub" in str(exc) or "FINNHUB" in str(exc),
                        )
                        if session is not None and not session.is_connected():
                            safe_to_stop = False
                            session = None
                            self._session = None
                            reconciled = False
                except (OSError, TimeoutError) as exc:
                    if not reconciled:
                        safe_to_stop = False
                        await self._set_failure(
                            "Paper connection or order reconciliation failed; trading is blocked.",
                            unknown=True,
                        )
                        break
                    await self._set_failure(
                        f"Paper broker operation failed ({type(exc).__name__}); trading paused."
                    )
                    if session is not None and not session.is_connected():
                        safe_to_stop = False
                        session = None
                        self._session = None
                        reconciled = False
                except Exception as exc:
                    if not reconciled:
                        safe_to_stop = False
                        await self._set_failure(
                            "Bot startup or order reconciliation failed unexpectedly; "
                            "broker state is unknown.",
                            unknown=True,
                        )
                        self._log("startup_failed", error_type=type(exc).__name__)
                        break
                    await self._set_failure(
                        f"Paper evaluation failed ({type(exc).__name__}); trading paused."
                    )
                    self._log("evaluation_unexpected_error", error_type=type(exc).__name__)

                if self._stop_event is not None and not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=self._settings.poll_interval_seconds,
                        )
                    except TimeoutError:
                        pass
        except asyncio.CancelledError:
            pass
        finally:
            if session is not None:
                try:
                    await asyncio.wait_for(session.close(), timeout=STOP_TIMEOUT_SECONDS - 2)
                except Exception:
                    safe_to_stop = False
                    self._log("cleanup_unconfirmed")
            async with self._lock:
                if safe_to_stop:
                    self._unknown_stop = False
                    self._state["state"] = "stopped"
                    self._state["last_error"] = None
                    self._activity_locked("Paper bot stopped; owned-order cleanup confirmed.")
                else:
                    self._unknown_stop = True
                    self._state["state"] = "unknown"
                    self._state["last_error"] = (
                        "IBKR could not confirm cancellation of every bot-owned order. "
                        "Broker state is unknown; no new orders will be submitted."
                    )
                    self._activity_locked("Cleanup incomplete; broker state is unknown.")
                self._session = None
            self._log("stopped" if safe_to_stop else "stop_unknown")
            await self._publish(persist=True)
            async with self._lock:
                self._access_token = None

    def _recompute_bot_held_locked(self) -> Decimal:
        total = Decimal("0")
        for rung in self._state.get("grid_rungs", []):
            if rung.get("status") == "holding":
                try:
                    total += Decimal(str(rung.get("filled_quantity", "0")))
                except (InvalidOperation, ValueError):
                    continue
        self._state["bot_held_quantity"] = str(total)
        return total

    def _add_realized_pnl_locked(self, delta: Decimal) -> None:
        try:
            current = Decimal(str(self._state.get("realized_pnl", "0.00")))
        except (InvalidOperation, ValueError):
            current = Decimal("0.00")
        updated = (current + delta).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self._state["realized_pnl"] = str(updated)

    def _apply_flatten_fill_locked(self, fill_price: Decimal, sold_qty: Decimal) -> None:
        remaining = sold_qty
        pnl_delta = Decimal("0")
        for rung in self._state.get("grid_rungs", []):
            if rung.get("status") != "holding" or remaining <= 0:
                continue
            rung_qty = Decimal(str(rung.get("filled_quantity", "0")))
            entry_raw = rung.get("entry_price")
            if rung_qty <= 0:
                continue
            consumed = min(rung_qty, remaining)
            if entry_raw is not None:
                entry = Decimal(str(entry_raw))
                pnl_delta += (fill_price - entry) * consumed
            leftover = rung_qty - consumed
            remaining -= consumed
            if leftover <= 0:
                rung["status"] = "waiting_buy"
                rung["filled_quantity"] = "0"
                rung["entry_price"] = None
            else:
                rung["filled_quantity"] = str(leftover)
        self._add_realized_pnl_locked(pnl_delta)
        self._recompute_bot_held_locked()

    async def _submit_grid_order(
        self,
        session: Any,
        side: Literal["BUY", "SELL"],
        symbol: str,
        quantity: Decimal,
        limit_price: Decimal,
    ) -> tuple[str, Decimal]:
        try:
            status = await session.place_order(
                side,
                symbol,
                quantity,
                limit_price,
                self._order_ref,
            )
        except BotSafetyError:
            raise
        except Exception as exc:
            raise BotSafetyError(
                "IBKR did not confirm the bot order outcome; trading is halted."
            ) from exc
        raw_fill = getattr(session, "last_fill_price", None)
        if isinstance(raw_fill, Decimal) and raw_fill.is_finite() and raw_fill > 0:
            return status, raw_fill
        return status, limit_price

    async def _evaluate_grid_once(
        self,
        session: Any,
        symbol: str,
        price: Decimal,
        ibkr_qty: Decimal,
    ) -> None:
        async with self._lock:
            if (
                not self._state.get("grid_rungs")
                and self._settings.lower_price is not None
                and self._settings.upper_price is not None
            ):
                self._state["grid_rungs"] = self._build_rungs(
                    self._settings.lower_price,
                    self._settings.upper_price,
                    self._settings.grid_levels,
                    spot_price=price,
                    above_spot_mode=self._settings.above_spot_mode,
                )
                self._state["lower_price"] = str(self._settings.lower_price)
                self._state["upper_price"] = str(self._settings.upper_price)
                if self._settings.stop_loss_price is not None:
                    self._state["stop_loss_price"] = str(self._settings.stop_loss_price)

            if self._settings.above_spot_mode == "dip_only":
                for target in self._state.get("grid_rungs", []):
                    if (
                        target.get("status") == "above_spot"
                        and price > Decimal(str(target["price"]))
                    ):
                        target["status"] = "waiting_buy"

            bot_held = Decimal(str(self._state.get("bot_held_quantity", "0")))
            stop_loss_raw = self._state.get("stop_loss_price")
            stop_loss = Decimal(str(stop_loss_raw)) if stop_loss_raw is not None else None
            rungs = copy.deepcopy(self._state.get("grid_rungs", []))

        if (stop_loss is not None and price <= stop_loss) or self._stop_loss_triggered:
            self._stop_loss_triggered = True
            await session.cancel_bot_orders()
            flattened_msg = ""
            if self._settings.stop_loss_flatten and bot_held > 0 and ibkr_qty > 0:
                flatten_qty = min(bot_held, ibkr_qty)
                flatten_limit = max(
                    Decimal("0.01"),
                    (price * Decimal("0.995")).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
                )
                async with self._lock:
                    self._increment_metric_locked("order_attempts")
                    self._activity_locked(
                        f"Stop-loss flattening {flatten_qty} {symbol} @ ${flatten_limit}."
                    )
                if not await self._publish(persist=True):
                    async with self._lock:
                        self._pause_reason = PERSISTENCE_PAUSE_REASON
                        self._state["state"] = "paused"
                        self._state["last_error"] = PERSISTENCE_PAUSE_REASON
                    await self._publish()
                    return
                result, fill_price = await self._submit_grid_order(
                    session, "SELL", symbol, flatten_qty, flatten_limit
                )
                if result == "Filled":
                    async with self._lock:
                        self._apply_flatten_fill_locked(fill_price, flatten_qty)
                    flattened_msg = f" Flattened {flatten_qty} {symbol} ({result} @ ${fill_price})."
                else:
                    retry_msg = (
                        f"Hard stop-loss sell for {symbol} ended with {result}; "
                        "will retry on next cycle while position remains open."
                    )
                    async with self._lock:
                        self._increment_metric_locked("order_errors")
                        self._state["state"] = "degraded"
                        self._state["last_error"] = retry_msg
                        self._activity_locked(retry_msg)
                    self._log(
                        "grid_stop_loss_retry_needed",
                        price=str(price),
                        status=result,
                    )
                    await self._publish(persist=True)
                    return

            async with self._lock:
                self._increment_metric_locked("stop_loss_triggers")
                self._pause_reason = (
                    f"Hard stop-loss triggered for {symbol} at ${price.quantize(Decimal('0.01'))} "
                    f"(<= ${stop_loss}).{flattened_msg}"
                )
                self._state["state"] = "paused"
                self._state["last_error"] = self._pause_reason
                self._activity_locked(self._pause_reason)
            self._log("grid_stop_loss_triggered", price=str(price), stop_loss=str(stop_loss))
            await self._publish(persist=True)
            return

        orders = await session.bot_orders()
        if orders:
            async with self._lock:
                self._state["state"] = "running"
            await self._publish()
            return

        # Seed above-spot rungs in a single combined buy order when configured
        if self._settings.above_spot_mode == "seed_once" and not self._grid_seeded:
            above_rungs = (
                [
                    rung
                    for rung in rungs
                    if rung.get("status") == "waiting_buy"
                    and Decimal(str(rung["price"])) > price
                ]
                if bot_held == 0
                else []
            )
            if above_rungs:
                k = len(above_rungs)
                buy_rung_count = max(1, len(rungs) - 1)
                per_level_budget = (self._settings.budget / Decimal(buy_rung_count)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                )
                combined_budget = min(self._settings.budget, per_level_budget * Decimal(k))
                limit_price = price.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                total_qty = _compute_share_quantity(
                    combined_budget,
                    limit_price,
                    allow_fractional=self._settings.allow_fractional_shares,
                )
                if total_qty > 0 and total_qty * limit_price <= self._settings.budget:
                    async with self._lock:
                        self._increment_metric_locked("order_attempts")
                        self._activity_locked(
                            f"Seeding {k} above-spot rungs ({total_qty} {symbol}) @ ${limit_price}."
                        )
                    if not await self._publish(persist=True):
                        async with self._lock:
                            self._pause_reason = PERSISTENCE_PAUSE_REASON
                            self._state["state"] = "paused"
                            self._state["last_error"] = PERSISTENCE_PAUSE_REASON
                        await self._publish()
                        return
                    result, fill_price = await self._submit_grid_order(
                        session, "BUY", symbol, total_qty, limit_price
                    )
                    self._grid_seeded = True
                    async with self._lock:
                        if result == "Filled":
                            self._increment_metric_locked("grid_buys")
                            above_indices = [r["index"] for r in above_rungs]
                            allocations: dict[int, Decimal] = {}
                            if self._settings.allow_fractional_shares:
                                base_qty = (total_qty / Decimal(k)).quantize(
                                    Decimal("0.000001"), rounding=ROUND_DOWN
                                )
                                assigned = Decimal("0")
                                for pos, rung_idx in enumerate(above_indices):
                                    slice_qty = total_qty - assigned if pos == k - 1 else base_qty
                                    assigned += slice_qty
                                    if slice_qty > 0:
                                        allocations[rung_idx] = slice_qty
                            else:
                                whole_total = int(total_qty)
                                base_whole, remainder = divmod(whole_total, k)
                                for pos, rung_idx in enumerate(above_indices):
                                    share_slice = base_whole + (1 if pos < remainder else 0)
                                    if share_slice > 0:
                                        allocations[rung_idx] = Decimal(share_slice)
                            for target in self._state["grid_rungs"]:
                                slice_qty = allocations.get(target.get("index"))
                                if slice_qty:
                                    target["status"] = "holding"
                                    target["filled_quantity"] = str(slice_qty)
                                    target["entry_price"] = str(fill_price)
                            self._recompute_bot_held_locked()
                            self._state["state"] = "running"
                            self._state["last_error"] = None
                            self._activity_locked(
                                f"Seeded {k} above-spot rungs ({total_qty} {symbol}) in 1 order @ ${fill_price}."
                            )
                        else:
                            self._state["state"] = "running"
                            self._activity_locked(
                                f"Above-spot seed order ended with {result}."
                            )
                    self._log("grid_seed_terminal", status=result, rungs=k)
                    await self._publish(persist=True)
                    return
            self._grid_seeded = True

        # 1. Check sell targets first (lowest index holding rung whose target is hit)
        sell_candidate = next(
            (
                rung
                for rung in rungs
                if rung.get("status") == "holding"
                and rung.get("target_sell_price") is not None
                and price >= Decimal(str(rung["target_sell_price"]))
            ),
            None,
        )
        if sell_candidate is not None and ibkr_qty > 0:
            rung_qty = Decimal(str(sell_candidate.get("filled_quantity", "0")))
            sell_qty = min(rung_qty, ibkr_qty)
            limit_price = price.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if sell_qty > 0 and limit_price > 0:
                async with self._lock:
                    self._increment_metric_locked("order_attempts")
                    self._activity_locked(
                        f"Grid sell rung #{sell_candidate['index']} {sell_qty} {symbol} @ ${limit_price}."
                    )
                if not await self._publish(persist=True):
                    async with self._lock:
                        self._pause_reason = PERSISTENCE_PAUSE_REASON
                        self._state["state"] = "paused"
                        self._state["last_error"] = PERSISTENCE_PAUSE_REASON
                    await self._publish()
                    return
                result, fill_price = await self._submit_grid_order(
                    session, "SELL", symbol, sell_qty, limit_price
                )
                async with self._lock:
                    if result == "Filled":
                        self._increment_metric_locked("grid_sells")
                        for target in self._state["grid_rungs"]:
                            if target.get("index") == sell_candidate["index"]:
                                entry = Decimal(str(target.get("entry_price") or fill_price))
                                self._add_realized_pnl_locked((fill_price - entry) * sell_qty)
                                target["status"] = "waiting_buy"
                                target["filled_quantity"] = "0"
                                target["entry_price"] = None
                                break
                        self._recompute_bot_held_locked()
                        self._state["state"] = "running"
                        self._state["last_error"] = None
                        self._activity_locked(
                            f"Grid sell #{sell_candidate['index']} filled {sell_qty} {symbol} @ ${fill_price}."
                        )
                    else:
                        self._state["state"] = "running"
                        self._activity_locked(
                            f"Grid sell #{sell_candidate['index']} ended with {result}."
                        )
                self._log("grid_sell_terminal", status=result, rung=sell_candidate["index"])
                await self._publish(persist=True)
                return

        # 2. Check buy levels (closest waiting_buy rung at or above current price)
        buy_candidates = [
            rung
            for rung in rungs
            if rung.get("status") == "waiting_buy"
            and price <= Decimal(str(rung["price"]))
        ]
        if buy_candidates:
            buy_candidate = buy_candidates[0]
            deployed = sum(
                (
                    Decimal(str(r.get("filled_quantity", "0")))
                    * Decimal(str(r.get("entry_price") or "0"))
                    for r in rungs
                    if r.get("status") == "holding" and r.get("entry_price") is not None
                ),
                Decimal("0"),
            )
            remaining_budget = max(Decimal("0.00"), self._settings.budget - deployed)
            buy_rung_count = max(1, len(rungs) - 1)
            per_level_budget = min(
                remaining_budget,
                (self._settings.budget / Decimal(buy_rung_count)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            )
            limit_price = price.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            buy_qty = _compute_share_quantity(
                per_level_budget,
                limit_price,
                allow_fractional=self._settings.allow_fractional_shares,
            )
            if (
                buy_qty > 0
                and limit_price > 0
                and buy_qty * limit_price <= remaining_budget
                and buy_qty * limit_price <= self._settings.budget
            ):
                async with self._lock:
                    self._increment_metric_locked("order_attempts")
                    self._activity_locked(
                        f"Grid buy rung #{buy_candidate['index']} {buy_qty} {symbol} @ ${limit_price}."
                    )
                if not await self._publish(persist=True):
                    async with self._lock:
                        self._pause_reason = PERSISTENCE_PAUSE_REASON
                        self._state["state"] = "paused"
                        self._state["last_error"] = PERSISTENCE_PAUSE_REASON
                    await self._publish()
                    return
                result, fill_price = await self._submit_grid_order(
                    session, "BUY", symbol, buy_qty, limit_price
                )
                async with self._lock:
                    if result == "Filled":
                        self._increment_metric_locked("grid_buys")
                        for target in self._state["grid_rungs"]:
                            if target.get("index") == buy_candidate["index"]:
                                target["status"] = "holding"
                                target["filled_quantity"] = str(buy_qty)
                                target["entry_price"] = str(fill_price)
                                break
                        self._recompute_bot_held_locked()
                        self._state["state"] = "running"
                        self._state["last_error"] = None
                        self._activity_locked(
                            f"Grid buy #{buy_candidate['index']} filled {buy_qty} {symbol} @ ${fill_price}."
                        )
                    else:
                        self._state["state"] = "running"
                        self._activity_locked(
                            f"Grid buy #{buy_candidate['index']} ended with {result}."
                        )
                self._log("grid_buy_terminal", status=result, rung=buy_candidate["index"])
                await self._publish(persist=True)
                return

        async with self._lock:
            self._state["state"] = "running"
            self._state["last_error"] = None
        await self._publish()

    async def evaluate_once(self) -> None:
        async with self._evaluation_lock:
            started = time.monotonic()
            symbol = self._settings.symbol
            try:
                async with self._lock:
                    persistence_available = (
                        self._state["persistence_status"] == "saved"
                    )
                    if not persistence_available:
                        self._pause_reason = PERSISTENCE_PAUSE_REASON
                        self._state["state"] = "paused"
                        self._state["last_error"] = PERSISTENCE_PAUSE_REASON
                if not persistence_available:
                    await self._publish(persist=True)
                    return

                market_open = self._rth_checker()
                async with self._lock:
                    self._state["market_hours_open"] = market_open
                if not market_open:
                    async with self._lock:
                        if self._pause_reason:
                            self._state["state"] = "paused"
                            self._state["last_error"] = self._pause_reason
                        else:
                            self._state["state"] = "running"
                            self._state["last_error"] = None
                            if not self._rth_waiting:
                                self._rth_waiting = True
                                self._activity_locked(
                                    "US regular trading hours closed (09:30–16:00 ET); waiting to trade."
                                )
                    await self._publish()
                    return
                self._rth_waiting = False

                quote = await self._quote_cache.get(
                    symbol,
                    ttl_seconds=self._settings.cache_ttl_seconds,
                )
                if not is_fresh_quote(quote):
                    raise BrokerError(
                        "Finnhub quote is stale or has no valid source timestamp; trading paused."
                    )
                try:
                    price = Decimal(str(quote.get("current_price")))
                except (InvalidOperation, ValueError, TypeError) as exc:
                    raise BrokerError(f"Finnhub returned an invalid {symbol} price.") from exc
                if not price.is_finite() or price <= 0:
                    raise BrokerError(f"Finnhub returned an invalid {symbol} price.")
                observed_at = quote["observed_at"]
                async with self._lock:
                    self._increment_metric_locked("fresh_quotes")
                    self._state["last_quote_observed_at"] = observed_at
                    self._state["last_price"] = str(
                        price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    )
                    if observed_at != self._last_source_timestamp:
                        self._prices.append(float(price))
                        self._last_source_timestamp = observed_at
                    bot_held_qty = Decimal(str(self._state.get("bot_held_quantity", "0")))

                session = self._session
                if session is None:
                    raise BrokerError("IBKR paper connection is not ready.")
                positions = await session.positions()
                ibkr_qty = sum(
                    (
                        Decimal(str(position.get("quantity", 0)))
                        for position in positions
                        if position.get("symbol") == symbol
                        and position.get("sec_type") == "STK"
                        and position.get("account") == session.account
                    ),
                    Decimal("0"),
                )
                manual_position = (
                    (ibkr_qty != 0)
                    if self._settings.strategy == "trend"
                    else (bot_held_qty == 0 and ibkr_qty != 0)
                )
                if manual_position:
                    async with self._lock:
                        previous = self._state["state"]
                        self._state["state"] = "paused"
                        self._state["last_error"] = (
                            f"An {symbol} position already exists. The bot will not take over, "
                            "add to, or liquidate it."
                        )
                        self._increment_metric_locked("manual_position_blocks")
                        if previous != "paused":
                            self._activity_locked(
                                f"Trading paused because an existing {symbol} position was detected."
                            )
                    self._log("manual_position_detected")
                    await self._publish(persist=True)
                    return

                if self._pause_reason:
                    async with self._lock:
                        self._state["state"] = "paused"
                        self._state["last_error"] = self._pause_reason
                    await self._publish()
                    return

                if self._settings.strategy == "grid":
                    await self._evaluate_grid_once(session, symbol, price, ibkr_qty)
                    return

                orders = await session.bot_orders()
                if orders:
                    async with self._lock:
                        self._state["state"] = "running"
                    await self._publish()
                    return

                signal = trend_signal(
                    list(self._prices),
                    window=self._settings.trend_window,
                )
                if signal != "buy":
                    async with self._lock:
                        self._state["state"] = "running"
                        self._state["last_error"] = None
                    await self._publish()
                    return

                try:
                    limit_price = price.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                except InvalidOperation as exc:
                    raise BrokerError(f"Finnhub returned an invalid {symbol} price.") from exc
                if limit_price <= 0:
                    raise BrokerError("The quote is below the supported order price increment.")
                quantity = _compute_share_quantity(
                    self._settings.budget,
                    limit_price,
                    allow_fractional=self._settings.allow_fractional_shares,
                )
                if (
                    not limit_price.is_finite()
                    or limit_price <= 0
                    or not quantity.is_finite()
                    or quantity <= 0
                    or quantity * limit_price > self._settings.budget
                ):
                    if not self._settings.allow_fractional_shares:
                        raise BrokerError(
                            f"Configured budget (${self._settings.budget}) cannot buy 1 whole share of {symbol} at ${limit_price}."
                        )
                    raise BrokerError(f"The configured budget cannot buy a valid {symbol} fraction.")
                async with self._lock:
                    self._increment_metric_locked("order_attempts")
                    self._activity_locked(
                        f"Submitting one budget-capped {symbol} paper limit order."
                    )
                if not await self._publish(persist=True):
                    async with self._lock:
                        self._pause_reason = PERSISTENCE_PAUSE_REASON
                        self._state["state"] = "paused"
                        self._state["last_error"] = PERSISTENCE_PAUSE_REASON
                    await self._publish()
                    return
                try:
                    if symbol == BOT_SYMBOL and hasattr(session, "place_buy"):
                        result = await session.place_buy(
                            quantity,
                            limit_price,
                            self._order_ref,
                        )
                    else:
                        result = await session.place_order(
                            "BUY",
                            symbol,
                            quantity,
                            limit_price,
                            self._order_ref,
                        )
                except BotSafetyError:
                    raise
                except Exception as exc:
                    raise BotSafetyError(
                        "IBKR did not confirm the bot order outcome; trading is halted."
                    ) from exc
                async with self._lock:
                    self._pause_reason = (
                        f"Order ended with {result}; no automatic retry will be made."
                    )
                    self._state["state"] = "paused"
                    self._state["last_error"] = self._pause_reason
                    self._activity_locked(f"Paper buy order reached terminal state: {result}.")
                self._log("order_terminal", status=result)
                await self._publish(persist=True)
            except BotSafetyError:
                raise
            except BrokerError as exc:
                async with self._lock:
                    if "Finnhub" in str(exc) or "FINNHUB" in str(exc):
                        self._increment_metric_locked("quote_errors")
                    else:
                        self._increment_metric_locked("order_errors")
                    self._state["state"] = (
                        "paused" if "confirmed and no retry" in str(exc) else "degraded"
                    )
                    self._state["last_error"] = str(exc)
                    if self._state["state"] == "paused":
                        self._pause_reason = str(exc)
                        self._activity_locked("Trading paused after a timed-out order.")
                self._log("evaluation_degraded", error_type=type(exc).__name__)
                await self._publish(persist=True)
            except (OSError, TimeoutError) as exc:
                await self._set_failure(
                    f"Evaluation failed ({type(exc).__name__}); trading paused."
                )
            finally:
                async with self._lock:
                    metrics = self._state["metrics"]
                    self._increment_metric_locked("evaluations")
                    metrics["last_latency_ms"] = round(
                        min((time.monotonic() - started) * 1000, 3_600_000),
                        2,
                    )
                    self._state["last_evaluation_at"] = datetime.now(
                        timezone.utc
                    ).isoformat()
                await self._publish(
                    persist=(
                        time.monotonic() - self._last_persisted_at >= 60
                    )
                )

    def _increment_metric_locked(self, metric: str) -> None:
        metrics = self._state["metrics"]
        metrics[metric] = min(metrics[metric] + 1, 2_147_483_647)

    async def _set_failure(
        self,
        message: str,
        *,
        quote_error: bool = False,
        unknown: bool = False,
    ) -> None:
        async with self._lock:
            changed = self._state["last_error"] != message or self._state["state"] != (
                "stopping_unknown" if unknown else "degraded"
            )
            self._state["state"] = "stopping_unknown" if unknown else "degraded"
            self._state["last_error"] = message
            if quote_error:
                self._increment_metric_locked("quote_errors")
            if changed:
                self._activity_locked(message)
        self._log(
            "evaluation_failed",
            error_type="provider_or_broker_error",
            unknown=unknown,
        )
        await self._publish(persist=True)


bot_manager = PaperBotManager()
