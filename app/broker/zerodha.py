"""Strictly read-only Zerodha Kite Connect OAuth and portfolio sync helpers."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from uuid import UUID

from kiteconnect import KiteConnect

from app.db.models import Holding
from app.db.repository import PortfolioRepository

_QUANT_4 = Decimal("0.0001")
_EQUITY_EXCHANGES: tuple[Literal["NSE", "BSE"], ...] = ("NSE", "BSE")

# Starter static sector mapping for top Nifty 100 NSE symbols (§7.3).
# Unknown symbols default to None and are compared against NIFTY50.
_STARTER_NSE_SECTORS: dict[str, str] = {
    # BANK
    "HDFCBANK": "BANK",
    "ICICIBANK": "BANK",
    "SBIN": "BANK",
    "KOTAKBANK": "BANK",
    "AXISBANK": "BANK",
    "INDUSINDBK": "BANK",
    "BANKBARODA": "BANK",
    "PNB": "BANK",
    "CANBK": "BANK",
    "FEDERALBNK": "BANK",
    "IDFCFIRSTB": "BANK",
    # IT
    "TCS": "IT",
    "INFY": "IT",
    "WIPRO": "IT",
    "HCLTECH": "IT",
    "TECHM": "IT",
    "LTIM": "IT",
    "PERSISTENT": "IT",
    "COFORGE": "IT",
    "MPHASIS": "IT",
    # AUTO
    "MARUTI": "AUTO",
    "TATAMOTORS": "AUTO",
    "M&M": "AUTO",
    "BAJAJ-AUTO": "AUTO",
    "EICHERMOT": "AUTO",
    "HEROMOTOCO": "AUTO",
    "TVSMOTOR": "AUTO",
    "BHARATFORG": "AUTO",
    "BOSCHLTD": "AUTO",
    # PHARMA
    "SUNPHARMA": "PHARMA",
    "DRREDDY": "PHARMA",
    "CIPLA": "PHARMA",
    "DIVISLAB": "PHARMA",
    "APOLLOHOSP": "PHARMA",
    "LUPIN": "PHARMA",
    "AUROPHARMA": "PHARMA",
    "TORNTPHARM": "PHARMA",
    "ZYDUSLIFE": "PHARMA",
    # FMCG
    "HINDUNILVR": "FMCG",
    "ITC": "FMCG",
    "NESTLEIND": "FMCG",
    "BRITANNIA": "FMCG",
    "TATACONSUM": "FMCG",
    "DABUR": "FMCG",
    "GODREJCP": "FMCG",
    "MARICO": "FMCG",
    "COLPAL": "FMCG",
    "VBL": "FMCG",
    "UNITEDSPR": "FMCG",
    # METAL
    "TATASTEEL": "METAL",
    "JSWSTEEL": "METAL",
    "HINDALCO": "METAL",
    "VEDL": "METAL",
    "COALINDIA": "METAL",
    "JINDALSTEL": "METAL",
    "NMDC": "METAL",
    "NATIONALUM": "METAL",
    # ENERGY
    "RELIANCE": "ENERGY",
    "ONGC": "ENERGY",
    "NTPC": "ENERGY",
    "POWERGRID": "ENERGY",
    "BPCL": "ENERGY",
    "IOC": "ENERGY",
    "GAIL": "ENERGY",
    "TATAPOWER": "ENERGY",
    "ADANIGREEN": "ENERGY",
    "ADANIPOWER": "ENERGY",
    # REALTY
    "DLF": "REALTY",
    "GODREJPROP": "REALTY",
    "LODHA": "REALTY",
    "OBEROIRLTY": "REALTY",
    "PRESTIGE": "REALTY",
    "PHOENIXLTD": "REALTY",
    # FINANCE
    "BAJFINANCE": "FINANCE",
    "BAJAJFINSV": "FINANCE",
    "HDFCLIFE": "FINANCE",
    "SBILIFE": "FINANCE",
    "ICICIGI": "FINANCE",
    "ICICIPRULI": "FINANCE",
    "JIOFIN": "FINANCE",
    "CHOLAFIN": "FINANCE",
    "SHRIRAMFIN": "FINANCE",
    "PFC": "FINANCE",
    "RECLTD": "FINANCE",
    "MUTHOOTFIN": "FINANCE",
}


def get_sector_for_symbol(tradingsymbol: str) -> str | None:
    """Return the normalized sector key for an NSE symbol, or None if unknown."""
    normalized = tradingsymbol.strip().upper()
    try:
        from app.market.yfinance_provider import COMMON_NSE_SECTORS

        sector_map = COMMON_NSE_SECTORS
    except ImportError:
        sector_map = _STARTER_NSE_SECTORS
    return sector_map.get(normalized)


def create_kite_client(api_key: str) -> KiteConnect:
    """Create a read-only KiteConnect instance configured with the user's API key."""
    return KiteConnect(api_key=api_key)


@dataclass
class _MergedEntry:
    tradingsymbol: str
    exchange: Literal["NSE", "BSE"]
    isin: str | None
    quantity: Decimal
    total_cost: Decimal
    last_known_price: Decimal | None


def _parse_decimal(value: Any, default: str = "0") -> Decimal:
    if value is None or value == "":
        return Decimal(default)
    return Decimal(str(value))


def _normalize_exchange(raw_exchange: Any) -> Literal["NSE", "BSE"] | None:
    value = str(raw_exchange or "NSE").strip().upper()
    if value == "NSE":
        return "NSE"
    if value == "BSE":
        return "BSE"
    return None


def _merge_entry(
    merged: dict[tuple[str, Literal["NSE", "BSE"]], _MergedEntry],
    *,
    tradingsymbol: str,
    exchange: Literal["NSE", "BSE"],
    isin: str | None,
    quantity: Decimal,
    average_price: Decimal,
    last_price: Decimal | None,
) -> None:
    key = (tradingsymbol, exchange)
    existing = merged.get(key)
    if existing is None:
        merged[key] = _MergedEntry(
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            isin=isin,
            quantity=quantity,
            total_cost=quantity * average_price,
            last_known_price=last_price,
        )
        return

    existing.quantity += quantity
    existing.total_cost += quantity * average_price
    if existing.isin is None and isin is not None:
        existing.isin = isin
    if last_price is not None:
        existing.last_known_price = last_price


def merge_holdings_and_positions(
    user_id: UUID,
    raw_holdings: list[dict[str, Any]] | None,
    raw_positions: dict[str, Any] | None,
) -> list[Holding]:
    """Merge Zerodha settled/T1 holdings with equity CNC net delivery positions."""
    merged: dict[tuple[str, Literal["NSE", "BSE"]], _MergedEntry] = {}

    for item in raw_holdings or []:
        symbol = str(item.get("tradingsymbol") or "").strip().upper()
        if not symbol:
            continue
        exchange = _normalize_exchange(item.get("exchange") or "NSE")
        if exchange is None:
            continue

        total_qty = _parse_decimal(item.get("quantity")) + _parse_decimal(item.get("t1_quantity"))
        if total_qty <= 0:
            continue

        avg_price = _parse_decimal(item.get("average_price"))
        if avg_price < 0:
            continue

        last_price_raw = item.get("last_price")
        last_price = _parse_decimal(last_price_raw) if last_price_raw is not None else None
        isin = str(item["isin"]).strip() if item.get("isin") else None

        _merge_entry(
            merged,
            tradingsymbol=symbol,
            exchange=exchange,
            isin=isin,
            quantity=total_qty,
            average_price=avg_price,
            last_price=last_price,
        )

    net_positions = (raw_positions or {}).get("net") or []
    for pos in net_positions:
        raw_exchange = str(pos.get("exchange") or "").strip().upper()
        if raw_exchange not in _EQUITY_EXCHANGES:
            continue
        exchange: Literal["NSE", "BSE"] = "NSE" if raw_exchange == "NSE" else "BSE"

        product = str(pos.get("product") or "").strip().upper()
        if product != "CNC":
            continue

        qty = _parse_decimal(pos.get("quantity"))
        if qty <= 0:
            continue

        symbol = str(pos.get("tradingsymbol") or "").strip().upper()
        if not symbol:
            continue

        avg_raw = pos.get("average_price")
        if avg_raw is None:
            avg_raw = pos.get("buy_price")
        avg_price = _parse_decimal(avg_raw)
        if avg_price < 0:
            continue

        last_price_raw = pos.get("last_price")
        last_price = _parse_decimal(last_price_raw) if last_price_raw is not None else None

        _merge_entry(
            merged,
            tradingsymbol=symbol,
            exchange=exchange,
            isin=None,
            quantity=qty,
            average_price=avg_price,
            last_price=last_price,
        )

    holdings: list[Holding] = []
    for key in sorted(merged.keys()):
        entry = merged[key]
        if entry.quantity <= 0:
            continue
        weighted_avg = (entry.total_cost / entry.quantity).quantize(
            _QUANT_4, rounding=ROUND_HALF_UP
        )
        quantized_qty = entry.quantity.quantize(_QUANT_4, rounding=ROUND_HALF_UP)
        quantized_last = (
            entry.last_known_price.quantize(_QUANT_4, rounding=ROUND_HALF_UP)
            if entry.last_known_price is not None
            else None
        )
        holdings.append(
            Holding(
                user_id=user_id,
                tradingsymbol=entry.tradingsymbol,
                exchange=entry.exchange,
                isin=entry.isin,
                sector=get_sector_for_symbol(entry.tradingsymbol),
                quantity=quantized_qty,
                average_price=weighted_avg,
                last_known_price=quantized_last,
                source="zerodha",
            )
        )
    return holdings


def sync_user_holdings(
    user_id: UUID,
    kite: KiteConnect | Any,
    repo: PortfolioRepository | None = None,
) -> list[Holding]:
    """Fetch holdings and CNC positions from Zerodha and cache them in Postgres."""
    active_repo = repo if repo is not None else PortfolioRepository()
    raw_holdings = kite.holdings()
    raw_positions = kite.positions()
    holdings = merge_holdings_and_positions(
        user_id=user_id,
        raw_holdings=raw_holdings,
        raw_positions=raw_positions,
    )
    active_repo.replace_zerodha_holdings(user_id=user_id, holdings=holdings)
    return holdings
