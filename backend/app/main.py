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

from .agent import run_agent
from .providers import BrokerError, DemoBroker, IBKRPaperBroker
from .research import MAX_SYMBOLS, run_live_quote, run_research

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


class ResearchRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    symbols: list[str] | None = Field(default=None, min_length=1, max_length=MAX_SYMBOLS)

    @field_validator("question")
    @classmethod
    def question_must_not_be_blank(cls, value: str) -> str:
        question = value.strip()
        if not question:
            raise ValueError("Question must not be blank.")
        return question

    @field_validator("symbols")
    @classmethod
    def symbols_must_not_be_blank(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and any(not symbol.strip() for symbol in value):
            raise ValueError("Ticker symbols must not be blank.")
        return value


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
            return self._with_provenance(await self.broker.get_account_summary())
        if name == "get_positions":
            positions = await self.broker.get_positions()
            if self.mode == "demo":
                simulated_market_fields = {
                    "market_price",
                    "market_value",
                    "unrealized_pnl",
                    "change_pct",
                }
                positions = [
                    {
                        key: value
                        for key, value in position.items()
                        if key not in simulated_market_fields
                    }
                    for position in positions
                ]
            return self._with_provenance({"positions": positions})
        if name == "get_historical_bars":
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9.]{1,10}", symbol):
                raise ValueError("Provide a valid ticker symbol.")
            if self.mode == "demo":
                return {
                    "symbol": symbol.upper(),
                    "status": "unavailable",
                    "message": "Historical market data is unavailable in demo mode.",
                    **self._provenance(),
                }
            return self._with_provenance(
                {
                    "symbol": symbol.upper(),
                    "bars": await self.broker.get_history(symbol),
                }
            )
        if name == "get_live_quote":
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9.-]{0,9}", symbol
            ):
                raise ValueError("Provide a valid stock ticker symbol.")
            return await run_live_quote(
                os.getenv("FINNHUB_API_KEY", "").strip(),
                symbol,
            )
        if name == "get_live_market_research":
            question = arguments.get("question", "")
            if not isinstance(question, str) or not question.strip():
                raise ValueError("Provide a market research question.")
            google_api_key = os.getenv("GOOGLE_API_KEY", "").strip()
            finnhub_api_key = os.getenv("FINNHUB_API_KEY", "").strip()
            if not google_api_key or not finnhub_api_key:
                missing = [
                    name
                    for name, value in (
                        ("GOOGLE_API_KEY", google_api_key),
                        ("FINNHUB_API_KEY", finnhub_api_key),
                    )
                    if not value
                ]
                return {
                    "status": "unavailable",
                    "message": (
                        "Live market research is not configured; missing "
                        + " and ".join(missing)
                        + "."
                    ),
                    "data_provenance": "No live market data retrieved.",
                }
            research = await run_research(
                google_api_key,
                finnhub_api_key,
                question.strip(),
            )
            has_available_data = any(
                item.get("status") == "available"
                for section in research["sections"].values()
                for item in section
            )
            return {
                "status": "available" if has_available_data else "unavailable",
                "data_provenance": "Live research from Finnhub; see per-section sources and freshness.",
                "summary": research["summary"],
                "symbols": research["symbols"],
                "sections": research["sections"],
            }
        raise ValueError("The requested tool is not available.")

    def _provenance(self) -> dict[str, str]:
        if self.mode == "demo":
            return {
                "data_mode": "demo",
                "data_provenance": "Simulated demo portfolio data; not live market data.",
            }
        return {
            "data_mode": "paper",
            "data_provenance": "IBKR paper account data.",
        }

    def _with_provenance(self, data: dict[str, Any]) -> dict[str, Any]:
        return {**data, **self._provenance()}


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
        return await asyncio.to_thread(
            run_agent,
            api_key,
            request.question,
            portfolio,
        )
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (APIError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "The assistant could not complete this request. Check the configured "
                "Gemini models, API access, and network connection."
            ),
        ) from exc


@app.post("/api/research")
async def research(request: ResearchRequest) -> dict[str, Any]:
    google_api_key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not google_api_key:
        raise HTTPException(
            status_code=503,
            detail="Gemini is not configured. Add GOOGLE_API_KEY to the backend .env file.",
        )
    finnhub_api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    if not finnhub_api_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "Live research is not configured. Add FINNHUB_API_KEY to the "
                "backend .env file."
            ),
        )
    try:
        return await run_research(
            google_api_key,
            finnhub_api_key,
            request.question,
            request.symbols,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (APIError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "The research brief could not be completed. Check the configured "
                "Gemini model, API access, and network connection."
            ),
        ) from exc
