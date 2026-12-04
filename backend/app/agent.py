from __future__ import annotations

import asyncio
import operator
import os
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypedDict

from google import genai
from google.genai import types
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ValidationError

from .research import _plan_symbols

Route = Literal["fast", "balanced", "reasoning", "deep"]
MAX_TOOL_ROUNDS = 4
MAX_TOOL_CALLS = 8
MAX_GRAPH_STEPS = 12
LIVE_QUOTE_INTENT = re.compile(
    r"\b(?:live|current|latest|real[- ]?time|now|today)\b.{0,50}"
    r"\b(?:price|quote|trading|trade)\b|"
    r"\b(?:price|quote|trading|trade)\b.{0,50}"
    r"\b(?:live|current|latest|real[- ]?time|now|today)\b",
    re.IGNORECASE,
)


class RouteDecision(BaseModel):
    route: Route


@dataclass(frozen=True)
class ModelSettings:
    router: str
    fast: str
    balanced: str
    reasoning: str
    deep: str

    @classmethod
    def from_env(cls) -> ModelSettings:
        return cls(
            router=os.getenv("GEMINI_MODEL_ROUTER", "gemini-3.5-flash-lite"),
            fast=os.getenv("GEMINI_MODEL_FAST", "gemini-3.5-flash-lite"),
            balanced=os.getenv("GEMINI_MODEL_DEFAULT", "gemini-4-hydrogen"),
            reasoning=os.getenv("GEMINI_MODEL_REASONING", "gemini-4-neon"),
            deep=os.getenv("GEMINI_MODEL_DEEP", "gemini-4-carbon"),
        )

    def for_route(self, route: Route) -> str:
        return {
            "fast": self.fast,
            "balanced": self.balanced,
            "reasoning": self.reasoning,
            "deep": self.deep,
        }[route]


class AgentState(TypedDict):
    question: str
    route: Route
    model: str
    contents: Annotated[list[Any], operator.add]
    pending_calls: list[Any]
    tool_rounds: int
    total_tool_calls: int
    answer: str


def build_tools() -> list[types.Tool]:
    declarations = [
        types.FunctionDeclaration(
            name="get_account_summary",
            description="Read the current account summary, including net liquidation, cash, and P&L.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="get_positions",
            description="Read all current portfolio positions and market values.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="get_historical_bars",
            description=(
                "Read approximately one month of daily historical bars from the "
                "connected paper account. Bars are unavailable in demo mode."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "symbol": types.Schema(
                        type=types.Type.STRING,
                        description="Ticker symbol, for example AAPL.",
                    )
                },
                required=["symbol"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_live_quote",
            description=(
                "Retrieve a timestamped live/current stock quote from Finnhub. "
                "Always use this for live, current, latest, or real-time price requests. "
                "Never substitute historical bars or demo portfolio prices."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "symbol": types.Schema(
                        type=types.Type.STRING,
                        description="Stock ticker symbol, for example NVDA.",
                    )
                },
                required=["symbol"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_live_market_research",
            description=(
                "Use the configured Finnhub research provider for company news, "
                "analyst trends, and upcoming earnings catalysts. For live/current "
                "stock prices, use get_live_quote instead."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "question": types.Schema(
                        type=types.Type.STRING,
                        description="The user's market research question.",
                    )
                },
                required=["question"],
            ),
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


def _format_live_quotes(quotes: list[dict[str, Any]]) -> str:
    answers = []
    for quote in quotes:
        symbol = quote["symbol"]
        if quote.get("status") == "available":
            delivery_status = quote.get(
                "delivery_status",
                "real-time/delayed status not specified by Finnhub",
            )
            answers.append(
                f"{symbol}: ${quote['current_price']:.2f} USD as of "
                f"{quote['market_timestamp']} (Finnhub; {delivery_status}). "
                f"Source: {quote['source_url']}"
            )
            continue
        message = quote.get("message") or "Finnhub returned no usable live quote."
        source = quote.get("source_url")
        source_text = f" Source: {source}" if source else ""
        market_timestamp = quote.get("market_timestamp")
        timestamp_text = (
            f" Last quote timestamp: {market_timestamp}."
            if market_timestamp
            else ""
        )
        delivery_status = quote.get("delivery_status")
        delivery_text = (
            f" Feed status: {delivery_status}."
            if delivery_status and delivery_status != "not specified by Finnhub"
            else ""
        )
        answers.append(
            f"{symbol}: Live quote unavailable. {message} No historical or demo "
            f"price was substituted.{timestamp_text}{delivery_text}{source_text}"
        )
    return "\n".join(answers)


def build_agent_graph(
    client: genai.Client,
    portfolio: Any,
    settings: ModelSettings,
):
    tools = build_tools()

    def classify(state: AgentState) -> dict[str, Any]:
        prompt = (
            "Choose a model route for this portfolio-assistant question. "
            "Use fast for a direct lookup, definition, or brief summary. "
            "Use balanced for a normal explanation or one-step account question. "
            "Use reasoning for comparisons, calculations across multiple holdings, "
            "or multi-step analysis. Use deep only when the user explicitly asks for "
            "deep analysis or the question genuinely needs extended reasoning. "
            "Never escalate solely because the user asks for a particular model. "
            "Do not answer the question; classify it only.\n\n"
            f"Question: {state['question']}"
        )
        response = client.models.generate_content(
            model=settings.router,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=RouteDecision,
                temperature=0,
                max_output_tokens=64,
            ),
        )
        try:
            parsed = getattr(response, "parsed", None)
            text = getattr(response, "text", None)
            if isinstance(parsed, RouteDecision):
                decision = parsed
            elif parsed is not None:
                decision = RouteDecision.model_validate(parsed)
            elif text:
                decision = RouteDecision.model_validate_json(text)
            else:
                raise ValueError("The model router returned an empty response.")
        except (ValidationError, ValueError) as exc:
            raise RuntimeError("The model router returned an invalid route.") from exc

        return {
            "route": decision.route,
            "model": settings.for_route(decision.route),
        }

    def generate(state: AgentState) -> dict[str, Any]:
        data_mode = getattr(portfolio, "mode", "unknown")
        if data_mode == "demo":
            mode_guidance = (
                "The portfolio is in DEMO mode. Every account, position, and price value "
                "from its tools is simulated sample data, not a live or current market fact. "
                "Demo position market prices and values are omitted from the assistant's "
                "tools. Never use a demo value to answer a quote or current-price request. "
                "Historical bars are unavailable in demo mode. For live quotes, news, analyst "
                "ratings, or catalysts, use the relevant Finnhub research tool. For live, "
                "current, latest, or real-time price requests, always call get_live_quote "
                "before answering; never use historical bars or demo values as a fallback. "
                "If the quote is unavailable or stale, say so and provide no current price."
            )
        else:
            mode_guidance = (
                "The portfolio is connected to an IBKR paper account. Treat broker position "
                "prices as account data, not as a timestamped live quote. For live quotes, "
                "always use get_live_quote, not historical bars. Use the Finnhub research "
                "tool for news, ratings, or catalysts and clearly report unavailable or "
                "no-data results."
            )
        response = client.models.generate_content(
            model=state["model"],
            contents=state["contents"],
            config=types.GenerateContentConfig(
                tools=tools,
                temperature=0.2,
                max_output_tokens=1024,
                system_instruction=(
                    "You are a read-only portfolio assistant. Use only account data "
                    "returned by the supplied read-only tools. Do not invent prices, "
                    "balances, performance, or missing values. State when data is "
                    "unavailable and include its currency and timeframe when relevant. "
                    "Be concise: summarize historical periods with the date range and "
                    "overall movement instead of listing every bar, unless exact bars "
                    "are explicitly requested. If giving exact bars, label their source "
                    "and data mode. For live research, cite the provider and mention "
                    "stale or unavailable sections. "
                    f"{mode_guidance} "
                    "You are not a financial adviser: do not recommend buying or selling "
                    "securities, and do not claim to place orders."
                ),
            ),
        )
        candidate = response.candidates[0] if response.candidates else None
        if candidate is None or candidate.content is None:
            raise RuntimeError("Gemini returned an empty response.")

        model_content = candidate.content
        calls = [
            part.function_call
            for part in model_content.parts or []
            if part.function_call is not None
        ]
        if not calls:
            answer = (response.text or "").strip()
            if not answer:
                raise RuntimeError("Gemini returned an empty response.")
            return {"contents": [model_content], "pending_calls": [], "answer": answer}

        if state["tool_rounds"] >= MAX_TOOL_ROUNDS:
            raise RuntimeError("Gemini exceeded the read-only tool-call round limit.")
        if state["total_tool_calls"] + len(calls) > MAX_TOOL_CALLS:
            raise RuntimeError("Gemini exceeded the read-only tool-call limit.")

        return {
            "contents": [model_content],
            "pending_calls": calls,
            "total_tool_calls": state["total_tool_calls"] + len(calls),
        }

    def execute_tools(state: AgentState) -> dict[str, Any]:
        async def execute_all() -> list[types.Part]:
            results: list[types.Part] = []
            for call in state["pending_calls"]:
                if not call.name:
                    raise ValueError("Gemini returned a tool call without a name.")
                result = await portfolio.execute_read_tool(
                    call.name,
                    dict(call.args or {}),
                )
                results.append(
                    types.Part.from_function_response(
                        name=call.name,
                        response=result,
                    )
                )
            return results

        responses = asyncio.run(execute_all())
        return {
            "contents": [types.Content(role="user", parts=responses)],
            "pending_calls": [],
            "tool_rounds": state["tool_rounds"] + 1,
        }

    def after_generation(state: AgentState) -> str:
        return "execute_tools" if state["pending_calls"] else END

    graph = StateGraph(AgentState)
    graph.add_node("classify", classify)
    graph.add_node("generate", generate)
    graph.add_node("execute_tools", execute_tools)
    graph.add_edge(START, "classify")
    graph.add_edge("classify", "generate")
    graph.add_conditional_edges("generate", after_generation)
    graph.add_edge("execute_tools", "generate")
    return graph.compile()


def run_agent(
    api_key: str,
    question: str,
    portfolio: Any,
    settings: ModelSettings | None = None,
) -> dict[str, str]:
    selected_settings = settings or ModelSettings.from_env()
    with genai.Client(api_key=api_key) as client:
        if LIVE_QUOTE_INTENT.search(question):
            symbols = _plan_symbols(client, question)
            if not symbols:
                return {
                    "answer": (
                        "I couldn't identify a stock ticker for a live quote. Include "
                        "the ticker symbol; no historical or demo price is used as a "
                        "live-price substitute."
                    ),
                    "model": selected_settings.fast,
                    "route": "fast",
                }

            async def read_quotes() -> list[dict[str, Any]]:
                return list(
                    await asyncio.gather(
                        *(
                            portfolio.execute_read_tool(
                                "get_live_quote",
                                {"symbol": symbol},
                            )
                            for symbol in symbols
                        )
                    )
                )

            return {
                "answer": _format_live_quotes(asyncio.run(read_quotes())),
                "model": selected_settings.fast,
                "route": "fast",
            }

        graph = build_agent_graph(client, portfolio, selected_settings)
        state = graph.invoke(
            {
                "question": question,
                "route": "balanced",
                "model": "",
                "contents": [
                    types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=question)],
                    )
                ],
                "pending_calls": [],
                "tool_rounds": 0,
                "total_tool_calls": 0,
                "answer": "",
            },
            config={"recursion_limit": MAX_GRAPH_STEPS},
        )
    if not state["answer"]:
        raise RuntimeError("The portfolio assistant returned an empty response.")
    return {"answer": state["answer"], "model": state["model"], "route": state["route"]}
