from __future__ import annotations

import asyncio
import math
import os
import threading
from datetime import datetime, timezone
from typing import Any

import httpx

FINNHUB_QUOTE_URL = "https://finnhub.io/api/v1/quote"
PAPER_PORTS = {7497, 4002}


class BrokerError(RuntimeError):
    pass


def finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


async def fetch_finnhub_quote(
    symbol: str,
    api_key: str,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    normalized = symbol.strip().upper()
    if not api_key:
        raise BrokerError(
            "Real-time quotes require FINNHUB_API_KEY in the backend .env file."
        )

    async def _request(http_client: httpx.AsyncClient) -> Any:
        try:
            response = await http_client.get(
                FINNHUB_QUOTE_URL,
                params={"symbol": normalized, "token": api_key},
            )
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise BrokerError(
                f"Finnhub returned HTTP {exc.response.status_code} for {normalized}."
            ) from exc
        except (httpx.RequestError, ValueError) as exc:
            raise BrokerError(
                f"Could not fetch live quote for {normalized} from Finnhub."
            ) from exc

    if client is not None:
        payload = await _request(client)
    else:
        async with httpx.AsyncClient(timeout=10.0) as http_client:
            payload = await _request(http_client)

    if not isinstance(payload, dict):
        raise BrokerError(f"Finnhub returned an invalid quote response for {normalized}.")

    current_price = finite_number(payload.get("c"))
    if current_price is None or current_price <= 0:
        raise BrokerError(f"No live quote data available from Finnhub for {normalized}.")

    timestamp = finite_number(payload.get("t"))
    observed_at = None
    if timestamp is not None and timestamp > 0:
        try:
            observed_at = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            observed_at = None

    return {
        "symbol": normalized,
        "current_price": current_price,
        "change": finite_number(payload.get("d")),
        "change_pct": finite_number(payload.get("dp")),
        "high": finite_number(payload.get("h")),
        "low": finite_number(payload.get("l")),
        "open": finite_number(payload.get("o")),
        "previous_close": finite_number(payload.get("pc")),
        "observed_at": observed_at,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "currency": "USD",
        "provider": "Finnhub",
    }


_IBKR_THREAD_LOCK = threading.Lock()


async def _read_account_summary_from_ib(ib: Any) -> dict[str, Any]:
    accounts = ib.managedAccounts()
    paper_accounts = [
        acc for acc in accounts if isinstance(acc, str) and acc.startswith("DU")
    ]
    if len(paper_accounts) != 1:
        raise BrokerError("IBKR must report exactly one DU paper account.")
    account = paper_accounts[0]
    values = await ib.accountSummaryAsync(account)

    base_currency = next(
        (
            item.value.upper()
            for item in ib.accountValues(account)
            if item.tag in {"Currency", "RealCurrency"}
            and isinstance(item.value, str)
            and item.value.strip()
            and item.value.strip().upper() != "BASE"
        ),
        "",
    )
    if not base_currency:
        base_currency = next(
            (
                item.currency.upper()
                for item in values
                if item.account == account
                and item.tag
                in {"NetLiquidation", "TotalCashValue", "AvailableFunds", "FullAvailableFunds"}
                and isinstance(item.currency, str)
                and item.currency.strip()
                and item.currency.strip().upper() != "BASE"
            ),
            "",
        )

    account_values: dict[str, str] = {}
    for item in values:
        if item.account != account:
            continue
        if item.currency == "BASE":
            account_values.setdefault(item.tag, item.value)
        elif base_currency and item.currency == base_currency:
            account_values[item.tag] = item.value

    unrealized_pnl = finite_number(account_values.get("UnrealizedPnL"))
    if unrealized_pnl is None:
        unrealized_pnl = next(
            (
                finite_number(item.value)
                for item in ib.accountValues(account)
                if item.tag == "UnrealizedPnL"
                and item.currency in {base_currency, "BASE"}
            ),
            None,
        )

    try:
        if not base_currency:
            raise BrokerError("IBKR did not provide the account base currency.")
        buying_power_raw = account_values.get("AvailableFunds") or account_values[
            "FullAvailableFunds"
        ]
        return {
            "net_liquidation": float(account_values["NetLiquidation"]),
            "cash": float(account_values["TotalCashValue"]),
            "buying_power": float(buying_power_raw),
            "daily_pnl": None,
            "unrealized_pnl": unrealized_pnl,
            "currency": base_currency,
        }
    except (KeyError, ValueError) as exc:
        raise BrokerError(
            "IBKR did not return a complete base-currency account summary."
        ) from exc


async def _read_positions_from_ib(ib: Any) -> list[dict[str, Any]]:
    await ib.reqPositionsAsync()
    portfolio = {item.contract.conId: item for item in ib.portfolio()}
    positions = []
    for position in ib.positions():
        contract = position.contract
        if contract.secType not in {"STK", "OPT"} or not position.position:
            continue
        portfolio_item = portfolio.get(contract.conId)
        market_price = (
            finite_number(portfolio_item.marketPrice) if portfolio_item else None
        )
        if market_price is not None and market_price <= 0:
            market_price = None
        multiplier = (
            (finite_number(getattr(contract, "multiplier", None)) or 100.0)
            if contract.secType == "OPT"
            else 1.0
        )
        market_value = (
            market_price * float(position.position) * multiplier
            if market_price is not None
            else None
        )
        cost = finite_number(position.avgCost)
        unrealized = (
            finite_number(portfolio_item.unrealizedPNL) if portfolio_item else None
        )
        if contract.secType == "OPT":
            exp = getattr(contract, "lastTradeDateOrContractMonth", "") or ""
            strike = getattr(contract, "strike", "")
            right = getattr(contract, "right", "")
            display_name = contract.localSymbol or f"{contract.symbol} {exp} {strike}{right}".strip()
        else:
            display_name = contract.localSymbol or contract.symbol
        positions.append(
            {
                "symbol": contract.symbol,
                "name": display_name,
                "sec_type": contract.secType,
                "quantity": float(position.position),
                "avg_cost": cost,
                "market_price": market_price,
                "market_value": market_value,
                "unrealized_pnl": unrealized,
                "change_pct": None,
            }
        )
    return sorted(
        positions,
        key=lambda item: item["market_value"] or 0,
        reverse=True,
    )


class IBKRPaperBroker:
    def __init__(self, host: str, port: int, client_id: int) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id

    async def _read(self, operation: Any) -> Any:
        if os.getenv("IBKR_MODE", "paper").strip().lower() != "paper":
            raise BrokerError("IBKR_MODE must be 'paper' to read IBKR accounts.")
        if self.port not in PAPER_PORTS:
            raise BrokerError("IBKR portfolio reader only supports paper ports 7497 and 4002.")

        try:
            from ib_async import IB, RequestError
        except ImportError as exc:
            raise BrokerError("IBKR support is unavailable. Install backend requirements.") from exc

        try:
            await asyncio.to_thread(_IBKR_THREAD_LOCK.acquire)
            try:
                ib = IB()
                try:
                    await ib.connectAsync(
                        self.host,
                        self.port,
                        clientId=self.client_id,
                        timeout=5,
                        readonly=True,
                    )
                    return await asyncio.wait_for(operation(ib), timeout=10)
                finally:
                    try:
                        ib.disconnect()
                    except Exception:
                        pass
            finally:
                _IBKR_THREAD_LOCK.release()
        except BrokerError:
            raise
        except (ConnectionError, OSError, TimeoutError, RequestError) as exc:
            raise BrokerError(
                "Could not read the IBKR paper account. Confirm TWS or IB Gateway is "
                f"running with socket clients enabled at {self.host}:{self.port}."
            ) from exc

    async def get_account_summary(self) -> dict[str, Any]:
        return await self._read(_read_account_summary_from_ib)

    async def get_positions(self) -> list[dict[str, Any]]:
        return await self._read(_read_positions_from_ib)

    async def get_account_and_positions(
        self,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        async def read(ib: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            summary = await _read_account_summary_from_ib(ib)
            positions = await _read_positions_from_ib(ib)
            return summary, positions

        return await self._read(read)

    async def get_history(self, symbol: str) -> list[dict[str, Any]]:
        async def read(ib: Any) -> list[dict[str, Any]]:
            from ib_async import Stock

            contract = Stock(symbol.upper(), "SMART", "USD")
            qualified = await ib.qualifyContractsAsync(contract)
            if not qualified:
                raise BrokerError(f"IBKR could not identify ticker {symbol.upper()}.")
            bars = await ib.reqHistoricalDataAsync(
                qualified[0],
                endDateTime="",
                durationStr="1 M",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
            )
            return [
                {"date": bar.date.strftime("%b %d"), "value": float(bar.close)}
                for bar in bars
            ]

        return await self._read(read)
