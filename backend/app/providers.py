from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from typing import Any


class BrokerError(RuntimeError):
    pass


def finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class DemoBroker:
    _positions = [
        {
            "symbol": "AAPL",
            "name": "Apple Inc.",
            "quantity": 28,
            "avg_cost": 187.4,
            "market_price": 213.07,
            "market_value": 5965.96,
            "unrealized_pnl": 718.76,
            "change_pct": 1.24,
        },
        {
            "symbol": "MSFT",
            "name": "Microsoft Corp.",
            "quantity": 12,
            "avg_cost": 402.1,
            "market_price": 428.76,
            "market_value": 5145.12,
            "unrealized_pnl": 319.92,
            "change_pct": 0.82,
        },
        {
            "symbol": "NVDA",
            "name": "NVIDIA Corp.",
            "quantity": 18,
            "avg_cost": 109.55,
            "market_price": 124.62,
            "market_value": 2243.16,
            "unrealized_pnl": 271.26,
            "change_pct": 2.18,
        },
        {
            "symbol": "GOOGL",
            "name": "Alphabet Inc.",
            "quantity": 9,
            "avg_cost": 165.22,
            "market_price": 176.31,
            "market_value": 1586.79,
            "unrealized_pnl": 99.81,
            "change_pct": -0.36,
        },
        {
            "symbol": "AMZN",
            "name": "Amazon.com Inc.",
            "quantity": 7,
            "avg_cost": 184.8,
            "market_price": 191.13,
            "market_value": 1337.91,
            "unrealized_pnl": 44.31,
            "change_pct": 0.57,
        },
    ]

    async def get_account_summary(self) -> dict[str, Any]:
        return {
            "net_liquidation": 48762.34,
            "cash": 32483.40,
            "buying_power": 64966.80,
            "daily_pnl": 382.18,
            "unrealized_pnl": sum(item["unrealized_pnl"] for item in self._positions),
            "currency": "USD",
        }

    async def get_positions(self) -> list[dict[str, Any]]:
        return [position.copy() for position in self._positions]

    async def get_history(self, symbol: str) -> list[dict[str, Any]]:
        normalized = symbol.upper()
        position = next(
            (item for item in self._positions if item["symbol"] == normalized),
            None,
        )
        base = position["market_price"] if position else 600.0
        now = datetime.now(timezone.utc)
        bars = []
        for index in range(22):
            wave = ((index * 17 + len(normalized) * 11) % 17 - 8) * 0.005
            trend = index * 0.004
            factor = 1 if index == 21 else 0.91 + trend + wave
            bars.append(
                {
                    "date": (now - timedelta(days=(21 - index) * 1.4)).strftime("%b %d"),
                    "value": round(base * factor, 2),
                }
            )
        return bars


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
