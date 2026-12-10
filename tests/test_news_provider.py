"""Unit tests for GoogleNewsRSSProvider using mocked HTTP responses via respx."""

from __future__ import annotations

import logging

import httpx
import pytest
import respx

from app.market.news_provider import GOOGLE_NEWS_RSS_BASE, GoogleNewsRSSProvider

SAMPLE_RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Google News</title>
    <item>
      <title>TCS wins multi-year cloud transformation deal - Economic Times</title>
      <link>https://example.com/tcs-deal</link>
      <pubDate>Thu, 10 Dec 2026 06:15:00 GMT</pubDate>
      <source url="https://economictimes.indiatimes.com">Economic Times</source>
    </item>
    <item>
      <title>IT index edges higher ahead of US Fed minutes - Mint</title>
      <link>https://example.com/it-index</link>
      <pubDate>Thu, 10 Dec 2026 05:30:00 GMT</pubDate>
      <source url="https://livemint.com">Mint</source>
    </item>
    <item>
      <title>Brokerages review Q3 margin outlook for tier-1 IT - Moneycontrol</title>
      <link>https://example.com/q3-it</link>
      <pubDate>Wed, 09 Dec 2026 11:00:00 GMT</pubDate>
      <source url="https://moneycontrol.com">Moneycontrol</source>
    </item>
  </channel>
</rss>
"""


@pytest.mark.asyncio
@respx.mock
async def test_fetch_symbol_news_parses_rss_and_caps_limit() -> None:
    route = respx.get(GOOGLE_NEWS_RSS_BASE).mock(
        return_value=httpx.Response(200, text=SAMPLE_RSS_XML)
    )
    provider = GoogleNewsRSSProvider(timeout=5.0)

    headlines = await provider.fetch_symbol_news("TCS.NS", limit=2, days=3)

    assert route.called
    req_url = str(route.calls[0].request.url)
    assert "hl=en-IN" in req_url
    assert "gl=IN" in req_url
    assert "ceid=IN%3Aen" in req_url or "ceid=IN:en" in req_url
    assert "TCS" in req_url
    assert "when%3A3d" in req_url or "when:3d" in req_url

    assert len(headlines) == 2
    assert headlines[0].title == "TCS wins multi-year cloud transformation deal - Economic Times"
    assert headlines[0].source == "Economic Times"
    assert headlines[0].published_at == "Thu, 10 Dec 2026 06:15:00 GMT"
    assert headlines[0].link == "https://example.com/tcs-deal"
    assert headlines[1].source == "Mint"


@pytest.mark.asyncio
@respx.mock
async def test_fetch_market_news_parses_rss() -> None:
    route = respx.get(GOOGLE_NEWS_RSS_BASE).mock(
        return_value=httpx.Response(200, text=SAMPLE_RSS_XML)
    )
    provider = GoogleNewsRSSProvider()

    headlines = await provider.fetch_market_news(limit=5, days=2)

    assert route.called
    req_url = str(route.calls[0].request.url)
    assert "Indian+stock+market" in req_url
    assert "Nifty" in req_url
    assert len(headlines) == 3


@pytest.mark.asyncio
@respx.mock
async def test_fetch_news_returns_empty_list_on_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    respx.get(GOOGLE_NEWS_RSS_BASE).mock(side_effect=httpx.ReadTimeout("timed out"))
    provider = GoogleNewsRSSProvider(timeout=1.0)

    with caplog.at_level(logging.WARNING):
        headlines = await provider.fetch_symbol_news("RELIANCE")

    assert headlines == []
    assert "Google News RSS fetch failed" in caplog.text


@pytest.mark.asyncio
@respx.mock
async def test_fetch_news_returns_empty_list_on_http_error_or_bad_xml(
    caplog: pytest.LogCaptureFixture,
) -> None:
    respx.get(GOOGLE_NEWS_RSS_BASE).mock(return_value=httpx.Response(503, text="Service Down"))
    provider = GoogleNewsRSSProvider()

    with caplog.at_level(logging.WARNING):
        assert await provider.fetch_market_news() == []

    respx.get(GOOGLE_NEWS_RSS_BASE).mock(return_value=httpx.Response(200, text="<rss><broken"))
    with caplog.at_level(logging.WARNING):
        assert await provider.fetch_symbol_news("INFY") == []
    assert "Google News RSS fetch failed" in caplog.text
