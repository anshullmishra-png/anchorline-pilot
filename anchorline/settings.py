"""All configuration comes from environment variables (.env locally, project env vars on Vercel).

Nothing secret is ever hard-coded. See .env.example for every variable.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

try:  # optional locally, absent is fine in production
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass


def _get(name: str, default: str = "") -> str:
    v = os.getenv(name)
    return default if v is None or v.strip() == "" else v.strip()


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip() for x in _get(name, default).split(",") if x.strip()]


def _date(name: str, default: str) -> date:
    return date.fromisoformat(_get(name, default))


# USD per 1M tokens: [input, output], from ai.google.dev/gemini-api/docs/pricing (checked 2026-12-09).
# gemini-3.6-flash is $0.75/$3.75 through 2026-12-31 (rises to $1.50/$7.50 in Jan 2027).
# Override with GEMINI_PRICES_JSON if they differ. Unknown models are costed at UNKNOWN_MODEL_PRICE (deliberately high).
DEFAULT_GEMINI_PRICES = {
    "gemini-3.5-flash-lite": [0.30, 2.50],
    "gemini-3.6-flash": [0.75, 3.75],
    "gemini-3.5-flash": [1.50, 9.00],
    "gemini-2.5-flash": [0.30, 2.50],
    "gemini-2.5-pro": [1.25, 10.00],
    # OpenAI, the paid second opinion (openai.com/api/pricing). Unknown models fall to UNKNOWN_MODEL_PRICE.
    "gpt-4.1-mini": [0.40, 1.60],
    "gpt-4.1-nano": [0.10, 0.40],
    "gpt-4o-mini": [0.15, 0.60],
    "gpt-5-mini": [0.25, 2.00],
    "gpt-5-nano": [0.05, 0.40],
}
UNKNOWN_MODEL_PRICE = [2.00, 12.00]
# If a configured model is retired (404), the call moves down this list.
FAST_FALLBACKS = ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.5-flash"]
STRONG_FALLBACKS = ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.7-flash"]


@dataclass(frozen=True)
class Settings:
    # Broker (paper only)
    alpaca_key: str
    alpaca_secret: str
    alpaca_trading_url: str
    alpaca_data_url: str
    live_feed: str
    history_feed: str
    # LLM
    gemini_api_key: str
    gemini_fast_model: str
    gemini_strong_model: str
    gemini_prices: dict
    fast_thinking_budget: int | None
    strong_thinking_budget: int | None
    daily_llm_budget_usd: float
    hosting_cost_per_day_usd: float
    # Storage
    database_url: str
    # Email
    mail_address: str
    mail_password: str
    gmail_client_id: str
    mistral_api_key: str
    mistral_model: str
    openai_api_key: str
    openai_model: str
    gmail_client_secret: str
    gmail_refresh_token: str
    imap_host: str
    smtp_host: str
    smtp_port: int
    report_to: list[str]
    authorized_senders: list[str]
    authorized_domain: str
    mail_since: date
    # Data sources
    sec_user_agent: str
    # App
    cron_secret: str
    dashboard_token: str
    public_url: str
    pilot_start: date
    pilot_end: date
    pilot_start_equity: float
    tick_budget_seconds: float
    trading_enabled: bool
    usd_inr: float | None


def _int_or_none(name: str, default: str) -> int | None:
    v = _get(name, default)
    if v.lower() in ("", "none", "off"):
        return None
    return int(v)


@lru_cache(maxsize=1)
def settings() -> Settings:
    prices = dict(DEFAULT_GEMINI_PRICES)
    if _get("GEMINI_PRICES_JSON"):
        prices.update(json.loads(_get("GEMINI_PRICES_JSON")))
    report_to = _list("REPORT_TO", "squad_1@pg27.mesaschool.co")
    authorized = [a.lower() for a in _list("AUTHORIZED_SENDERS", "squad_1@pg27.mesaschool.co")]
    return Settings(
        alpaca_key=_get("ALPACA_API_KEY_ID"),
        alpaca_secret=_get("ALPACA_API_SECRET_KEY"),
        alpaca_trading_url=_get("ALPACA_TRADING_URL", "https://paper-api.alpaca.markets"),
        alpaca_data_url=_get("ALPACA_DATA_URL", "https://data.alpaca.markets"),
        live_feed=_get("ALPACA_LIVE_FEED", "iex"),
        history_feed=_get("ALPACA_HISTORY_FEED", "sip"),
        gemini_api_key=_get("GEMINI_API_KEY"),
        gemini_fast_model=_get("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite"),
        gemini_strong_model=_get("GEMINI_STRONG_MODEL", "gemini-3.6-flash"),
        gemini_prices=prices,
        fast_thinking_budget=_int_or_none("GEMINI_FAST_THINKING_BUDGET", "0"),
        strong_thinking_budget=_int_or_none("GEMINI_STRONG_THINKING_BUDGET", "1024"),
        daily_llm_budget_usd=float(_get("DAILY_LLM_BUDGET_USD", "10")),
        hosting_cost_per_day_usd=float(_get("HOSTING_COST_PER_DAY_USD", "0")),
        # Neon's Vercel integration may name it differently; on Vercel a SQLite file cannot be written.
        database_url=_get("DATABASE_URL") or _get("POSTGRES_URL") or _get("NEON_DATABASE_URL")
        or _get("DATABASE_URL_UNPOOLED") or "sqlite:///anchorline_local.db",
        mail_address=_get("MAIL_ADDRESS"),
        mail_password=_get("MAIL_APP_PASSWORD"),
        gmail_client_id=_get("GMAIL_OAUTH_CLIENT_ID"),
        mistral_api_key=_get("MISTRAL_API_KEY"),
        mistral_model=_get("MISTRAL_MODEL", "mistral-small-latest"),  # large is not on the free tier
        openai_api_key=_get("OPENAI_API_KEY"),
        openai_model=_get("OPENAI_MODEL", "gpt-4.1-mini"),
        gmail_client_secret=_get("GMAIL_OAUTH_CLIENT_SECRET"),
        gmail_refresh_token=_get("GMAIL_OAUTH_REFRESH_TOKEN"),
        imap_host=_get("IMAP_HOST", "imap.gmail.com"),
        smtp_host=_get("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=int(_get("SMTP_PORT", "465")),
        report_to=report_to,
        authorized_senders=authorized,
        authorized_domain=_get("AUTHORIZED_RECIPIENT_DOMAIN", "pg27.mesaschool.co").lower(),
        mail_since=_date("MAIL_SINCE", "2026-12-16"),
        sec_user_agent=_get("SEC_USER_AGENT", "AnchorlinePilot research-bot@example.com"),
        cron_secret=_get("CRON_SECRET"),
        dashboard_token=_get("DASHBOARD_TOKEN"),
        public_url=_get("PUBLIC_URL", ""),
        pilot_start=_date("PILOT_START", "2026-12-16"),
        pilot_end=_date("PILOT_END", "2026-12-31"),
        pilot_start_equity=float(_get("PILOT_START_EQUITY", "100000")),
        tick_budget_seconds=float(_get("TICK_BUDGET_SECONDS", "45")),
        trading_enabled=_get("TRADING_ENABLED", "true").lower() == "true",
        usd_inr=float(_get("USD_INR")) if _get("USD_INR") else None,
    )


def reload() -> Settings:
    settings.cache_clear()
    return settings()
