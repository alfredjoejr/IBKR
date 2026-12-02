from __future__ import annotations

import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from google.genai.errors import APIError
from pydantic import BaseModel, Field, field_validator

from .providers import BrokerError, DemoBroker, IBKRPaperBroker

load_dotenv()


class AssistantRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)

    @field_validator("question")
    @classmethod
    def question_must_not_be_blank(cls, value: str) -> str:
        question = value.strip()
        if not question:
            raise ValueError("Question must not be blank.")
        return question


class PortfolioService:
    def __init__(self) -> None:
        mode = os.getenv("IBKR_MODE", "demo").strip().lower()
        if mode not in {"demo", "paper"}:
            raise RuntimeError("IBKR_MODE must be either 'demo' or 'paper'.")
        self.mode = mode
        self.broker = (
            DemoBroker()
            if mode == "demo"
            else IBKRPaperBroker(
                host=os.getenv("IBKR_HOST", "127.0.0.1"),
                port=int(os.getenv("IBKR_PORT", "7497")),
                client_id=int(os.getenv("IBKR_CLIENT_ID", "19")),
            )
        )

    async def dashboard(self) -> dict[str, Any]:
        account, positions = await asyncio.gather(
            self.broker.get_account_summary(),
            self.broker.get_positions(),
        )
        symbol = positions[0]["symbol"] if positions else "SPY"
        return {
            "mode": self.mode,
            "last_updated": datetime.now(timezone.utc).strftime("%H:%M UTC"),
            "account": account,
            "positions": positions,
            "equity_curve": await self.broker.get_history(symbol) if positions else [],
        }

    async def execute_read_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_account_summary":
            return await self.broker.get_account_summary()
        if name == "get_positions":
            return {"positions": await self.broker.get_positions()}
        if name == "get_historical_bars":
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9.]{1,10}", symbol):
                raise ValueError("Provide a valid ticker symbol.")
            return {"symbol": symbol.upper(), "bars": await self.broker.get_history(symbol)}
        raise ValueError("The requested tool is not available.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield


app = FastAPI(title="Glassfolio API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


def service() -> PortfolioService:
    try:
        return PortfolioService()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/health")
async def health() -> dict[str, str]:
    mode = os.getenv("IBKR_MODE", "demo").strip().lower()
    return {"status": "ok", "mode": mode}


@app.get("/api/dashboard")
async def dashboard() -> dict[str, Any]:
    portfolio = service()
    try:
        return await portfolio.dashboard()
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/market/{symbol}/history")
async def market_history(symbol: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9.]{1,10}", symbol):
        raise HTTPException(status_code=422, detail="Provide a valid ticker symbol.")
    try:
        return {"symbol": symbol.upper(), "bars": await service().broker.get_history(symbol)}
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/assistant")
async def assistant(request: AssistantRequest) -> dict[str, str]:
    api_key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="Gemini is not configured. Add GOOGLE_API_KEY to the backend .env file.",
        )

    portfolio = service()
    try:
        answer = await asyncio.to_thread(
            run_gemini,
            api_key,
            os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            request.question.strip(),
            portfolio,
        )
        return {"answer": answer}
    except (BrokerError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (APIError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(
            status_code=502,
            detail="Gemini request failed. Check the API key, model name, and network connection.",
        ) from exc


def run_gemini(
    api_key: str,
    model: str,
    question: str,
    portfolio: PortfolioService,
) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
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
    ]
    tools = [types.Tool(function_declarations=declarations)]
    contents: list[Any] = [
        types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text=(
                        "Answer concisely using account data only when relevant. "
                        "You are a read-only portfolio assistant, not a financial adviser. "
                        "Never claim to place or recommend a trade. User question: "
                        + question
                    )
                )
            ],
        )
    ]

    for _ in range(5):
        response = client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(tools=tools, temperature=0.2),
        )
        candidate = response.candidates[0] if response.candidates else None
        if candidate is None or candidate.content is None:
            raise RuntimeError("Gemini returned an empty response.")

        model_content = candidate.content
        function_calls = [
            part.function_call
            for part in model_content.parts or []
            if part.function_call is not None
        ]
        if not function_calls:
            answer = (response.text or "").strip()
            if not answer:
                raise RuntimeError("Gemini returned an empty response.")
            return answer

        contents.append(model_content)
        function_responses = []
        for call in function_calls:
            arguments = dict(call.args or {})
            result = asyncio.run(portfolio.execute_read_tool(call.name, arguments))
            function_responses.append(
                types.Part.from_function_response(name=call.name, response=result)
            )
        contents.append(types.Content(role="user", parts=function_responses))

    raise RuntimeError("Gemini exceeded the read-only tool-call limit.")
