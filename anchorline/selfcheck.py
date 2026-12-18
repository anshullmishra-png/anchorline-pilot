"""Connection checks and the one-off paper-account lock, shared by scripts/ and the admin endpoints.

Never returns secret values: only account numbers, counts and model names.
"""
from __future__ import annotations

from datetime import timedelta

from .settings import settings


def _run(name, fn):
    try:
        return {"name": name, "ok": True, "detail": fn()}
    except Exception as e:  # report, never raise
        return {"name": name, "ok": False, "detail": f"{e.__class__.__name__}: {str(e)[:300]}"}


def run_checks(send_test: bool = False) -> dict:
    s = settings()
    from .alpaca import Alpaca

    def alpaca():
        a = Alpaca()
        acct = a.account()
        cfg = a.account_config()
        return (f"paper account {acct.get('account_number')} equity ${float(acct['equity']):,.2f} cash "
                f"${float(acct['cash']):,.2f}; margin multiplier {cfg.get('max_margin_multiplier')}, "
                f"no_shorting={cfg.get('no_shorting')}")

    def data():
        a = Alpaca()
        bars = a.daily_bars("AAPL")
        snap = a.snapshots(["AAPL"]).get("AAPL", {})
        return f"{len(bars)} daily bars ({s.history_feed}); AAPL last {snap.get('latestTrade', {}).get('p')}"

    def news():
        from .timeutil import now_utc
        n = Alpaca().news(now_utc() - timedelta(hours=6))
        return f"{len(n.get('news', []))} news items in the last 6h"

    def gemini():
        from .llm import client
        names = [m.name.replace("models/", "") for m in client().models.list()]
        gem = [n for n in names if n.startswith("gemini")]
        missing = [m for m in (s.gemini_fast_model, s.gemini_strong_model) if m not in names]
        if missing:
            raise RuntimeError(f"configured model(s) not found: {missing}. Available: {gem[:15]}")
        return f"fast={s.gemini_fast_model}, strong={s.gemini_strong_model}; available: {', '.join(sorted(gem))}"

    def gemini_call():
        from pydantic import BaseModel
        from . import llm

        class Ping(BaseModel):
            answer: str
        out, cost = llm.call_json("setup_check", "fast", "Reply with JSON.", "Say OK.", Ping)
        if out is None:
            from sqlalchemy import select
            from . import db
            last = db.one(select(db.llm_calls.c.model, db.llm_calls.c.error)
                          .where(db.llm_calls.c.purpose == "setup_check").order_by(db.llm_calls.c.id.desc()).limit(1))
            raise RuntimeError(f"no valid response; last error ({last and last['model']}): "
                               f"{(last and last['error'] or '')[:900]}")
        return f"fast model replied '{out.answer}' (cost ${cost:.6f}, logged)"

    def second_opinion(provider):
        def check():
            from pydantic import BaseModel
            from sqlalchemy import select
            from . import db, llm

            class Ping(BaseModel):
                answer: str
            key_attr, model_attr = llm.PROVIDERS[provider][1:]
            if not getattr(s, key_attr):
                raise RuntimeError(f"{key_attr.upper()} is not set")
            out, cost = llm._openai_compatible(provider, "setup_check", "Reply with JSON.",
                                               'Return {"answer": "OK"}.', Ping, None, "v1")
            if out is None:
                last = db.one(select(db.llm_calls.c.error).where(db.llm_calls.c.purpose == "setup_check")
                              .where(db.llm_calls.c.model.like(f"{provider}/%"))
                              .order_by(db.llm_calls.c.id.desc()).limit(1))
                raise RuntimeError(f"{getattr(s, model_attr)}: {(last and last['error'] or '')[:400]}")
            return f"{getattr(s, model_attr)} replied '{out.answer}' (cost ${cost:.6f})"
        return check

    def gemini_free():
        if not s.gemini_free_api_key:
            return "GEMINI_FREE_API_KEY not set: paid key only"
        from .llm import free_available, free_client
        out = free_client().models.generate_content(model=s.gemini_fast_model, contents="Reply with the word OK")
        tried = {m: free_available(m) for m in (s.gemini_fast_model, s.gemini_strong_model)}
        return f"free key replied '{(out.text or '').strip()}' on {s.gemini_fast_model}; in use now: {tried}"

    def database():
        from . import conditions, db
        v, _ = conditions.current()
        return f"{db.engine().url.get_backend_name()} ready; conditions v{v}"

    def imap():
        from . import mailer
        mailer.fetch_new(10**9)  # logs in, reads nothing new
        return f"logged in to {s.imap_host}"

    def smtp():
        import smtplib
        import ssl
        from . import mailer
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ssl.create_default_context(), timeout=20) as srv:
            mailer.smtp_login(srv)
        if send_test:
            mailer.send([s.mail_address], "Anchorline pilot: test email", "If you can read this, sending works.")
            return "login ok; test email sent to the system's own address"
        return "login ok"

    def edgar():
        from .news import cik_ticker_map
        return f"{len(cik_ticker_map())} SEC tickers mapped"

    checks = [_run("Alpaca paper", alpaca), _run("Alpaca market data", data), _run("Alpaca news", news),
              _run("Gemini", gemini), _run("Gemini call + cost log", gemini_call),
              _run("Gemini free-tier key", gemini_free),
              _run("Second opinion: Mistral", second_opinion("mistral")),
              _run("Second opinion: Groq", second_opinion("groq")), _run("Database", database),
              _run("Email read (IMAP)", imap), _run("Email send (SMTP)", smtp), _run("SEC EDGAR", edgar)]
    other = {"report_to": s.report_to, "authorized_senders": s.authorized_senders,
             "pilot": f"{s.pilot_start}..{s.pilot_end}", "cron_secret": bool(s.cron_secret),
             "public_url": s.public_url or "MISSING", "sec_user_agent_set": "your-system-address" not in s.sec_user_agent}
    return {"all_ok": all(c["ok"] for c in checks), "checks": checks, "settings": other}


def lock_account() -> dict:
    """Paper account: margin multiplier 1 (cash only), shorting disabled."""
    from .alpaca import Alpaca

    a = Alpaca()
    keys = ("max_margin_multiplier", "no_shorting")
    before = a.account_config()
    after = a.set_account_config({"max_margin_multiplier": "1", "no_shorting": True})
    acct = a.account()
    return {"before": {k: before.get(k) for k in keys}, "after": {k: after.get(k) for k in keys},
            "account": acct.get("account_number"), "equity": acct.get("equity"),
            "cash": acct.get("cash"), "buying_power": acct.get("buying_power")}
