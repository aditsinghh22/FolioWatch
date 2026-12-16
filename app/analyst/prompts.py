"""Prompt builders and non-advisory guardrails for the FolioWatch Gemini Analyst."""

from __future__ import annotations

from collections import defaultdict
from typing import Literal

from app.db.models import AnomalyTrigger, ChatMessage, Holding, MarketContext, Quote, User
from app.market.base import get_sector_for_symbol
from app.market.news_provider import NewsHeadline
from app.time_utils import now_ist

Language = Literal["en", "hinglish"]

FALLBACK_NO_NEWS_TEXT = (
    "No specific company news or exchange filing found right now — "
    "move appears technical/sector-driven."
)
FALLBACK_PUBLIC_NEWS_TEXT = "No clear stock-specific catalyst found in public news"

INTENT_CLASSIFIER_SYSTEM_PROMPT = (
    "You are an intent classifier for an Indian equity portfolio WhatsApp assistant.\n"
    "Classify the user's current message into exactly one intent, using Recent Chat History "
    "when the user is replying to a pending trade clarification:\n"
    '- "portfolio_update": the user is reporting a completed stock buy or sell trade OR '
    "completing a missing field (such as price, quantity, or ticker) for a trade started in "
    "Recent Chat History.\n"
    "  * Accept flexible natural phrasings regardless of word order or filler words like "
    '"more", "extra", "additional", "shares", "@", or "at current rate" — e.g. '
    '"Bought 20 TCS at 3950", "bought 2 more TCS at 3950", "bought 2 INFY more at 1125", '
    '"Bought 2 more TCS at current rate", "Sold 10 INFY", "Added 5 RELIANCE @ 2900".\n'
    '  * If the user says "at current rate", "at CMP", or omits the price, STILL classify as '
    '"portfolio_update" with price=null (never classify it as "question").\n'
    "  * Multi-turn resolution: If Recent Chat History shows FolioWatch just asked for a "
    "missing trade field (e.g., buy price per share) and the Current Message supplies it "
    '(e.g., Turn 1: "Bought 2 more TCS at current rate" -> Bot asks for buy price -> '
    'Turn 2: "3950" or "₹3,950" or "at 3950"), combine the prior turn\'s action, '
    "tradingsymbol, and quantity with the Current Message's value into a complete "
    '"portfolio_update".\n'
    "  * Set action to 'buy' or 'sell'.\n"
    "  * Set tradingsymbol to the uppercase NSE ticker symbol (e.g. TCS, RELIANCE, HDFCBANK).\n"
    "  * Set quantity to the numeric share count.\n"
    "  * Set price to the numeric per-share price in INR if stated, otherwise null.\n"
    '- "sync": the user explicitly asks to sync or refresh their Zerodha account.\n'
    '- "question": any portfolio query, market/stock question, or general greeting.\n'
    "  * Leave action, tradingsymbol, quantity, and price as null."
)


def _normalize_lang(preferred_lang: str | None) -> Language:
    """Normalize user language preference to 'en' or 'hinglish'."""
    if preferred_lang == "hinglish":
        return "hinglish"
    return "en"


def _language_instruction(lang: Language) -> str:
    """Return explicit output language instructions for English or WhatsApp Hinglish."""
    if lang == "hinglish":
        return (
            "Write in natural WhatsApp Hinglish (conversational Hindi + English in Roman script, "
            "e.g., 'Aaj TCS 4.2% gira hai, aapke portfolio pe ₹12,400 ka impact hai'). "
            "Keep stock tickers, numbers, ₹ amounts, and market terms in English."
        )
    return "Write in crisp, clear English."


def _build_system_prompt(
    role_instruction: str,
    preferred_lang: str | None,
    *,
    max_words: int,
    include_uncertainty: bool = True,
) -> str:
    """Assemble a guarded system prompt enforcing all FolioWatch §9.2 constraints."""
    lang = _normalize_lang(preferred_lang)
    guardrails = [
        f"Role: {role_instruction}",
        f"1. Language: {_language_instruction(lang)}",
        (
            "2. Strict Factual Attribution Only: Report ONLY verified price moves, rupee (₹) "
            "portfolio impact, index/sector comparison, and grounded news or NSE/BSE exchange "
            "filings. NEVER recommend buying, selling, holding, averaging down, or booking "
            "profits, and NEVER predict future prices or price targets."
        ),
        (
            "3. WhatsApp-Native Formatting: Use WhatsApp bold (*text*), bullet points (•), and "
            "short scannable lines. Do NOT use markdown # headers, **double asterisks**, or "
            f"markdown tables. Keep the total response strictly under {max_words} words."
        ),
    ]
    if include_uncertainty:
        guardrails.append(
            "4. Honest Uncertainty: Rely on the Recent Public Headlines (India) provided in the "
            "prompt (or live Google Search if enabled). If none explain the move, state "
            f'explicitly: "{FALLBACK_PUBLIC_NEWS_TEXT}" (or "{FALLBACK_NO_NEWS_TEXT}").'
        )
    return "\n".join(guardrails)


def format_news_headlines(news_headlines: list[NewsHeadline] | None) -> str:
    """Format public Indian news headlines into a compact prompt section."""
    if not news_headlines:
        return ""
    lines = ["Recent Public Headlines (India):"]
    for item in news_headlines:
        meta_parts = [p for p in (item.source, item.published_at) if p]
        suffix = f" ({' | '.join(meta_parts)})" if meta_parts else ""
        lines.append(f"• {item.title}{suffix}")
    return "\n".join(lines)


def format_market_context(market_context: MarketContext | None) -> str:
    """Format Nifty 50, India VIX, and sector index changes for prompt context."""
    if market_context is None:
        return "Market Context: Unavailable"
    sectors = (
        ", ".join(
            f"{sec}: {chg:+.2f}%" for sec, chg in sorted(market_context.sector_changes.items())
        )
        or "None"
    )
    return (
        f"Nifty 50: {market_context.nifty50_pct:+.2f}% | "
        f"India VIX: {market_context.india_vix:.2f} | "
        f"Sectors: {sectors}"
    )


def format_holdings_summary(
    holdings: list[Holding],
    quotes: dict[str, Quote] | None = None,
) -> str:
    """Format cached holdings and live quotes into a compact prompt table."""
    if not holdings:
        return "Portfolio Holdings: None cached."

    quote_map = quotes or {}
    lines: list[str] = []
    total_value = 0.0
    total_invested = 0.0
    total_day_pnl = 0.0

    for h in holdings:
        qty = float(h.quantity)
        avg = float(h.average_price)
        invested = qty * avg
        sector = h.sector or get_sector_for_symbol(h.tradingsymbol) or "OTHER"
        quote = quote_map.get(h.tradingsymbol)
        if quote is not None:
            ltp = quote.price
            day_pct = quote.day_change_pct
            day_pnl = (quote.price - quote.prev_close) * qty
            val = qty * ltp
            total_day_pnl += day_pnl
            line = (
                f"- {h.tradingsymbol} ({sector}): "
                f"qty={qty:g}, avg=₹{avg:,.2f}, ltp=₹{ltp:,.2f} ({day_pct:+.2f}%), "
                f"value=₹{val:,.0f}, day_pnl=₹{day_pnl:+,.0f}, "
                f"total_pnl=₹{(val - invested):+,.0f}"
            )
        else:
            ltp = float(h.last_known_price) if h.last_known_price is not None else avg
            val = qty * ltp
            line = (
                f"- {h.tradingsymbol} ({sector}): "
                f"qty={qty:g}, avg=₹{avg:,.2f}, last_known=₹{ltp:,.2f}, value=₹{val:,.0f}"
            )
        total_invested += invested
        total_value += val
        lines.append(line)

    overall_pnl = total_value - total_invested
    overall_pct = ((overall_pnl / total_invested) * 100.0) if total_invested > 0 else 0.0
    header = (
        f"Portfolio Totals: Value=₹{total_value:,.0f}, Invested=₹{total_invested:,.0f}, "
        f"Day P&L=₹{total_day_pnl:+,.0f}, Unrealized P&L=₹{overall_pnl:+,.0f} ({overall_pct:+.2f}%)"
    )
    return header + "\n" + "\n".join(lines)


def _format_sector_breakdown(
    holdings: list[Holding],
    quotes: dict[str, Quote] | None = None,
) -> str:
    """Summarize portfolio weight percentage by sector."""
    if not holdings:
        return "Sector Allocation: None"
    quote_map = quotes or {}
    sector_values: dict[str, float] = defaultdict(float)
    total_val = 0.0
    for h in holdings:
        qty = float(h.quantity)
        quote = quote_map.get(h.tradingsymbol)
        price = (
            quote.price
            if quote is not None
            else float(h.last_known_price if h.last_known_price is not None else h.average_price)
        )
        val = qty * price
        sector = h.sector or get_sector_for_symbol(h.tradingsymbol) or "OTHER"
        sector_values[sector] += val
        total_val += val

    if total_val <= 0:
        return "Sector Allocation: Unavailable"
    parts = [
        f"{sec}: {(val / total_val) * 100:.1f}%"
        for sec, val in sorted(sector_values.items(), key=lambda kv: kv[1], reverse=True)
    ]
    return "Sector Allocation: " + ", ".join(parts)


def build_anomaly_alert_prompts(
    user: User,
    trigger: AnomalyTrigger,
    market_context: MarketContext | None = None,
    news_headlines: list[NewsHeadline] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for an intraday anomaly alert (< 120 words)."""
    system_prompt = _build_system_prompt(
        "You are FolioWatch, an Indian equity portfolio watchdog sending an urgent intraday "
        "WhatsApp alert. Use Google Search to check why the stock moved today (NSE/BSE filings, "
        "earnings, block deals, regulatory orders, or sector news).",
        user.preferred_lang,
        max_words=120,
        include_uncertainty=True,
    )

    lines = [
        f"Investor: {user.display_name}",
        f"IST Timestamp: {now_ist().strftime('%Y-%m-%d %H:%M IST')}",
        f"Symbol: {trigger.tradingsymbol}",
        f"Trigger Type: {trigger.alert_type} (Severity Tier {trigger.severity_tier})",
        (
            f"Price Move: ₹{trigger.current_price:,.2f} (prev close ₹{trigger.prev_close:,.2f}, "
            f"day {trigger.day_change_pct:+.2f}%)"
        ),
        (
            f"Position Impact: {trigger.quantity:g} shares | Avg ₹{trigger.average_price:,.2f} | "
            f"Value ₹{trigger.position_value_inr:,.0f} "
            f"({trigger.portfolio_weight_pct:.1f}% weight) | "
            f"Day P&L ₹{trigger.day_pnl_inr:+,.0f} | Total P&L ₹{trigger.total_pnl_inr:+,.0f}"
        ),
    ]
    if trigger.change_30m_pct is not None:
        lines.append(f"30-min Rapid Move: {trigger.change_30m_pct:+.2f}%")
    if trigger.volume_ratio is not None:
        lines.append(f"Volume Ratio vs 20d Avg: {trigger.volume_ratio:.2f}x")
    if trigger.sector or trigger.sector_change_pct is not None:
        sec_chg = (
            f"{trigger.sector_change_pct:+.2f}%"
            if trigger.sector_change_pct is not None
            else "N/A"
        )
        lines.append(f"Sector ({trigger.sector or 'N/A'}): {sec_chg}")
    if trigger.nifty50_pct is not None:
        lines.append(f"Nifty 50: {trigger.nifty50_pct:+.2f}%")
    if market_context is not None:
        lines.append(format_market_context(market_context))
    news_block = format_news_headlines(news_headlines)
    if news_block:
        lines.append(news_block)

    lines.append(
        "Task: Summarize the move, exact ₹ portfolio impact, Nifty/sector comparison, and "
        "verified news/filing cause (if found in the provided headlines or Search) in WhatsApp "
        "bullets under 120 words."
    )
    return system_prompt, "\n".join(lines)


def build_pre_market_prompts(
    user: User,
    holdings: list[Holding],
    quotes: dict[str, Quote] | None = None,
    market_context: MarketContext | None = None,
    news_headlines: list[NewsHeadline] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for the 08:45 IST pre-market brief (< 220 words)."""
    system_prompt = _build_system_prompt(
        "You are FolioWatch preparing the 08:45 IST pre-market portfolio brief. Check global/"
        "GIFT Nifty cues and any pre-market news, results, or NSE/BSE corporate filings affecting "
        "the user's holdings today using the provided headlines or Google Search if enabled.",
        user.preferred_lang,
        max_words=220,
        include_uncertainty=True,
    )
    parts = [
        f"Investor: {user.display_name}",
        f"IST Date: {now_ist().strftime('%A, %d %b %Y')}",
        format_market_context(market_context),
        format_holdings_summary(holdings, quotes),
    ]
    news_block = format_news_headlines(news_headlines)
    if news_block:
        parts.append(news_block)
    parts.append(
        "Task: Deliver a crisp pre-market watch-list brief covering global/GIFT Nifty "
        "cues and any verified company news or scheduled events today for these holdings."
    )
    return system_prompt, "\n".join(parts)


def build_post_market_prompts(
    user: User,
    holdings: list[Holding],
    quotes: dict[str, Quote] | None = None,
    market_context: MarketContext | None = None,
    news_headlines: list[NewsHeadline] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for the 16:00 IST post-market wrap (< 220 words)."""
    system_prompt = _build_system_prompt(
        "You are FolioWatch preparing the 16:00 IST post-market closing wrap. Verify today's "
        "key Indian market drivers and news/filings behind the biggest gainers and losers in "
        "the user's portfolio using the provided headlines or Google Search if enabled.",
        user.preferred_lang,
        max_words=220,
        include_uncertainty=True,
    )
    parts = [
        f"Investor: {user.display_name}",
        f"IST Date: {now_ist().strftime('%A, %d %b %Y')}",
        format_market_context(market_context),
        format_holdings_summary(holdings, quotes),
    ]
    news_block = format_news_headlines(news_headlines)
    if news_block:
        parts.append(news_block)
    parts.append(
        "Task: Summarize today's portfolio closing ₹ P&L vs Nifty 50, highlight top "
        "movers with their rupee impact, and explain verified reasons for key moves."
    )
    return system_prompt, "\n".join(parts)


def build_weekly_review_prompts(
    user: User,
    holdings: list[Holding],
    quotes: dict[str, Quote] | None = None,
    market_context: MarketContext | None = None,
    news_headlines: list[NewsHeadline] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for the Sunday 18:00 IST weekly review."""
    system_prompt = _build_system_prompt(
        "You are FolioWatch preparing the Sunday weekly portfolio review. Review major weekly "
        "developments, sector trends, and upcoming corporate events (earnings, dividends, "
        "ex-dates, macro events) for the coming week using provided headlines or Google Search.",
        user.preferred_lang,
        max_words=320,
        include_uncertainty=True,
    )
    parts = [
        f"Investor: {user.display_name}",
        f"IST Date: {now_ist().strftime('%A, %d %b %Y')}",
        format_market_context(market_context),
        _format_sector_breakdown(holdings, quotes),
        format_holdings_summary(holdings, quotes),
    ]
    news_block = format_news_headlines(news_headlines)
    if news_block:
        parts.append(news_block)
    parts.append(
        "Task: Provide a structured weekly review covering portfolio & sector "
        "concentration, key weekly stock/sector drivers, and factual upcoming events "
        "next week."
    )
    return system_prompt, "\n".join(parts)


def build_chat_question_prompts(
    user: User,
    question: str,
    holdings: list[Holding],
    quotes: dict[str, Quote] | None = None,
    chat_history: list[ChatMessage] | None = None,
    news_headlines: list[NewsHeadline] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for 2-way WhatsApp portfolio Q&A."""
    base_system_prompt = _build_system_prompt(
        "You are FolioWatch answering an investor's question on WhatsApp about their portfolio "
        "or Indian equities. Use the cached holdings/prices and Recent Public Headlines (India) "
        "provided (or Google Search if enabled) for live company news, filings, or market facts.",
        user.preferred_lang,
        max_words=180,
        include_uncertainty=True,
    )
    read_only_guardrail = (
        "5. Read-Only Q&A (No Database Write Access): This Q&A mode is strictly read-only "
        "and has NO database write access. NEVER claim, confirm, or imply that a holding or "
        "trade was added, updated, recorded, or deleted. Only treat the cached holdings listed "
        "in the prompt as current. If the user appears to be reporting a trade or supplying a "
        "missing trade detail that was not captured, state honestly that you could not record "
        'it here and ask them to restate it clearly in one message (e.g., "Bought 2 TCS at 3950").'
    )
    system_prompt = f"{base_system_prompt}\n{read_only_guardrail}"

    recent_history = (chat_history or [])[-6:]
    if recent_history:
        history_lines = [
            f"{'User' if m.direction == 'inbound' else 'FolioWatch'}: {m.body}"
            for m in recent_history
        ]
        history_block = "Recent Chat History (oldest to newest):\n" + "\n".join(history_lines)
    else:
        history_block = "Recent Chat History: None"

    parts = [
        f"Investor: {user.display_name}",
        f"IST Timestamp: {now_ist().strftime('%Y-%m-%d %H:%M IST')}",
        format_holdings_summary(holdings, quotes),
    ]
    news_block = format_news_headlines(news_headlines)
    if news_block:
        parts.append(news_block)
    parts.extend([history_block, f"User Question: {question}"])
    return system_prompt, "\n".join(parts)


def build_intent_classifier_prompts(
    text: str,
    chat_history: list[ChatMessage] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for structured JSON intent classification."""
    recent_history = (chat_history or [])[-6:]
    if recent_history:
        history_lines = [
            f"{'User' if m.direction == 'inbound' else 'FolioWatch'}: {m.body}"
            for m in recent_history
        ]
        history_block = "Recent Chat History (oldest to newest):\n" + "\n".join(history_lines)
        user_prompt = f"{history_block}\n\nCurrent Message: {text}"
    else:
        user_prompt = f"Message: {text}"
    return INTENT_CLASSIFIER_SYSTEM_PROMPT, user_prompt
