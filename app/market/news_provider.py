"""Live Indian equity and market news providers (free Google News India RSS)."""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from urllib.parse import quote_plus

import httpx
from pydantic import BaseModel

logger = logging.getLogger(__name__)

GOOGLE_NEWS_RSS_BASE = "https://news.google.com/rss/search"


class NewsHeadline(BaseModel):
    """Normalized public news headline item."""

    title: str
    source: str | None = None
    published_at: str | None = None
    link: str | None = None


class NewsProvider(ABC):
    """Abstract interface for fetching recent stock-specific and market-wide news."""

    @abstractmethod
    async def fetch_symbol_news(
        self,
        symbol: str,
        limit: int = 5,
        days: int = 3,
    ) -> list[NewsHeadline]:
        """Fetch recent headlines for a bare NSE equity symbol."""

    @abstractmethod
    async def fetch_market_news(
        self,
        limit: int = 5,
        days: int = 2,
    ) -> list[NewsHeadline]:
        """Fetch recent Indian equity market headlines (Nifty, Sensex, macro)."""


def _clean_symbol(symbol: str) -> str:
    cleaned = symbol.strip().upper()
    if cleaned.endswith((".NS", ".BO")):
        cleaned = cleaned[:-3]
    return cleaned


def _child_text(item: ET.Element, tag: str) -> str | None:
    el = item.find(tag)
    if el is None or el.text is None:
        return None
    value = el.text.strip()
    return value or None


def parse_google_news_rss(xml_text: str, *, limit: int = 5) -> list[NewsHeadline]:
    """Parse Google News RSS XML into capped NewsHeadline models."""
    if limit <= 0 or not xml_text.strip():
        return []

    root = ET.fromstring(xml_text)
    headlines: list[NewsHeadline] = []
    for item in root.findall(".//item"):
        title = _child_text(item, "title")
        if not title:
            continue
        headlines.append(
            NewsHeadline(
                title=title,
                source=_child_text(item, "source"),
                published_at=_child_text(item, "pubDate"),
                link=_child_text(item, "link"),
            )
        )
        if len(headlines) >= limit:
            break
    return headlines


class GoogleNewsRSSProvider(NewsProvider):
    """Free Google News India RSS fetcher with fail-safe error handling."""

    def __init__(self, *, timeout: float = 5.0) -> None:
        self._timeout = timeout

    async def _fetch_rss(self, query: str, *, limit: int) -> list[NewsHeadline]:
        if limit <= 0:
            return []

        encoded_query = quote_plus(query)
        url = f"{GOOGLE_NEWS_RSS_BASE}?q={encoded_query}&hl=en-IN&gl=IN&ceid=IN:en"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(url)
                response.raise_for_status()
            return parse_google_news_rss(response.text, limit=limit)
        except (httpx.HTTPError, ET.ParseError) as exc:
            logger.warning("Google News RSS fetch failed for query %r: %s", query, exc)
            return []
        except Exception as exc:
            logger.warning("Unexpected error fetching Google News RSS for %r: %s", query, exc)
            return []

    async def fetch_symbol_news(
        self,
        symbol: str,
        limit: int = 5,
        days: int = 3,
    ) -> list[NewsHeadline]:
        """Fetch recent India news headlines for an NSE stock symbol."""
        cleaned = _clean_symbol(symbol)
        if not cleaned:
            return []
        query = f'"{cleaned}" NSE stock when:{days}d'
        return await self._fetch_rss(query, limit=limit)

    async def fetch_market_news(
        self,
        limit: int = 5,
        days: int = 2,
    ) -> list[NewsHeadline]:
        """Fetch recent Indian stock market (Nifty/Sensex) headlines."""
        query = f'"Indian stock market" Nifty Sensex when:{days}d'
        return await self._fetch_rss(query, limit=limit)
