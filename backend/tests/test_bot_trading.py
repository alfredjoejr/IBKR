import asyncio
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from backend.app.bot_trading import (
    BotConfiguration,
    BotSafetyError,
    BotStoreError,
    IBKRExecutionSession,
    PaperBotManager,
    QuoteCache,
    build_grid_levels,
    compute_atr_grid,
    is_fresh_quote,
    is_us_regular_trading_hours,
    trend_signal,
)
from backend.app.providers import BrokerError


def _ready_manager(
    quote_fetcher: AsyncMock,
    *,
    rth_open: bool = True,
) -> PaperBotManager:
    store = SimpleNamespace(
        save=AsyncMock(),
        load=AsyncMock(return_value=None),
    )
    manager = PaperBotManager(
        quote_fetcher=quote_fetcher,
        rth_checker=lambda: rth_open,
        state_store=store,
    )
    manager._state["persistence_status"] = "saved"
    manager._last_persisted_at = time.monotonic()
    manager._access_token = "test-token"
    return manager


class TrendAndFreshnessTests(unittest.TestCase):
    def test_trend_signal_requires_history_and_detects_uptrend(self) -> None:
        self.assertEqual(trend_signal([10, 10.1, 10.2, 10.3, 10.5], window=5), "buy")
        self.assertEqual(trend_signal([10, 10.2, 10.1, 10.1, 10.0], window=5), "hold")
        self.assertEqual(trend_signal([10, 11, 12], window=5), "hold")

    def test_quote_freshness_requires_a_recent_source_timestamp(self) -> None:
        now = datetime.now(timezone.utc)
        fresh = {"observed_at": (now - timedelta(seconds=20)).isoformat()}
        stale = {"observed_at": (now - timedelta(minutes=3)).isoformat()}
        missing = {"observed_at": None}
        future = {"observed_at": (now + timedelta(minutes=1)).isoformat()}

        self.assertTrue(is_fresh_quote(fresh, now=now, max_age_seconds=90))
        self.assertFalse(is_fresh_quote(stale, now=now, max_age_seconds=90))
        self.assertFalse(is_fresh_quote(missing, now=now, max_age_seconds=90))
        self.assertFalse(is_fresh_quote(future, now=now, max_age_seconds=90))


class QuoteCacheTests(unittest.TestCase):
    def test_concurrent_misses_share_one_provider_request(self) -> None:
        async def run() -> None:
            gate = asyncio.Event()
            calls = 0
            now = datetime.now(timezone.utc)

            async def fetch(symbol: str) -> dict[str, object]:
                nonlocal calls
                calls += 1
                await gate.wait()
                return {
                    "symbol": symbol,
                    "current_price": 100.0,
                    "observed_at": now.isoformat(),
                    "retrieved_at": now.isoformat(),
                }

            cache = QuoteCache(fetch)
            first = asyncio.create_task(cache.get("MSFT", ttl_seconds=10))
            second = asyncio.create_task(cache.get("MSFT", ttl_seconds=10))
            await asyncio.sleep(0)
            gate.set()
            quotes = await asyncio.gather(first, second)
            self.assertEqual(calls, 1)
            self.assertEqual(quotes[0], quotes[1])

        asyncio.run(run())


class PaperBotEvaluationTests(unittest.TestCase):
    def test_manual_position_pauses_without_submitting_or_liquidating(self) -> None:
        async def run() -> None:
            quote_time = datetime.now(timezone.utc)
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(
                    return_value=[
                        {
                            "symbol": "MSFT",
                            "quantity": Decimal("0.25"),
                            "sec_type": "STK",
                            "account": "DU123456",
                        }
                    ]
                ),
                bot_orders=AsyncMock(return_value=[]),
                place_buy=AsyncMock(),
            )
            quote_fetcher = AsyncMock(
                return_value={
                    "symbol": "MSFT",
                    "current_price": 100.0,
                    "previous_close": 90.0,
                    "observed_at": quote_time.isoformat(),
                    "retrieved_at": quote_time.isoformat(),
                }
            )
            manager = _ready_manager(quote_fetcher)
            manager._session = session
            manager._owner_id = "user-1"
            manager._settings = BotConfiguration(
                budget=Decimal("25"),
                allow_fractional_shares=True,
            )
            manager._prices.extend([90.0, 92.0, 94.0, 96.0])

            await manager.evaluate_once()
            status = await manager.snapshot()

            self.assertEqual(status["state"], "paused")
            self.assertIn("position", status["last_error"].lower())
            session.place_buy.assert_not_awaited()

        asyncio.run(run())

    def test_stale_provider_quote_degrades_without_trading(self) -> None:
        async def run() -> None:
            old_time = datetime.now(timezone.utc) - timedelta(minutes=5)
            session = SimpleNamespace(
                positions=AsyncMock(return_value=[]),
                bot_orders=AsyncMock(return_value=[]),
                place_buy=AsyncMock(),
            )
            manager = _ready_manager(
                AsyncMock(
                    return_value={
                        "symbol": "MSFT",
                        "current_price": 100.0,
                        "observed_at": old_time.isoformat(),
                        "retrieved_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
            )
            manager._session = session
            manager._owner_id = "user-1"
            manager._settings = BotConfiguration()
            manager._prices.extend([90.0, 92.0, 94.0, 96.0])

            await manager.evaluate_once()
            status = await manager.snapshot()

            self.assertEqual(status["state"], "degraded")
            self.assertIn("stale", status["last_error"].lower())
            session.positions.assert_not_awaited()
            session.place_buy.assert_not_awaited()

        asyncio.run(run())

    def test_finnhub_outage_is_reported_without_quote_fallback(self) -> None:
        async def run() -> None:
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(return_value=[]),
                bot_orders=AsyncMock(return_value=[]),
                place_buy=AsyncMock(),
            )
            quote_fetcher = AsyncMock(side_effect=BrokerError("Finnhub unavailable."))
            manager = _ready_manager(quote_fetcher)
            manager._session = session
            manager._owner_id = "user-1"
            manager._settings = BotConfiguration()

            await manager.evaluate_once()
            status = await manager.snapshot()

            self.assertEqual(status["state"], "degraded")
            self.assertIn("Finnhub", status["last_error"])
            self.assertEqual(status["metrics"]["quote_errors"], 1)
            quote_fetcher.assert_awaited_once_with("MSFT")
            session.positions.assert_not_awaited()
            session.place_buy.assert_not_awaited()

        asyncio.run(run())

    def test_successful_quote_clears_degraded_state_after_recovery(self) -> None:
        async def run() -> None:
            quote_time = datetime.now(timezone.utc)
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(return_value=[]),
                bot_orders=AsyncMock(return_value=[]),
                place_buy=AsyncMock(),
            )
            quote_fetcher = AsyncMock(
                side_effect=[
                    BrokerError("Finnhub unavailable."),
                    {
                        "symbol": "MSFT",
                        "current_price": 100.0,
                        "observed_at": quote_time.isoformat(),
                        "retrieved_at": quote_time.isoformat(),
                    },
                ]
            )
            manager = _ready_manager(quote_fetcher)
            manager._session = session
            manager._owner_id = "user-1"
            manager._settings = BotConfiguration()

            await manager.evaluate_once()
            self.assertEqual((await manager.snapshot())["state"], "degraded")
            await manager.evaluate_once()
            status = await manager.snapshot()

            self.assertEqual(status["state"], "running")
            self.assertIsNone(status["last_error"])
            session.place_buy.assert_not_awaited()

        asyncio.run(run())

    def test_order_quantity_and_limit_price_stay_within_budget_once(self) -> None:
        async def run() -> None:
            quote_time = datetime.now(timezone.utc)
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(return_value=[]),
                bot_orders=AsyncMock(return_value=[]),
                place_buy=AsyncMock(return_value="Filled"),
            )
            manager = _ready_manager(
                AsyncMock(
                    return_value={
                        "symbol": "MSFT",
                        "current_price": 54.129,
                        "observed_at": quote_time.isoformat(),
                        "retrieved_at": quote_time.isoformat(),
                    }
                )
            )
            manager._session = session
            manager._owner_id = "user-1"
            manager._settings = BotConfiguration(
                budget=Decimal("25"),
                allow_fractional_shares=True,
            )
            manager._order_ref = "GF-BOT-0123456789abcdef0123"
            manager._prices.extend([50.0, 51.0, 52.0, 53.0])

            await manager.evaluate_once()
            await manager.evaluate_once()

            session.place_buy.assert_awaited_once()
            quantity, limit_price, order_ref = session.place_buy.await_args.args
            self.assertLessEqual(quantity * limit_price, Decimal("25"))
            self.assertEqual(limit_price, Decimal("54.12"))
            self.assertLessEqual(len(order_ref), 32)
            self.assertEqual((await manager.snapshot())["state"], "paused")

        asyncio.run(run())


class BotConfigurationTests(unittest.TestCase):
    def test_risk_settings_are_bounded(self) -> None:
        with self.assertRaises(ValueError):
            BotConfiguration(budget=Decimal("1001"))
        with self.assertRaises(ValueError):
            BotConfiguration(poll_interval_seconds=1)
        with self.assertRaises(ValueError):
            BotConfiguration(trend_window=2)


class PaperBotLifecycleTests(unittest.TestCase):
    def test_concurrent_start_requests_register_only_one_task(self) -> None:
        async def run() -> None:
            class HoldingManager(PaperBotManager):
                async def _run(self) -> None:
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        async with self._lock:
                            self._state["state"] = "stopped"

            manager = HoldingManager(
                state_store=SimpleNamespace(
                    save=AsyncMock(),
                    load=AsyncMock(return_value=None),
                )
            )
            user = SimpleNamespace(id="user-1", access_token="test-token")
            first, second = await asyncio.gather(
                manager.start(user, BotConfiguration()),
                manager.start(user, BotConfiguration()),
            )
            self.assertEqual(first["started_at"], second["started_at"])
            self.assertIsNotNone(manager._task)
            self.assertFalse(manager._task.done())
            stopped = await manager.stop(user)
            self.assertEqual(stopped["state"], "stopped")
            stopped_again = await manager.stop(user)
            self.assertEqual(stopped_again["state"], "stopped")

        asyncio.run(run())

    def test_repeated_concurrent_stop_requests_cancel_task_once(self) -> None:
        async def run() -> None:
            release = asyncio.Event()

            class HoldingManager(PaperBotManager):
                cancellations = 0

                async def _run(self) -> None:
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        self.cancellations += 1
                        await release.wait()
                    async with self._lock:
                        self._state["state"] = "stopped"

            manager = HoldingManager(
                state_store=SimpleNamespace(
                    save=AsyncMock(),
                    load=AsyncMock(return_value=None),
                )
            )
            user = SimpleNamespace(id="user-1", access_token="test-token")
            await manager.start(user, BotConfiguration())

            first = asyncio.create_task(manager.stop(user))
            await asyncio.sleep(0)
            second = asyncio.create_task(manager.stop(user))
            await asyncio.sleep(0)
            self.assertEqual(manager.cancellations, 1)
            release.set()
            first_status, second_status = await asyncio.gather(first, second)
            self.assertEqual(first_status["state"], "stopped")
            self.assertEqual(second_status["state"], "stopped")

        asyncio.run(run())

    def test_persisted_status_is_sanitized_and_stale_activity_bounded(self) -> None:
        async def run() -> None:
            store = SimpleNamespace(
                load=AsyncMock(
                    return_value={
                        "state": "running",
                        "symbol": "AAPL",
                        "budget": "2000",
                        "metrics": {"evaluations": 9_999_999_999},
                        "activity": [
                            {"at": "2026-01-01T00:00:00+00:00", "event": str(index)}
                            for index in range(150)
                        ],
                    }
                )
            )
            manager = PaperBotManager(state_store=store)
            user = SimpleNamespace(id="user-1", access_token="test-token")

            status = await manager.status_for(user)

            self.assertEqual(status["state"], "unknown")
            self.assertEqual(status["symbol"], "MSFT")
            self.assertEqual(status["budget"], "25")
            self.assertEqual(status["metrics"]["evaluations"], 2_147_483_647)
            self.assertEqual(len(status["activity"]), 100)

        asyncio.run(run())

    def test_start_requires_persisting_initial_user_state_before_task(self) -> None:
        async def run() -> None:
            store = SimpleNamespace(
                save=AsyncMock(side_effect=BotStoreError("storage unavailable")),
                load=AsyncMock(return_value=None),
            )
            manager = PaperBotManager(state_store=store)
            user = SimpleNamespace(id="user-1", access_token="test-token")

            with self.assertRaises(BotStoreError):
                await manager.start(user, BotConfiguration())

            self.assertIsNone(manager._task)
            self.assertIsNone(manager._owner_id)
            store.save.assert_awaited_once()

        asyncio.run(run())

    def test_stop_timeout_reports_unknown_instead_of_stopped(self) -> None:
        async def run() -> None:
            release = asyncio.Event()
            manager = PaperBotManager()
            user = SimpleNamespace(id="user-1", access_token="test-token")
            manager._owner_id = user.id
            manager._access_token = user.access_token
            manager._stop_event = asyncio.Event()

            async def cannot_finish_cleanup() -> None:
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    await release.wait()

            manager._task = asyncio.create_task(cannot_finish_cleanup())
            await asyncio.sleep(0)
            with patch("backend.app.bot_trading.STOP_TIMEOUT_SECONDS", 0.01):
                status = await manager.stop(user)
            self.assertEqual(status["state"], "stopping_unknown")
            release.set()
            await manager._task

        asyncio.run(run())


class IBKRExecutionSafetyTests(unittest.TestCase):
    def test_connect_failure_always_disconnects(self) -> None:
        class FakeIB:
            disconnected = False

            async def connectAsync(self, *_args: object, **_kwargs: object) -> None:
                raise ConnectionError("mock connection failure")

            def disconnect(self) -> None:
                self.disconnected = True

        fake = FakeIB()
        with (
            patch.dict(os.environ, {"IBKR_MODE": "paper"}),
            patch("ib_async.IB", return_value=fake),
        ):
            session = IBKRExecutionSession(
                host="127.0.0.1",
                port=7497,
                client_id=29,
            )
            with self.assertRaises(ConnectionError):
                asyncio.run(session.connect())

        self.assertTrue(fake.disconnected)
        self.assertIsNone(session.ib)

    def test_non_paper_port_and_non_du_account_are_rejected(self) -> None:
        class FakeIB:
            disconnected = False

            async def connectAsync(self, *_args: object, **_kwargs: object) -> None:
                return None

            def managedAccounts(self) -> list[str]:
                return ["U123456"]

            def disconnect(self) -> None:
                self.disconnected = True

        fake = FakeIB()
        with patch.dict(os.environ, {"IBKR_MODE": "paper"}):
            live_port = IBKRExecutionSession(
                host="127.0.0.1",
                port=7496,
                client_id=29,
            )
            with self.assertRaises(BotSafetyError):
                asyncio.run(live_port.connect())
            with patch("ib_async.IB", return_value=fake):
                non_du = IBKRExecutionSession(
                    host="127.0.0.1",
                    port=7497,
                    client_id=29,
                )
                with self.assertRaises(BotSafetyError):
                    asyncio.run(non_du.connect())

        self.assertTrue(fake.disconnected)
        self.assertIsNone(non_du.ib)

    def test_order_uses_budget_capped_limit_order_only(self) -> None:
        async def run() -> None:
            order = SimpleNamespace(
                clientId=29,
                account=None,
                orderRef="",
                tif="",
                outsideRth=True,
            )
            captured: dict[str, object] = {}
            trade = SimpleNamespace(
                orderStatus=SimpleNamespace(status="Filled", avgFillPrice=120.42)
            )

            class FakeIB:
                async def qualifyContractsAsync(self, contract: object) -> list[object]:
                    captured["contract"] = contract
                    return [contract]

                def placeOrder(self, contract: object, placed_order: object) -> object:
                    captured["order"] = placed_order
                    return trade

                def isConnected(self) -> bool:
                    return True

            session = IBKRExecutionSession(
                host="127.0.0.1",
                port=7497,
                client_id=29,
            )
            session.ib = FakeIB()
            session.account = "DU123456"
            with (
                patch("ib_async.Stock", return_value=object()),
                patch("ib_async.LimitOrder", return_value=order) as limit_order,
            ):
                result = await session.place_buy(
                    Decimal("0.46"),
                    Decimal("54.12"),
                    "GF-BOT-0123456789abcdef0123",
                )

            limit_order.assert_called_once_with("BUY", 0.46, 54.12)
            self.assertEqual(result, "Filled")
            self.assertEqual(order.account, "DU123456")
            self.assertEqual(order.tif, "DAY")
            self.assertFalse(order.outsideRth)

        asyncio.run(run())

    def test_orphan_cleanup_cancels_only_this_client_bots_tagged_orders(self) -> None:
        async def run() -> None:
            bot_order = SimpleNamespace(
                clientId=29,
                account="DU123456",
                orderRef="GF-BOT-a1b2c3",
            )
            manual_order = SimpleNamespace(
                clientId=29,
                account="DU123456",
                orderRef="",
            )
            bot_trade = SimpleNamespace(
                order=bot_order,
                orderStatus=SimpleNamespace(status="Submitted"),
            )
            manual_trade = SimpleNamespace(
                order=manual_order,
                orderStatus=SimpleNamespace(status="Submitted"),
            )

            class FakeIB:
                def __init__(self) -> None:
                    self.cancelled = []

                async def reqOpenOrdersAsync(self) -> None:
                    return None

                def openTrades(self) -> list[SimpleNamespace]:
                    return [bot_trade, manual_trade]

                def cancelOrder(self, order: object) -> None:
                    self.cancelled.append(order)
                    bot_trade.orderStatus.status = "Cancelled"

                def isConnected(self) -> bool:
                    return True

            fake = FakeIB()
            session = IBKRExecutionSession(
                host="127.0.0.1",
                port=7497,
                client_id=29,
            )
            session.ib = fake
            session.account = "DU123456"

            await session.cancel_bot_orders()

            self.assertEqual(fake.cancelled, [bot_order])
            self.assertEqual(manual_trade.orderStatus.status, "Submitted")

        asyncio.run(run())


class GridTradingBotTests(unittest.TestCase):
    def test_build_grid_levels_and_compute_atr_grid(self) -> None:
        levels = build_grid_levels(Decimal("90.00"), Decimal("110.00"), 5)
        self.assertEqual(
            levels,
            [
                Decimal("90.00"),
                Decimal("95.00"),
                Decimal("100.00"),
                Decimal("105.00"),
                Decimal("110.00"),
            ],
        )

        highs = [Decimal("102"), Decimal("104"), Decimal("103"), Decimal("105")]
        lows = [Decimal("98"), Decimal("99"), Decimal("98"), Decimal("99")]
        closes = [Decimal("100"), Decimal("101"), Decimal("100"), Decimal("102")]
        grid = compute_atr_grid(highs, lows, closes, Decimal("102"), grid_levels=6)
        self.assertLess(grid["lower_price"], Decimal("102"))
        self.assertGreater(grid["upper_price"], Decimal("102"))
        self.assertLess(grid["stop_loss_price"], grid["lower_price"])
        self.assertEqual(grid["grid_levels"], 6)
        self.assertEqual(len(grid["levels"]), 6)

    def test_grid_configuration_validation(self) -> None:
        with self.assertRaises(ValueError):
            BotConfiguration(strategy="grid", grid_mode="manual", budget=Decimal("50"))
        with self.assertRaises(ValueError):
            BotConfiguration(
                strategy="grid",
                grid_mode="manual",
                lower_price=Decimal("120.00"),
                upper_price=Decimal("100.00"),
            )
        with self.assertRaises(ValueError):
            BotConfiguration(
                strategy="grid",
                grid_mode="manual",
                lower_price=Decimal("90.00"),
                upper_price=Decimal("110.00"),
                stop_loss_price=Decimal("95.00"),
            )
        with self.assertRaises(ValueError):
            BotConfiguration(symbol="../BAD", strategy="grid")
        with self.assertRaises(ValueError):
            BotConfiguration(budget=Decimal("6000"), strategy="grid")

    def test_grid_buys_on_dip_sells_on_bounce_and_tracks_pnl(self) -> None:
        async def run() -> None:
            now = datetime.now(timezone.utc)
            prices = iter([95.00, 101.00])
            held_qty = Decimal("0")

            async def fetch_quote(symbol: str) -> dict[str, object]:
                current = next(prices)
                return {
                    "symbol": symbol,
                    "current_price": current,
                    "observed_at": (now + timedelta(seconds=1)).isoformat(),
                    "retrieved_at": now.isoformat(),
                }

            async def positions() -> list[dict[str, object]]:
                if held_qty <= 0:
                    return []
                return [
                    {
                        "symbol": "AAPL",
                        "quantity": held_qty,
                        "sec_type": "STK",
                        "account": "DU123456",
                    }
                ]

            async def place_order(
                side: str,
                symbol: str,
                qty: Decimal,
                limit_price: Decimal,
                _order_ref: str,
            ) -> str:
                nonlocal held_qty
                self.assertEqual(symbol, "AAPL")
                if side == "BUY":
                    held_qty += qty
                else:
                    held_qty -= qty
                return "Filled"

            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(side_effect=positions),
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=AsyncMock(side_effect=place_order),
            )
            manager = _ready_manager(AsyncMock(side_effect=fetch_quote))
            manager._session = session
            manager._owner_id = "user-1"
            manager._order_ref = "GF-BOT-gridtest000001"
            manager._settings = BotConfiguration(
                symbol="AAPL",
                strategy="grid",
                budget=Decimal("100.00"),
                cache_ttl_seconds=2,
                grid_mode="manual",
                grid_levels=5,
                lower_price=Decimal("90.00"),
                upper_price=Decimal("110.00"),
                stop_loss_price=Decimal("85.00"),
                allow_fractional_shares=True,
            )
            manager._state["symbol"] = "AAPL"
            manager._state["strategy"] = "grid"
            manager._state["grid_mode"] = "manual"
            manager._state["grid_levels"] = 5
            manager._state["lower_price"] = "90.00"
            manager._state["upper_price"] = "110.00"
            manager._state["stop_loss_price"] = "85.00"

            await manager.evaluate_once()
            after_buy = await manager.snapshot()
            self.assertEqual(after_buy["metrics"]["grid_buys"], 1)
            self.assertEqual(after_buy["state"], "running")
            self.assertGreater(Decimal(after_buy["bot_held_quantity"]), Decimal("0"))

            manager._quote_cache._loaded_at.clear()
            await manager.evaluate_once()
            after_sell = await manager.snapshot()
            self.assertEqual(after_sell["metrics"]["grid_sells"], 1)
            self.assertEqual(Decimal(after_sell["bot_held_quantity"]), Decimal("0"))
            self.assertGreater(Decimal(after_sell["realized_pnl"]), Decimal("0"))
            self.assertEqual(after_sell["state"], "running")

        asyncio.run(run())

    def test_hard_stop_loss_cancels_orders_flattens_and_pauses(self) -> None:
        async def run() -> None:
            now = datetime.now(timezone.utc)
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(
                    return_value=[
                        {
                            "symbol": "NVDA",
                            "quantity": Decimal("0.500000"),
                            "sec_type": "STK",
                            "account": "DU123456",
                        }
                    ]
                ),
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=AsyncMock(return_value="Filled"),
            )
            manager = _ready_manager(
                AsyncMock(
                    return_value={
                        "symbol": "NVDA",
                        "current_price": 80.00,
                        "observed_at": now.isoformat(),
                        "retrieved_at": now.isoformat(),
                    }
                )
            )
            manager._session = session
            manager._owner_id = "user-1"
            manager._order_ref = "GF-BOT-stoptest000001"
            manager._settings = BotConfiguration(
                symbol="NVDA",
                strategy="grid",
                budget=Decimal("100.00"),
                grid_mode="manual",
                grid_levels=4,
                lower_price=Decimal("90.00"),
                upper_price=Decimal("120.00"),
                stop_loss_price=Decimal("85.00"),
                stop_loss_flatten=True,
                allow_fractional_shares=True,
            )
            manager._state["symbol"] = "NVDA"
            manager._state["strategy"] = "grid"
            manager._state["stop_loss_price"] = "85.00"
            manager._state["bot_held_quantity"] = "0.500000"
            manager._state["grid_rungs"] = [
                {
                    "index": 0,
                    "price": "90.00",
                    "status": "holding",
                    "filled_quantity": "0.500000",
                    "entry_price": "90.00",
                    "target_sell_price": "100.00",
                },
                {
                    "index": 1,
                    "price": "100.00",
                    "status": "sell_only",
                    "filled_quantity": "0",
                    "entry_price": None,
                    "target_sell_price": None,
                },
            ]

            await manager.evaluate_once()
            snapshot = await manager.snapshot()
            session.cancel_bot_orders.assert_awaited_once()
            session.place_order.assert_awaited_once()
            side, sym, qty, _limit, _ref = session.place_order.await_args.args
            self.assertEqual((side, sym, qty), ("SELL", "NVDA", Decimal("0.500000")))
            self.assertEqual(snapshot["state"], "paused")
            self.assertEqual(snapshot["metrics"]["stop_loss_triggers"], 1)
            self.assertEqual(Decimal(snapshot["bot_held_quantity"]), Decimal("0"))

        asyncio.run(run())

    def test_manual_position_in_custom_symbol_pauses_without_trading(self) -> None:
        async def run() -> None:
            now = datetime.now(timezone.utc)
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(
                    return_value=[
                        {
                            "symbol": "AAPL",
                            "quantity": Decimal("5"),
                            "sec_type": "STK",
                            "account": "DU123456",
                        }
                    ]
                ),
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=AsyncMock(),
            )
            manager = _ready_manager(
                AsyncMock(
                    return_value={
                        "symbol": "AAPL",
                        "current_price": 190.0,
                        "observed_at": now.isoformat(),
                        "retrieved_at": now.isoformat(),
                    }
                )
            )
            manager._session = session
            manager._owner_id = "user-1"
            manager._order_ref = "GF-BOT-manualtest001"
            manager._settings = BotConfiguration(
                symbol="AAPL",
                strategy="grid",
                budget=Decimal("100.00"),
                grid_mode="manual",
                grid_levels=4,
                lower_price=Decimal("180.00"),
                upper_price=Decimal("210.00"),
            )
            manager._state["symbol"] = "AAPL"
            manager._state["strategy"] = "grid"

            await manager.evaluate_once()
            snapshot = await manager.snapshot()
            self.assertEqual(snapshot["state"], "paused")
            self.assertEqual(snapshot["metrics"]["manual_position_blocks"], 1)
            session.place_order.assert_not_awaited()

        asyncio.run(run())

    def test_session_place_order_supports_sell_and_custom_symbol(self) -> None:
        async def run() -> None:
            order = SimpleNamespace(
                clientId=29,
                account=None,
                orderRef="",
                tif="",
                outsideRth=True,
            )
            trade = SimpleNamespace(
                orderStatus=SimpleNamespace(status="Filled", avgFillPrice=120.42)
            )

            class FakeIB:
                async def qualifyContractsAsync(self, contract: object) -> list[object]:
                    return [contract]

                def placeOrder(self, _contract: object, _placed_order: object) -> object:
                    return trade

                def isConnected(self) -> bool:
                    return True

            session = IBKRExecutionSession(
                host="127.0.0.1",
                port=4002,
                client_id=29,
            )
            session.ib = FakeIB()
            session.account = "DU123456"
            with (
                patch("ib_async.Stock") as stock_cls,
                patch("ib_async.LimitOrder", return_value=order) as limit_order,
            ):
                result = await session.place_order(
                    "SELL",
                    "NVDA",
                    Decimal("0.25"),
                    Decimal("120.50"),
                    "GF-BOT-0123456789abcdef0123",
                )

            stock_cls.assert_called_once_with("NVDA", "SMART", "USD")
            limit_order.assert_called_once_with("SELL", 0.25, 120.5)
            self.assertEqual(result, "Filled")
            self.assertEqual(session.last_fill_price, Decimal("120.42"))
            self.assertEqual(order.tif, "DAY")
            self.assertFalse(order.outsideRth)

        asyncio.run(run())

    def test_grid_budget_allows_up_to_5000_while_trend_caps_at_100(self) -> None:
        cfg = BotConfiguration(strategy="grid", budget=Decimal("2000.00"))
        self.assertEqual(cfg.budget, Decimal("2000.00"))
        trend_cfg = BotConfiguration(strategy="trend", budget=Decimal("1000.00"))
        self.assertEqual(trend_cfg.budget, Decimal("1000.00"))
        with self.assertRaises(ValueError):
            BotConfiguration(strategy="grid", budget=Decimal("6000.00"))
        with self.assertRaises(ValueError):
            BotConfiguration(strategy="trend", budget=Decimal("1001.00"))

    def test_us_rth_checker_handles_open_closed_and_weekend(self) -> None:
        eastern = ZoneInfo("America/New_York")
        # 2026-12-07 is a Monday
        self.assertTrue(is_us_regular_trading_hours(datetime(2026, 12, 7, 10, 0, tzinfo=eastern)))
        self.assertFalse(is_us_regular_trading_hours(datetime(2026, 12, 7, 9, 29, tzinfo=eastern)))
        self.assertFalse(is_us_regular_trading_hours(datetime(2026, 12, 7, 16, 0, tzinfo=eastern)))
        # 2026-12-05 is a Saturday
        self.assertFalse(is_us_regular_trading_hours(datetime(2026, 12, 5, 12, 0, tzinfo=eastern)))
        # Holidays: Good Friday 2026-04-03, Thanksgiving 2026-11-26, Christmas 2026-12-25
        self.assertFalse(is_us_regular_trading_hours(datetime(2026, 4, 3, 12, 0, tzinfo=eastern)))
        self.assertFalse(is_us_regular_trading_hours(datetime(2026, 11, 26, 12, 0, tzinfo=eastern)))
        self.assertFalse(is_us_regular_trading_hours(datetime(2026, 12, 25, 12, 0, tzinfo=eastern)))

    def test_closed_market_hours_skips_orders_without_error(self) -> None:
        async def run() -> None:
            stale_time = datetime.now(timezone.utc) - timedelta(hours=12)
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(return_value=[]),
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=AsyncMock(),
            )
            quote_mock = AsyncMock(
                return_value={
                    "symbol": "MSFT",
                    "current_price": 450.0,
                    "observed_at": stale_time.isoformat(),
                    "retrieved_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            manager = _ready_manager(quote_mock, rth_open=False)
            manager._session = session
            manager._owner_id = "user-1"
            manager._settings = BotConfiguration(
                symbol="MSFT",
                strategy="grid",
                budget=Decimal("500.00"),
                grid_mode="manual",
                grid_levels=4,
                lower_price=Decimal("420.00"),
                upper_price=Decimal("480.00"),
            )

            await manager.evaluate_once()
            await manager.evaluate_once()
            snapshot = await manager.snapshot()
            self.assertEqual(snapshot["state"], "running")
            self.assertIsNone(snapshot["last_error"])
            self.assertIs(snapshot["market_hours_open"], False)
            self.assertEqual(snapshot["metrics"]["quote_errors"], 0)
            self.assertEqual(snapshot["metrics"]["order_errors"], 0)
            quote_mock.assert_not_awaited()
            session.place_order.assert_not_awaited()
            waiting_msgs = [
                item for item in snapshot["activity"] if "regular trading hours closed" in item["event"]
            ]
            self.assertEqual(len(waiting_msgs), 1)

        asyncio.run(run())

    def test_dip_only_ignores_above_spot_until_rally_then_buys_pullback(self) -> None:
        async def run() -> None:
            now = datetime.now(timezone.utc)
            # Spot starts at 96: grid [90, 95, 100, 105, 110].
            # 100 and 105 start as above_spot, so 96 triggers no buy; 102 arms 100; 99 buys rung #2 (100)!
            prices = iter([96.0, 102.0, 99.0])

            async def fetch_quote(symbol: str) -> dict[str, object]:
                return {
                    "symbol": symbol,
                    "current_price": next(prices),
                    "observed_at": (now + timedelta(seconds=1)).isoformat(),
                    "retrieved_at": now.isoformat(),
                }

            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(return_value=[]),
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=AsyncMock(return_value="Filled"),
            )
            manager = _ready_manager(AsyncMock(side_effect=fetch_quote))
            manager._session = session
            manager._owner_id = "user-1"
            manager._order_ref = "GF-BOT-diponlytest001"
            manager._settings = BotConfiguration(
                symbol="AAPL",
                strategy="grid",
                budget=Decimal("400.00"),
                grid_mode="manual",
                grid_levels=5,
                lower_price=Decimal("90.00"),
                upper_price=Decimal("110.00"),
                above_spot_mode="dip_only",
            )

            await manager.evaluate_once()
            snap1 = await manager.snapshot()
            self.assertEqual(snap1["metrics"]["grid_buys"], 0)
            self.assertEqual(snap1["grid_rungs"][2]["status"], "above_spot")

            manager._quote_cache._loaded_at.clear()
            await manager.evaluate_once()
            snap2 = await manager.snapshot()
            self.assertEqual(snap2["metrics"]["grid_buys"], 0)
            self.assertEqual(snap2["grid_rungs"][2]["status"], "waiting_buy")
            self.assertEqual(snap2["grid_rungs"][3]["status"], "above_spot")

            manager._quote_cache._loaded_at.clear()
            await manager.evaluate_once()
            snap3 = await manager.snapshot()
            self.assertEqual(snap3["metrics"]["grid_buys"], 1)
            self.assertEqual(snap3["grid_rungs"][2]["status"], "holding")

        asyncio.run(run())

    def test_seed_once_buys_above_spot_rungs_in_single_order_and_uses_avg_fill_price(self) -> None:
        async def run() -> None:
            now = datetime.now(timezone.utc)
            # Grid [90, 95, 100, 105, 110]. Initial spot 98 -> rungs #2 (100) and #3 (105) are above spot.
            # Seed order places 1 combined BUY at limit 98.00, actual IBKR avgFillPrice = 97.50.
            # Next tick price 105.00 sells rung #2 at limit 105.00, actual IBKR avgFillPrice = 105.50.
            prices = iter([98.00, 105.00])
            held_qty = Decimal("0")
            session_obj = SimpleNamespace(
                account="DU123456",
                last_fill_price=None,
                positions=None,
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=None,
            )

            async def fetch_quote(symbol: str) -> dict[str, object]:
                return {
                    "symbol": symbol,
                    "current_price": next(prices),
                    "observed_at": (now + timedelta(seconds=1)).isoformat(),
                    "retrieved_at": now.isoformat(),
                }

            async def positions() -> list[dict[str, object]]:
                if held_qty <= 0:
                    return []
                return [
                    {
                        "symbol": "MSFT",
                        "quantity": held_qty,
                        "sec_type": "STK",
                        "account": "DU123456",
                    }
                ]

            async def place_order(
                side: str,
                _symbol: str,
                qty: Decimal,
                _limit_price: Decimal,
                _order_ref: str,
            ) -> str:
                nonlocal held_qty
                if side == "BUY":
                    held_qty += qty
                    session_obj.last_fill_price = Decimal("97.50")
                else:
                    held_qty -= qty
                    session_obj.last_fill_price = Decimal("105.50")
                return "Filled"

            session_obj.positions = AsyncMock(side_effect=positions)
            session_obj.place_order = AsyncMock(side_effect=place_order)

            manager = _ready_manager(AsyncMock(side_effect=fetch_quote))
            manager._session = session_obj
            manager._owner_id = "user-1"
            manager._order_ref = "GF-BOT-seedtest000001"
            manager._settings = BotConfiguration(
                symbol="MSFT",
                strategy="grid",
                budget=Decimal("400.00"),
                grid_mode="manual",
                grid_levels=5,
                lower_price=Decimal("90.00"),
                upper_price=Decimal("110.00"),
                above_spot_mode="seed_once",
                allow_fractional_shares=True,
            )

            await manager.evaluate_once()
            after_seed = await manager.snapshot()
            self.assertEqual(session_obj.place_order.await_count, 1)
            self.assertEqual(after_seed["metrics"]["grid_buys"], 1)
            self.assertEqual(after_seed["grid_rungs"][2]["status"], "holding")
            self.assertEqual(after_seed["grid_rungs"][3]["status"], "holding")
            self.assertEqual(after_seed["grid_rungs"][2]["entry_price"], "97.50")
            self.assertEqual(after_seed["grid_rungs"][3]["entry_price"], "97.50")

            sold_slice = Decimal(after_seed["grid_rungs"][2]["filled_quantity"])
            expected_pnl = ((Decimal("105.50") - Decimal("97.50")) * sold_slice).quantize(
                Decimal("0.01")
            )

            manager._quote_cache._loaded_at.clear()
            await manager.evaluate_once()
            after_sell = await manager.snapshot()
            self.assertEqual(session_obj.place_order.await_count, 2)
            self.assertEqual(after_sell["metrics"]["grid_sells"], 1)
            self.assertEqual(Decimal(after_sell["realized_pnl"]), expected_pnl)

        asyncio.run(run())

    def test_whole_share_default_blocks_insufficient_start_and_rounds_orders(self) -> None:
        async def run() -> None:
            class NoRunManager(PaperBotManager):
                async def _run(self) -> None:
                    return None

            manager = NoRunManager(
                grid_preview_fetcher=AsyncMock(
                    return_value={
                        "lower_price": "400.00",
                        "upper_price": "460.00",
                        "current_price": "450.00",
                        "stop_loss_price": "388.00",
                    }
                ),
                state_store=SimpleNamespace(save=AsyncMock(), load=AsyncMock(return_value=None)),
            )
            user = SimpleNamespace(id="user-1", access_token="tok-1")
            # $100 / 5 buy rungs = $20 < $450 spot -> must block start when whole-share default is active
            with (
                patch.dict(os.environ, {"IBKR_MODE": "paper", "IBKR_PORT": "4002"}),
                self.assertRaises(BotSafetyError),
            ):
                await manager.start(
                    user,
                    BotConfiguration(symbol="MSFT", strategy="grid", budget=Decimal("100.00"), grid_levels=6),
                )

            # Manual whole-share evaluation buys integer shares (floor($350 / $95) = 3, not 3.684)
            now = datetime.now(timezone.utc)
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(return_value=[]),
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=AsyncMock(return_value="Filled"),
            )
            eval_manager = _ready_manager(
                AsyncMock(
                    return_value={
                        "symbol": "AAPL",
                        "current_price": 95.0,
                        "observed_at": now.isoformat(),
                        "retrieved_at": now.isoformat(),
                    }
                )
            )
            eval_manager._session = session
            eval_manager._owner_id = "user-1"
            eval_manager._order_ref = "GF-BOT-wholetest00001"
            eval_manager._settings = BotConfiguration(
                symbol="AAPL",
                strategy="grid",
                budget=Decimal("1400.00"),
                grid_mode="manual",
                grid_levels=5,
                lower_price=Decimal("90.00"),
                upper_price=Decimal("110.00"),
                stop_loss_price=Decimal("85.00"),
                allow_fractional_shares=False,
            )
            await eval_manager.evaluate_once()
            session.place_order.assert_awaited_once()
            qty = session.place_order.await_args.args[2]
            self.assertEqual(qty, Decimal("3"))

        asyncio.run(run())

    def test_failed_stop_loss_sell_retries_on_next_cycle_until_filled(self) -> None:
        async def run() -> None:
            now = datetime.now(timezone.utc)
            prices = iter([84.00, 86.00])  # Second cycle even bounces above 85, _stop_loss_triggered still flattens!
            session = SimpleNamespace(
                account="DU123456",
                positions=AsyncMock(
                    return_value=[
                        {
                            "symbol": "NVDA",
                            "quantity": Decimal("2"),
                            "sec_type": "STK",
                            "account": "DU123456",
                        }
                    ]
                ),
                bot_orders=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_order=AsyncMock(side_effect=["Cancelled", "Filled"]),
            )
            manager = _ready_manager(
                AsyncMock(
                    side_effect=lambda symbol: {
                        "symbol": symbol,
                        "current_price": next(prices),
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                        "retrieved_at": now.isoformat(),
                    }
                )
            )
            manager._session = session
            manager._owner_id = "user-1"
            manager._order_ref = "GF-BOT-retrySL00001"
            manager._settings = BotConfiguration(
                symbol="NVDA",
                strategy="grid",
                budget=Decimal("500.00"),
                grid_mode="manual",
                grid_levels=4,
                lower_price=Decimal("90.00"),
                upper_price=Decimal("120.00"),
                stop_loss_price=Decimal("85.00"),
                stop_loss_flatten=True,
                cache_ttl_seconds=2,
            )
            manager._state["stop_loss_price"] = "85.00"
            manager._state["bot_held_quantity"] = "2"
            manager._state["grid_rungs"] = [
                {
                    "index": 0,
                    "price": "90.00",
                    "status": "holding",
                    "filled_quantity": "2",
                    "entry_price": "90.00",
                    "target_sell_price": "100.00",
                },
                {
                    "index": 1,
                    "price": "100.00",
                    "status": "sell_only",
                    "filled_quantity": "0",
                    "entry_price": None,
                    "target_sell_price": None,
                },
            ]

            await manager.evaluate_once()
            after_fail = await manager.snapshot()
            self.assertEqual(after_fail["state"], "degraded")
            self.assertEqual(after_fail["metrics"]["stop_loss_triggers"], 0)
            self.assertEqual(Decimal(after_fail["bot_held_quantity"]), Decimal("2"))

            manager._quote_cache._loaded_at.clear()
            await manager.evaluate_once()
            after_retry = await manager.snapshot()
            self.assertEqual(session.place_order.await_count, 2)
            self.assertEqual(after_retry["state"], "paused")
            self.assertEqual(after_retry["metrics"]["stop_loss_triggers"], 1)
            self.assertEqual(Decimal(after_retry["bot_held_quantity"]), Decimal("0"))

        asyncio.run(run())

    def test_status_for_refreshes_owner_access_token(self) -> None:
        async def run() -> None:
            manager = _ready_manager(AsyncMock())
            manager._owner_id = "user-1"
            manager._access_token = "old-token"
            await manager.status_for(SimpleNamespace(id="user-1", access_token="fresh-token"))
            self.assertEqual(manager._access_token, "fresh-token")

        asyncio.run(run())
