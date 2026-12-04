import asyncio
import time
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from google import genai
from google.genai import types

from backend.app.agent import ModelSettings, RouteDecision, _format_live_quotes, run_agent
from backend.app.main import PortfolioService, app
from backend.app.providers import DemoBroker, IBKRPaperBroker
from backend.app.research import (
    FinnhubResearchProvider,
    ResearchProviderError,
    _collect,
    _normalize_symbols,
    run_live_quote,
    run_research,
)


class DemoBrokerTests(unittest.TestCase):
    def test_demo_data_and_history_are_read_only(self) -> None:
        broker = DemoBroker()
        account = asyncio.run(broker.get_account_summary())
        positions = asyncio.run(broker.get_positions())
        bars = asyncio.run(broker.get_history("AAPL"))

        self.assertEqual(len(positions), 5)
        self.assertEqual(account["currency"], "USD")
        self.assertEqual(bars, [])

    def test_demo_assistant_tools_label_simulated_values_and_withhold_history(self) -> None:
        service = PortfolioService()

        account = asyncio.run(service.execute_read_tool("get_account_summary", {}))
        positions = asyncio.run(service.execute_read_tool("get_positions", {}))
        history = asyncio.run(
            service.execute_read_tool("get_historical_bars", {"symbol": "NVDA"})
        )

        self.assertEqual(account["data_mode"], "demo")
        self.assertIn("not live market data", account["data_provenance"])
        self.assertEqual(positions["data_mode"], "demo")
        for position in positions["positions"]:
            self.assertNotIn("market_price", position)
            self.assertNotIn("market_value", position)
        self.assertEqual(history["status"], "unavailable")
        self.assertEqual(history["symbol"], "NVDA")
        self.assertNotIn("bars", history)

    def test_live_quote_tool_reports_missing_key_and_rejects_invalid_ticker(self) -> None:
        service = PortfolioService()
        with patch.dict(os.environ, {}, clear=True):
            result = asyncio.run(
                service.execute_read_tool("get_live_quote", {"symbol": "NVDA"})
            )
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("FINNHUB_API_KEY", result["message"])
        self.assertIsNone(result["current_price"])
        self.assertIsNone(result["market_timestamp"])

        with self.assertRaises(ValueError):
            asyncio.run(
                service.execute_read_tool(
                    "get_live_quote",
                    {"symbol": "../account"},
                )
            )

    def test_live_quote_tool_uses_configured_finnhub_key(self) -> None:
        service = PortfolioService()
        quote = {
            "symbol": "NVDA",
            "status": "available",
            "current_price": 120.5,
            "market_timestamp": "2026-12-04T09:00:00+00:00",
            "provider": "Finnhub",
        }
        with (
            patch.dict(os.environ, {"FINNHUB_API_KEY": "configured-key"}, clear=True),
            patch(
                "backend.app.main.run_live_quote",
                new_callable=AsyncMock,
                return_value=quote,
            ) as run,
        ):
            result = asyncio.run(
                service.execute_read_tool("get_live_quote", {"symbol": "NVDA"})
            )

        self.assertEqual(result, quote)
        run.assert_awaited_once_with("configured-key", "NVDA")

    def test_live_research_tool_reports_missing_provider_configuration(self) -> None:
        service = PortfolioService()
        with patch.dict(os.environ, {}, clear=True):
            result = asyncio.run(
                service.execute_read_tool(
                    "get_live_market_research",
                    {"question": "What is NVDA's latest quote?"},
                )
            )

        self.assertEqual(result["status"], "unavailable")
        self.assertIn("FINNHUB_API_KEY", result["message"])
        self.assertIn("No live market data", result["data_provenance"])

    def test_live_research_tool_uses_configured_provider(self) -> None:
        service = PortfolioService()
        expected = {
            "summary": "NVDA research summary.",
            "symbols": ["NVDA"],
            "sections": {"market_signals": [{"status": "available"}]},
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GOOGLE_API_KEY": "google-test-key",
                    "FINNHUB_API_KEY": "finnhub-test-key",
                },
                clear=True,
            ),
            patch(
                "backend.app.main.run_research",
                new_callable=AsyncMock,
                return_value=expected,
            ) as run,
        ):
            result = asyncio.run(
                service.execute_read_tool(
                    "get_live_market_research",
                    {"question": "What is NVDA's latest quote?"},
                )
            )

        self.assertEqual(result["status"], "available")
        self.assertEqual(result["summary"], expected["summary"])
        self.assertIn("Finnhub", result["data_provenance"])
        run.assert_awaited_once_with(
            "google-test-key",
            "finnhub-test-key",
            "What is NVDA's latest quote?",
        )

    def test_tool_dispatch_rejects_order_tools_and_invalid_symbols(self) -> None:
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

    def test_agent_routes_requests_and_exposes_only_read_tools(self) -> None:
        function_call = types.FunctionCall(name="get_account_summary", args={})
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
                        parts=[types.Part.from_text(text="Your account summary is ready.")],
                    )
                )
            ],
            text="Your account summary is ready.",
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
        with patch.object(genai, "Client", return_value=fake_client):
            result = run_agent(
                "test-key",
                "Summarize my account",
                PortfolioService(),
                settings=settings,
            )

        self.assertEqual(result["answer"], "Your account summary is ready.")
        self.assertEqual(result["model"], "fast-model")
        self.assertEqual(result["route"], "fast")
        tool_config = fake_client.models.calls[1]["config"]
        system_instruction = tool_config.system_instruction
        self.assertIn("simulated sample data", system_instruction)
        self.assertIn("Historical bars are unavailable in demo mode", system_instruction)
        self.assertIn("summarize historical periods", system_instruction)
        self.assertIn("always call get_live_quote", system_instruction)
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
                "get_live_market_research",
            ],
        )

    def test_live_price_question_uses_quote_without_historical_fallback(self) -> None:
        class FakeClient:
            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *args: object) -> None:
                pass

        service = PortfolioService()
        quote = {
            "symbol": "NVDA",
            "status": "available",
            "current_price": 124.62,
            "market_timestamp": "2026-12-04T09:00:00+00:00",
            "provider": "Finnhub",
            "source_url": "https://finnhub.io/quote/NVDA",
            "delivery_status": "not specified by Finnhub",
        }
        with (
            patch.dict(os.environ, {"FINNHUB_API_KEY": "test-key"}, clear=True),
            patch.object(genai, "Client", return_value=FakeClient()),
            patch("backend.app.agent._plan_symbols", return_value=["NVDA"]),
            patch(
                "backend.app.main.run_live_quote",
                new_callable=AsyncMock,
                return_value=quote,
            ) as get_quote,
        ):
            result = run_agent(
                "test-key",
                "whats the live price of NVDA",
                service,
                settings=ModelSettings(
                    router="router-model",
                    fast="fast-model",
                    balanced="balanced-model",
                    reasoning="reasoning-model",
                    deep="deep-model",
                ),
            )

        self.assertIn("$124.62 USD", result["answer"])
        self.assertIn("2026-12-04T09:00:00+00:00", result["answer"])
        self.assertIn("finnhub.io/quote/NVDA", result["answer"])
        self.assertEqual(result["model"], "fast-model")
        get_quote.assert_awaited_once_with("test-key", "NVDA")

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
        with patch.object(genai, "Client", return_value=fake_client):
            result = run_agent(
                "test-key",
                "Deeply analyze portfolio concentration risk",
                PortfolioService(),
                settings=settings,
            )

        self.assertEqual(result["route"], "deep")
        self.assertEqual(result["model"], "deep-model")
        self.assertEqual(fake_client.models.models, ["router-model", "deep-model"])


class AssistantEndpointTests(unittest.TestCase):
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
    def test_stale_quote_answer_keeps_timestamp_without_reporting_its_price(self) -> None:
        answer = _format_live_quotes(
            [
                {
                    "symbol": "NVDA",
                    "status": "stale",
                    "current_price": None,
                    "market_timestamp": "2026-12-04T09:00:00+00:00",
                    "message": "Finnhub's latest quote is older than 15 minutes.",
                    "source_url": "https://finnhub.io/quote/NVDA",
                    "delivery_status": "delayed",
                }
            ]
        )

        self.assertIn("Live quote unavailable", answer)
        self.assertIn("Last quote timestamp: 2026-12-04T09:00:00+00:00", answer)
        self.assertIn("Feed status: delayed", answer)
        self.assertNotIn("$124.62", answer)

    def test_live_quote_includes_source_timestamp_and_delivery_status(self) -> None:
        now = int(time.time())

        async def run() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                self.assertEqual(request.url.path, "/api/v1/quote")
                self.assertEqual(request.url.params["symbol"], "NVDA")
                return httpx.Response(
                    200,
                    json={"c": 124.62, "t": now, "isDelayed": True},
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                provider = FinnhubResearchProvider(client, "test-key")
                return await provider.live_quote("NVDA")

        result = asyncio.run(run())
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["current_price"], 124.62)
        self.assertIsNotNone(result["market_timestamp"])
        self.assertEqual(result["provider"], "Finnhub")
        self.assertEqual(result["delivery_status"], "delayed")
        self.assertEqual(result["freshness"], "fresh")

    def test_live_quote_does_not_return_stale_or_missing_quote_price(self) -> None:
        now = int(time.time())

        async def read_quote(quote: dict[str, object]) -> dict[str, object]:
            async def handle(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, json=quote)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle)
            ) as client:
                provider = FinnhubResearchProvider(client, "test-key")
                return await provider.live_quote("NVDA")

        stale = asyncio.run(read_quote({"c": 124.62, "t": now - 3600}))
        missing_timestamp = asyncio.run(read_quote({"c": 124.62, "t": 0}))

        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["current_price"])
        self.assertIn("older than 15 minutes", stale["message"])
        self.assertEqual(missing_timestamp["status"], "no_data")
        self.assertIsNone(missing_timestamp["current_price"])

    def test_run_live_quote_surfaces_finnhub_access_errors(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        with patch(
            "backend.app.research.httpx.AsyncClient",
            return_value=mock_client,
        ):
            result = asyncio.run(run_live_quote("invalid-key", "NVDA"))
        asyncio.run(mock_client.aclose())

        self.assertEqual(result["status"], "unavailable")
        self.assertIn("check FINNHUB_API_KEY", result["message"])
        self.assertIn("HTTP 401", result["message"])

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

    def test_market_signals_never_substitute_historical_close_for_quote(self) -> None:
        now = int(time.time())

        async def run() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/quote"):
                    return httpx.Response(200, json={"c": 0, "t": 0})
                return httpx.Response(
                    200,
                    json={"s": "ok", "t": [now - 86400], "c": [124.62], "v": [100]},
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                provider = FinnhubResearchProvider(client, "test-key")
                return await provider.market_signals("NVDA")

        result = asyncio.run(run())
        self.assertIsNone(result["current_price"])
        self.assertIsNone(result["observed_at"])
        self.assertEqual(result["status"], "no_data")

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
        self.assertEqual(requested["account_updates"], "DU123456")
        self.assertTrue(requested["disconnected"])
