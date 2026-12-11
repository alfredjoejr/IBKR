from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from google.genai.errors import APIError
from pydantic import BaseModel, Field, field_validator

from .agent import run_agent
from .auth import AuthenticatedUser, require_authenticated_user
from .bot_trading import (
    BotConfiguration,
    BotOwnershipError,
    BotSafetyError,
    BotStoreError,
    bot_manager,
    preview_auto_grid,
)
from .options_bot import (
    OptionsAnalyzeRequest,
    OptionsApproveRequest,
    OptionsCloseRequest,
    options_bot_manager,
)
from .providers import BrokerError, IBKRPaperBroker, fetch_finnhub_quote
from .research import MAX_SYMBOLS, FinnhubResearchProvider, ResearchProviderError, run_research
from .supabase_store import (
    WatchlistStoreError,
    get_user_watchlist_symbols,
    save_user_watchlist_symbols,
)
from .watchlist import get_company_fundamentals, get_watchlist, search_symbols

WATCHLIST_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")

load_dotenv()


class AssistantHistoryTurn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    answer: str = Field(min_length=1, max_length=8000)


class AssistantRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    history: list[AssistantHistoryTurn] = Field(default_factory=list, max_length=12)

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


class WatchlistSymbolsRequest(BaseModel):
    symbols: list[str] = Field(min_length=0, max_length=30)

    @field_validator("symbols")
    @classmethod
    def validate_symbols(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            sym = raw.strip().upper()
            if not sym or not WATCHLIST_SYMBOL_PATTERN.fullmatch(sym):
                raise ValueError(f"Invalid ticker symbol: {raw}")
            if sym not in seen:
                seen.add(sym)
                cleaned.append(sym)
        return cleaned


class PortfolioService:
    def __init__(self) -> None:
        mode = os.getenv("IBKR_MODE", "paper").strip().lower()
        if mode != "paper":
            raise RuntimeError("IBKR_MODE must be 'paper'. Demo mode has been removed.")
        self.mode = mode
        self.finnhub_api_key = os.getenv("FINNHUB_API_KEY", "").strip()
        self.broker = IBKRPaperBroker(
            host=os.getenv("IBKR_HOST", "127.0.0.1"),
            port=int(os.getenv("IBKR_PORT", "7497")),
            client_id=int(os.getenv("IBKR_CLIENT_ID", "19")),
        )

    async def _enrich_positions_with_live_quotes(
        self, positions: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not self.finnhub_api_key or not positions:
            return positions

        async def enrich(position: dict[str, Any]) -> dict[str, Any]:
            if position.get("sec_type") == "OPT":
                return position
            try:
                quote = await fetch_finnhub_quote(position["symbol"], self.finnhub_api_key)
            except BrokerError:
                return position
            updated = dict(position)
            updated["market_price"] = quote["current_price"]
            updated["market_value"] = quote["current_price"] * float(position["quantity"])
            if quote["change_pct"] is not None:
                updated["change_pct"] = quote["change_pct"]
            if quote.get("change") is not None:
                updated["day_pnl"] = quote["change"] * float(position["quantity"])
            if updated["avg_cost"] is not None:
                updated["unrealized_pnl"] = (
                    quote["current_price"] - float(updated["avg_cost"])
                ) * float(position["quantity"])
            return updated

        enriched = list(await asyncio.gather(*(enrich(pos) for pos in positions)))
        return sorted(enriched, key=lambda item: item["market_value"] or 0, reverse=True)

    async def dashboard(self) -> dict[str, Any]:
        account, positions = await self.broker.get_account_and_positions()
        positions = await self._enrich_positions_with_live_quotes(positions)
        if account.get("daily_pnl") is None:
            day_pnls = [
                pos["day_pnl"]
                for pos in positions
                if pos.get("day_pnl") is not None
            ]
            if day_pnls:
                account = {**account, "daily_pnl": round(sum(day_pnls), 2)}
        stock_positions = [p for p in positions if p.get("sec_type", "STK") == "STK"]
        symbol = stock_positions[0]["symbol"] if stock_positions else "SPY"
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
            positions = await self.broker.get_positions()
            return {"positions": await self._enrich_positions_with_live_quotes(positions)}
        if name == "get_historical_bars":
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9.]{1,10}", symbol):
                raise ValueError("Provide a valid ticker symbol.")
            return {"symbol": symbol.upper(), "bars": await self.broker.get_history(symbol)}
        if name == "get_live_quote":
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,12}", symbol):
                raise ValueError("Provide a valid ticker symbol.")
            return await fetch_finnhub_quote(symbol, self.finnhub_api_key)
        if name == "get_company_fundamentals":
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,12}", symbol):
                raise ValueError("Provide a valid ticker symbol.")
            return await get_company_fundamentals(symbol)
        if name == "get_analyst_ratings":
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,12}", symbol):
                raise ValueError("Provide a valid ticker symbol.")
            items = await get_watchlist([symbol.strip().upper()], self.finnhub_api_key)
            if not items:
                return {"symbol": symbol.strip().upper(), "status": "unavailable"}
            item = items[0]
            return {
                "symbol": item["symbol"],
                "name": item.get("name"),
                "currency": item.get("currency"),
                "price": item.get("price"),
                "consensus": item.get("consensus"),
                "analyst_count": item.get("analyst_count"),
                "ratings": item.get("ratings"),
                "price_target": item.get("price_target"),
                "upside_pct": item.get("upside_pct"),
                "status": item.get("status"),
            }
        if name in {"get_company_news", "get_upcoming_earnings"}:
            symbol = arguments.get("symbol", "")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,12}", symbol):
                raise ValueError("Provide a valid ticker symbol.")
            normalized = symbol.strip().upper()
            if not self.finnhub_api_key:
                return {
                    "symbol": normalized,
                    "status": "unavailable",
                    "error": "FINNHUB_API_KEY is not configured.",
                }
            async with httpx.AsyncClient(timeout=10.0) as client:
                provider = FinnhubResearchProvider(client, self.finnhub_api_key)
                try:
                    if name == "get_company_news":
                        return await provider.news(normalized)
                    return await provider.upcoming_catalysts(normalized)
                except ResearchProviderError as exc:
                    return {
                        "symbol": normalized,
                        "status": "unavailable",
                        "error": str(exc),
                    }
        raise ValueError("The requested tool is not available.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        yield
    finally:
        await bot_manager.shutdown()
        await options_bot_manager.shutdown()


_fastapi_kwargs: dict[str, Any] = {
    "title": "Glassfolio API",
    "version": "0.1.0",
    "lifespan": lifespan,
}
if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
    _fastapi_kwargs["telemetry"] = {
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
    }

app = FastAPI(**_fastapi_kwargs)
_cors_origins = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next: Any) -> Any:
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


def service() -> PortfolioService:
    try:
        return PortfolioService()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/bot/status")
async def paper_bot_status(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await bot_manager.status_for(user)


@app.get("/api/bot/grid-preview")
async def paper_bot_grid_preview(
    symbol: str = "MSFT",
    grid_levels: int = 6,
    _user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    try:
        return await preview_auto_grid(symbol, grid_levels=grid_levels)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BrokerError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/bot/start")
async def paper_bot_start(
    settings: BotConfiguration,
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    opt_snap = await options_bot_manager.snapshot()
    if any(
        p.get("symbol") == settings.symbol for p in opt_snap.get("open_positions", [])
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"An open options bot position exists on {settings.symbol}; "
                "close it before starting the stock grid bot on the same symbol."
            ),
        )
    try:
        return await bot_manager.start(user, settings)
    except BotOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except BotSafetyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BotStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except BrokerError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/bot/stop")
async def paper_bot_stop(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    try:
        return await bot_manager.stop(user)
    except BotOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.get("/api/bot/events")
async def paper_bot_events(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> StreamingResponse:
    async def stream_events():
        async for snapshot in bot_manager.stream(user):
            if snapshot.get("event") == "heartbeat":
                yield ": heartbeat\n\n"
                continue
            yield f"data: {json.dumps(snapshot, separators=(',', ':'))}\n\n"

    return StreamingResponse(
        stream_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


async def _run_options_bot_action(coro: Any) -> dict[str, Any]:
    try:
        return await coro
    except BotOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except BotSafetyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BotStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BrokerError as exc:
        status_code = 503 if "GOOGLE_API_KEY" in str(exc) else 502
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    except APIError as exc:
        raise HTTPException(status_code=502, detail=f"Gemini API error: {exc}") from exc


@app.get("/api/options-bot/status")
async def options_bot_status(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await _run_options_bot_action(options_bot_manager.status_for(user))


@app.post("/api/options-bot/analyze")
async def options_bot_analyze(
    payload: OptionsAnalyzeRequest,
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await _run_options_bot_action(options_bot_manager.analyze(user, payload))


@app.post("/api/options-bot/approve")
async def options_bot_approve(
    payload: OptionsApproveRequest,
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    opt_snap = await options_bot_manager.snapshot()
    proposal = opt_snap.get("active_proposal") or {}
    stock_snap = await bot_manager.snapshot()
    if (
        proposal.get("proposal_id") == payload.proposal_id
        and stock_snap.get("state") in {"starting", "running"}
        and stock_snap.get("symbol") == proposal.get("symbol")
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"The stock paper bot is actively running on {proposal['symbol']}; "
                "stop it before opening options on the same symbol."
            ),
        )
    return await _run_options_bot_action(
        options_bot_manager.approve_proposal(
            user,
            payload.proposal_id,
            limit_price=payload.limit_price,
        )
    )


@app.post("/api/options-bot/dismiss")
async def options_bot_dismiss(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await _run_options_bot_action(options_bot_manager.dismiss_proposal(user))


@app.post("/api/options-bot/refresh-quote")
async def options_bot_refresh_quote(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await _run_options_bot_action(options_bot_manager.refresh_proposal_quotes(user))


@app.post("/api/options-bot/monitor/start")
async def options_bot_monitor_start(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await _run_options_bot_action(options_bot_manager.start_monitor(user))


@app.post("/api/options-bot/monitor/stop")
async def options_bot_monitor_stop(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await _run_options_bot_action(options_bot_manager.stop_monitor(user))


@app.post("/api/options-bot/positions/{position_id}/close")
async def options_bot_close_position(
    position_id: str,
    payload: OptionsCloseRequest | None = Body(default=None),
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return await _run_options_bot_action(
        options_bot_manager.close_position(
            user,
            position_id,
            limit_price=payload.limit_price if payload else None,
        )
    )


@app.get("/api/dashboard")
async def dashboard(
    _: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    portfolio = service()
    try:
        return await portfolio.dashboard()
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/market/{symbol}/history")
async def market_history(
    symbol: str,
    _: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9.]{1,10}", symbol):
        raise HTTPException(status_code=422, detail="Provide a valid ticker symbol.")
    try:
        return {"symbol": symbol.upper(), "bars": await service().broker.get_history(symbol)}
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/market/{symbol}/quote")
async def market_quote(
    symbol: str,
    _: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,10}", symbol):
        raise HTTPException(status_code=422, detail="Provide a valid ticker symbol.")
    api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    try:
        return await fetch_finnhub_quote(symbol, api_key)
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/watchlist/symbols")
async def watchlist_symbols_get(
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, list[str]]:
    return {"symbols": await get_user_watchlist_symbols(user)}


@app.put("/api/watchlist/symbols")
async def watchlist_symbols_put(
    request: WatchlistSymbolsRequest,
    user: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, list[str]]:
    try:
        return {"symbols": await save_user_watchlist_symbols(user, request.symbols)}
    except WatchlistStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/watchlist")
async def watchlist(
    symbols: str = "",
    _: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="Live quotes require FINNHUB_API_KEY in the backend .env file.",
        )

    parsed: list[str] = []
    seen: set[str] = set()
    for raw in symbols.split(","):
        cleaned = raw.strip().upper()
        if not cleaned:
            continue
        if not WATCHLIST_SYMBOL_PATTERN.fullmatch(cleaned):
            raise HTTPException(
                status_code=422, detail=f"Invalid ticker symbol: {cleaned}"
            )
        if cleaned not in seen:
            seen.add(cleaned)
            parsed.append(cleaned)

    if not parsed or len(parsed) > 30:
        raise HTTPException(
            status_code=422, detail="Provide between 1 and 30 ticker symbols."
        )

    items = await get_watchlist(parsed, api_key)
    return {
        "items": items,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/symbols/search")
async def symbols_search(
    q: str = "",
    _: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
    query = q.strip()
    if not 1 <= len(query) <= 40:
        raise HTTPException(
            status_code=422, detail="Search query must be between 1 and 40 characters."
        )
    api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="Symbol search requires FINNHUB_API_KEY in the backend .env file.",
        )
    try:
        return {"results": await search_symbols(query, api_key)}
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/assistant")
async def assistant(
    request: AssistantRequest,
    _: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, str]:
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
            None,
            [turn.model_dump() for turn in request.history],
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
async def research(
    request: ResearchRequest,
    _: AuthenticatedUser = Depends(require_authenticated_user),
) -> dict[str, Any]:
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
