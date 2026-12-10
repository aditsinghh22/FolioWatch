"""Yahoo Finance market data provider for NSE equities, benchmarks, and sectors."""

from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

import pandas as pd
import yfinance as yf

from app.db.models import MarketContext, Quote
from app.market.base import COMMON_NSE_SECTORS, MarketDataProvider, get_sector_for_symbol

logger = logging.getLogger(__name__)

NIFTY50 = "^NSEI"
INDIA_VIX = "^INDIAVIX"

SECTOR_INDICES: dict[str, str] = {
    "BANK": "^NSEBANK",
    "IT": "^CNXIT",
    "AUTO": "^CNXAUTO",
    "PHARMA": "^CNXPHARMA",
    "FMCG": "^CNXFMCG",
    "METAL": "^CNXMETAL",
    "ENERGY": "^CNXENERGY",
    "REALTY": "^CNXREALTY",
    "FINANCE": "^CNXFIN",
}

__all__ = [
    "COMMON_NSE_SECTORS",
    "INDIA_VIX",
    "NIFTY50",
    "SECTOR_INDICES",
    "YFinanceMarketDataProvider",
    "get_sector_for_symbol",
    "to_yf_symbol",
]


def to_yf_symbol(symbol: str) -> str:
    """Translate a bare NSE symbol (e.g. HDFCBANK) into Yahoo Finance format (HDFCBANK.NS)."""
    cleaned = symbol.strip().upper()
    if cleaned.endswith((".NS", ".BO")) or cleaned.startswith("^"):
        return cleaned
    return f"{cleaned}.NS"


def _normalize_bare_symbol(symbol: str) -> str:
    cleaned = symbol.strip().upper()
    if cleaned.endswith(".NS"):
        return cleaned[:-3]
    return cleaned


def _download_history(tickers: list[str]) -> pd.DataFrame | None:
    """Execute a synchronous batched 1-month daily download via yfinance."""
    return yf.download(
        tickers=tickers if len(tickers) > 1 else tickers[0],
        period="1mo",
        interval="1d",
        group_by="ticker",
        auto_adjust=True,
        progress=False,
        threads=True,
    )


def _extract_ticker_frame(
    df: pd.DataFrame | None,
    yf_ticker: str,
    total_tickers: int,
) -> pd.DataFrame | None:
    """Extract a single-ticker OHLCV DataFrame from single- or multi-index download output."""
    if df is None or df.empty:
        return None

    if isinstance(df.columns, pd.MultiIndex):
        level_0 = df.columns.get_level_values(0)
        level_1 = df.columns.get_level_values(1)
        if yf_ticker in level_0:
            sub = df[yf_ticker]
            return sub if isinstance(sub, pd.DataFrame) else None
        if yf_ticker in level_1:
            sub = df.xs(yf_ticker, axis=1, level=1)
            return sub if isinstance(sub, pd.DataFrame) else None
        return None

    if total_tickers == 1:
        return df
    return None


def _compute_price_and_change(ticker_df: pd.DataFrame) -> tuple[float, float, float] | None:
    """Compute (price, prev_close, day_change_pct) from daily history, or None if invalid."""
    if "Close" not in ticker_df.columns:
        return None

    closes = pd.to_numeric(ticker_df["Close"], errors="coerce").dropna()
    if closes.empty:
        return None

    price = float(closes.iloc[-1])
    if not math.isfinite(price) or price <= 0:
        return None

    if len(closes) >= 2:
        prev_close = float(closes.iloc[-2])
    elif "Open" in ticker_df.columns:
        opens = pd.to_numeric(ticker_df["Open"], errors="coerce").dropna()
        prev_close = float(opens.iloc[-1]) if not opens.empty else price
    else:
        prev_close = price

    if not math.isfinite(prev_close) or prev_close <= 0:
        return None

    day_change_pct = ((price - prev_close) / prev_close) * 100.0
    return price, prev_close, day_change_pct


def _compute_volumes(ticker_df: pd.DataFrame) -> tuple[int | None, int | None]:
    """Extract latest volume and prior 20-day average daily volume."""
    if "Volume" not in ticker_df.columns or "Close" not in ticker_df.columns:
        return None, None

    closes = pd.to_numeric(ticker_df["Close"], errors="coerce").dropna()
    if closes.empty:
        return None, None

    volumes = pd.to_numeric(ticker_df["Volume"], errors="coerce").reindex(closes.index)

    latest_raw: Any = volumes.iloc[-1]
    latest_volume: int | None = None
    if pd.notna(latest_raw) and math.isfinite(float(latest_raw)) and float(latest_raw) >= 0:
        latest_volume = int(float(latest_raw))

    valid_volumes = volumes.dropna()
    valid_volumes = valid_volumes[valid_volumes >= 0]
    if valid_volumes.empty:
        return latest_volume, None

    prior_window = valid_volumes.iloc[:-1].tail(20) if len(valid_volumes) >= 2 else valid_volumes
    if prior_window.empty:
        return latest_volume, None

    mean_vol = float(prior_window.mean())
    avg_volume_20d = int(round(mean_vol)) if math.isfinite(mean_vol) and mean_vol > 0 else None
    return latest_volume, avg_volume_20d


class YFinanceMarketDataProvider(MarketDataProvider):
    """MarketDataProvider backed by batched non-blocking yfinance downloads."""

    async def fetch_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Fetch live quotes for bare NSE symbols in one batched yfinance call."""
        symbol_pairs: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        for raw_symbol in symbols:
            bare = _normalize_bare_symbol(raw_symbol)
            if not bare or bare in seen_keys:
                continue
            seen_keys.add(bare)
            symbol_pairs.append((bare, to_yf_symbol(bare)))

        if not symbol_pairs:
            return {}

        yf_tickers = [yf_sym for _, yf_sym in symbol_pairs]
        try:
            history_df = await asyncio.to_thread(_download_history, yf_tickers)
        except Exception as exc:
            logger.warning("Batched yfinance quote download failed: %s", exc)
            return {}

        if history_df is None or history_df.empty:
            logger.warning("Batched yfinance quote download returned empty DataFrame")
            return {}

        quotes: dict[str, Quote] = {}
        total = len(yf_tickers)
        for bare_symbol, yf_ticker in symbol_pairs:
            try:
                ticker_df = _extract_ticker_frame(history_df, yf_ticker, total)
                if ticker_df is None or ticker_df.empty:
                    logger.warning("Skipping %s (%s): empty ticker history", bare_symbol, yf_ticker)
                    continue

                computed = _compute_price_and_change(ticker_df)
                if computed is None:
                    logger.warning(
                        "Skipping %s (%s): invalid or NaN price data", bare_symbol, yf_ticker
                    )
                    continue

                price, prev_close, day_change_pct = computed
                volume, avg_volume_20d = _compute_volumes(ticker_df)
                quotes[bare_symbol] = Quote(
                    tradingsymbol=bare_symbol,
                    price=price,
                    prev_close=prev_close,
                    day_change_pct=day_change_pct,
                    volume=volume,
                    avg_volume_20d=avg_volume_20d,
                    sector=get_sector_for_symbol(bare_symbol),
                )
            except Exception as exc:
                logger.warning(
                    "Skipping %s (%s) due to parse error: %s",
                    bare_symbol,
                    yf_ticker,
                    exc,
                )
                continue

        return quotes

    async def fetch_market_context(self, sectors: set[str]) -> MarketContext:
        """Fetch Nifty 50 change %, India VIX level, and requested sector index changes."""
        tickers: list[str] = [NIFTY50, INDIA_VIX]
        requested_sectors: list[tuple[str, str]] = []
        for sector in sorted(sectors):
            normalized_sector = sector.strip().upper()
            index_ticker = SECTOR_INDICES.get(normalized_sector)
            if index_ticker is None:
                continue
            requested_sectors.append((normalized_sector, index_ticker))
            if index_ticker not in tickers:
                tickers.append(index_ticker)

        try:
            history_df = await asyncio.to_thread(_download_history, tickers)
        except Exception as exc:
            logger.warning("Batched yfinance market context download failed: %s", exc)
            return MarketContext(nifty50_pct=0.0, india_vix=0.0, sector_changes={})

        if history_df is None or history_df.empty:
            logger.warning("Batched yfinance market context returned empty DataFrame")
            return MarketContext(nifty50_pct=0.0, india_vix=0.0, sector_changes={})

        total = len(tickers)

        nifty50_pct = 0.0
        try:
            nifty_df = _extract_ticker_frame(history_df, NIFTY50, total)
            nifty_stats = _compute_price_and_change(nifty_df) if nifty_df is not None else None
            if nifty_stats is not None:
                nifty50_pct = nifty_stats[2]
            else:
                logger.warning("Missing or invalid %s data in market context", NIFTY50)
        except Exception as exc:
            logger.warning("Failed to parse %s in market context: %s", NIFTY50, exc)

        india_vix = 0.0
        try:
            vix_df = _extract_ticker_frame(history_df, INDIA_VIX, total)
            vix_stats = _compute_price_and_change(vix_df) if vix_df is not None else None
            if vix_stats is not None:
                india_vix = vix_stats[0]
            else:
                logger.warning("Missing or invalid %s data in market context", INDIA_VIX)
        except Exception as exc:
            logger.warning("Failed to parse %s in market context: %s", INDIA_VIX, exc)

        sector_changes: dict[str, float] = {}
        for sector_name, index_ticker in requested_sectors:
            try:
                sec_df = _extract_ticker_frame(history_df, index_ticker, total)
                sec_stats = _compute_price_and_change(sec_df) if sec_df is not None else None
                if sec_stats is None:
                    logger.warning(
                        "Skipping sector %s (%s): missing or NaN index data",
                        sector_name,
                        index_ticker,
                    )
                    continue
                sector_changes[sector_name] = sec_stats[2]
            except Exception as exc:
                logger.warning(
                    "Skipping sector %s (%s) due to parse error: %s",
                    sector_name,
                    index_ticker,
                    exc,
                )
                continue

        return MarketContext(
            nifty50_pct=nifty50_pct,
            india_vix=india_vix,
            sector_changes=sector_changes,
        )
