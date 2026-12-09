import asyncio
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from google import genai
from google.genai import types

from backend.app.agent import ModelSettings, RouteDecision, run_agent
from backend.app.auth import AuthenticatedUser, clear_auth_cache, require_authenticated_user
from backend.app.main import PortfolioService, app
from backend.app.providers import BrokerError, IBKRPaperBroker, fetch_finnhub_quote
from backend.app.research import (
    FinnhubResearchProvider,
    ResearchProviderError,
    _collect,
    _normalize_symbols,
    run_research,
)
from backend.app.supabase_store import WatchlistStoreError
from backend.app import watchlist as watchlist_module
from backend.app.watchlist import clear_watchlist_cache, get_watchlist, search_symbols


class PortfolioAndQuoteTests(unittest.TestCase):
    def test_demo_mode_is_rejected(self) -> None:
        with patch.dict(os.environ, {"IBKR_MODE": "demo"}):
            with self.assertRaises(RuntimeError):
                PortfolioService()

    def test_fetch_finnhub_quote_returns_live_price(self) -> None:
        now_ts = int(time.time())

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.params["symbol"], "MSFT")
            self.assertEqual(request.url.params["token"], "finnhub-key")
            return httpx.Response(
                200,
                json={
                    "c": 451.82,
                    "d": -1.15,
                    "dp": -0.25,
                    "h": 455.0,
                    "l": 449.5,
                    "o": 452.0,
                    "pc": 452.97,
                    "t": now_ts,
                },
            )

        async def run() -> dict[str, object]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await fetch_finnhub_quote("msft", "finnhub-key", client=client)

        quote = asyncio.run(run())
        self.assertEqual(quote["symbol"], "MSFT")
        self.assertEqual(quote["current_price"], 451.82)
        self.assertEqual(quote["change_pct"], -0.25)
        self.assertEqual(quote["currency"], "USD")
        self.assertEqual(quote["provider"], "Finnhub")
        self.assertIsNotNone(quote["observed_at"])

    def test_fetch_finnhub_quote_requires_api_key(self) -> None:
        with self.assertRaises(BrokerError):
            asyncio.run(fetch_finnhub_quote("MSFT", ""))

    def test_fetch_finnhub_quote_rejects_unrepresentable_source_timestamp(self) -> None:
        async def run() -> dict[str, object]:
            def handler(_: httpx.Request) -> httpx.Response:
                return httpx.Response(200, json={"c": 451.82, "t": 1e20})

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                return await fetch_finnhub_quote("MSFT", "finnhub-key", client=client)

        quote = asyncio.run(run())
        self.assertIsNone(quote["observed_at"])

    def test_tool_dispatch_rejects_order_tools_and_invalid_symbols(self) -> None:
        with patch.dict(os.environ, {"IBKR_MODE": "paper"}):
            service = PortfolioService()

        with self.assertRaises(ValueError):
            asyncio.run(service.execute_read_tool("place_order", {}))
        with self.assertRaises(ValueError):
            asyncio.run(
                service.execute_read_tool(
                    "get_historical_bars",
                    {"symbol": "../account"},
                )
            )
        with self.assertRaises(ValueError):
            asyncio.run(
                service.execute_read_tool(
                    "get_live_quote",
                    {"symbol": "../account"},
                )
            )

    def test_agent_routes_requests_and_exposes_only_read_tools(self) -> None:
        function_call = types.FunctionCall(name="get_live_quote", args={"symbol": "MSFT"})
        route_response = SimpleNamespace(
            parsed=RouteDecision(route="fast"),
            text='{"route":"fast"}',
        )
        tool_response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(function_call=function_call)],
                    )
                )
            ],
            text=None,
        )
        answer_response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text="MSFT is trading at $451.82 USD.")],
                    )
                )
            ],
            text="MSFT is trading at $451.82 USD.",
        )

        class FakeModels:
            def __init__(self) -> None:
                self.responses = [route_response, tool_response, answer_response]
                self.calls = []

            def generate_content(self, **kwargs: object) -> SimpleNamespace:
                self.calls.append(kwargs)
                return self.responses.pop(0)

        class FakeClient:
            def __init__(self) -> None:
                self.models = FakeModels()

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *args: object) -> None:
                pass

        fake_client = FakeClient()
        settings = ModelSettings(
            router="router-model",
            fast="fast-model",
            balanced="balanced-model",
            reasoning="reasoning-model",
            deep="deep-model",
        )
        mocked_quote = {
            "symbol": "MSFT",
            "current_price": 451.82,
            "currency": "USD",
            "observed_at": "2026-12-04T17:31:00+00:00",
            "provider": "Finnhub",
        }
        with (
            patch.dict(os.environ, {"IBKR_MODE": "paper", "FINNHUB_API_KEY": "finnhub-key"}),
            patch("backend.app.main.fetch_finnhub_quote", return_value=mocked_quote),
            patch.object(genai, "Client", return_value=fake_client),
        ):
            result = run_agent(
                "test-key",
                "What is the latest price of MSFT?",
                PortfolioService(),
                settings=settings,
            )

        self.assertEqual(result["answer"], "MSFT is trading at $451.82 USD.")
        self.assertEqual(result["model"], "fast-model")
        self.assertEqual(result["route"], "fast")
        tool_config = fake_client.models.calls[1]["config"]
        declarations = [
            declaration.name
            for tool in tool_config.tools
            for declaration in tool.function_declarations
        ]
        self.assertEqual(
            declarations,
            [
                "get_account_summary",
                "get_positions",
                "get_historical_bars",
                "get_live_quote",
                "get_company_news",
                "get_analyst_ratings",
                "get_company_fundamentals",
                "get_upcoming_earnings",
            ],
        )

    def test_execute_read_tool_dispatches_research_tools(self) -> None:
        mock_fundamentals = {
            "symbol": "MSFT",
            "name": "Microsoft Corporation",
            "trailing_pe": 23.4,
            "profit_margin_pct": 41.17,
        }
        mock_watchlist = [
            {
                "symbol": "MSFT",
                "name": "Microsoft Corporation",
                "currency": "USD",
                "price": 450.0,
                "consensus": "Buy",
                "analyst_count": 58,
                "ratings": {"strong_buy": 14, "buy": 41, "hold": 3, "sell": 0, "strong_sell": 0},
                "price_target": {"mean": 630.0, "high": 722.0, "low": 500.0},
                "upside_pct": 40.0,
                "status": "available",
            }
        ]
        with (
            patch.dict(os.environ, {"IBKR_MODE": "paper", "FINNHUB_API_KEY": "finnhub-key"}),
            patch("backend.app.main.get_company_fundamentals", return_value=mock_fundamentals),
            patch("backend.app.main.get_watchlist", return_value=mock_watchlist),
        ):
            service = PortfolioService()
            fund = asyncio.run(service.execute_read_tool("get_company_fundamentals", {"symbol": "MSFT"}))
            ratings = asyncio.run(service.execute_read_tool("get_analyst_ratings", {"symbol": "MSFT"}))

        self.assertEqual(fund["trailing_pe"], 23.4)
        self.assertEqual(ratings["analyst_count"], 58)
        self.assertEqual(ratings["consensus"], "Buy")

    def test_agent_passes_conversation_history(self) -> None:
        captured_contents: list[object] = []

        class FakeModels:
            def generate_content(self, **kwargs: object) -> SimpleNamespace:
                if kwargs["model"] == "router-model":
                    return SimpleNamespace(
                        parsed=RouteDecision(route="fast"),
                        text='{"route":"fast"}',
                    )
                captured_contents.extend(kwargs["contents"])
                return SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            content=types.Content(
                                role="model",
                                parts=[types.Part.from_text(text="MSFT P/E is 23.4.")],
                            )
                        )
                    ],
                    text="MSFT P/E is 23.4.",
                )

        class FakeClient:
            def __init__(self) -> None:
                self.models = FakeModels()

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *args: object) -> None:
                pass

        settings = ModelSettings(
            router="router-model",
            fast="fast-model",
            balanced="balanced-model",
            reasoning="reasoning-model",
            deep="deep-model",
        )
        with (
            patch.dict(os.environ, {"IBKR_MODE": "paper"}),
            patch.object(genai, "Client", return_value=FakeClient()),
        ):
            result = run_agent(
                "test-key",
                "What is its P/E?",
                PortfolioService(),
                settings=settings,
                history=[{"question": "Price of MSFT?", "answer": "MSFT is $450 USD."}],
            )

        self.assertEqual(result["answer"], "MSFT P/E is 23.4.")
        self.assertEqual(len(captured_contents), 3)
        self.assertEqual(captured_contents[0].parts[0].text, "Price of MSFT?")
        self.assertEqual(captured_contents[1].parts[0].text, "MSFT is $450 USD.")
        self.assertEqual(captured_contents[2].parts[0].text, "What is its P/E?")

    def test_agent_routes_deep_questions_to_deep_model(self) -> None:
        class FakeModels:
            def __init__(self) -> None:
                self.models = []

            def generate_content(self, **kwargs: object) -> SimpleNamespace:
                self.models.append(kwargs["model"])
                if kwargs["model"] == "router-model":
                    return SimpleNamespace(
                        parsed=RouteDecision(route="deep"),
                        text='{"route":"deep"}',
                    )
                return SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            content=types.Content(
                                role="model",
                                parts=[types.Part.from_text(text="Detailed analysis.")],
                            )
                        )
                    ],
                    text="Detailed analysis.",
                )

        class FakeClient:
            def __init__(self) -> None:
                self.models = FakeModels()

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *args: object) -> None:
                pass

        fake_client = FakeClient()
        settings = ModelSettings(
            router="router-model",
            fast="fast-model",
            balanced="balanced-model",
            reasoning="reasoning-model",
            deep="deep-model",
        )
        with (
            patch.dict(os.environ, {"IBKR_MODE": "paper"}),
            patch.object(genai, "Client", return_value=fake_client),
        ):
            result = run_agent(
                "test-key",
                "Deeply analyze portfolio concentration risk",
                PortfolioService(),
                settings=settings,
            )

        self.assertEqual(result["route"], "deep")
        self.assertEqual(result["model"], "deep-model")
        self.assertEqual(fake_client.models.models, ["router-model", "deep-model"])


def _fake_user() -> AuthenticatedUser:
    return AuthenticatedUser(
        id="user-1",
        email="owner@example.com",
        access_token="test-access-token",
    )


class AssistantEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        app.dependency_overrides[require_authenticated_user] = _fake_user

    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def test_assistant_returns_answer_and_selected_model(self) -> None:
        expected = {
            "answer": "Your account summary is ready.",
            "model": "gemini-3.5-flash-lite",
            "route": "fast",
        }
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "test-key"}),
            patch("backend.app.main.run_agent", return_value=expected),
        ):
            response = TestClient(app).post(
                "/api/assistant",
                json={"question": "Summarize my account"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)


class ResearchEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        app.dependency_overrides[require_authenticated_user] = _fake_user

    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def test_research_requires_both_server_side_provider_keys(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            response = TestClient(app).post(
                "/api/research",
                json={"question": "Research Apple", "symbols": ["AAPL"]},
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("GOOGLE_API_KEY", response.json()["detail"])
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "google-test-key"}, clear=True),
            TestClient(app) as client,
        ):
            response = client.post(
                "/api/research",
                json={"question": "Research Apple", "symbols": ["AAPL"]},
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("FINNHUB_API_KEY", response.json()["detail"])

    def test_research_returns_structured_brief(self) -> None:
        expected = {
            "question": "Research Apple",
            "symbols": ["AAPL"],
            "generated_at": "2026-01-01T00:00:00+00:00",
            "summary": "A neutral research summary.",
            "sections": {
                "news": [],
                "market_signals": [],
                "analyst_ratings": [],
                "upcoming_catalysts": [],
            },
            "model": "research-model",
        }
        with (
            patch.dict(
                os.environ,
                {"GOOGLE_API_KEY": "google-test-key", "FINNHUB_API_KEY": "finnhub-test-key"},
            ),
            patch("backend.app.main.run_research", return_value=expected) as run,
        ):
            response = TestClient(app).post(
                "/api/research",
                json={"question": "Research Apple", "symbols": ["AAPL"]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)
        run.assert_awaited_once_with(
            "google-test-key",
            "finnhub-test-key",
            "Research Apple",
            ["AAPL"],
        )

    def test_research_rejects_blank_question_and_invalid_symbol(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"GOOGLE_API_KEY": "google-test-key", "FINNHUB_API_KEY": "finnhub-test-key"},
            ),
            TestClient(app) as client,
        ):
            blank = client.post(
                "/api/research",
                json={"question": " ", "symbols": ["AAPL"]},
            )
            invalid_symbol = client.post(
                "/api/research",
                json={"question": "Research this", "symbols": ["../account"]},
            )

        self.assertEqual(blank.status_code, 422)
        self.assertEqual(invalid_symbol.status_code, 422)


class FinnhubResearchProviderTests(unittest.TestCase):
    def test_run_research_coordinates_all_specialists(self) -> None:
        now = int(time.time())

        class FakeModels:
            def __init__(self) -> None:
                self.calls = []

            def generate_content(self, **kwargs: object) -> SimpleNamespace:
                self.calls.append(kwargs)
                return SimpleNamespace(text="A neutral summary from current source data.")

        class FakeClient:
            def __init__(self) -> None:
                self.models = FakeModels()

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *args: object) -> None:
                pass

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/company-news"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "headline": "Current company news",
                            "url": "https://example.com/news",
                            "datetime": now,
                        }
                    ],
                )
            if request.url.path.endswith("/quote"):
                return httpx.Response(200, json={"c": 100, "t": now})
            if request.url.path.endswith("/stock/candle"):
                return httpx.Response(
                    200,
                    json={"s": "no_data", "c": [], "v": [], "t": []},
                )
            if request.url.path.endswith("/stock/recommendation"):
                return httpx.Response(200, json=[])
            return httpx.Response(200, json={"earningsCalendar": []})

        fake_model_client = FakeClient()
        mock_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        with (
            patch(
                "backend.app.research.genai.Client",
                return_value=fake_model_client,
            ),
            patch(
                "backend.app.research.httpx.AsyncClient",
                return_value=mock_http_client,
            ),
        ):
            result = asyncio.run(
                run_research(
                    "google-test-key",
                    "finnhub-test-key",
                    "Research Apple",
                    ["AAPL"],
                )
            )
        asyncio.run(mock_http_client.aclose())

        self.assertEqual(result["symbols"], ["AAPL"])
        self.assertIn("A neutral summary", result["summary"])
        self.assertEqual(
            set(result["sections"]),
            {"news", "market_signals", "analyst_ratings", "upcoming_catalysts"},
        )
        self.assertEqual(result["sections"]["news"][0]["status"], "available")
        self.assertEqual(result["sections"]["market_signals"][0]["current_price"], 100)
        self.assertEqual(len(fake_model_client.models.calls), 1)

    def test_news_includes_original_url_and_published_timestamp(self) -> None:
        now = int(time.time())

        async def run() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                self.assertEqual(request.url.params["symbol"], "AAPL")
                return httpx.Response(
                    200,
                    json=[
                        {
                            "headline": "Company update",
                            "summary": "Reported update.",
                            "source": "Example News",
                            "url": "https://example.com/article",
                            "datetime": now,
                        }
                    ],
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                provider = FinnhubResearchProvider(client, "test-key")
                return await provider.news("AAPL")

        result = asyncio.run(run())
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["freshness"], "fresh")
        self.assertEqual(
            result["items"][0]["source_url"],
            "https://example.com/article",
        )
        self.assertIsNotNone(result["items"][0]["published_at"])
        self.assertNotIn("test-key", result["source_url"])

    def test_market_signals_calculate_volume_and_map_from_parameter(self) -> None:
        now = int(time.time())
        timestamps = list(range(now - 22 * 86400, now, 86400))[-21:]
        candles = {
            "s": "ok",
            "t": timestamps,
            "c": [100 + index for index in range(21)],
            "v": [100] * 20 + [200],
        }

        async def run() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/quote"):
                    return httpx.Response(
                        200,
                        json={"c": 120, "d": 1, "dp": 0.84, "t": now},
                    )
                self.assertLess(int(request.url.params["from"]), timestamps[0])
                self.assertNotIn("_from", request.url.params)
                return httpx.Response(200, json=candles)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                provider = FinnhubResearchProvider(client, "test-key")
                return await provider.market_signals("AAPL")

        result = asyncio.run(run())
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["latest_volume_vs_20_day_average"], 2)
        self.assertAlmostEqual(result["latest_daily_return_pct"], 1 / 119 * 100)

    def test_market_signals_falls_back_to_yahoo_when_candles_403(self) -> None:
        now = int(time.time())
        yahoo_candles = [
            (float(now - (21 - idx) * 86400), float(100 + idx), float(100 if idx < 20 else 250))
            for idx in range(21)
        ]

        async def run() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/quote"):
                    return httpx.Response(200, json={"c": 120, "d": 1, "dp": 0.84, "t": now})
                return httpx.Response(403, json={"error": "You don't have access to this resource."})

            with patch("backend.app.research._yahoo_candles", return_value=yahoo_candles):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as client:
                    provider = FinnhubResearchProvider(client, "test-key")
                    return await provider.market_signals("AAPL")

        result = asyncio.run(run())
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["current_price"], 120)
        self.assertEqual(result["latest_volume_vs_20_day_average"], 2.5)
        self.assertAlmostEqual(result["latest_daily_return_pct"], 1 / 119 * 100)

    def test_analyst_trends_and_earnings_catalysts_include_source_metadata(self) -> None:
        async def run() -> tuple[dict[str, object], dict[str, object]]:
            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/stock/recommendation"):
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "period": datetime.now(timezone.utc)
                                .date()
                                .replace(day=1)
                                .isoformat(),
                                "strongBuy": 2,
                                "buy": 3,
                                "hold": 1,
                                "sell": 0,
                                "strongSell": 0,
                            }
                        ],
                    )
                return httpx.Response(
                    200,
                    json={
                        "earningsCalendar": [
                            {
                                "symbol": "AAPL",
                                "date": (
                                    datetime.now(timezone.utc).date()
                                    + timedelta(days=10)
                                ).isoformat(),
                                "hour": "amc",
                                "quarter": 4,
                                "year": 2026,
                                "epsEstimate": 2.5,
                                "revenueEstimate": 1000000,
                            }
                        ]
                    },
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                provider = FinnhubResearchProvider(client, "test-key")
                return (
                    await provider.analyst_ratings("AAPL"),
                    await provider.upcoming_catalysts("AAPL"),
                )

        analyst, catalysts = asyncio.run(run())
        self.assertEqual(analyst["status"], "available")
        self.assertEqual(analyst["ratings"][0]["strong_buy"], 2)
        self.assertIsNotNone(analyst["observed_at"])
        self.assertEqual(
            catalysts["events"][0]["date"],
            (datetime.now(timezone.utc).date() + timedelta(days=10)).isoformat(),
        )
        self.assertIn("earnings", catalysts["scope"].lower())
        self.assertIsNotNone(catalysts["retrieved_at"])

    def test_provider_failure_is_reported_for_its_section(self) -> None:
        async def run() -> dict[str, object]:
            def handler(_: httpx.Request) -> httpx.Response:
                return httpx.Response(401)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                provider = FinnhubResearchProvider(client, "bad-key")
                return (await _collect(provider, provider.news, "news", ["AAPL"]))[0]

        result = asyncio.run(run())
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["category"], "news")
        self.assertIn("HTTP 401", result["error"])

    def test_symbols_are_normalized_deduplicated_and_validated(self) -> None:
        self.assertEqual(_normalize_symbols([" aapl ", "AAPL", "msft"]), ["AAPL", "MSFT"])
        with self.assertRaises(ValueError):
            _normalize_symbols(["../account"])


class IBKRPaperBrokerTests(unittest.TestCase):
    def test_account_summary_uses_async_read_only_connection(self) -> None:
        requested: dict[str, object] = {}

        class FakeIB:
            async def connectAsync(self, host: str, port: int, **kwargs: object) -> None:
                requested.update(host=host, port=port, **kwargs)

            def managedAccounts(self) -> list[str]:
                return ["DU123456"]

            async def reqAccountUpdatesAsync(self, account: str) -> None:
                requested["account_updates"] = account

            async def accountSummaryAsync(
                self, account: str
            ) -> list[SimpleNamespace]:
                return [
                    SimpleNamespace(
                        account=account,
                        tag="NetLiquidation",
                        value="12000",
                        currency="BASE",
                    ),
                    SimpleNamespace(
                        account=account,
                        tag="TotalCashValue",
                        value="3000",
                        currency="BASE",
                    ),
                    SimpleNamespace(
                        account=account,
                        tag="AvailableFunds",
                        value="6000",
                        currency="BASE",
                    ),
                ]

            def accountValues(self, account: str) -> list[SimpleNamespace]:
                return [SimpleNamespace(tag="Currency", value="USD")]

            def isConnected(self) -> bool:
                return True

            def disconnect(self) -> None:
                requested["disconnected"] = True

        broker = IBKRPaperBroker("127.0.0.1", 7497, 7)
        original_ib = __import__("ib_async").IB
        __import__("ib_async").IB = FakeIB
        try:
            summary = asyncio.run(broker.get_account_summary())
        finally:
            __import__("ib_async").IB = original_ib

        self.assertEqual(summary["net_liquidation"], 12000)
        self.assertEqual(summary["currency"], "USD")
        self.assertIsNone(summary["daily_pnl"])
        self.assertTrue(requested["readonly"])
        self.assertNotIn("account_updates", requested)
        self.assertTrue(requested["disconnected"])

    def test_account_summary_derives_currency_from_summary_and_full_available_funds(self) -> None:
        class FakeIB:
            async def connectAsync(self, host: str, port: int, **kwargs: object) -> None:
                pass

            def managedAccounts(self) -> list[str]:
                return ["DUR334173"]

            async def accountSummaryAsync(self, account: str) -> list[SimpleNamespace]:
                return [
                    SimpleNamespace(
                        account=account,
                        tag="NetLiquidation",
                        value="1002696.39",
                        currency="USD",
                    ),
                    SimpleNamespace(
                        account=account,
                        tag="TotalCashValue",
                        value="1002509.93",
                        currency="USD",
                    ),
                    SimpleNamespace(
                        account=account,
                        tag="FullAvailableFunds",
                        value="1002509.93",
                        currency="USD",
                    ),
                ]

            def accountValues(self, _account: str) -> list[SimpleNamespace]:
                return []

            def isConnected(self) -> bool:
                return True

            def disconnect(self) -> None:
                pass

        broker = IBKRPaperBroker("127.0.0.1", 4002, 25)
        original_ib = __import__("ib_async").IB
        __import__("ib_async").IB = FakeIB
        try:
            summary = asyncio.run(broker.get_account_summary())
        finally:
            __import__("ib_async").IB = original_ib

        self.assertEqual(summary["net_liquidation"], 1002696.39)
        self.assertEqual(summary["cash"], 1002509.93)
        self.assertEqual(summary["buying_power"], 1002509.93)
        self.assertEqual(summary["currency"], "USD")

    def test_connect_failure_always_calls_disconnect_even_when_not_connected(self) -> None:
        disconnected = {"called": False}

        class FailingIB:
            async def connectAsync(self, _host: str, _port: int, **_kwargs: object) -> None:
                raise ConnectionError("connect failed mid-handshake")

            def isConnected(self) -> bool:
                return False

            def disconnect(self) -> None:
                disconnected["called"] = True

        broker = IBKRPaperBroker("127.0.0.1", 4002, 25)
        original_ib = __import__("ib_async").IB
        __import__("ib_async").IB = FailingIB
        try:
            with self.assertRaises(BrokerError):
                asyncio.run(broker.get_account_summary())
        finally:
            __import__("ib_async").IB = original_ib

        self.assertTrue(disconnected["called"])


class WatchlistTests(unittest.TestCase):
    def setUp(self) -> None:
        app.dependency_overrides[require_authenticated_user] = _fake_user
        self._temp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = watchlist_module.CACHE_DB_PATH
        watchlist_module.CACHE_DB_PATH = Path(self._temp_dir.name) / "watchlist.db"
        clear_watchlist_cache()

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        clear_watchlist_cache()
        watchlist_module.CACHE_DB_PATH = self._orig_db_path
        self._temp_dir.cleanup()

    def test_sqlite_cache_persists_across_memory_reset(self) -> None:
        mock_yahoo = {
            "name": "HSBC Holdings plc",
            "exchange": "LSE",
            "currency": "GBp",
            "price": 1278.2,
            "change": -13.8,
            "change_pct": -1.07,
            "observed_at": "2026-12-04T16:35:00+00:00",
            "price_target": {"mean": 1516.0, "high": 1867.0, "low": 821.0},
            "analyst_count": 17,
            "ratings": {
                "strong_buy": 2,
                "buy": 4,
                "hold": 10,
                "sell": 0,
                "strong_sell": 1,
                "period": "0m",
            },
        }
        with patch(
            "backend.app.watchlist._yahoo_snapshot", return_value=mock_yahoo
        ) as yf_mock:
            first = asyncio.run(get_watchlist(["HSBA.L"], "finnhub-key"))
            self.assertEqual(yf_mock.call_count, 1)

            # Simulate process restart: wipe RAM cache, keep SQLite file.
            watchlist_module._cache.clear()
            second = asyncio.run(get_watchlist(["HSBA.L"], "finnhub-key"))
            self.assertEqual(yf_mock.call_count, 1)
            self.assertEqual(second[0]["price"], first[0]["price"])
            self.assertEqual(second[0]["analyst_count"], 17)

    def test_us_symbol_combines_finnhub_and_yahoo_targets(self) -> None:
        mock_quote = {
            "symbol": "AAPL",
            "current_price": 200.0,
            "change": 2.5,
            "change_pct": 1.26,
            "observed_at": "2026-12-04T17:30:00+00:00",
            "currency": "USD",
            "provider": "Finnhub",
        }
        mock_profile = {
            "name": "Apple Inc.",
            "exchange": "NASDAQ",
            "currency": "USD",
        }
        mock_ratings = [
            {
                "period": "2026-12-01",
                "strongBuy": 12,
                "buy": 21,
                "hold": 13,
                "sell": 3,
                "strongSell": 2,
            }
        ]
        mock_yahoo = {
            "name": "Apple Inc.",
            "exchange": "NMS",
            "currency": "USD",
            "price": 200.0,
            "change": 2.5,
            "change_pct": 1.26,
            "observed_at": None,
            "price_target": {"mean": 250.0, "high": 300.0, "low": 180.0},
            "analyst_count": 38,
            "ratings": None,
        }

        async def fake_finnhub_get(
            _client: object, path: str, _key: str, **_params: object
        ) -> object:
            if path == "stock/profile2":
                return mock_profile
            if path == "stock/recommendation":
                return mock_ratings
            return {}

        with (
            patch("backend.app.watchlist.fetch_finnhub_quote", return_value=mock_quote),
            patch("backend.app.watchlist._finnhub_get", side_effect=fake_finnhub_get),
            patch("backend.app.watchlist._yahoo_snapshot", return_value=mock_yahoo),
        ):
            items = asyncio.run(get_watchlist(["AAPL"], "finnhub-key"))

        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["status"], "available")
        self.assertEqual(item["symbol"], "AAPL")
        self.assertEqual(item["name"], "Apple Inc.")
        self.assertEqual(item["price"], 200.0)
        self.assertEqual(item["consensus"], "Buy")
        self.assertEqual(item["upside_pct"], 25.0)
        self.assertEqual(item["analyst_count"], 51)

    def test_us_symbol_prefers_yahoo_ratings_and_matches_rating_sum(self) -> None:
        mock_quote = {
            "symbol": "MSFT",
            "current_price": 450.0,
            "change": -15.0,
            "change_pct": -3.23,
            "observed_at": "2026-12-04T17:30:00+00:00",
            "currency": "USD",
            "provider": "Finnhub",
        }
        mock_profile = {
            "name": "Microsoft Corporation",
            "exchange": "NASDAQ",
            "currency": "USD",
        }
        mock_yahoo = {
            "name": "Microsoft Corporation",
            "exchange": "NMS",
            "currency": "USD",
            "price": 450.0,
            "change": -15.0,
            "change_pct": -3.23,
            "observed_at": None,
            "price_target": {"mean": 630.0, "high": 722.0, "low": 500.0},
            "analyst_count": 54,
            "ratings": {
                "strong_buy": 14,
                "buy": 41,
                "hold": 3,
                "sell": 0,
                "strong_sell": 0,
                "period": "0m",
            },
        }
        called_paths: list[str] = []

        async def fake_finnhub_get(
            _client: object, path: str, _key: str, **_params: object
        ) -> object:
            called_paths.append(path)
            if path == "stock/profile2":
                return mock_profile
            return {}

        with (
            patch("backend.app.watchlist.fetch_finnhub_quote", return_value=mock_quote),
            patch("backend.app.watchlist._finnhub_get", side_effect=fake_finnhub_get),
            patch("backend.app.watchlist._yahoo_snapshot", return_value=mock_yahoo),
        ):
            items = asyncio.run(get_watchlist(["MSFT"], "finnhub-key"))

        item = items[0]
        self.assertEqual(item["analyst_count"], 58)
        self.assertEqual(item["consensus"], "Buy")
        self.assertNotIn("stock/recommendation", called_paths)

    def test_non_us_symbol_uses_yahoo_only(self) -> None:
        mock_yahoo = {
            "name": "HSBC Holdings plc",
            "exchange": "LSE",
            "currency": "GBp",
            "price": 1200.0,
            "change": -12.0,
            "change_pct": -0.99,
            "observed_at": "2026-12-04T16:35:00+00:00",
            "price_target": {"mean": 1440.0, "high": 1600.0, "low": 1000.0},
            "analyst_count": 17,
            "ratings": {
                "strong_buy": 2,
                "buy": 4,
                "hold": 10,
                "sell": 0,
                "strong_sell": 1,
                "period": "0m",
            },
        }
        with (
            patch("backend.app.watchlist._yahoo_snapshot", return_value=mock_yahoo) as yf_mock,
            patch("backend.app.watchlist.fetch_finnhub_quote") as fh_mock,
        ):
            items = asyncio.run(get_watchlist(["HSBA.L"], "finnhub-key"))

        yf_mock.assert_called_once_with("HSBA.L")
        fh_mock.assert_not_called()
        item = items[0]
        self.assertEqual(item["status"], "available")
        self.assertEqual(item["currency"], "GBp")
        self.assertEqual(item["price"], 1200.0)
        self.assertEqual(item["upside_pct"], 20.0)
        self.assertEqual(item["consensus"], "Hold")

    def test_partial_failure_returns_unavailable_for_failed_symbol_only(self) -> None:
        mock_yahoo = {
            "name": "HSBC Holdings plc",
            "exchange": "LSE",
            "currency": "GBp",
            "price": 1200.0,
            "change": 0.0,
            "change_pct": 0.0,
            "observed_at": None,
            "price_target": None,
            "analyst_count": None,
            "ratings": None,
        }
        with (
            patch(
                "backend.app.watchlist.fetch_finnhub_quote",
                side_effect=BrokerError("Quote unavailable"),
            ),
            patch("backend.app.watchlist._yahoo_snapshot", return_value=mock_yahoo),
        ):
            items = asyncio.run(get_watchlist(["BAD", "HSBA.L"], "finnhub-key"))

        self.assertEqual(items[0]["symbol"], "BAD")
        self.assertEqual(items[0]["status"], "unavailable")
        self.assertEqual(items[1]["symbol"], "HSBA.L")
        self.assertEqual(items[1]["status"], "available")

    def test_watchlist_endpoint_validates_symbols_and_limit(self) -> None:
        with patch.dict(os.environ, {"FINNHUB_API_KEY": "finnhub-key"}):
            client = TestClient(app)
            bad_symbol = client.get("/api/watchlist?symbols=../bad")
            too_many = client.get(
                "/api/watchlist?symbols=" + ",".join(f"SYM{i}" for i in range(31))
            )

        self.assertEqual(bad_symbol.status_code, 422)
        self.assertEqual(too_many.status_code, 422)

    def test_search_endpoint_filters_allowed_types(self) -> None:
        fake_payload = {
            "result": [
                {"symbol": "HSBC", "description": "HSBC ADR", "type": "ADR"},
                {"symbol": "HSBA.L", "description": "HSBC Holdings", "type": "Common Stock"},
                {"symbol": "HSBC.OPT", "description": "Option", "type": "Option"},
            ]
        }

        async def fake_finnhub_get(*_args: object, **_kwargs: object) -> object:
            return fake_payload

        with (
            patch.dict(os.environ, {"FINNHUB_API_KEY": "finnhub-key"}),
            patch("backend.app.watchlist._finnhub_get", side_effect=fake_finnhub_get),
        ):
            response = TestClient(app).get("/api/symbols/search?q=hsbc")
            results_direct = asyncio.run(search_symbols("hsbc", "finnhub-key"))

        self.assertEqual(response.status_code, 200)
        results = response.json()["results"]
        self.assertEqual([r["symbol"] for r in results], ["HSBC", "HSBA.L"])
        self.assertEqual(len(results_direct), 2)


class AuthSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        app.dependency_overrides.clear()
        clear_auth_cache()

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        clear_auth_cache()

    def test_health_is_public_with_security_headers(self) -> None:
        response = TestClient(app).get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")

    def test_all_protected_endpoints_reject_missing_auth(self) -> None:
        env = {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_ANON_KEY": "anon-key",
            "ALLOWED_EMAILS": "owner@example.com",
        }
        with patch.dict(os.environ, env):
            client = TestClient(app)
            checks = [
                client.get("/api/dashboard"),
                client.get("/api/watchlist?symbols=AAPL"),
                client.get("/api/watchlist/symbols"),
                client.put("/api/watchlist/symbols", json={"symbols": ["AAPL"]}),
                client.get("/api/symbols/search?q=aapl"),
                client.get("/api/market/AAPL/quote"),
                client.get("/api/market/AAPL/history"),
                client.post("/api/assistant", json={"question": "Price of AAPL?"}),
                client.post("/api/research", json={"question": "Research AAPL", "symbols": ["AAPL"]}),
                client.get("/api/bot/status"),
                client.get("/api/bot/grid-preview?symbol=MSFT"),
                client.get("/api/bot/events"),
                client.post("/api/bot/start", json={}),
                client.post("/api/bot/stop"),
                client.get("/api/options-bot/status"),
                client.post("/api/options-bot/analyze", json={}),
                client.post("/api/options-bot/approve", json={"proposal_id": "12345678"}),
                client.post("/api/options-bot/dismiss"),
                client.post("/api/options-bot/monitor/start"),
                client.post("/api/options-bot/monitor/stop"),
            ]
        for res in checks:
            self.assertEqual(res.status_code, 401, f"Expected 401 for {res.request.url}")

    def test_rejects_non_allowlisted_user_with_403_and_invalid_token_with_401(self) -> None:
        env = {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_ANON_KEY": "anon-key",
            "ALLOWED_EMAILS": "owner@example.com",
        }

        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization")
            if auth == "Bearer bad-token":
                return httpx.Response(401, json={"error": "invalid"})
            if auth == "Bearer stranger-token":
                return httpx.Response(
                    200,
                    json={
                        "id": "u-stranger",
                        "email": "attacker@evil.com",
                        "email_confirmed_at": "2026-12-01T00:00:00Z",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "u-owner",
                    "email": "owner@example.com",
                    "email_confirmed_at": "2026-12-01T00:00:00Z",
                },
            )

        real_async_client = httpx.AsyncClient

        class FakeAsyncClient:
            def __init__(self, *args: object, **kwargs: object) -> None:
                self._inner = real_async_client(transport=httpx.MockTransport(handler))

            async def __aenter__(self) -> httpx.AsyncClient:
                return await self._inner.__aenter__()

            async def __aexit__(self, *args: object) -> None:
                await self._inner.__aexit__(*args)

        with (
            patch.dict(os.environ, env),
            patch("backend.app.auth.httpx.AsyncClient", FakeAsyncClient),
        ):
            client = TestClient(app)
            bad_res = client.get(
                "/api/watchlist/symbols",
                headers={"Authorization": "Bearer bad-token"},
            )
            stranger_res = client.get(
                "/api/watchlist/symbols",
                headers={"Authorization": "Bearer stranger-token"},
            )
            owner_res = client.get(
                "/api/watchlist/symbols",
                headers={"Authorization": "Bearer owner-token"},
            )

        self.assertEqual(bad_res.status_code, 401)
        self.assertEqual(stranger_res.status_code, 403)
        self.assertEqual(owner_res.status_code, 200)
        self.assertIn("NVDA", owner_res.json()["symbols"])

    def test_watchlist_symbols_put_validates_and_saves(self) -> None:
        app.dependency_overrides[require_authenticated_user] = _fake_user
        with patch(
            "backend.app.main.save_user_watchlist_symbols",
            return_value=["AAPL", "HSBA.L"],
        ) as save_mock:
            client = TestClient(app)
            bad = client.put("/api/watchlist/symbols", json={"symbols": ["../bad"]})
            ok = client.put("/api/watchlist/symbols", json={"symbols": ["aapl", "hsba.l"]})

        self.assertEqual(bad.status_code, 422)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json(), {"symbols": ["AAPL", "HSBA.L"]})
        save_mock.assert_awaited_once()

    def test_grid_preview_endpoint_returns_atr_grid_when_authenticated(self) -> None:
        app.dependency_overrides[require_authenticated_user] = _fake_user
        mock_preview = {
            "symbol": "AAPL",
            "source": "Yahoo Finance",
            "current_price": "200.00",
            "atr_14": "4.00",
            "lower_price": "190.00",
            "upper_price": "210.00",
            "grid_step": "4.00",
            "stop_loss_price": "186.00",
            "grid_levels": 6,
            "levels": ["190.00", "194.00", "198.00", "202.00", "206.00", "210.00"],
        }
        try:
            with patch(
                "backend.app.main.preview_auto_grid",
                new=AsyncMock(return_value=mock_preview),
            ):
                res = TestClient(app).get("/api/bot/grid-preview?symbol=AAPL&grid_levels=6")
        finally:
            app.dependency_overrides.clear()

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["symbol"], "AAPL")
        self.assertEqual(res.json()["grid_levels"], 6)

    def test_paper_only_enforcement_rejects_live_port_and_non_du_account(self) -> None:
        live_port_broker = IBKRPaperBroker("127.0.0.1", 7496, 19)
        with patch.dict(os.environ, {"IBKR_MODE": "paper"}):
            with self.assertRaises(BrokerError):
                asyncio.run(live_port_broker.get_account_summary())

        class MixedAccountIB:
            async def connectAsync(self, *_args: object, **_kwargs: object) -> None:
                return None

            def managedAccounts(self) -> list[str]:
                return ["U123456"]

            def isConnected(self) -> bool:
                return True

            def disconnect(self) -> None:
                return None

        paper_broker = IBKRPaperBroker("127.0.0.1", 4002, 19)
        original_ib = __import__("ib_async").IB
        __import__("ib_async").IB = MixedAccountIB
        try:
            with patch.dict(os.environ, {"IBKR_MODE": "paper"}):
                with self.assertRaises(BrokerError):
                    asyncio.run(paper_broker.get_account_summary())
        finally:
            __import__("ib_async").IB = original_ib

    def test_cross_event_loop_ibkr_broker_reads_succeed_cleanly(self) -> None:
        class FakeIB:
            async def connectAsync(self, *_args: object, **_kwargs: object) -> None:
                return None

            def managedAccounts(self) -> list[str]:
                return ["DU123456"]

            async def accountSummaryAsync(self, account: str) -> list[SimpleNamespace]:
                return [
                    SimpleNamespace(account=account, tag="NetLiquidation", value="50000", currency="USD"),
                    SimpleNamespace(account=account, tag="TotalCashValue", value="50000", currency="USD"),
                    SimpleNamespace(account=account, tag="AvailableFunds", value="50000", currency="USD"),
                ]

            def accountValues(self, _account: str) -> list[SimpleNamespace]:
                return []

            def isConnected(self) -> bool:
                return True

            def disconnect(self) -> None:
                return None

        broker = IBKRPaperBroker("127.0.0.1", 4002, 19)
        original_ib = __import__("ib_async").IB
        __import__("ib_async").IB = FakeIB
        try:
            first = asyncio.run(broker.get_account_summary())
            second = asyncio.run(broker.get_account_summary())
        finally:
            __import__("ib_async").IB = original_ib
        self.assertEqual(first["net_liquidation"], 50000.0)
        self.assertEqual(second["net_liquidation"], 50000.0)

    def test_dashboard_recalculates_unrealized_pnl_daily_pnl_and_preserves_options(self) -> None:
        async def run() -> dict[str, object]:
            with patch.dict(os.environ, {"IBKR_MODE": "paper", "FINNHUB_API_KEY": "fh-key"}):
                service = PortfolioService()
                service.broker = SimpleNamespace(
                    get_account_and_positions=AsyncMock(
                        return_value=(
                            {
                                "net_liquidation": 100000.0,
                                "cash": 90000.0,
                                "buying_power": 90000.0,
                                "daily_pnl": None,
                                "unrealized_pnl": 50.0,
                                "currency": "USD",
                            },
                            [
                                {
                                    "symbol": "MSFT",
                                    "name": "MSFT",
                                    "sec_type": "STK",
                                    "quantity": 10.0,
                                    "avg_cost": 440.0,
                                    "market_price": 445.0,
                                    "market_value": 4450.0,
                                    "unrealized_pnl": 50.0,  # stale IBKR PnL
                                    "change_pct": None,
                                },
                                {
                                    "symbol": "NVDA",
                                    "name": "NVDA 20270108 125P",
                                    "sec_type": "OPT",
                                    "quantity": 1.0,
                                    "avg_cost": 185.0,
                                    "market_price": 1.67,
                                    "market_value": 167.0,
                                    "unrealized_pnl": -18.0,
                                    "change_pct": None,
                                },
                            ],
                        )
                    ),
                    get_history=AsyncMock(return_value=[{"date": "Dec 09", "value": 450.0}]),
                )
                with patch(
                    "backend.app.main.fetch_finnhub_quote",
                    new=AsyncMock(
                        return_value={
                            "symbol": "MSFT",
                            "current_price": 452.0,
                            "change": 3.5,
                            "change_pct": 0.78,
                        }
                    ),
                ):
                    return await service.dashboard()

        dash = asyncio.run(run())
        self.assertEqual(dash["account"]["daily_pnl"], 35.0)
        msft = next(p for p in dash["positions"] if p["symbol"] == "MSFT")
        nvda_opt = next(p for p in dash["positions"] if p["symbol"] == "NVDA")
        self.assertEqual(msft["unrealized_pnl"], 120.0)
        self.assertEqual(nvda_opt["sec_type"], "OPT")
        self.assertEqual(nvda_opt["market_value"], 167.0)

    def test_fundamentals_scales_dividend_yield_and_watchlist_handles_empty_and_errors(self) -> None:
        fake_ticker = SimpleNamespace(
            info={
                "longName": "Microsoft Corporation",
                "dividendYield": 0.0072,
                "profitMargins": 0.35,
            }
        )
        with patch("yfinance.Ticker", return_value=fake_ticker):
            fund = watchlist_module._yahoo_fundamentals("MSFT")
        self.assertEqual(fund["dividend_yield_pct"], 0.72)

        app.dependency_overrides[require_authenticated_user] = _fake_user
        try:
            with patch(
                "backend.app.main.save_user_watchlist_symbols",
                new=AsyncMock(return_value=[]),
            ):
                ok_empty = TestClient(app).put("/api/watchlist/symbols", json={"symbols": []})
            self.assertEqual(ok_empty.status_code, 200)
            self.assertEqual(ok_empty.json(), {"symbols": []})

            with patch(
                "backend.app.main.save_user_watchlist_symbols",
                new=AsyncMock(side_effect=WatchlistStoreError("Supabase error")),
            ):
                err_res = TestClient(app).put("/api/watchlist/symbols", json={"symbols": ["MSFT"]})
            self.assertEqual(err_res.status_code, 503)
        finally:
            app.dependency_overrides.clear()
