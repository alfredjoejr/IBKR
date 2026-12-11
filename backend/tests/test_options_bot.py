import asyncio
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.app.bot_trading import BotSafetyError
from backend.app.options_bot import (
    IBKROptionsExecutionSession,
    OptionsAnalyzeRequest,
    OptionsBotManager,
    _estimate_chain_implied_spot,
    _reprice_contracts_to_live_spot,
    _run_gemini_selection_sync,
    build_option_candidates,
)
from backend.app.providers import BrokerError


def _sample_chain() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    calls = [
        {"strike": Decimal("445.00"), "bid": Decimal("12.80"), "ask": Decimal("13.20"), "mid": Decimal("13.00"), "iv_pct": 24.0},
        {"strike": Decimal("450.00"), "bid": Decimal("9.40"), "ask": Decimal("9.60"), "mid": Decimal("9.50"), "iv_pct": 23.5},
        {"strike": Decimal("455.00"), "bid": Decimal("6.50"), "ask": Decimal("6.70"), "mid": Decimal("6.60"), "iv_pct": 23.0},
        {"strike": Decimal("465.00"), "bid": Decimal("2.70"), "ask": Decimal("2.90"), "mid": Decimal("2.80"), "iv_pct": 22.0},
        {"strike": Decimal("475.00"), "bid": Decimal("0.90"), "ask": Decimal("1.10"), "mid": Decimal("1.00"), "iv_pct": 21.5},
    ]
    puts = [
        {"strike": Decimal("425.00"), "bid": Decimal("1.10"), "ask": Decimal("1.30"), "mid": Decimal("1.20"), "iv_pct": 25.0},
        {"strike": Decimal("435.00"), "bid": Decimal("2.70"), "ask": Decimal("2.90"), "mid": Decimal("2.80"), "iv_pct": 24.5},
        {"strike": Decimal("445.00"), "bid": Decimal("5.90"), "ask": Decimal("6.10"), "mid": Decimal("6.00"), "iv_pct": 24.0},
        {"strike": Decimal("450.00"), "bid": Decimal("8.40"), "ask": Decimal("8.60"), "mid": Decimal("8.50"), "iv_pct": 23.8},
    ]
    return calls, puts


def _future_exp(days: int = 28) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


def _make_store() -> SimpleNamespace:
    saved: list[dict[str, object]] = []

    async def save(_uid: str, _tok: str, snapshot: dict[str, object]) -> None:
        saved.append(snapshot)

    return SimpleNamespace(
        save=AsyncMock(side_effect=save),
        load=AsyncMock(return_value=None),
        saved=saved,
    )


class OptionsCandidateBuilderTests(unittest.TestCase):
    def test_builds_defined_risk_candidates_within_max_loss(self) -> None:
        calls, puts = _sample_chain()
        exp = _future_exp(28)
        settings = OptionsAnalyzeRequest(
            symbol="MSFT",
            max_loss_usd=Decimal("900.00"),
            allowed_strategies="all_defined_risk",
        )
        candidates, blackout = build_option_candidates(
            symbol="MSFT",
            spot_price=Decimal("450.00"),
            expiration=exp,
            dte=28,
            calls=calls,
            puts=puts,
            settings=settings,
        )
        self.assertIsNone(blackout)
        strategies = {c["strategy"] for c in candidates}
        self.assertIn("bull_call_spread", strategies)
        self.assertIn("bear_put_spread", strategies)
        self.assertIn("bull_put_spread", strategies)
        self.assertIn("bear_call_spread", strategies)
        for cand in candidates:
            self.assertLessEqual(Decimal(cand["max_loss_usd"]), Decimal("900.00"))
            self.assertGreaterEqual(cand["contracts"], 1)
            self.assertEqual(cand["mid_price"], cand["limit_price"])
            self.assertIn("natural_price", cand)
            self.assertGreaterEqual(Decimal(cand["natural_price"]), Decimal("0.05"))
            if cand["structure"] == "debit":
                self.assertGreaterEqual(Decimal(cand["natural_price"]), Decimal(cand["mid_price"]))
            else:
                self.assertLessEqual(Decimal(cand["natural_price"]), Decimal(cand["mid_price"]))

    def test_earnings_blackout_blocks_expirations_spanning_earnings(self) -> None:
        calls, puts = _sample_chain()
        exp = _future_exp(28)
        earnings_date = _future_exp(10)
        settings = OptionsAnalyzeRequest(
            symbol="MSFT",
            max_loss_usd=Decimal("500.00"),
            earnings_blackout=True,
        )
        candidates, blackout = build_option_candidates(
            symbol="MSFT",
            spot_price=Decimal("450.00"),
            expiration=exp,
            dte=28,
            calls=calls,
            puts=puts,
            settings=settings,
            days_to_earnings=10,
            next_earnings_date=earnings_date,
        )
        self.assertEqual(candidates, [])
        self.assertIsNotNone(blackout)
        self.assertIn("blackout active", blackout or "")

    def test_tight_budget_selects_narrow_spreads_and_affordable_otm_single_legs(self) -> None:
        exp = _future_exp(30)
        calls = [
            {"strike": Decimal("460.00"), "bid": Decimal("8.80"), "ask": Decimal("9.00"), "mid": Decimal("8.90"), "iv_pct": 24.0},
            {"strike": Decimal("462.50"), "bid": Decimal("7.40"), "ask": Decimal("7.60"), "mid": Decimal("7.50"), "iv_pct": 23.8},
            {"strike": Decimal("475.00"), "bid": Decimal("2.40"), "ask": Decimal("2.60"), "mid": Decimal("2.50"), "iv_pct": 22.0},
            {"strike": Decimal("480.00"), "bid": Decimal("1.45"), "ask": Decimal("1.55"), "mid": Decimal("1.50"), "iv_pct": 21.5},
        ]
        puts = [
            {"strike": Decimal("435.00"), "bid": Decimal("1.45"), "ask": Decimal("1.55"), "mid": Decimal("1.50"), "iv_pct": 25.0},
            {"strike": Decimal("440.00"), "bid": Decimal("2.30"), "ask": Decimal("2.40"), "mid": Decimal("2.35"), "iv_pct": 24.5},
            {"strike": Decimal("455.00"), "bid": Decimal("6.90"), "ask": Decimal("7.10"), "mid": Decimal("7.00"), "iv_pct": 24.0},
            {"strike": Decimal("457.50"), "bid": Decimal("8.25"), "ask": Decimal("8.45"), "mid": Decimal("8.35"), "iv_pct": 23.8},
        ]
        settings = OptionsAnalyzeRequest(
            symbol="MSFT",
            max_loss_usd=Decimal("200.00"),
            allowed_strategies="all_defined_risk",
        )
        candidates, blackout = build_option_candidates(
            symbol="MSFT",
            spot_price=Decimal("459.01"),
            expiration=exp,
            dte=30,
            calls=calls,
            puts=puts,
            settings=settings,
        )
        self.assertIsNone(blackout)
        strategies = {c["strategy"] for c in candidates}
        self.assertIn("bull_call_spread", strategies)
        self.assertIn("bear_put_spread", strategies)
        self.assertIn("long_call", strategies)
        self.assertIn("long_put", strategies)
        for cand in candidates:
            self.assertLessEqual(Decimal(cand["max_loss_usd"]), Decimal("200.00"))
            self.assertGreaterEqual(cand["contracts"], 1)
            self.assertIn("spread_drag_pct", cand)

    def test_select_best_spread_prefers_tighter_bid_ask_spread_strikes(self) -> None:
        exp = _future_exp(30)
        # Wide-spread 125/120 vs tighter 124/119 near 3.5% target width on spot=126.00
        puts = [
            {"strike": Decimal("119.00"), "bid": Decimal("3.10"), "ask": Decimal("3.20"), "mid": Decimal("3.15"), "iv_pct": 38.0},
            {"strike": Decimal("120.00"), "bid": Decimal("3.45"), "ask": Decimal("3.85"), "mid": Decimal("3.65"), "iv_pct": 38.5},
            {"strike": Decimal("124.00"), "bid": Decimal("4.90"), "ask": Decimal("5.00"), "mid": Decimal("4.95"), "iv_pct": 39.0},
            {"strike": Decimal("125.00"), "bid": Decimal("5.15"), "ask": Decimal("5.55"), "mid": Decimal("5.35"), "iv_pct": 39.5},
        ]
        settings = OptionsAnalyzeRequest(
            symbol="NVDA",
            max_loss_usd=Decimal("300.00"),
            allowed_strategies="spreads_only",
        )
        candidates, _ = build_option_candidates(
            symbol="NVDA",
            spot_price=Decimal("126.00"),
            expiration=exp,
            dte=30,
            calls=[],
            puts=puts,
            settings=settings,
        )
        bear_put = next(c for c in candidates if c["strategy"] == "bear_put_spread")
        strikes = [leg["strike"] for leg in bear_put["legs"]]
        self.assertEqual(strikes, ["124.00", "119.00"])
        self.assertLessEqual(bear_put["spread_drag_pct"], 12.0)


class OptionsBotManagerTests(unittest.TestCase):
    def _mock_context(self, exp: str) -> dict[str, object]:
        return {
            "symbol": "MSFT",
            "spot_price": "450.00",
            "return_5d_pct": 1.8,
            "return_20d_pct": 4.2,
            "hv_20_pct": 21.0,
            "atm_iv_pct": 23.5,
            "expiration": exp,
            "dte": 28,
            "next_earnings_date": None,
            "days_to_earnings": None,
            "headlines": ["Microsoft cloud demand stays resilient."],
            "analyst_summary": {"strong_buy": 10, "buy": 20, "hold": 2},
            "candidates": [
                {
                    "candidate_id": "MSFT-BULL-CALL",
                    "strategy": "bull_call_spread",
                    "strategy_label": "Bull Call Debit Spread",
                    "structure": "debit",
                    "expiration": exp,
                    "dte": 28,
                    "legs": [
                        {"side": "BUY", "right": "C", "strike": "450.00", "bid": "9.40", "ask": "9.60", "mid": "9.50", "iv_pct": 23.5},
                        {"side": "SELL", "right": "C", "strike": "465.00", "bid": "2.70", "ask": "2.90", "mid": "2.80", "iv_pct": 22.0},
                    ],
                    "limit_price": "6.70",
                    "contracts": 1,
                    "max_loss_usd": "670.00",
                    "max_profit_usd": "830.00",
                    "breakeven_price": "456.70",
                }
            ],
            "blackout_reason": None,
        }

    def test_analyze_downgrades_unknown_gemini_candidate_id_to_no_trade(self) -> None:
        async def run() -> None:
            exp = _future_exp(28)
            context = self._mock_context(exp)
            manager = OptionsBotManager(
                context_collector=AsyncMock(return_value=context),
                gemini_selector=AsyncMock(
                    return_value={
                        "decision": {
                            "action": "propose_trade",
                            "candidate_id": "HALLUCINATED-NAKED-CALL",
                            "market_regime": "bullish",
                            "confidence": 82,
                            "thesis": "Looks bullish.",
                            "key_risks": ["Volatility drop"],
                            "earnings_warning": None,
                        },
                        "model": "gemini-test",
                    }
                ),
                rth_checker=lambda: True,
                state_store=_make_store(),
            )
            user = SimpleNamespace(id="u-1", access_token="tok-1")
            snap = await manager.analyze(user, OptionsAnalyzeRequest(max_loss_usd=Decimal("700.00")))
            self.assertEqual(snap["active_proposal"]["action"], "no_trade")
            self.assertIsNone(snap["active_proposal"]["candidate"])
            self.assertEqual(len(snap["audit_log"]), 1)

        asyncio.run(run())

    def test_approve_requires_rth_and_valid_expiry_and_records_position(self) -> None:
        async def run() -> None:
            exp = _future_exp(28)
            context = self._mock_context(exp)
            session = SimpleNamespace(
                connect=AsyncMock(),
                cancel_bot_orders=AsyncMock(),
                place_options_order=AsyncMock(return_value=("Filled", Decimal("6.65"))),
                close=AsyncMock(),
            )
            is_open = False
            manager = OptionsBotManager(
                context_collector=AsyncMock(return_value=context),
                gemini_selector=AsyncMock(
                    return_value={
                        "decision": {
                            "action": "propose_trade",
                            "candidate_id": "MSFT-BULL-CALL",
                            "market_regime": "bullish",
                            "confidence": 78,
                            "thesis": "Uptrend with moderate IV.",
                            "key_risks": ["Pullback below 445"],
                            "earnings_warning": None,
                        },
                        "model": "gemini-test",
                    }
                ),
                rth_checker=lambda: is_open,
                session_factory=lambda: session,
                state_store=_make_store(),
            )
            user = SimpleNamespace(id="u-1", access_token="tok-1")
            snap = await manager.analyze(user, OptionsAnalyzeRequest(max_loss_usd=Decimal("700.00")))
            proposal_id = snap["active_proposal"]["proposal_id"]

            with self.assertRaises(BotSafetyError):
                await manager.approve_proposal(user, proposal_id)

            is_open = True
            after_approve = await manager.approve_proposal(user, proposal_id)
            self.assertIsNone(after_approve["active_proposal"])
            self.assertEqual(len(after_approve["open_positions"]), 1)
            pos = after_approve["open_positions"][0]
            self.assertEqual(pos["entry_price"], "6.65")
            session.place_options_order.assert_awaited_once()

            # Test expired proposal rejection
            snap2 = await manager.analyze(user, OptionsAnalyzeRequest(max_loss_usd=Decimal("700.00")))
            pid2 = snap2["active_proposal"]["proposal_id"]
            manager._state["active_proposal"]["expires_at"] = (
                datetime.now(timezone.utc) - timedelta(minutes=1)
            ).isoformat()
            with self.assertRaises(BotSafetyError):
                await manager.approve_proposal(user, pid2)

        asyncio.run(run())

    def test_approve_supports_limit_override_guards_max_loss_and_logs_timeout(self) -> None:
        async def run() -> None:
            exp = _future_exp(30)
            credit_context = {
                "symbol": "NFLX",
                "spot_price": "60.12",
                "return_5d_pct": -0.5,
                "return_20d_pct": -4.9,
                "hv_20_pct": 29.9,
                "atm_iv_pct": 37.0,
                "expiration": exp,
                "dte": 30,
                "next_earnings_date": None,
                "days_to_earnings": None,
                "headlines": [],
                "analyst_summary": None,
                "candidates": [
                    {
                        "candidate_id": "NFLX-BEAR-CALL",
                        "strategy": "bear_call_spread",
                        "strategy_label": "Bear Call Credit Spread",
                        "structure": "credit",
                        "expiration": exp,
                        "dte": 30,
                        "legs": [
                            {"side": "SELL", "right": "C", "strike": "62.00", "bid": "1.68", "ask": "1.80", "mid": "1.74", "iv_pct": 37.0},
                            {"side": "BUY", "right": "C", "strike": "64.00", "bid": "1.04", "ask": "1.14", "mid": "1.09", "iv_pct": 36.4},
                        ],
                        "limit_price": "0.65",
                        "mid_price": "0.65",
                        "natural_price": "0.54",
                        "contracts": 1,
                        "max_loss_usd": "135.00",
                        "max_profit_usd": "65.00",
                        "breakeven_price": "62.65",
                    }
                ],
                "blackout_reason": None,
            }
            timeout_err = BrokerError(
                "Options order fill timed out; cancellation confirmed and no retry was made."
            )
            session = SimpleNamespace(
                connect=AsyncMock(),
                cancel_bot_orders=AsyncMock(),
                place_options_order=AsyncMock(
                    side_effect=[timeout_err, ("Filled", Decimal("0.55"))]
                ),
                close=AsyncMock(),
            )
            manager = OptionsBotManager(
                context_collector=AsyncMock(return_value=credit_context),
                gemini_selector=AsyncMock(
                    return_value={
                        "decision": {
                            "action": "propose_trade",
                            "candidate_id": "NFLX-BEAR-CALL",
                            "market_regime": "neutral_high_iv",
                            "confidence": 68,
                            "thesis": "Elevated IV bear call spread.",
                            "key_risks": ["Upside gap"],
                            "earnings_warning": None,
                        },
                        "model": "gemini-test",
                    }
                ),
                rth_checker=lambda: True,
                session_factory=lambda: session,
                state_store=_make_store(),
            )
            user = SimpleNamespace(id="u-1", access_token="tok-1")
            snap = await manager.analyze(
                user, OptionsAnalyzeRequest(symbol="NFLX", max_loss_usd=Decimal("150.00"))
            )
            proposal_id = snap["active_proposal"]["proposal_id"]

            # Lowering credit limit too far breaches max_loss_usd cap ($2.00 - $0.40 = $160 > $150)
            with self.assertRaises(BotSafetyError):
                await manager.approve_proposal(user, proposal_id, limit_price=Decimal("0.40"))

            # Limit price >= spread width ($2.00) must also be rejected
            with self.assertRaises(BotSafetyError):
                await manager.approve_proposal(user, proposal_id, limit_price=Decimal("2.00"))

            # Timeout records warning audit entry and keeps proposal active for adjustment
            with self.assertRaises(BrokerError):
                await manager.approve_proposal(user, proposal_id, limit_price=Decimal("0.65"))

            after_timeout = await manager.snapshot()
            self.assertIsNotNone(after_timeout["active_proposal"])
            self.assertEqual(after_timeout["audit_log"][0]["kind"], "warning")
            self.assertIn("Order not filled on NFLX", after_timeout["audit_log"][0]["event"])

            # Retrying with natural/marketable credit limit ($0.55 -> max loss $145 <= $150) succeeds
            after_fill = await manager.approve_proposal(
                user, proposal_id, limit_price=Decimal("0.55")
            )
            self.assertIsNone(after_fill["active_proposal"])
            self.assertEqual(len(after_fill["open_positions"]), 1)
            pos = after_fill["open_positions"][0]
            self.assertEqual(pos["entry_price"], "0.55")
            self.assertEqual(pos["max_loss_usd"], "145.00")
            self.assertEqual(pos["max_profit_usd"], "55.00")
            self.assertEqual(
                session.place_options_order.await_args_list[-1].kwargs["limit_price"],
                Decimal("0.55"),
            )

        asyncio.run(run())

    def test_evaluate_exits_triggers_tp_sl_and_dte_floor(self) -> None:
        async def run() -> None:
            exp_far = _future_exp(25)
            exp_mid = _future_exp(20)
            exp_near = _future_exp(2)
            close_session = SimpleNamespace(
                connect=AsyncMock(),
                cancel_bot_orders=AsyncMock(),
                place_options_order=AsyncMock(
                    side_effect=[
                        ("Filled", Decimal("9.60")),
                        ("Filled", Decimal("2.40")),
                        ("Filled", Decimal("1.90")),
                    ]
                ),
                close=AsyncMock(),
            )
            marks_by_exp = {
                exp_far: {"C:450.00": Decimal("13.00"), "C:465.00": Decimal("3.40")},
                exp_mid: {"P:420.00": Decimal("2.40")},
                exp_near: {"C:440.00": Decimal("2.00")},
            }
            manager = OptionsBotManager(
                chain_mark_fetcher=lambda _sym, exp: marks_by_exp[exp],
                rth_checker=lambda: True,
                session_factory=lambda: close_session,
                state_store=_make_store(),
            )
            manager._owner_id = "u-1"
            manager._access_token = "tok-1"
            manager._state["open_positions"] = [
                {
                    "position_id": "pos-tp",
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "symbol": "MSFT",
                    "strategy": "bull_call_spread",
                    "strategy_label": "Bull Call Debit Spread",
                    "structure": "debit",
                    "expiration": exp_far,
                    "dte": 25,
                    "legs": [
                        {"side": "BUY", "right": "C", "strike": "450.00"},
                        {"side": "SELL", "right": "C", "strike": "465.00"},
                    ],
                    "contracts": 1,
                    "entry_price": "6.50",
                    "mark_price": "6.50",
                    "max_loss_usd": "650.00",
                    "max_profit_usd": "850.00",
                    "unrealized_pnl_usd": "0.00",
                    "pnl_pct": 0.0,
                    "exit_rules": {"take_profit_pct": 40, "stop_loss_pct": 50, "min_dte_exit": 3},
                    "order_ref": "GF-OPT-1",
                },
                {
                    "position_id": "pos-sl",
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "symbol": "NVDA",
                    "strategy": "long_put",
                    "strategy_label": "Long Put",
                    "structure": "debit",
                    "expiration": exp_mid,
                    "dte": 20,
                    "legs": [{"side": "BUY", "right": "P", "strike": "420.00"}],
                    "contracts": 1,
                    "entry_price": "5.00",
                    "mark_price": "5.00",
                    "max_loss_usd": "500.00",
                    "max_profit_usd": "41500.00",
                    "unrealized_pnl_usd": "0.00",
                    "pnl_pct": 0.0,
                    "exit_rules": {"take_profit_pct": 40, "stop_loss_pct": 50, "min_dte_exit": 3},
                    "order_ref": "GF-OPT-3",
                },
                {
                    "position_id": "pos-dte",
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "symbol": "AAPL",
                    "strategy": "long_call",
                    "strategy_label": "Long Call",
                    "structure": "debit",
                    "expiration": exp_near,
                    "dte": 2,
                    "legs": [{"side": "BUY", "right": "C", "strike": "440.00"}],
                    "contracts": 1,
                    "entry_price": "2.50",
                    "mark_price": "2.50",
                    "max_loss_usd": "250.00",
                    "max_profit_usd": "Unlimited",
                    "unrealized_pnl_usd": "0.00",
                    "pnl_pct": 0.0,
                    "exit_rules": {"take_profit_pct": 40, "stop_loss_pct": 50, "min_dte_exit": 3},
                    "order_ref": "GF-OPT-2",
                },
            ]

            await manager.evaluate_exits_once()
            snap = await manager.snapshot()
            self.assertEqual(len(snap["open_positions"]), 0)
            self.assertEqual(len(snap["closed_positions"]), 3)
            reasons = {c["exit_reason"] for c in snap["closed_positions"]}
            self.assertTrue(any("Take-profit hit" in r for r in reasons))
            self.assertTrue(any("Stop-loss hit" in r for r in reasons))
            self.assertTrue(any("DTE floor" in r for r in reasons))

        asyncio.run(run())

    def test_gemini_selection_falls_back_to_fast_model_on_truncated_json(self) -> None:
        calls_seen: list[str] = []

        class FakeModels:
            def generate_content(self, *, model: str, **_kwargs: object) -> SimpleNamespace:
                calls_seen.append(model)
                if model == "gemini-deep-test":
                    return SimpleNamespace(parsed=None, text='{"action":"propose_trade"')
                return SimpleNamespace(
                    parsed=None,
                    text=(
                        '{"action":"propose_trade","candidate_id":"MSFT-BULL-CALL",'
                        '"market_regime":"bullish","confidence":76,'
                        '"thesis":"Constructive momentum.","key_risks":["Macro pullback"],'
                        '"earnings_warning":null}'
                    ),
                )

        class FakeClient:
            def __init__(self, api_key: str) -> None:
                self.models = FakeModels()

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        ctx = self._mock_context(_future_exp(28))
        with (
            patch.dict(
                "os.environ",
                {
                    "GEMINI_MODEL_DEEP": "gemini-deep-test",
                    "GEMINI_MODEL_FAST": "gemini-fast-test",
                },
            ),
            patch("backend.app.options_bot.genai.Client", FakeClient),
        ):
            decision, used_model = _run_gemini_selection_sync("fake-key", ctx)

        self.assertEqual(calls_seen, ["gemini-deep-test", "gemini-fast-test"])
        self.assertEqual(used_model, "gemini-fast-test")
        self.assertEqual(decision.action, "propose_trade")
        self.assertEqual(decision.candidate_id, "MSFT-BULL-CALL")

    def test_close_position_uses_fresh_natural_bid_buffer_and_supports_override(self) -> None:
        async def run() -> None:
            exp = _future_exp(30)
            close_session = SimpleNamespace(
                connect=AsyncMock(),
                cancel_bot_orders=AsyncMock(),
                place_options_order=AsyncMock(
                    side_effect=[("Filled", Decimal("1.48")), ("Filled", Decimal("1.46"))]
                ),
                close=AsyncMock(),
            )
            fresh_quotes = {
                "P:125.00": {"bid": Decimal("5.20"), "ask": Decimal("5.40"), "mid": Decimal("5.30")},
                "P:120.00": {"bid": Decimal("3.55"), "ask": Decimal("3.71"), "mid": Decimal("3.63")},
            }
            manager = OptionsBotManager(
                chain_mark_fetcher=lambda _sym, _exp: fresh_quotes,
                rth_checker=lambda: True,
                session_factory=lambda: close_session,
                state_store=_make_store(),
            )
            manager._owner_id = "u-1"
            manager._access_token = "tok-1"
            base_pos = {
                "opened_at": datetime.now(timezone.utc).isoformat(),
                "symbol": "NVDA",
                "strategy": "bear_put_spread",
                "strategy_label": "Bear Put Debit Spread",
                "structure": "debit",
                "expiration": exp,
                "dte": 30,
                "legs": [
                    {"side": "BUY", "right": "P", "strike": "125.00", "bid": "5.20", "ask": "5.40", "mid": "5.30"},
                    {"side": "SELL", "right": "P", "strike": "120.00", "bid": "3.55", "ask": "3.71", "mid": "3.63"},
                ],
                "contracts": 1,
                "entry_price": "1.85",
                "mark_price": "1.67",
                "max_loss_usd": "185.00",
                "max_profit_usd": "315.00",
                "unrealized_pnl_usd": "-18.00",
                "pnl_pct": -9.7,
                "exit_rules": {"take_profit_pct": 40, "stop_loss_pct": 50, "min_dte_exit": 3},
                "order_ref": "GF-OPT-nvda1",
            }
            manager._state["open_positions"] = [
                {**base_pos, "position_id": "nvda-auto"},
                {**base_pos, "position_id": "nvda-override"},
            ]
            user = SimpleNamespace(id="u-1", access_token="tok-1")

            # Natural bid = 5.20 - 3.71 = 1.49; 5% buffer = 0.07 -> 1.42 (<= 1.44, well below old 1.59)
            snap1 = await manager.close_position(user, "nvda-auto")
            self.assertEqual(len(snap1["open_positions"]), 1)
            auto_limit = close_session.place_options_order.await_args_list[0].kwargs["limit_price"]
            self.assertLessEqual(auto_limit, Decimal("1.44"))

            # Reject limit override >= spread width ($5.00)
            with self.assertRaises(BotSafetyError):
                await manager.close_position(user, "nvda-override", limit_price=Decimal("5.00"))

            # Valid explicit close limit override forwards exact price
            snap2 = await manager.close_position(user, "nvda-override", limit_price=Decimal("1.45"))
            self.assertEqual(len(snap2["open_positions"]), 0)
            self.assertEqual(
                close_session.place_options_order.await_args_list[1].kwargs["limit_price"],
                Decimal("1.45"),
            )

        asyncio.run(run())


class IBKROptionsExecutionTests(unittest.TestCase):
    def test_places_two_leg_vertical_spread_bag_and_single_leg_option(self) -> None:
        async def run() -> None:
            placed_orders: list[tuple[object, object]] = []
            order_obj = SimpleNamespace(
                clientId=39,
                account=None,
                orderRef="",
                tif="",
                outsideRth=True,
            )
            trade = SimpleNamespace(
                orderStatus=SimpleNamespace(status="Filled", avgFillPrice=1.45)
            )

            class FakeIB:
                async def qualifyContractsAsync(self, contract: object) -> list[object]:
                    contract.conId = 1001 if getattr(contract, "strike", 0) == 450.0 else 1002
                    return [contract]

                def placeOrder(self, contract: object, placed_order: object) -> object:
                    placed_orders.append((contract, placed_order))
                    return trade

                def isConnected(self) -> bool:
                    return True

            session = IBKROptionsExecutionSession(host="127.0.0.1", port=4002, client_id=39)
            session.ib = FakeIB()
            session.account = "DU123456"

            with patch("ib_async.LimitOrder", return_value=order_obj) as limit_mock:
                status, fill_price = await session.place_options_order(
                    symbol="MSFT",
                    expiration="2027-01-15",
                    legs=[
                        {"side": "SELL", "right": "P", "strike": "450.00"},
                        {"side": "BUY", "right": "P", "strike": "440.00"},
                    ],
                    structure="credit",
                    open_or_close="OPEN",
                    contracts=1,
                    limit_price=Decimal("1.40"),
                    order_ref="GF-OPT-spread12345",
                )

            self.assertEqual(status, "Filled")
            self.assertEqual(fill_price, Decimal("1.45"))
            limit_mock.assert_called_once_with("SELL", 1, 1.4)
            bag_contract = placed_orders[0][0]
            self.assertEqual(len(bag_contract.comboLegs), 2)
            # Credit spread normalized: SELL leg -> Bag BUY, BUY wing -> Bag SELL
            self.assertEqual(bag_contract.comboLegs[0].action, "BUY")
            self.assertEqual(bag_contract.comboLegs[1].action, "SELL")
            self.assertEqual(order_obj.tif, "DAY")
            self.assertFalse(order_obj.outsideRth)
            self.assertEqual(order_obj.smartComboRoutingParams, [])

        asyncio.run(run())

    def test_partial_combo_fill_after_timeout_raises_safety_error(self) -> None:
        async def run() -> None:
            order_obj = SimpleNamespace(
                clientId=39,
                account=None,
                orderRef="",
                tif="",
                outsideRth=True,
            )
            partial_trade = SimpleNamespace(
                order=order_obj,
                orderStatus=SimpleNamespace(status="Cancelled", avgFillPrice=0.0, filled=1),
                fills=[SimpleNamespace(execution=SimpleNamespace(side="BOT"))],
            )

            class FakeIB:
                async def qualifyContractsAsync(self, contract: object) -> list[object]:
                    contract.conId = 1001 if getattr(contract, "strike", 0) == 450.0 else 1002
                    return [contract]

                def placeOrder(self, _contract: object, _placed_order: object) -> object:
                    return partial_trade

                def isConnected(self) -> bool:
                    return True

            session = IBKROptionsExecutionSession(host="127.0.0.1", port=4002, client_id=39)
            session.ib = FakeIB()
            session.account = "DU123456"

            with patch("ib_async.LimitOrder", return_value=order_obj):
                with self.assertRaises(BotSafetyError) as ctx:
                    await session.place_options_order(
                        symbol="MSFT",
                        expiration="2027-01-15",
                        legs=[
                            {"side": "SELL", "right": "P", "strike": "450.00"},
                            {"side": "BUY", "right": "P", "strike": "440.00"},
                        ],
                        structure="credit",
                        open_or_close="OPEN",
                        contracts=1,
                        limit_price=Decimal("1.40"),
                        order_ref="GF-OPT-partial1234",
                    )
            self.assertIn("Partial combo leg fill", str(ctx.exception))

        asyncio.run(run())

    def test_cancel_trade_skips_duplicate_cancel_when_pending_cancel(self) -> None:
        async def run() -> None:
            order_obj = SimpleNamespace(
                clientId=39,
                account="DU123456",
                orderRef="GF-OPT-pendcancel1",
            )
            trade = SimpleNamespace(
                order=order_obj,
                orderStatus=SimpleNamespace(status="PendingCancel"),
            )

            class FakeIB:
                def __init__(self) -> None:
                    self.cancelled: list[object] = []

                def cancelOrder(self, order: object) -> None:
                    self.cancelled.append(order)

                def isConnected(self) -> bool:
                    return True

            fake_ib = FakeIB()
            session = IBKROptionsExecutionSession(host="127.0.0.1", port=4002, client_id=39)
            session.ib = fake_ib
            session.account = "DU123456"

            async def transition_status() -> None:
                await asyncio.sleep(0.05)
                trade.orderStatus.status = "Cancelled"

            updater = asyncio.create_task(transition_status())
            status = await session._cancel_trade(trade)
            await updater

            self.assertEqual(status, "Cancelled")
            self.assertEqual(fake_ib.cancelled, [])

        asyncio.run(run())


class OptionsSafetyHardeningTests(unittest.TestCase):
    def test_earnings_blackout_fails_closed_without_finnhub_data(self) -> None:
        exp = _future_exp(30)
        calls, puts = _sample_chain()
        settings = OptionsAnalyzeRequest(symbol="MSFT", max_loss_usd=Decimal("500.00"), earnings_blackout=True)
        candidates, reason = build_option_candidates(
            symbol="MSFT",
            spot_price=Decimal("450.00"),
            expiration=exp,
            dte=30,
            calls=calls,
            puts=puts,
            settings=settings,
            earnings_checked=False,
        )
        self.assertEqual(candidates, [])
        self.assertIsNotNone(reason)
        self.assertIn("could not be verified", reason or "")

    def test_approve_guards_against_tampered_same_side_legs_unmanaged_positions_and_close_errors(self) -> None:
        async def run() -> None:
            exp = _future_exp(30)
            manager = OptionsBotManager(
                rth_checker=lambda: True,
                state_store=_make_store(),
            )
            user = SimpleNamespace(id="u-1", access_token="tok-1")
            manager._owner_id = "u-1"
            manager._access_token = "tok-1"
            manager._state["active_proposal"] = {
                "proposal_id": "prop-tampered1",
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
                "symbol": "MSFT",
                "action": "propose_trade",
                "candidate": {
                    "strategy": "bear_call_spread",
                    "strategy_label": "Tampered Short",
                    "structure": "credit",
                    "expiration": exp,
                    "legs": [
                        {"side": "SELL", "right": "C", "strike": "455.00"},
                        {"side": "SELL", "right": "C", "strike": "465.00"},
                    ],
                    "contracts": 1,
                    "limit_price": "1.20",
                    "max_loss_usd": "880.00",
                    "max_profit_usd": "120.00",
                },
                "max_loss_budget_usd": "900.00",
                "exit_rules": {"take_profit_pct": 40, "stop_loss_pct": 50, "min_dte_exit": 3},
            }
            with self.assertRaises(BotSafetyError):
                await manager.approve_proposal(user, "prop-tampered1")

            # Valid proposal but unmanaged option exists in IBKR -> blocked
            unmanaged_session = SimpleNamespace(
                connect=AsyncMock(),
                option_positions=AsyncMock(
                    return_value=[
                        {
                            "symbol": "MSFT",
                            "expiration": exp.replace("-", ""),
                            "strike": Decimal("440.00"),
                            "right": "P",
                            "quantity": Decimal("-1"),
                        }
                    ]
                ),
                cancel_bot_orders=AsyncMock(),
                place_options_order=AsyncMock(),
                close=AsyncMock(),
            )
            manager_unmanaged = OptionsBotManager(
                rth_checker=lambda: True,
                session_factory=lambda: unmanaged_session,
                state_store=_make_store(),
            )
            manager_unmanaged._owner_id = "u-1"
            manager_unmanaged._access_token = "tok-1"
            manager_unmanaged._state["active_proposal"] = {
                **manager._state["active_proposal"],
                "proposal_id": "prop-valid1234",
                "candidate": {
                    **manager._state["active_proposal"]["candidate"],
                    "legs": [
                        {"side": "SELL", "right": "C", "strike": "455.00"},
                        {"side": "BUY", "right": "C", "strike": "465.00"},
                    ],
                },
            }
            with self.assertRaises(BotSafetyError):
                await manager_unmanaged.approve_proposal(user, "prop-valid1234")
            unmanaged_session.place_options_order.assert_not_awaited()

            # Close failure after confirmed fill does NOT drop recorded position
            flaky_close_session = SimpleNamespace(
                connect=AsyncMock(),
                option_positions=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                place_options_order=AsyncMock(return_value=("Filled", Decimal("1.15"))),
                close=AsyncMock(side_effect=RuntimeError("cleanup socket hung")),
            )
            manager_filled = OptionsBotManager(
                rth_checker=lambda: True,
                session_factory=lambda: flaky_close_session,
                state_store=_make_store(),
            )
            manager_filled._owner_id = "u-1"
            manager_filled._access_token = "tok-1"
            manager_filled._state["active_proposal"] = {
                **manager_unmanaged._state["active_proposal"],
                "proposal_id": "prop-flakyclose",
            }
            snap = await manager_filled.approve_proposal(user, "prop-flakyclose")
            self.assertEqual(len(snap["open_positions"]), 1)
            self.assertEqual(snap["open_positions"][0]["entry_price"], "1.15")

        asyncio.run(run())

    def test_concurrent_close_guard_blocks_duplicate_close(self) -> None:
        async def run() -> None:
            exp = _future_exp(30)
            gate = asyncio.Event()

            async def slow_place(**_kwargs: object) -> tuple[str, Decimal]:
                await gate.wait()
                return ("Filled", Decimal("1.50"))

            slow_session = SimpleNamespace(
                connect=AsyncMock(),
                place_options_order=AsyncMock(side_effect=slow_place),
                close=AsyncMock(),
            )
            manager = OptionsBotManager(
                chain_mark_fetcher=lambda _s, _e: {"C:450.00": {"bid": Decimal("1.48"), "ask": Decimal("1.52"), "mid": Decimal("1.50")}},
                rth_checker=lambda: True,
                session_factory=lambda: slow_session,
                state_store=_make_store(),
            )
            user = SimpleNamespace(id="u-1", access_token="tok-1")
            manager._owner_id = "u-1"
            manager._access_token = "tok-1"
            manager._state["open_positions"] = [
                {
                    "position_id": "pos-concurrent",
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "symbol": "MSFT",
                    "strategy": "long_call",
                    "strategy_label": "Long Call",
                    "structure": "debit",
                    "expiration": exp,
                    "dte": 30,
                    "legs": [{"side": "BUY", "right": "C", "strike": "450.00", "bid": "1.48", "ask": "1.52", "mid": "1.50"}],
                    "contracts": 1,
                    "entry_price": "1.50",
                    "mark_price": "1.50",
                    "max_loss_usd": "150.00",
                    "max_profit_usd": "Unlimited",
                    "unrealized_pnl_usd": "0.00",
                    "pnl_pct": 0.0,
                    "exit_rules": {"take_profit_pct": 40, "stop_loss_pct": 50, "min_dte_exit": 3},
                    "order_ref": "GF-OPT-conc1",
                }
            ]
            first = asyncio.create_task(manager.close_position(user, "pos-concurrent"))
            await asyncio.sleep(0)
            with self.assertRaises(BotSafetyError):
                await manager.close_position(user, "pos-concurrent")
            gate.set()
            snap = await first
            self.assertEqual(len(snap["open_positions"]), 0)

        asyncio.run(run())


class OptionsLiveQuoteAndTimingTests(unittest.TestCase):
    def test_live_spot_black_scholes_repricing_shifts_put_spread_when_spot_drops(self) -> None:
        calls = [
            {"strike": Decimal("120.00"), "bid": Decimal("8.40"), "ask": Decimal("8.60"), "mid": Decimal("8.50"), "iv_pct": 55.0},
            {"strike": Decimal("125.00"), "bid": Decimal("5.40"), "ask": Decimal("5.60"), "mid": Decimal("5.50"), "iv_pct": 55.0},
        ]
        puts = [
            {"strike": Decimal("120.00"), "bid": Decimal("2.90"), "ask": Decimal("3.10"), "mid": Decimal("3.00"), "iv_pct": 55.0},
            {"strike": Decimal("125.00"), "bid": Decimal("4.90"), "ask": Decimal("5.10"), "mid": Decimal("5.00"), "iv_pct": 55.0},
        ]
        implied_spot = _estimate_chain_implied_spot(calls, puts, Decimal("125.00"), dte=28)
        self.assertGreater(implied_spot, Decimal("124.50"))
        self.assertLess(implied_spot, Decimal("126.00"))

        repriced_calls = _reprice_contracts_to_live_spot(
            calls, right="C", chain_spot=implied_spot, live_spot=Decimal("123.00"), dte=28
        )
        repriced_puts = _reprice_contracts_to_live_spot(
            puts, right="P", chain_spot=implied_spot, live_spot=Decimal("123.00"), dte=28
        )
        self.assertLess(repriced_calls[1]["mid"], calls[1]["mid"])
        self.assertGreater(repriced_puts[1]["mid"], puts[1]["mid"])
        self.assertGreater(repriced_puts[0]["mid"], puts[0]["mid"])
        # 125P/120P debit widens when spot drops $2
        old_debit = puts[1]["mid"] - puts[0]["mid"]
        new_debit = repriced_puts[1]["mid"] - repriced_puts[0]["mid"]
        self.assertGreater(new_debit, old_debit)

    def test_candidate_builder_requires_natural_price_within_max_loss_and_sizes_contracts(self) -> None:
        exp = _future_exp(28)
        # Put spread whose mid ($1.90) fits $200 max loss, while natural ($2.15) exceeds $200,
        # alongside a narrower/cheaper spread whose natural ($1.65) fits $200.
        puts = [
            {"strike": Decimal("115.00"), "bid": Decimal("2.45"), "ask": Decimal("2.55"), "mid": Decimal("2.50"), "iv_pct": 40.0},
            {"strike": Decimal("119.00"), "bid": Decimal("3.95"), "ask": Decimal("4.05"), "mid": Decimal("4.00"), "iv_pct": 40.0},
            {"strike": Decimal("120.00"), "bid": Decimal("4.20"), "ask": Decimal("4.50"), "mid": Decimal("4.35"), "iv_pct": 40.0},
            {"strike": Decimal("125.00"), "bid": Decimal("6.10"), "ask": Decimal("6.40"), "mid": Decimal("6.25"), "iv_pct": 40.0},
        ]
        settings = OptionsAnalyzeRequest(
            symbol="NVDA",
            max_loss_usd=Decimal("200.00"),
            allowed_strategies="spreads_only",
        )
        candidates, _ = build_option_candidates(
            symbol="NVDA",
            spot_price=Decimal("126.00"),
            expiration=exp,
            dte=28,
            calls=[],
            puts=puts,
            settings=settings,
        )
        bear_put = next(c for c in candidates if c["strategy"] == "bear_put_spread")
        self.assertLessEqual(Decimal(bear_put["natural_price"]) * Decimal("100"), Decimal("200.00"))

        # With $350 budget on a $1.65 natural spread ($165/ct), natural 2x=$330 <= $350, whereas on $310 budget contracts=1
        tight_settings = OptionsAnalyzeRequest(
            symbol="NVDA",
            max_loss_usd=Decimal("310.00"),
            allowed_strategies="spreads_only",
        )
        sized_candidates, _ = build_option_candidates(
            symbol="NVDA",
            spot_price=Decimal("126.00"),
            expiration=exp,
            dte=28,
            calls=[],
            puts=[
                {"strike": Decimal("115.00"), "bid": Decimal("2.45"), "ask": Decimal("2.55"), "mid": Decimal("2.50"), "iv_pct": 40.0},
                {"strike": Decimal("119.00"), "bid": Decimal("3.95"), "ask": Decimal("4.05"), "mid": Decimal("4.00"), "iv_pct": 40.0},
            ],
            settings=tight_settings,
        )
        sized_put = next(c for c in sized_candidates if c["strategy"] == "bear_put_spread")
        self.assertEqual(sized_put["contracts"], 1)

    def test_quote_legs_uses_model_greeks_and_two_phase_wait_separates_pending_submit(self) -> None:
        async def run() -> None:
            cancelled_opts: list[object] = []

            class FakeQuoteIB:
                def isConnected(self) -> bool:
                    return True

                async def qualifyContractsAsync(self, contract: object) -> list[object]:
                    contract.conId = 2001 if getattr(contract, "strike", 0) == 125.0 else 2002
                    return [contract]

                def reqMarketDataType(self, _mdt: int) -> None:
                    return None

                def reqMktData(self, contract: object, _g: str, _s: bool, _r: bool) -> object:
                    if getattr(contract, "strike", 0) == 125.0:
                        return SimpleNamespace(
                            contract=contract,
                            marketDataType=3,
                            bid=8.10,
                            ask=8.30,
                            modelGreeks=SimpleNamespace(optPrice=8.65, impliedVol=0.63, undPrice=124.85),
                        )
                    return SimpleNamespace(
                        contract=contract,
                        marketDataType=3,
                        bid=5.95,
                        ask=6.15,
                        modelGreeks=SimpleNamespace(optPrice=6.40, impliedVol=0.64, undPrice=124.85),
                    )

                def cancelMktData(self, contract: object) -> None:
                    cancelled_opts.append(contract)

            session = IBKROptionsExecutionSession(host="127.0.0.1", port=4002, client_id=39)
            session.ib = FakeQuoteIB()
            session.account = "DU123456"

            quote_res = await session.quote_legs(
                symbol="NVDA",
                expiration="2027-01-08",
                legs=[
                    {"side": "BUY", "right": "P", "strike": "125.00"},
                    {"side": "SELL", "right": "P", "strike": "120.00"},
                ],
            )
            self.assertIsNotNone(quote_res)
            assert quote_res is not None
            self.assertEqual(quote_res["quote_source"], "ibkr_live")
            self.assertEqual(quote_res["spot_price"], "124.85")
            self.assertEqual(quote_res["legs"][0]["mid"], "8.65")
            self.assertEqual(quote_res["legs"][0]["bid"], "8.55")
            self.assertEqual(quote_res["legs"][0]["ask"], "8.75")
            self.assertEqual(len(cancelled_opts), 2)

            # Verify two-phase wait handles PendingSubmit -> Submitted -> Filled without expiring early
            trade = SimpleNamespace(orderStatus=SimpleNamespace(status="PendingSubmit"))

            async def progress_order() -> None:
                await asyncio.sleep(0.25)
                trade.orderStatus.status = "Submitted"
                await asyncio.sleep(0.25)
                trade.orderStatus.status = "Filled"

            with (
                patch("backend.app.options_bot.OPTIONS_ORDER_ACCEPT_TIMEOUT_SECONDS", 1.0),
                patch("backend.app.options_bot.OPTIONS_ORDER_FILL_TIMEOUT_SECONDS", 0.35),
            ):
                prog = asyncio.create_task(progress_order())
                final_status = await session._wait_for_order_execution(trade)
                await prog
            self.assertEqual(final_status, "Filled")

        asyncio.run(run())

    def test_approve_preflight_refreshes_stale_limit_and_refresh_endpoint_updates_quotes(self) -> None:
        async def run() -> None:
            exp = _future_exp(28)
            live_legs = [
                {"side": "BUY", "right": "P", "strike": "125.00", "bid": "8.55", "ask": "8.75", "mid": "8.65", "iv_pct": 63.0},
                {"side": "SELL", "right": "P", "strike": "120.00", "bid": "6.30", "ask": "6.50", "mid": "6.40", "iv_pct": 64.0},
            ]
            session = SimpleNamespace(
                connect=AsyncMock(),
                option_positions=AsyncMock(return_value=[]),
                cancel_bot_orders=AsyncMock(),
                quote_legs=AsyncMock(
                    return_value={
                        "legs": live_legs,
                        "spot_price": "124.85",
                        "quote_source": "ibkr_live",
                    }
                ),
                place_options_order=AsyncMock(),
                close=AsyncMock(),
            )
            manager = OptionsBotManager(
                rth_checker=lambda: True,
                session_factory=lambda: session,
                state_store=_make_store(),
            )
            user = SimpleNamespace(id="u-1", access_token="tok-1")
            manager._owner_id = "u-1"
            manager._access_token = "tok-1"
            manager._state["active_proposal"] = {
                "proposal_id": "prop-stale-nvda",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
                "symbol": "NVDA",
                "model": "gemini-test",
                "action": "propose_trade",
                "market_regime": "bearish",
                "confidence": 75,
                "thesis": "Bearish setup.",
                "key_risks": [],
                "earnings_warning": None,
                "market_context": {
                    "spot_price": "126.00",
                    "return_5d_pct": -1.0,
                    "return_20d_pct": -2.0,
                    "hv_20_pct": 35.0,
                    "atm_iv_pct": 55.0,
                    "expiration": exp,
                    "dte": 28,
                    "next_earnings_date": None,
                    "days_to_earnings": None,
                    "candidate_count": 1,
                },
                "candidate": {
                    "candidate_id": "NVDA-BEAR-PUT",
                    "strategy": "bear_put_spread",
                    "strategy_label": "Bear Put Debit Spread",
                    "structure": "debit",
                    "expiration": exp,
                    "dte": 28,
                    "legs": [
                        {"side": "BUY", "right": "P", "strike": "125.00", "bid": "7.90", "ask": "8.05", "mid": "7.98", "iv_pct": 63.0},
                        {"side": "SELL", "right": "P", "strike": "120.00", "bid": "6.00", "ask": "6.15", "mid": "6.08", "iv_pct": 64.0},
                    ],
                    "limit_price": "1.92",
                    "mid_price": "1.90",
                    "natural_price": "2.05",
                    "contracts": 1,
                    "max_loss_usd": "190.00",
                    "max_profit_usd": "310.00",
                    "breakeven_price": "123.10",
                },
                "max_loss_budget_usd": "300.00",
                "exit_rules": {"take_profit_pct": 40, "stop_loss_pct": 50, "min_dte_exit": 3},
            }

            with self.assertRaises(BrokerError) as err_ctx:
                await manager.approve_proposal(user, "prop-stale-nvda", limit_price=Decimal("1.92"))
            self.assertIn("Live IBKR quotes moved above your $1.92 limit", str(err_ctx.exception))
            session.place_options_order.assert_not_awaited()

            refreshed = await manager.snapshot()
            cand = refreshed["active_proposal"]["candidate"]
            self.assertEqual(cand["mid_price"], "2.25")
            self.assertEqual(cand["natural_price"], "2.45")
            self.assertEqual(cand["quote_source"], "ibkr_live")

            snap2 = await manager.refresh_proposal_quotes(user)
            self.assertEqual(snap2["active_proposal"]["candidate"]["natural_price"], "2.45")
            self.assertIn("Refreshed NVDA option quotes", snap2["audit_log"][0]["event"])

        asyncio.run(run())
