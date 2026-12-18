"""Tests never use the real .env.

anchorline.settings loads .env on import, so on a laptop with real keys a test could log in to Gmail, call
Alpaca or Gemini, or write to the real database. Every test starts from the same blank settings as CI.
"""
import os

import pytest

_PREFIXES = ("ALPACA_", "GEMINI_", "GMAIL_", "MISTRAL_", "OPENAI_", "MAIL_", "SMTP_", "IMAP_", "PILOT_", "REPORT_",
             "AUTHORIZED_", "DATABASE_", "POSTGRES_", "NEON_", "CRON_", "DASHBOARD_", "PUBLIC_", "SEC_", "DAILY_",
             "HOSTING_", "TICK_", "TRADING_", "USD_")


@pytest.fixture(autouse=True)
def _no_real_env(monkeypatch):
    for k in list(os.environ):
        if k.startswith(_PREFIXES):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CRON_SECRET", "test-secret")  # the fixed test value, never the real one
    from anchorline.settings import reload

    reload()
    yield
    reload()
