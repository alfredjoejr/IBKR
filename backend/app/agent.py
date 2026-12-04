from __future__ import annotations

import asyncio
import operator
import os
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypedDict

from google import genai
from google.genai import types
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ValidationError

Route = Literal["fast", "balanced", "reasoning", "deep"]
MAX_TOOL_ROUNDS = 4
MAX_TOOL_CALLS = 8
MAX_GRAPH_STEPS = 12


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
            description="Read approximately one month of daily historical bars for a stock ticker.",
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
                "Read the latest real-time market quote for a stock ticker from Finnhub, "
                "including current price, daily change, change percent, day high/low, open, "
                "previous close, and quote timestamp."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "symbol": types.Schema(
                        type=types.Type.STRING,
                        description="Ticker symbol, for example MSFT or AAPL.",
                    )
                },
                required=["symbol"],
            ),
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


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
        response = client.models.generate_content(
            model=state["model"],
            contents=state["contents"],
            config=types.GenerateContentConfig(
                tools=tools,
                temperature=0.2,
                max_output_tokens=1024,
                system_instruction=(
                    "You are a read-only portfolio and market assistant. Use only data "
                    "returned by the supplied read-only tools. Use get_live_quote for "
                    "current or real-time stock prices, and use account tools for "
                    "balances, positions, and historical bars. Do not invent prices, "
                    "balances, performance, or missing values. Always include the "
                    "currency and exact quote timestamp (converting to the user's "
                    "requested timezone if asked) when reporting prices. State clearly "
                    "when data is unavailable. Be concise. You are not a financial "
                    "adviser: do not recommend buying or selling securities, and do not "
                    "claim to place orders."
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
    with genai.Client(api_key=api_key) as client:
        graph = build_agent_graph(client, portfolio, settings or ModelSettings.from_env())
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
