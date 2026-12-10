"""Unit tests for MarketDataProvider, YFinanceMarketDataProvider, and sector mapping."""

from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd
import pytest

from app.broker import zerodha as zerodha_module
from app.market import base as market_base
from app.market import yfinance_provider as yf_mod
from app.market.base import COMMON_NSE_SECTORS, MarketDataProvider, get_sector_for_symbol
from app.market.yfinance_provider import (
    INDIA_VIX,
    NIFTY50,
    SECTOR_INDICES,
    YFinanceMarketDataProvider,
    to_yf_symbol,
)


def _build_single_ticker_df(
    closes: list[float],
    volumes: list[float] | None = None,
    opens: list[float] | None = None,
) -> pd.DataFrame:
    dates = pd.date_range("2026-11-10", periods=len(closes), freq="B")
    data: dict[str, Any] = {
        "Open": opens if opens is not None else closes,
        "High": closes,
        "Low": closes,
        "Close": closes,
        "Volume": volumes if volumes is not None else [100_000] * len(closes),
    }
    return pd.DataFrame(data, index=dates)


def _build_multi_ticker_df(
    per_ticker: dict[str, pd.DataFrame],
    *,
    group_by: str = "ticker",
) -> pd.DataFrame:
    if group_by == "ticker":
        return pd.concat(per_ticker, axis=1)
    swapped = pd.concat(per_ticker, axis=1)
    swapped.columns = swapped.columns.swaplevel(0, 1)
    return swapped


def test_market_data_provider_is_abstract() -> None:
    with pytest.raises(TypeError):
        MarketDataProvider()  # type: ignore[abstract]


def test_symbol_translation_and_single_sector_source_of_truth() -> None:
    assert to_yf_symbol("hdfcbank") == "HDFCBANK.NS"
    assert to_yf_symbol("TCS.NS") == "TCS.NS"
    assert to_yf_symbol("RELIANCE.BO") == "RELIANCE.BO"
    assert to_yf_symbol("^NSEI") == "^NSEI"

    assert yf_mod.COMMON_NSE_SECTORS is market_base.COMMON_NSE_SECTORS
    assert zerodha_module.get_sector_for_symbol is market_base.get_sector_for_symbol
    assert get_sector_for_symbol("HDFCBANK") == "BANK"
    assert get_sector_for_symbol("TCS.NS") == "IT"
    assert get_sector_for_symbol("UNKNOWNXYZ") is None
    assert COMMON_NSE_SECTORS["RELIANCE"] == "ENERGY"


async def test_fetch_quotes_empty_list_skips_download(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def _fail_if_called(**_kwargs: Any) -> pd.DataFrame:
        nonlocal called
        called = True
        return pd.DataFrame()

    monkeypatch.setattr(yf_mod.yf, "download", _fail_if_called)
    provider = YFinanceMarketDataProvider()
    assert await provider.fetch_quotes([]) == {}
    assert called is False


async def test_fetch_quotes_batch_computes_pct_and_avg_volume_20d(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, Any]] = []

    # 21 prior days with volume 1000 + latest day with volume 3500 -> avg_volume_20d = 1000
    hdfc_closes = [1500.0] * 20 + [1500.0, 1575.0]
    hdfc_volumes = [1000.0] * 21 + [3500.0]
    hdfc_df = _build_single_ticker_df(hdfc_closes, hdfc_volumes)

    tcs_df = _build_single_ticker_df([4000.0, 3920.0], [5000.0, 7500.0])
    unknown_df = _build_single_ticker_df([200.0, 210.0], [100.0, 150.0])

    batch_df = _build_multi_ticker_df(
        {
            "HDFCBANK.NS": hdfc_df,
            "TCS.NS": tcs_df,
            "SMALLCAP.NS": unknown_df,
        },
        group_by="ticker",
    )

    def _fake_download(**kwargs: Any) -> pd.DataFrame:
        captured_calls.append(kwargs)
        return batch_df

    monkeypatch.setattr(yf_mod.yf, "download", _fake_download)

    provider = YFinanceMarketDataProvider()
    quotes = await provider.fetch_quotes(["hdfcbank", "TCS", "HDFCBANK", "SMALLCAP"])

    assert len(captured_calls) == 1
    assert captured_calls[0]["tickers"] == ["HDFCBANK.NS", "TCS.NS", "SMALLCAP.NS"]
    assert captured_calls[0]["period"] == "1mo"
    assert captured_calls[0]["interval"] == "1d"

    assert set(quotes.keys()) == {"HDFCBANK", "TCS", "SMALLCAP"}

    hdfc = quotes["HDFCBANK"]
    assert hdfc.tradingsymbol == "HDFCBANK"
    assert hdfc.price == pytest.approx(1575.0)
    assert hdfc.prev_close == pytest.approx(1500.0)
    assert hdfc.day_change_pct == pytest.approx(5.0)
    assert hdfc.volume == 3500
    assert hdfc.avg_volume_20d == 1000
    assert hdfc.sector == "BANK"

    tcs = quotes["TCS"]
    assert tcs.day_change_pct == pytest.approx(-2.0)
    assert tcs.avg_volume_20d == 5000
    assert tcs.sector == "IT"

    smallcap = quotes["SMALLCAP"]
    assert smallcap.sector is None


async def test_fetch_quotes_single_ticker_flat_dataframe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    single_df = _build_single_ticker_df([100.0, 104.0], [2000.0, 4000.0])
    monkeypatch.setattr(yf_mod.yf, "download", lambda **_kwargs: single_df)

    provider = YFinanceMarketDataProvider()
    quotes = await provider.fetch_quotes(["INFY"])

    assert list(quotes.keys()) == ["INFY"]
    assert quotes["INFY"].price == pytest.approx(104.0)
    assert quotes["INFY"].day_change_pct == pytest.approx(4.0)
    assert quotes["INFY"].sector == "IT"


async def test_fetch_quotes_skips_nan_and_bad_tickers_without_crashing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: Any,
) -> None:
    good_df = _build_single_ticker_df([1000.0, 1025.0], [500.0, 600.0])
    nan_df = _build_single_ticker_df([np.nan, np.nan], [np.nan, np.nan])
    zero_prev_df = _build_single_ticker_df([0.0, 100.0], [100.0, 100.0])

    batch_df = _build_multi_ticker_df(
        {
            "SBIN.NS": good_df,
            "BADNAN.NS": nan_df,
            "ZEROPREV.NS": zero_prev_df,
        },
        group_by="column",
    )
    monkeypatch.setattr(yf_mod.yf, "download", lambda **_kwargs: batch_df)

    provider = YFinanceMarketDataProvider()
    with caplog.at_level(logging.WARNING):
        quotes = await provider.fetch_quotes(["SBIN", "BADNAN", "ZEROPREV", "MISSING"])

    assert list(quotes.keys()) == ["SBIN"]
    assert quotes["SBIN"].day_change_pct == pytest.approx(2.5)
    assert "BADNAN" in caplog.text
    assert "MISSING" in caplog.text


async def test_fetch_quotes_handles_download_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(**_kwargs: Any) -> pd.DataFrame:
        raise RuntimeError("Yahoo Finance timeout")

    monkeypatch.setattr(yf_mod.yf, "download", _boom)

    provider = YFinanceMarketDataProvider()
    assert await provider.fetch_quotes(["HDFCBANK"]) == {}


async def test_fetch_market_context_benchmarks_and_sectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_tickers: list[str] = []
    batch_df = _build_multi_ticker_df(
        {
            NIFTY50: _build_single_ticker_df([24000.0, 24240.0]),
            INDIA_VIX: _build_single_ticker_df([14.0, 15.25]),
            SECTOR_INDICES["BANK"]: _build_single_ticker_df([52000.0, 52520.0]),
            SECTOR_INDICES["IT"]: _build_single_ticker_df([40000.0, 39600.0]),
            SECTOR_INDICES["AUTO"]: _build_single_ticker_df([np.nan, np.nan]),
        }
    )

    def _fake_download(**kwargs: Any) -> pd.DataFrame:
        captured_tickers.extend(kwargs["tickers"])
        return batch_df

    monkeypatch.setattr(yf_mod.yf, "download", _fake_download)

    provider = YFinanceMarketDataProvider()
    ctx = await provider.fetch_market_context({"BANK", "IT", "AUTO", "NON_EXISTENT"})

    assert NIFTY50 in captured_tickers
    assert INDIA_VIX in captured_tickers
    assert SECTOR_INDICES["BANK"] in captured_tickers
    assert SECTOR_INDICES["IT"] in captured_tickers

    assert ctx.nifty50_pct == pytest.approx(1.0)
    assert ctx.india_vix == pytest.approx(15.25)
    assert ctx.sector_changes["BANK"] == pytest.approx(1.0)
    assert ctx.sector_changes["IT"] == pytest.approx(-1.0)
    assert "AUTO" not in ctx.sector_changes
    assert "NON_EXISTENT" not in ctx.sector_changes


async def test_fetch_market_context_handles_download_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(yf_mod.yf, "download", lambda **_kwargs: pd.DataFrame())
    provider = YFinanceMarketDataProvider()
    ctx = await provider.fetch_market_context({"BANK"})
    assert ctx.nifty50_pct == 0.0
    assert ctx.india_vix == 0.0
    assert ctx.sector_changes == {}
