from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from typing import Any

import httpx

FINNHUB_QUOTE_URL = "https://finnhub.io/api/v1/quote"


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
    observed_at = (
        datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        if timestamp is not None and timestamp > 0
        else None
    )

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


class IBKRPaperBroker:
    def __init__(self, host: str, port: int, client_id: int) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self._lock = asyncio.Lock()

    async def _read(self, operation: Any) -> Any:
        try:
            from ib_async import IB, RequestError
        except ImportError as exc:
            raise BrokerError("IBKR support is unavailable. Install backend requirements.") from exc

        try:
            async with self._lock:
                ib = IB()
                try:
                    await ib.connectAsync(
                        self.host,
                        self.port,
                        clientId=self.client_id,
                        timeout=5,
                        readonly=True,
                    )
                    return await operation(ib)
                finally:
                    if ib.isConnected():
                        ib.disconnect()
        except BrokerError:
            raise
        except (ConnectionError, OSError, TimeoutError, RequestError) as exc:
            raise BrokerError(
                "Could not read the IBKR paper account. Confirm TWS or IB Gateway is "
                f"running with socket clients enabled at {self.host}:{self.port}."
            ) from exc

    async def get_account_summary(self) -> dict[str, Any]:
        async def read(ib: Any) -> dict[str, Any]:
            accounts = ib.managedAccounts()
            if not accounts:
                raise BrokerError("IBKR did not report a managed paper account.")
            account = accounts[0]
            await ib.reqAccountUpdatesAsync(account)
            values = await ib.accountSummaryAsync(account)
            base_currency = next(
                (
                    item.value.upper()
                    for item in ib.accountValues(account)
                    if item.tag == "Currency"
                ),
                "",
            )
            account_values: dict[str, str] = {}
            for item in values:
                if item.account != account:
                    continue
                if item.currency == "BASE":
                    account_values.setdefault(item.tag, item.value)
                elif item.currency == base_currency:
                    account_values[item.tag] = item.value
            try:
                if not base_currency:
                    raise BrokerError("IBKR did not provide the account base currency.")
                return {
                    "net_liquidation": float(account_values["NetLiquidation"]),
                    "cash": float(account_values["TotalCashValue"]),
                    "buying_power": float(account_values["AvailableFunds"]),
                    "daily_pnl": None,
                    "unrealized_pnl": None,
                    "currency": base_currency,
                }
            except (KeyError, ValueError) as exc:
                raise BrokerError(
                    "IBKR did not return a complete base-currency account summary."
                ) from exc

        return await self._read(read)

    async def get_positions(self) -> list[dict[str, Any]]:
        async def read(ib: Any) -> list[dict[str, Any]]:
            accounts = ib.managedAccounts()
            if accounts:
                await ib.reqAccountUpdatesAsync(accounts[0])
            await ib.reqPositionsAsync()
            portfolio = {item.contract.conId: item for item in ib.portfolio()}
            positions = []
            for position in ib.positions():
                contract = position.contract
                if contract.secType != "STK" or not position.position:
                    continue
                portfolio_item = portfolio.get(contract.conId)
                market_price = (
                    finite_number(portfolio_item.marketPrice) if portfolio_item else None
                )
                if market_price is not None and market_price <= 0:
                    market_price = None
                market_value = (
                    market_price * float(position.position)
                    if market_price is not None
                    else None
                )
                cost = finite_number(position.avgCost)
                unrealized = (
                    finite_number(portfolio_item.unrealizedPNL) if portfolio_item else None
                )
                positions.append(
                    {
                        "symbol": contract.symbol,
                        "name": contract.localSymbol or contract.symbol,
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
