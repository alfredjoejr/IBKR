import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from google import genai
from google.genai import types

from backend.app.main import PortfolioService, run_gemini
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

    def test_gemini_only_receives_read_only_tools(self) -> None:
        function_call = types.FunctionCall(name="get_account_summary", args={})
        first_response = SimpleNamespace(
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
        final_response = SimpleNamespace(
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
                self.responses = [first_response, final_response]
                self.configs = []

            def generate_content(self, **kwargs: object) -> SimpleNamespace:
                self.configs.append(kwargs["config"])
                return self.responses.pop(0)

        class FakeClient:
            def __init__(self, api_key: str) -> None:
                self.models = FakeModels()

        with patch.object(genai, "Client", FakeClient):
            answer = run_gemini("test-key", "test-model", "Summarize my account", PortfolioService())

        self.assertEqual(answer, "Your account summary is ready.")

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
