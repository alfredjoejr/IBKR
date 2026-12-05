from __future__ import annotations

import asyncio
import copy
import logging
import math
import os
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Awaitable, Callable
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import AuthenticatedUser
from .providers import BrokerError, fetch_finnhub_quote

logger = logging.getLogger(__name__)

BOT_SYMBOL = "MSFT"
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


class BotConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    budget: Decimal = Field(default=Decimal("25"), ge=Decimal("5"), le=Decimal("100"))
    poll_interval_seconds: int = Field(default=30, ge=10, le=120)
    cache_ttl_seconds: int = Field(default=10, ge=2, le=30)
    trend_window: int = Field(default=5, ge=5, le=20)

    @field_validator("budget")
    @classmethod
    def budget_has_cent_precision(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value != value.quantize(Decimal("0.01")):
            raise ValueError("Budget must be a finite dollar amount with cent precision.")
        return value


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
        if current_status in {"Filled", "Cancelled", "ApiCancelled"}:
            return current_status
        ib = self._require_ib()
        ib.cancelOrder(trade.order)
        status = await self._wait_for_terminal(
            trade,
            timeout=ORDER_CANCEL_TIMEOUT_SECONDS,
        )
        if status not in {"Cancelled", "ApiCancelled", "Filled"}:
            raise BotSafetyError("IBKR cancellation was not confirmed.")
        return status

    async def place_buy(
        self,
        quantity: Decimal,
        limit_price: Decimal,
        order_ref: str,
    ) -> str:
        ib = self._require_ib()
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

        contract = Stock(BOT_SYMBOL, "SMART", "USD")
        qualified = await ib.qualifyContractsAsync(contract)
        if not qualified:
            raise BrokerError("IBKR could not qualify the fixed MSFT contract.")
        order = LimitOrder("BUY", float(quantity), float(limit_price))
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
            return await self._wait_for_terminal(
                trade,
                timeout=ORDER_FILL_TIMEOUT_SECONDS,
            )
        except BotSafetyError:
            if not self._is_bot_order(trade):
                raise
            status = await self._cancel_trade(trade)
            if status == "Filled":
                return status
            raise BrokerError(
                "Order fill timed out; cancellation was confirmed and no retry was made."
            )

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
        state_store: SupabaseBotStateStore | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._persist_lock = asyncio.Lock()
        self._evaluation_lock = asyncio.Lock()
        self._quote_fetcher = quote_fetcher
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
        self._unknown_stop = False
        self._last_persisted_at = 0.0

    @staticmethod
    def _initial_state() -> dict[str, Any]:
        return {
            "state": "stopped",
            "symbol": BOT_SYMBOL,
            "budget": "25.00",
            "poll_interval_seconds": 30,
            "cache_ttl_seconds": 10,
            "trend_window": 5,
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
                "last_latency_ms": None,
            },
            "persistence_status": "pending",
            "activity": [],
        }

    def _log(self, event: str, **fields: Any) -> None:
        logger.info(
            "paper_bot_event",
            extra={"event": event, "symbol": BOT_SYMBOL, **fields},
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
                    "budget": raw.get("budget", "25"),
                    "poll_interval_seconds": raw.get("poll_interval_seconds", 30),
                    "cache_ttl_seconds": raw.get("cache_ttl_seconds", 10),
                    "trend_window": raw.get("trend_window", 5),
                }
            )
        except (TypeError, ValueError):
            config = BotConfiguration()
        state.update(
            {
                "symbol": BOT_SYMBOL,
                "budget": str(config.budget),
                "poll_interval_seconds": config.poll_interval_seconds,
                "cache_ttl_seconds": config.cache_ttl_seconds,
                "trend_window": config.trend_window,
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

            order_ref = f"{BOT_ORDER_REF_PREFIX}{uuid4().hex[:20]}"
            next_state = self._initial_state()
            next_state.update(
                {
                    "state": "starting",
                    "budget": str(settings.budget),
                    "poll_interval_seconds": settings.poll_interval_seconds,
                    "cache_ttl_seconds": settings.cache_ttl_seconds,
                    "trend_window": settings.trend_window,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "persistence_status": "saved",
                }
            )
            started_activity = {
                "at": datetime.now(timezone.utc).isoformat(),
                "event": "Paper bot start requested.",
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
            self._settings = settings
            self._quote_cache = QuoteCache(self._quote_fetcher)
            self._prices.clear()
            self._last_source_timestamp = None
            self._pause_reason = None
            self._order_ref = order_ref
            self._stop_event = asyncio.Event()
            self._state = next_state
            self._activity = deque([started_activity], maxlen=MAX_ACTIVITY_ITEMS)
            self._unknown_stop = False
            self._last_persisted_at = time.monotonic()
            self._task = asyncio.create_task(self._run())
            snapshot = copy.deepcopy(self._state) | {"activity": list(self._activity)}
        self._log("start_requested", budget=str(settings.budget))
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

    async def evaluate_once(self) -> None:
        async with self._evaluation_lock:
            started = time.monotonic()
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

                quote = await self._quote_cache.get(
                    BOT_SYMBOL,
                    ttl_seconds=self._settings.cache_ttl_seconds,
                )
                if not is_fresh_quote(quote):
                    raise BrokerError(
                        "Finnhub quote is stale or has no valid source timestamp; trading paused."
                    )
                try:
                    price = Decimal(str(quote.get("current_price")))
                except (InvalidOperation, ValueError, TypeError) as exc:
                    raise BrokerError("Finnhub returned an invalid MSFT price.") from exc
                if not price.is_finite() or price <= 0:
                    raise BrokerError("Finnhub returned an invalid MSFT price.")
                observed_at = quote["observed_at"]
                async with self._lock:
                    self._increment_metric_locked("fresh_quotes")
                    self._state["last_quote_observed_at"] = observed_at
                    if observed_at != self._last_source_timestamp:
                        self._prices.append(float(price))
                        self._last_source_timestamp = observed_at

                session = self._session
                if session is None:
                    raise BrokerError("IBKR paper connection is not ready.")
                positions = await session.positions()
                manual_position = any(
                    position.get("symbol") == BOT_SYMBOL
                    and position.get("sec_type") == "STK"
                    and position.get("account") == session.account
                    and Decimal(str(position.get("quantity", 0))) != 0
                    for position in positions
                )
                if manual_position:
                    async with self._lock:
                        previous = self._state["state"]
                        self._state["state"] = "paused"
                        self._state["last_error"] = (
                            "An MSFT position already exists. The bot will not take over, "
                            "add to, or liquidate it."
                        )
                        self._increment_metric_locked("manual_position_blocks")
                        if previous != "paused":
                            self._activity_locked(
                                "Trading paused because an existing MSFT position was detected."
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
                    raise BrokerError("Finnhub returned an invalid MSFT price.") from exc
                if limit_price <= 0:
                    raise BrokerError("The quote is below the supported order price increment.")
                quantity = (self._settings.budget / limit_price).quantize(
                    Decimal("0.000001"),
                    rounding=ROUND_DOWN,
                )
                if (
                    not limit_price.is_finite()
                    or limit_price <= 0
                    or not quantity.is_finite()
                    or quantity <= 0
                    or quantity * limit_price > self._settings.budget
                ):
                    raise BrokerError("The configured budget cannot buy a valid MSFT fraction.")
                async with self._lock:
                    self._increment_metric_locked("order_attempts")
                    self._activity_locked(
                        "Submitting one budget-capped MSFT paper limit order."
                    )
                if not await self._publish(persist=True):
                    async with self._lock:
                        self._pause_reason = PERSISTENCE_PAUSE_REASON
                        self._state["state"] = "paused"
                        self._state["last_error"] = PERSISTENCE_PAUSE_REASON
                    await self._publish()
                    return
                try:
                    result = await session.place_buy(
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
