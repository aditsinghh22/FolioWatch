"""Abstract market data provider interface and canonical NSE sector mapping."""

from __future__ import annotations

from abc import ABC, abstractmethod

from app.db.models import MarketContext, Quote

# Starter static sector mapping for top Nifty 100 NSE symbols (§7.3).
# Unknown symbols default to None and are compared against NIFTY50.
COMMON_NSE_SECTORS: dict[str, str] = {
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
    if normalized.endswith(".NS") or normalized.endswith(".BO"):
        normalized = normalized[:-3]
    return COMMON_NSE_SECTORS.get(normalized)


class MarketDataProvider(ABC):
    """Abstract interface for fetching live equity quotes and benchmark context."""

    @abstractmethod
    async def fetch_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Fetch live quotes keyed by bare NSE tradingsymbol."""

    @abstractmethod
    async def fetch_market_context(self, sectors: set[str]) -> MarketContext:
        """Fetch Nifty 50, India VIX, and day change percentages for requested sectors."""
