import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from google import genai
from google.genai import types

from backend.app.agent import ModelSettings, RouteDecision, run_agent
from backend.app.main import PortfolioService, app
from backend.app.providers import DemoBroker, IBKRPaperBroker


class DemoBrokerTests(unittest.TestCase):
    def test_demo_data_and_history_are_read_only(self) -> None:
        broker = DemoBroker()
        account = asyncio.run(broker.get_account_summary())
        positions = asyncio.run(broker.get_positions())
        bars = asyncio.run(broker.get_history("AAPL"))

        self.assertEqual(len(positions), 5)
        self.assertEqual(account["currency"], "USD")
        self.assertEqual(len(bars), 22)
        self.assertGreater(bars[-1]["value"], 0)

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
        declarations = [
            declaration.name
            for tool in tool_config.tools
            for declaration in tool.function_declarations
        ]
        self.assertEqual(
            declarations,
            ["get_account_summary", "get_positions", "get_historical_bars"],
        )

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
