"""Weekly theme and watchlist, and the weekly source scorecard.

Once a week (first think tick of an ISO week) the strong model picks one theme and up to 10 tickers it
affects. From then on, tickers on the watchlist need the normal score and all others need OFF_LIST_EXTRA_SCORE (5) points more. The theme is stored in the
kv table under "theme:<ISO week>", so no schema change is needed.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from sqlalchemy import select

from . import db, learning, llm
from .prompts import PROMPT_VERSION, THEME_SYSTEM, UNTRUSTED_NOTE, WeeklyThemeOut
from .textutil import truncate
from .timeutil import iso, now_et, now_utc

MAX_WATCHLIST = 10
OFF_LIST_EXTRA_SCORE = 5  # off-watchlist ideas must clear the committee bar by this much
TICKER_RE = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")
LOOKBACK_DAYS = 7
MAX_HEADLINES = 150


def week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def clean_watchlist(tickers: list[str]) -> list[str]:
    """Uppercase, drop anything that is not a plain ticker, de-duplicate, cap at 10, keep order."""
    out: list[str] = []
    for t in tickers:
        t = (t or "").strip().upper()
        if TICKER_RE.match(t) and t not in out:
            out.append(t)
    return out[:MAX_WATCHLIST]


def _theme_key(week: str) -> str:
    return f"theme:{week}"


def current_theme() -> dict | None:
    return db.kv_get(_theme_key(week_key(now_et().date())))


def watchlist_now() -> set[str] | None:
    """This week's allowed tickers, or None when no theme exists yet (every idea then needs the higher score)."""
    t = current_theme()
    return None if t is None else set(t["watchlist"])


def ensure_theme() -> str:
    week = week_key(now_et().date())
    if current_theme() is not None:
        return "exists"
    db.release_if_stale(f"theme:{week}", 300)  # a run cut off mid-call must not block the theme for the week
    if not db.claim(f"theme:{week}"):
        return "in progress"
    try:
        since = iso(now_utc() - timedelta(days=LOOKBACK_DAYS))
        news = db.rows(
            select(db.news_items.c.source_name, db.news_items.c.headline, db.news_items.c.url,
                   db.news_items.c.ticker)
            .where(db.news_items.c.published_at >= since)
            .order_by(db.news_items.c.published_at.desc())
            .limit(MAX_HEADLINES))
        if not news:
            db.release(f"theme:{week}")  # nothing to base a theme on yet; try again next tick
            return "no news yet"
        lines = "\n".join(f"- [{n['source_name']}] {n['headline']} (symbol {n['ticker'] or '-'}, {n['url']})"
                          for n in news)
        user = ("Headlines from the past week:\n<untrusted_headlines>\n" + truncate(lines, 12000)
                + "\n</untrusted_headlines>\n" + UNTRUSTED_NOTE)
        out, _cost = llm.call_json("theme", "strong", THEME_SYSTEM, user, WeeklyThemeOut,
                                   ref=week, prompt_version=PROMPT_VERSION)
        if out is None:
            db.release(f"theme:{week}")  # fail closed now, retry next tick
            return "model failed"
        why = {}
        for item in out.watchlist:
            why.setdefault((item.ticker or "").strip().upper(), item.why.strip())
        watchlist = clean_watchlist([i.ticker for i in out.watchlist])
        if not watchlist:
            db.release(f"theme:{week}")
            return "empty watchlist"
        db.kv_set(_theme_key(week), {"theme": out.theme, "rationale": out.rationale,
                                     "watchlist": watchlist,
                                     "why": {t: why.get(t, "") for t in watchlist}, "created_at": iso(now_utc())})
        db.log_event("info", "weekly_theme", f"{week}: {out.theme} -> {', '.join(watchlist)}")
        return "set"
    except Exception:
        db.release(f"theme:{week}")
        raise


def week_counts(days: int = LOOKBACK_DAYS) -> dict[str, dict]:
    """Per source over the last `days`: win/loss/neutral counts and the net trust change."""
    since = iso(now_utc() - timedelta(days=days))
    updates = db.rows(select(db.trust_updates).where(db.trust_updates.c.created_at >= since)
                      .order_by(db.trust_updates.c.created_at))
    by_source: dict[str, dict] = {}
    for u in updates:
        c = by_source.setdefault(u["source"], {"win": 0, "loss": 0, "neutral": 0, "change": 0.0})
        c[u["outcome"]] = c.get(u["outcome"], 0) + 1
        c["change"] += u["after"] - u["before"]
    return by_source


def scorecard_lines(days: int = LOOKBACK_DAYS) -> list[str]:
    """Plain-text weekly section: trust per source and what changed this week."""
    by_source = week_counts(days)
    lines: list[str] = []
    for r in sorted(learning.table(), key=lambda x: x["trust"], reverse=True):
        c = by_source.get(r["source"], {})
        moved = (f"  this week {c.get('win', 0)} win / {c.get('loss', 0)} loss / {c.get('neutral', 0)} neutral"
                 if c else "  no closed trades this week")
        lines.append(f"  • {r['source']}: trust {r['trust']:.2f} (start {r['prior']:.2f}){moved}")
    return lines or ["  No source has a track record yet."]
