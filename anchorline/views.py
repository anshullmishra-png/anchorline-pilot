"""Read-only view models for the terminal dashboards.

Nothing in this module writes to the database, places orders, or changes conditions. It only reads the
same tables the trading engine writes (and a few read-only Alpaca endpoints) and shapes them for display.
"""
from __future__ import annotations

import re

import json
import math
import time as _time
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func, select

from . import db
from .risk import HIGHER_RISK_TAG, risk_floor
from .settings import settings
from .timeutil import ET, IST, fmt_et, iso, now_et, now_utc, parse_iso, weekday_sessions

_CACHE: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: float, fn):
    hit = _CACHE.get(key)
    if hit and _time.time() - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception as e:  # broker down etc. -> show as unavailable, never crash a page
        val = {"error": str(e)[:200]}
    _CACHE[key] = (_time.time(), val)
    return val


def _alp():
    from .report import _alp as r_alp

    return r_alp()


# ---------------- broker status ----------------

def market_clock() -> dict:
    def get():
        alp = _alp()
        if not alp:
            return {"error": "broker not configured"}
        c = alp.clock()
        return {"is_open": bool(c.get("is_open")), "next_open": c.get("next_open"), "next_close": c.get("next_close")}

    return _cached("clock", 30, get)


def account_flags() -> dict:
    def get():
        alp = _alp()
        if not alp:
            return {"error": "broker not configured"}
        a = alp.account()
        cfg = {}
        try:
            cfg = alp._req("GET", f"{alp.t}/v2/account/configurations")
        except Exception:
            pass
        return {"multiplier": float(a.get("multiplier") or 1), "account_number": a.get("account_number"),
                "status": a.get("status"), "shorting_enabled": a.get("shorting_enabled"),
                "no_shorting": cfg.get("no_shorting"), "initial_margin": float(a.get("initial_margin") or 0),
                "buying_power": float(a.get("buying_power") or 0)}

    return _cached("acct", 60, get)


def heartbeats() -> dict:
    out = {}
    for j in ("fast", "think", "analyse"):
        b = db.kv_get(f"heartbeat:{j}")
        dt = parse_iso(b) if b else None
        out[j] = {"at": dt, "mins": round((now_utc() - dt).total_seconds() / 60, 1) if dt else None}
    return out


def _beat_state(mins: float | None, expect: float) -> str:
    if mins is None:
        return "down"
    if mins <= expect * 2.5:
        return "ok"
    if mins <= expect * 10:
        return "warn"
    return "down"


# ---------------- pilot calendar ----------------

def countdown(cond) -> dict:
    s = settings()
    today = now_utc().astimezone(ET).date()
    sessions = weekday_sessions(s.pilot_start, s.pilot_end)
    act = active_session()
    left = [d for d in sessions if act and d > act]
    in_progress = act is not None
    deadline = datetime.combine(s.pilot_end, datetime.strptime(cond.exit_sweep_et, "%H:%M").time(), ET)
    return {"total": len(sessions), "left_after_today": len(left), "today_is_session": in_progress,
            "session_no": (sessions.index(act) + 1) if in_progress else None,
            "deadline": deadline, "deadline_txt": f"{deadline:%a %d %b %H:%M} ET / {deadline.astimezone(IST):%H:%M} IST",
            "started": today >= s.pilot_start, "ended": act is None and today >= s.pilot_end}


# ---------------- funnel ----------------

FUNNEL = [
    ("collected", "News collected", "Every article and SEC 8-K filing pulled in"),
    ("screened", "News screened", "Fast AI triage has looked at it"),
    ("relevant", "Relevant events", "Company-specific, tradeable, fresh"),
    ("analysed", "Opportunities analysed", "Live price and liquidity pre-check run"),
    ("thesis", "Theses generated", "Strong model wrote a buy thesis"),
    ("verified", "Source & quote verified", "Quote found verbatim in the article"),
    ("scored", "Cleared the score bar", "At or above the bar: the committee's minimum, or the half-size "
                                        "higher-risk lane down to the floor"),
    ("approved", "Risk approved", "Deterministic risk engine said yes"),
    ("executed", "Orders filled", "Alpaca paper fill received"),
]


def reached(t: dict) -> int:
    """Index into FUNNEL (3..8) of the furthest stage an idea reached."""
    if t.get("entry_filled_at"):
        return 8
    stage, status = t.get("stage"), t.get("status")
    if stage == "precheck" or (stage == "verify" and not t.get("thesis")):
        return 3
    if stage == "verify":
        return 4
    if stage == "score":
        return 5
    if stage in ("advocate", "risk") or status in ("proposed", "expired"):
        return 6  # cleared the score bar: the second AI, the risk engine or the entry window stopped it
    return 7  # approved: an order was actually sent (submitting/submitted/unfilled/broker-refused)


def decision(t: dict) -> tuple[str, str]:
    st = t.get("status")
    if t.get("entry_filled_at"):
        return "Executed", "exec"
    if st in ("submitting", "submitted"):
        return "Approved", "ok"
    if st == "unfilled":  # the risk engine approved it and the order went out: it just never filled
        return "Approved (not filled)", "ok"
    if st == "proposed":
        return "Waiting for the entry window", "pend"
    if st == "superseded":
        return "Re-checked", "pend"
    return "Rejected", "rej"


def funnel(since: str) -> list[dict]:
    news = defaultdict(int)
    for r in db.rows(select(db.news_items.c.status, func.count().label("n")).where(db.news_items.c.fetched_at >= since)
                     .group_by(db.news_items.c.status)):
        news[r["status"]] = r["n"]
    collected = sum(news.values())
    screened = collected - news["pending_triage"] - news["needs_content"]
    # Count ideas, not rows: one per news item, at the furthest stage it reached. A market pre-check that runs
    # before triage writes a rejection for an item that never became a candidate, and a tick that screened the
    # same item twice wrote two rows for one idea; neither is an extra opportunity, and counting them made
    # "Opportunities analysed" exceed "Relevant events".
    T, N = db.trades, db.news_items
    rows = db.rows(select(T.c.news_id, T.c.stage, T.c.status, T.c.entry_filled_at,
                          N.c.triage_json.label("news_triage_json"))
                   .select_from(T.join(N, N.c.id == T.c.news_id))
                   .where(T.c.created_at >= since))
    best: dict[str, int] = {}
    for t in rows:
        if t["news_triage_json"] is None:  # rejected by a pre-check before triage looked at it: never relevant
            continue
        best[t["news_id"]] = max(best.get(t["news_id"], 0), reached(t))
    # Relevant events are the items triage kept, plus any item that has since moved on from that status (expired
    # out of the queue, or left behind as an error) but still produced an idea. Without the second part an idea
    # could be counted below while the item it came from was no longer counted above.
    relevant_ids = {r["id"] for r in db.rows(select(N.c.id).where(N.c.fetched_at >= since)
                                             .where(N.c.status.in_(("candidate", "claimed", "analysed"))))}
    relevant = len(relevant_ids | set(best))
    counts = [collected, screened, relevant] + [sum(1 for v in best.values() if v >= i) for i in range(3, 9)]
    out = []
    for i, (key, label, hint) in enumerate(FUNNEL):
        prev = counts[i - 1] if i else None
        out.append({"key": key, "idx": i, "label": label, "hint": hint, "n": counts[i],
                    "conv": (counts[i] / prev * 100) if prev else None})
    return out


# ---------------- news ----------------

def news(since: str, limit: int = 400) -> list[dict]:
    q = (select(db.news_items.c.id, db.news_items.c.source, db.news_items.c.source_name, db.news_items.c.headline,
                db.news_items.c.summary, db.news_items.c.url, db.news_items.c.symbols, db.news_items.c.published_at,
                db.news_items.c.fetched_at, db.news_items.c.status, db.news_items.c.status_reason,
                db.news_items.c.ticker, db.news_items.c.event_type)
         .where(db.news_items.c.fetched_at >= since).order_by(db.news_items.c.published_at.desc()).limit(limit))
    now = now_utc()
    out = []
    for r in db.rows(q):
        try:
            r["symbols_list"] = json.loads(r["symbols"] or "[]")
        except Exception:
            r["symbols_list"] = []
        pub = parse_iso(r["published_at"])
        r["age_h"] = round((now - pub).total_seconds() / 3600, 1) if pub else None
        r["published_txt"] = fmt_et(pub)
        out.append(r)
    return out


SOURCE_TIER = {"SEC 8-K": ("Primary filing", 3), "businesswire": ("Company wire", 3), "globenewswire": ("Company wire", 3),
               "prnewswire": ("Company wire", 3), "benzinga": ("Newswire", 2)}


def source_tier(name: str | None) -> tuple[str, int]:
    if not name:
        return ("Unknown", 1)
    for k, v in SOURCE_TIER.items():
        if k.lower() in name.lower():
            return v
    return ("Secondary", 1)


# ---------------- jobs, AI, email ----------------

def job_history(limit: int = 300) -> list[dict]:
    rows = db.rows(select(db.job_runs).order_by(db.job_runs.c.id.desc()).limit(limit))
    for r in rows:
        a, b = parse_iso(r["started_at"]), parse_iso(r["finished_at"])
        r["secs"] = round((b - a).total_seconds(), 1) if a and b else None
    return rows


def job_stats(rows: list[dict]) -> dict:
    by = defaultdict(lambda: {"runs": 0, "failed": 0, "secs": []})
    for r in rows:
        j = by[r["job"]]
        j["runs"] += 1
        j["failed"] += 0 if r["ok"] else 1
        if r["secs"] is not None:
            j["secs"].append(r["secs"])
    out = {}
    for k, v in by.items():
        s = sorted(v["secs"])
        out[k] = {"runs": v["runs"], "failed": v["failed"], "avg": sum(s) / len(s) if s else None,
                  "p95": s[int(len(s) * .95) - 1] if len(s) >= 2 else (s[0] if s else None), "max": s[-1] if s else None}
    return out


def llm_stats(since: str) -> dict:
    rows = db.rows(select(db.llm_calls).where(db.llm_calls.c.at >= since).order_by(db.llm_calls.c.id.desc()))
    by_model = defaultdict(lambda: {"calls": 0, "errors": 0, "cost": 0.0, "tin": 0, "tout": 0, "lat": []})
    by_purpose = defaultdict(lambda: {"calls": 0, "cost": 0.0})
    for r in rows:
        m = by_model[r["model"] or "?"]
        m["calls"] += 1
        m["errors"] += 0 if r["ok"] else 1
        m["cost"] += float(r["cost_usd"] or 0)
        m["tin"] += r["tokens_in"] or 0
        m["tout"] += r["tokens_out"] or 0
        if r["latency_s"]:
            m["lat"].append(r["latency_s"])
        p = by_purpose[r["purpose"] or "?"]
        p["calls"] += 1
        p["cost"] += float(r["cost_usd"] or 0)
    for m in by_model.values():
        m["avg_lat"] = sum(m["lat"]) / len(m["lat"]) if m["lat"] else None
        del m["lat"]
    last_ok = next((r for r in rows if r["ok"]), None)
    last_err = next((r for r in rows if not r["ok"]), None)
    return {"calls": len(rows), "errors": sum(1 for r in rows if not r["ok"]),
            "cost": sum(float(r["cost_usd"] or 0) for r in rows), "by_model": dict(by_model),
            "by_purpose": dict(by_purpose), "last_ok": last_ok, "last_err": last_err, "recent": rows[:40]}


def _short_err(msg: str | None, n: int = 220) -> str:
    """Error text for the card: the status code plus the API's own reason, not the JSON wrapper."""
    msg = msg or ""
    m = re.search(r"'message':\s*'([^']+)'", msg) or re.search(r'"message":\s*"([^"]+)"', msg)
    head = msg.split(".", 1)[0] if m else ""
    out = f"{head}. {m.group(1)}" if m else msg
    return out if len(out) <= n else out[: n - 1] + "…"


def services(g: dict, beats: dict, llm: dict) -> list[dict]:
    clock = market_clock()
    acct_live = g["account"].get("live")
    ev = g["events"]
    last_report = next((e for e in ev if e["kind"] == "report_sent"), None)
    inbox_ok = db.one(select(db.job_runs.c.finished_at).where(db.job_runs.c.job == "fast",
                                                            db.job_runs.c.detail.like("%'inbox': {%"))
                      .order_by(db.job_runs.c.id.desc()).limit(1))
    inbox_err = next((e for e in ev if e["kind"] == "step_inbox"), None)
    last_report_err = next((e for e in ev if e["kind"] in ("report_failed", "email_error")), None)
    items = [
        {"name": "Think job", "desc": "News, triage, reports · every 3 min",
         "state": _beat_state(beats["think"]["mins"], 3), "at": beats["think"]["at"]},
        {"name": "Fast job", "desc": "Orders, exits, risk · every 2 min",
         "state": _beat_state(beats["fast"]["mins"], 2), "at": beats["fast"]["at"]},
        {"name": "Analyse job", "desc": "Theses, 4 in parallel · every 2 min",
         "state": _beat_state(beats["analyse"]["mins"], 2), "at": beats["analyse"]["at"]},
        {"name": "Alpaca paper", "desc": "Broker and market data",
         "state": "ok" if acct_live and "error" not in clock else "down", "at": g["now"] if acct_live else None},
        {"name": "Gemini", "desc": f"{llm['calls']} calls · {llm['errors']} errors (24 h)"
                                   + (f" · last error: {_short_err(llm['last_err'].get('error'))}" if llm["last_err"] else ""),
         "full": (llm["last_err"].get("error") or "") if llm["last_err"] else "",
         "state": "ok" if llm["last_ok"] and (not llm["last_err"] or llm["last_ok"]["id"] > llm["last_err"]["id"]) else ("warn" if llm["last_ok"] else "idle"),
         "at": parse_iso(llm["last_ok"]["at"]) if llm["last_ok"] else None},
        {"name": "Neon database" if settings().database_url.startswith("postgres") else "Local database",
         "desc": "Single source of truth", "state": "ok", "at": g["now"]},
        {"name": "Email (Gmail)",
         "desc": "Inbox checked every 2 min" + (f" · last report sent {parse_iso(last_report['at']):%d %b %H:%M} UTC"
                                                 if last_report else ""),
         "state": "warn" if (last_report_err and (not last_report or last_report_err["at"] > last_report["at"]))
                  or (inbox_err and (not inbox_ok or inbox_err["at"] > inbox_ok["finished_at"])) else "ok",
         "at": parse_iso(inbox_ok["finished_at"]) if inbox_ok else (parse_iso(last_report["at"]) if last_report else None)},
    ]
    return items


# ---------------- risk ----------------

def risk_view(g: dict, flags: dict) -> dict:
    a, cond = g["account"], g["cond"]
    eq = a["equity"] or 0
    weights = [(t["ticker"], t.get("weight_pct") or 0) for t in g["open"]]
    largest = max(weights, key=lambda x: x[1]) if weights else (None, 0.0)
    day_pct = (eq / a["last_equity"] - 1) * 100 if a.get("last_equity") else 0.0
    total_pct = a["pilot_ret_pct"]
    margin = flags.get("multiplier") if isinstance(flags, dict) and "error" not in flags else None
    invested = sum(t.get("market_value") or 0 for t in g["open"])
    breaches = [e for e in g["events"] if e["level"] == "breach"]

    def row(key, label, measure, measure_txt, limit_txt, ok, near=False, explain="", triggered=None, rule=""):
        return {"key": key, "label": label, "measure": measure, "measure_txt": measure_txt, "limit_txt": limit_txt,
                "state": "ok" if ok and not near else ("warn" if ok else "bad"), "explain": explain,
                "triggered": triggered or [], "rule": rule}

    rows = [
        row("max_pos", "Maximum single-stock allocation", largest[1], f"{largest[1]:.1f}%" + (f" ({largest[0]})" if largest[0] else ""),
            f"≤ {cond.max_position_pct:g}%", largest[1] <= cond.max_position_pct, largest[1] > cond.max_position_pct - 1.5,
            "Largest open position's market value ÷ portfolio equity. New entries are capped lower so price moves cannot push a stock past the limit.",
            rule=f"New entries ≤ {cond.max_entry_pct:g}%"),
        row("entry", "Entry allocation", None, "4% · 6% · 8%", "by score & source trust", True, False,
            f"Score {cond.min_score}–74 → 4%, 75–84 → 6%, 85+ → 8%; higher-risk ideas (under the bar, down to "
            f"{risk_floor(cond)}) get half, then × source-trust multiplier (0.8×–1.2×) × size multiplier "
            f"{cond.size_multiplier:g}, capped at {cond.max_entry_pct:g}%."),
        row("cash", "Cash floor", a["cash_pct"], f"{a['cash_pct']:.1f}%", f"≥ {cond.min_cash_pct:g}%",
            a["cash_pct"] >= cond.min_cash_pct, a["cash_pct"] < cond.min_cash_pct + 5,
            "Cash ÷ equity. An order is refused if it would push cash below the floor."),
        row("score", "Minimum investment score", None, f"{cond.min_score}",
            f"≥ {cond.min_score} / 100 (higher-risk floor {risk_floor(cond)})", True, False,
            "Six-part rubric: materiality 25, surprise 20, source 15, mechanism 15, price/volume 15, minus risk penalty."),
        row("stop", "Stop-loss", None, f"−{cond.stop_loss_pct:g}%", "bracket order at broker", True, False,
            "Placed with every entry as a server-side bracket leg at Alpaca, so it works even if our jobs stop."),
        row("target", "Take-profit", None, f"+{cond.take_profit_pct:g}%", "bracket order at broker", True, False,
            "Placed with every entry as the take-profit leg of the bracket."),
        row("hold", "Maximum holding period", None, f"{cond.max_hold_sessions} sessions", "sell by 15:30 ET", True, False,
            f"Each trade gets a sell-by date {cond.max_hold_sessions} trading sessions after entry; the fast job sells at {cond.exit_sweep_et} ET that day."),
        row("daily", "Daily kill switch", day_pct, f"{day_pct:+.2f}%", f"halt at −{cond.daily_loss_halt_pct:g}%",
            day_pct > -cond.daily_loss_halt_pct, day_pct < -cond.daily_loss_halt_pct * 0.6,
            "Equity ÷ yesterday's closing equity − 1. At the limit, new entries stop for the day."),
        row("total", "Total kill switch", total_pct, f"{total_pct:+.2f}%", f"flatten at −{cond.total_loss_flatten_pct:g}%",
            total_pct > -cond.total_loss_flatten_pct, total_pct < -cond.total_loss_flatten_pct * 0.6,
            "Equity ÷ pilot starting equity − 1. At the limit, every position is sold and entries stop."),
        row("margin", "No margin", margin, "1× (cash only)" if margin == 1 else (f"{margin:g}×" if margin else "unknown"),
            "1×", margin in (1, None), margin is None,
            "Paper account locked to 1× buying power; orders are also sized from cash, never borrowed money."),
        row("short", "No short selling", None, "disabled" if flags.get("no_shorting") or flags.get("shorting_enabled") is False else "check account",
            "long only", True, False, "Account configuration no_shorting = true, and the engine only ever sends buy-to-open orders."),
    ]
    kill = "armed"
    if day_pct <= -cond.daily_loss_halt_pct:
        kill = "daily halt active"
    if total_pct <= -cond.total_loss_flatten_pct:
        kill = "flatten triggered"
    if cond.paused:
        kill = "paused by committee"
    return {"rows": rows, "largest": largest, "day_pct": day_pct, "total_pct": total_pct, "kill": kill,
            "invested": invested, "exposure_pct": invested / eq * 100 if eq else 0, "margin": margin,
            "breaches": breaches}


# ---------------- committee ----------------

def condition_diffs(history: list[dict]) -> list[dict]:
    """history is newest first; diff each version against the one before it."""
    out = []
    for i, h in enumerate(history):
        cur = json.loads(h["json"] or "{}")
        prev = json.loads(history[i + 1]["json"] or "{}") if i + 1 < len(history) else None
        changes = []
        if prev is not None:
            for k in sorted(set(cur) | set(prev)):
                if cur.get(k) != prev.get(k):
                    changes.append({"key": k, "before": prev.get(k), "after": cur.get(k)})
        out.append({**h, "changes": changes, "is_initial": prev is None})
    return out


# ---------------- narrative ----------------

def briefing(g: dict, fun: list[dict], clock: dict, risk: dict) -> dict:
    p, a = g["pilot"], g["account"]
    f = {x["key"]: x["n"] for x in fun}
    lines = []
    head = []
    if p.get("spy_ret_pct") is not None:
        diff = a["pilot_ret_pct"] - p["spy_ret_pct"]
        head.append(f"Portfolio {a['pilot_ret_pct']:+.2f}% against the S&P 500's {p['spy_ret_pct']:+.2f}% "
                    f"since the pilot began, {'ahead' if diff >= 0 else 'behind'} by {abs(diff):.2f} points.")
    else:
        head.append(f"Portfolio {a['pilot_ret_pct']:+.2f}% since the pilot began.")
    lines.append(f"{f['collected']:,} news items and filings collected; {f['screened']:,} screened, "
                 f"{f['relevant']:,} judged company-specific and relevant.")
    rej = f["analysed"] - f["executed"] - (len(g["submitted"]))
    lines.append(f"{f['analysed']} opportunities evaluated, {f['scored']} passed the score check "
                 f"({g['cond'].min_score}+ full size, {risk_floor(g['cond'])}+ half size and flagged higher risk), "
                 f"{f['executed']} filled" + (f", {max(rej, 0)} rejected with reasons." if f["analysed"] else "."))
    if g["open"]:
        lines.append(f"{len(g['open'])} position{'s' if len(g['open']) != 1 else ''} open, "
                     f"{a['cash_pct']:.0f}% of capital in cash.")
    else:
        lines.append("No positions open: capital remains fully in cash.")
    best = max(g["rejected"], key=lambda t: t.get("score_total") or 0) if g["rejected"] else None
    if best and best.get("score_total"):
        lines.append(f"Closest call: {best['ticker']} scored {best['score_total']} ({best.get('reject_reason') or 'rejected'}).")
    attention = []
    if risk["breaches"]:
        attention.append(f"{len(risk['breaches'])} rule breach event(s) recorded — review Risk & Compliance.")
    if risk["kill"] != "armed":
        attention.append(f"Kill switch: {risk['kill']}.")
    errs = [e for e in g["events"] if e["level"] == "error"]
    if errs:
        attention.append(f"{len(errs)} system error event(s) in the last 24 h (latest: {errs[0]['kind']}).")
    if g["cond"].paused:
        attention.append("Trading is paused by committee instruction.")
    status = "All risk controls operational." if not attention else "Needs attention."
    return {"headline": head[0], "lines": lines, "attention": attention, "status": status}


def diary(g: dict) -> list[dict]:
    """Chronological list of the day's decisions (ET day)."""
    today = now_utc().astimezone(ET).date()
    items = []
    for t in g["trades"]:
        for when, kind, txt in ((t.get("created_at"), "idea", None), (t.get("entry_filled_at"), "entry", None),
                                (t.get("exit_filled_at"), "exit", None)):
            dt = parse_iso(when)
            if not dt or dt.astimezone(ET).date() != today:
                continue
            if kind == "idea":
                lab, cls = decision(t)
                txt = (f"{t['ticker']}: {lab.lower()}"
                       + (f" — {t['reject_reason']}" if t.get("reject_reason") else "")
                       + (f" (score {t['score_total']})" if t.get("score_total") else ""))
            elif kind == "entry":
                cls, txt = "exec", f"Bought {t['qty']} {t['ticker']} at ${t['entry_fill_px']:,.2f} ({t.get('size_pct') or 0:.1f}% of portfolio)"
            else:
                cls, txt = ("pos" if (t.get("pnl_usd") or 0) >= 0 else "neg"), \
                    f"Sold {t['ticker']} ({t.get('exit_reason') or 'exit'}): {t.get('ret_pct') or 0:+.2f}%, ${t.get('pnl_usd') or 0:+,.2f}"
            items.append({"at": dt, "cls": cls, "txt": txt, "id": t["id"]})
    for e in g["events"]:
        dt = parse_iso(e["at"])
        if dt and dt.astimezone(ET).date() == today and e["kind"] in ("conditions_changed", "report_sent", "rule_breach"):
            items.append({"at": dt, "cls": "info", "txt": e["message"], "id": None})
    return sorted(items, key=lambda x: x["at"])


def activity(g: dict, news_rows: list[dict], limit: int = 60) -> list[dict]:
    """Live feed: trades, events, emails and notable news, newest first."""
    out = []
    for t in g["trades"]:
        dt = parse_iso(t.get("created_at"))
        if dt and t["created_at"] >= g["since"]:
            lab, cls = decision(t)
            if t.get("stage") == "precheck":
                txt = f"Opportunity rejected at pre-check: {t.get('reject_reason')}"
            elif lab in ("Rejected", "Re-checked"):
                txt = f"Opportunity {lab.lower()} ({t.get('stage')}): {t.get('reject_reason')}"
            else:
                txt = f"Investment thesis generated — score {t.get('score_total')}, {lab.lower()}"
            out.append({"at": dt, "tag": "AI", "cls": cls, "ticker": t["ticker"], "txt": txt, "id": t["id"]})
        for when, tag, txt, cls in ((t.get("submitted_at"), "ORDER", f"Order sent to Alpaca: {t.get('qty')} sh, limit ${t.get('limit_px') or 0:,.2f}", "ok"),
                                    (t.get("entry_filled_at"), "FILL", "Position entered", "exec"),
                                    (t.get("exit_filled_at"), "EXIT", f"Position exited · {t.get('exit_reason')}", "info")):
            d2 = parse_iso(when)
            if d2 and when >= g["since"]:
                out.append({"at": d2, "tag": tag, "cls": cls, "ticker": t["ticker"], "txt": txt, "id": t["id"]})
    kind_tag = {"report_sent": "MAIL", "conditions_changed": "RULE", "rule_breach": "RISK", "trust_update": "LEARN"}
    for e in g["events"]:
        out.append({"at": parse_iso(e["at"]), "tag": kind_tag.get(e["kind"], e["level"].upper()),
                    "cls": {"error": "rej", "breach": "rej", "warn": "pend"}.get(e["level"], "info"),
                    "ticker": "", "txt": f"{e['kind'].replace('_', ' ')}: {e['message'][:160]}", "id": None})
    for n in news_rows[:120]:
        if n["source"] == "edgar":
            out.append({"at": parse_iso(n["fetched_at"]), "tag": "SEC", "cls": "info", "ticker": n.get("ticker") or "",
                        "txt": f"SEC filing detected: {n['headline'][:120]}", "id": None, "url": n.get("url")})
    for e in g["emails"]:
        dt = parse_iso(e["received_at"])
        if dt and e["received_at"] >= g["since"]:
            out.append({"at": dt, "tag": "EMAIL", "cls": "ok" if e["authenticated"] else "rej", "ticker": "",
                        "txt": f"Committee email {'verified' if e['authenticated'] else 'rejected'}: {e['subject'][:80]}", "id": None})
    out = [x for x in out if x["at"]]
    return sorted(out, key=lambda x: x["at"], reverse=True)[:limit]


def notifications(g: dict, hours: float = 48) -> list[dict]:
    since = iso(now_utc() - timedelta(hours=hours))
    out = []
    for t in g["trades"]:
        if (t.get("entry_filled_at") or "") >= since:
            out.append({"at": parse_iso(t["entry_filled_at"]), "cls": "exec", "title": f"New position · {t['ticker']}",
                        "body": f"{t['qty']} sh at ${t['entry_fill_px']:,.2f}", "id": t["id"]})
        if (t.get("exit_filled_at") or "") >= since:
            out.append({"at": parse_iso(t["exit_filled_at"]), "cls": "info", "title": f"Exit · {t['ticker']}",
                        "body": f"{t.get('exit_reason')} · {t.get('ret_pct') or 0:+.2f}%", "id": t["id"]})
    rows = db.rows(select(db.events).where(db.events.c.at >= since).order_by(db.events.c.at.desc()).limit(200))
    titles = {"rule_breach": "Risk threshold breached", "conditions_changed": "Committee rule change",
              "report_failed": "Report delivery failed", "email_error": "Email processing failed",
              "exit_failed": "Exit order failed", "broker_unreachable": "Broker unreachable",
              "llm_budget": "AI budget reached", "untracked_position": "Untracked position closed"}
    for e in rows:
        if e["kind"] in titles or e["kind"].startswith("step_"):
            out.append({"at": parse_iso(e["at"]), "cls": "rej" if e["level"] in ("error", "breach") else "pend",
                        "title": titles.get(e["kind"], "Job step failed"), "body": e["message"][:140], "id": None})
    return sorted([n for n in out if n["at"]], key=lambda x: x["at"], reverse=True)[:30]


def freshness(g: dict, beats: dict) -> dict:
    last_news = db.one(select(func.max(db.news_items.c.fetched_at).label("m")))
    snaps = g["curve"]
    return {"portfolio": g["now"] if g["account"].get("live") else None,
            "news": parse_iso(last_news["m"]) if last_news and last_news["m"] else None,
            "prices": beats["fast"]["at"], "snapshot": snaps[-1]["day"] if snaps else None}


# ---------------- analytics ----------------

def analytics(g: dict) -> dict:
    closed = g["closed_all"]
    daily = []
    prev_e = g["pilot"]["start_equity"]
    prev_s = g["spy_base"]
    for c in g["curve"]:
        daily.append({"day": c["day"], "ret": (c["equity"] / prev_e - 1) * 100 if prev_e else None,
                      "spy": (c["spy"] / prev_s - 1) * 100 if prev_s and c.get("spy") else None})
        prev_e, prev_s = c["equity"], c.get("spy") or prev_s

    def group(key):
        by = defaultdict(lambda: {"n": 0, "wins": 0, "pnl": 0.0, "abn": []})
        for t in closed:
            b = by[t.get(key) or "unknown"]
            b["n"] += 1
            b["wins"] += 1 if (t.get("pnl_usd") or 0) > 0 else 0
            b["pnl"] += t.get("pnl_usd") or 0
            if t.get("abnormal_ret_pct") is not None:
                b["abn"].append(t["abnormal_ret_pct"])
        return sorted([{"k": k, **v, "avg_abn": sum(v["abn"]) / len(v["abn"]) if v["abn"] else None}
                       for k, v in by.items()], key=lambda x: -x["pnl"])

    holds = []
    for t in closed:
        a, b = parse_iso(t.get("entry_filled_at")), parse_iso(t.get("exit_filled_at"))
        if a and b:
            holds.append((b - a).total_seconds() / 3600)
    scores = [t["score_total"] for t in closed if t.get("score_total")]
    unreal = sum(t.get("unrealized_pl") or 0 for t in g["open"])
    return {"daily": daily, "by_source": group("source_name"), "by_event": group("event_type"),
            "avg_hold_h": sum(holds) / len(holds) if holds else None,
            "avg_score": sum(scores) / len(scores) if scores else None,
            "wins": sum(1 for t in closed if (t.get("pnl_usd") or 0) > 0),
            "losses": sum(1 for t in closed if (t.get("pnl_usd") or 0) <= 0),
            "realized": g["pilot"]["realized_pnl"], "unrealized": unreal}


# ---------------- charts (JSON) ----------------

def curve(range_: str) -> dict:
    """Equity curve vs SPY. 1D/1W use Alpaca's own portfolio history (real fills/marks); PILOT uses daily snapshots."""
    s = settings()
    alp = _alp()
    if range_ in ("1D", "1W") and alp:
        try:
            tf = "5Min" if range_ == "1D" else "1H"
            h = alp._req("GET", f"{alp.t}/v2/account/portfolio/history",
                         params={"period": range_, "timeframe": tf, "extended_hours": "false"})
            pts = [(ts, e) for ts, e in zip(h.get("timestamp") or [], h.get("equity") or []) if e]
            if pts:
                start = datetime.fromtimestamp(pts[0][0], tz=ET)
                bars = alp.intraday_bars("SPY", start - timedelta(minutes=5), now_utc(), tf)
                spy = {}
                for b in bars:
                    t = parse_iso(b["t"])
                    spy[int(t.timestamp())] = b["c"]
                keys = sorted(spy)
                out, j, first_spy = [], 0, None
                for ts, e in pts:
                    while j + 1 < len(keys) and keys[j + 1] <= ts:
                        j += 1
                    sp = spy[keys[j]] if keys and keys[j] <= ts + 300 else None
                    first_spy = first_spy or sp
                    out.append({"t": datetime.fromtimestamp(ts, tz=ET).strftime("%a %d %b %H:%M ET"), "ts": ts,
                                "equity": round(e, 2), "spy": sp})
                base_e = out[0]["equity"]
                for o in out:
                    o["spy_eq"] = round(o["spy"] / first_spy * base_e, 2) if o["spy"] and first_spy else None
                return {"range": range_, "points": out, "base": base_e,
                        "note": f"Alpaca portfolio history, {tf} marks; SPY rebased to the same starting value."}
        except Exception as e:
            fallback_note = f"Intraday history unavailable ({str(e)[:80]}); showing daily closes."
        else:
            fallback_note = "No intraday history yet; showing daily closes."
    else:
        fallback_note = "Daily closing snapshots since the pilot began; last point is live."
    from .report import gather as _g

    g = _g(since_hours=24)
    start = g["pilot"]["start_equity"]
    base = g["spy_base"]
    pts = [{"t": f"Start ({s.pilot_start:%a %d %b})", "equity": start, "spy_eq": start if base else None}]
    for c in g["curve"]:
        pts.append({"t": c["day"], "equity": c["equity"], "spy_eq": round(c["spy"] / base * start, 2) if base and c.get("spy") else None})
    pts.append({"t": "Now", "equity": g["account"]["equity"],
                "spy_eq": round(g["spy_now"] / base * start, 2) if base and g.get("spy_now") else None})
    return {"range": "PILOT", "points": pts, "base": start, "note": fallback_note}


def bars_for_trade(t: dict) -> dict:
    alp = _alp()
    if not alp:
        return {"points": [], "note": "broker not configured"}
    start = parse_iso(t.get("entry_filled_at") or t.get("submitted_at") or t.get("created_at"))
    if not start:
        return {"points": [], "note": "no timestamps"}
    end = parse_iso(t.get("exit_filled_at")) or now_utc()
    try:
        bars = alp.intraday_bars(t["ticker"], start - timedelta(hours=6), min(end + timedelta(hours=2), now_utc() - timedelta(minutes=16)), "15Min")
    except Exception as e:
        return {"points": [], "note": f"price history unavailable ({str(e)[:80]})"}
    pts = [{"t": parse_iso(b["t"]).astimezone(ET).strftime("%d %b %H:%M"), "c": b["c"]} for b in bars]
    return {"points": pts, "entry": t.get("entry_fill_px"), "exit": t.get("exit_fill_px"), "stop": t.get("stop_px"),
            "target": t.get("target_px"), "note": "15-minute bars, US Eastern time (Alpaca market data)."}


def active_session(now: datetime | None = None) -> date | None:
    """The session people mean by "today": the first pilot session that has not closed yet.

    Readers are in India, where a US session opens at about 8 pm. After the US close (16:00 ET) the
    finished session is history and the next one is "tonight", even while it is still that day in New York.
    """
    s = settings()
    now = (now or now_utc()).astimezone(ET)
    for d in weekday_sessions(s.pilot_start, s.pilot_end):
        if datetime.combine(d, datetime.min.time(), ET).replace(hour=16) > now:
            return d
    return None


def pilot_days(now: datetime | None = None) -> list[dict]:
    """Each pilot session with its state (past / today / next) and, for today, whether it is live or tonight."""
    s = settings()
    now = (now or now_utc()).astimezone(ET)
    act = active_session(now)
    out = []
    for d in weekday_sessions(s.pilot_start, s.pilot_end):
        state = "past" if act is None or d < act else ("today" if d == act else "next")
        opens = datetime.combine(d, datetime.min.time(), ET).replace(hour=9, minute=30)
        # "tonight" only when it opens within 18 h (from the previous US close on); before the pilot starts
        # the first session can be a day or more away, and calling it "tonight" misleads readers in India
        when = "live" if now >= opens else ("tonight" if opens - now <= timedelta(hours=18) else "next")
        out.append({"d": d, "state": state, "when": when if state == "today" else "tonight"})
    return out


def voyage(g: dict, w: int = 1160, h: int = 230) -> dict | None:
    """The whole pilot on one line: daily closes, today's intraday path, and a pin for every buy and sell."""
    s = settings()
    days = [d["d"] for d in pilot_days()]
    if not days:
        return None
    dw = w / len(days)
    base = s.pilot_start_equity
    spy_base = g.get("spy_base")
    today = now_et().date()

    def x_of(dt):
        e = dt.astimezone(ET)
        if e.date() not in days:
            return None
        frac = min(max((e.hour * 60 + e.minute - 570) / 390, 0), 1)  # 09:30-16:00 ET
        return round(days.index(e.date()) * dw + frac * dw, 1)

    us, spy = [(0.0, base)], ([(0.0, base)] if spy_base else [])
    snaps = {c["day"]: c for c in g.get("curve") or []}
    for i, d in enumerate(days):
        c = snaps.get(d.isoformat())
        if d < today and c:
            us.append(((i + 1) * dw, c["equity"]))
            if spy_base and c.get("spy"):
                spy.append(((i + 1) * dw, c["spy"] / spy_base * base))
    if today in days:
        try:
            pts = curve("1D")["points"]
        except Exception:  # broker history is optional; the live point below still draws today
            pts = []
        for p in pts:
            x = x_of(datetime.fromtimestamp(p["ts"], tz=ET)) if p.get("ts") else None
            if x is not None:
                us.append((x, p["equity"]))
                if spy_base and p.get("spy"):
                    spy.append((x, p["spy"] / spy_base * base))
        x_now = x_of(now_utc())
        if x_now is not None and x_now > us[-1][0]:
            us.append((x_now, g["account"]["equity"]))
            if spy_base and g.get("spy_now"):
                spy.append((x_now, g["spy_now"] / spy_base * base))
    us.sort()
    spy.sort()
    vals = [v for _, v in us + spy]
    lo, hi = min(vals), max(vals)
    pad = max((hi - lo) * 0.18, base * 0.002)
    lo, hi = lo - pad, hi + pad

    def y(v):
        return round(h - (v - lo) / (hi - lo) * h, 1)

    def path(pts):
        return "M" + " L".join(f"{x},{y(v)}" for x, v in pts) if len(pts) > 1 else ""

    def y_at(x):
        for (x0, v0), (x1, v1) in zip(us, us[1:]):
            if x0 <= x <= x1:
                return y(v0 + (v1 - v0) * ((x - x0) / (x1 - x0) if x1 > x0 else 0))
        return y(us[-1][1])

    pins = []
    for t in g.get("trades") or []:
        for when, kind in ((t.get("entry_filled_at"), "buy"), (t.get("exit_filled_at"), "sell")):
            x = x_of(parse_iso(when)) if when else None
            if x is None:
                continue
            pnl = t.get("pnl_usd") or 0
            label = t["ticker"] if kind == "buy" else f"{'+' if pnl >= 0 else '-'}${abs(pnl):,.0f}"
            title = (f"Bought {t['ticker']} at ${t.get('entry_fill_px') or 0:,.2f}" if kind == "buy"
                     else f"Sold {t['ticker']} at ${t.get('exit_fill_px') or 0:,.2f}, {label}")
            pins.append({"x": x, "kind": kind, "pnl": pnl, "label": label, "title": title})
    # trades at (nearly) the same moment share one pin, so labels never collide
    grouped = []
    for pin in sorted(pins, key=lambda q: (q["kind"], q["x"])):
        last = grouped[-1] if grouped else None
        if last and last["kind"] == pin["kind"] and pin["x"] - last["x"] < 18:
            last["labels"].append(pin["label"])
            last["titles"].append(pin["title"])
            last["pnl"] += pin["pnl"]
        else:
            grouped.append({"x": pin["x"], "kind": pin["kind"], "pnl": pin["pnl"], "labels": [pin["label"]], "titles": [pin["title"]]})
    pins = [{"x": q["x"], "y": y_at(q["x"]), "label": ", ".join(q["labels"]) if q["kind"] == "buy" else " / ".join(q["labels"]),
             "kind": "buy" if q["kind"] == "buy" else ("win" if q["pnl"] >= 0 else "loss"), "title": "; ".join(q["titles"])}
            for q in sorted(grouped, key=lambda q: q["x"])]
    area = path(us) + f" L{us[-1][0]},{h} L0,{h} Z" if len(us) > 1 else ""
    return {"w": w, "h": h, "us": path(us), "spy": path(spy), "area": area, "base_y": y(base), "pins": pins,
            "end": {"x": us[-1][0], "y": y(us[-1][1])},
            "days": [{"x": round(i * dw, 1), "w": round(dw, 1), **pd} for i, pd in enumerate(pilot_days())]}


def ribbon(counts: list[int], w: int = 1160, h: int = 120) -> dict:
    """A narrowing band through the five steps; heights on a log scale so 900 and 2 both stay visible."""
    top = max(max(counts), 1)
    cw = w / len(counts)
    hs = [max(5.0, h * math.log10(c + 1) / math.log10(top + 1)) if c else 2.0 for c in counts]
    upper, lower = [], []
    for i, hh in enumerate(hs):
        x0, x1 = i * cw + cw * 0.18, (i + 1) * cw - cw * 0.18
        upper += [(x0, (h - hh) / 2), (x1, (h - hh) / 2)]
        lower += [(x0, (h + hh) / 2), (x1, (h + hh) / 2)]
    pts = upper + lower[::-1]
    return {"w": w, "h": h, "points": " ".join(f"{round(x, 1)},{round(v, 1)}" for x, v in pts),
            "cw": round(cw, 1), "hs": [round(x, 1) for x in hs], "counts": counts}


def daily_bars(g: dict) -> list[dict]:
    """Each pilot day's own return for us and for the S&P 500, so the owner sees how every day went."""
    s = settings()
    today = now_et().date()
    states = {x["d"]: x["state"] for x in pilot_days(now_et())}
    snaps = {c["day"]: c for c in g.get("curve") or []}
    prev_eq, prev_spy = s.pilot_start_equity, g.get("spy_base")
    out = []
    for d in sorted(states):
        row = {"d": d, "state": states.get(d, "next"), "us": None, "spy": None}
        c = snaps.get(d.isoformat())
        eq, spy = (c["equity"], c.get("spy")) if d < today and c else (None, None)
        if d == today:
            eq, spy = g["account"]["equity"], g.get("spy_now")
        if eq is not None and prev_eq:
            row["us"] = (eq / prev_eq - 1) * 100
            prev_eq = eq
        if spy and prev_spy:
            row["spy"] = (spy / prev_spy - 1) * 100
            prev_spy = spy
        out.append(row)
    return out


# ---------------- evidence trail, today strip, live pulse (display only) ----------------

# where a rejected idea stopped, as an index into TRAIL_STEPS
_STOP_AT = {"precheck": 2, "repeat": 2, "score": 3, "verify": 4, "advocate": 5, "risk": 6, "broker": 7}
TRAIL_STEPS = [("SOURCE", "News published"), ("AI", "Quick screen"), ("CODE", "Market checks"),
               ("AI", "Case and score"), ("CODE", "Quote and ticker verified"), ("AI", "Second AI argues against"),
               ("CODE", "Safety limits and sizing"), ("BROKER", "Order filled"), ("BROKER", "Sold")]


_SHORT = ["News", "Screened", "Checked", "Scored", "Verified", "Challenged", "Sized", "Bought", "Sold"]


def _when(x) -> str:
    dt = parse_iso(x) if isinstance(x, str) else x
    return f"{dt.astimezone(IST):%d %b %H:%M} IST" if dt else ""


def _second_check(t: dict) -> str:
    r = t.get("reason_text") or ""
    if t.get("stage") == "advocate":
        r = t.get("reject_reason") or ""
    m = re.search(r"Against:\s*(.+?)(?:\s+Verdict:|$)", r, re.S)
    return (m.group(1).strip() if m else "")[:220]


def trail(t: dict, min_score: int | None = None, cond=None) -> list[dict]:
    """The evidence chain for one idea: each step dated, tagged by who decided it, and marked done/stop/off."""
    stop = _STOP_AT.get(t.get("stage") or "") if not t.get("entry_filled_at") and \
        t.get("status") in ("rejected", "error", "superseded") else None
    filled, sold = bool(t.get("entry_filled_at")), bool(t.get("exit_filled_at"))
    sc = t.get("scores") or {}
    detail = [
        f"{t.get('source_name') or 'Source'} · {t.get('headline') or ''}",
        "Fast model flagged it as about one company, recent and tradeable.",
        (f"Price ${t['ref_price']:.2f}" if t.get("ref_price") else "Price, liquidity and repeat-story checks")
        + (f" · moved {t['move_pct']:+.1f}% since prior close" if t.get("move_pct") is not None else ""),
        (f"Scored {t['score_total']} / 100"
         + (" (under the usual bar: half size, flagged higher risk)" if (t.get("reason_text") or "").startswith(HIGHER_RISK_TAG)
            else (f" (needs {min_score})" if min_score else ""))
         + (f". {t['thesis'][:200]}" if t.get("thesis") else ""))
        if t.get("score_total") is not None else "Strong model writes the case and scores it out of 100.",
        f"“{t['quote'][:160]}”" if t.get("quote") else "The quote must appear word for word in the article.",
        _second_check(t) or "A second model is asked to argue against the trade.",
        (f"{t['size_pct']:.1f}% of the portfolio · stop ${t['stop_px']:.2f} · target ${t['target_px']:.2f}"
         if t.get("size_pct") and t.get("stop_px") and t.get("target_px")
         else (f"Cash floor, {cond.max_position_pct:g}% cap and daily limits checked by code." if cond
               else "Cash floor, position cap and daily limits checked by code.")),
        (f"{t.get('qty')} shares at ${t['entry_fill_px']:.2f}" if filled and t.get("entry_fill_px") else "Limit order with stop and target attached."),
        (f"{(t.get('exit_reason') or '').replace('_', ' ')} at ${t['exit_fill_px']:.2f}" + (f" · {t['ret_pct']:+.2f}%" if t.get("ret_pct") is not None else "")
         if sold and t.get("exit_fill_px") else (f"Sell by {t['exit_deadline']}" if t.get("exit_deadline") else "Sold within three trading days.")),
    ]
    when = [t.get("published_at"), t.get("created_at"), t.get("created_at"), t.get("created_at"), t.get("created_at"),
            t.get("created_at"), t.get("submitted_at"), t.get("entry_filled_at"), t.get("exit_filled_at")]
    out = []
    for i, (tag, label) in enumerate(TRAIL_STEPS):
        if stop is not None:
            state = "done" if i < stop else ("stop" if i == stop else "off")
        elif sold:
            state = "done"
        elif filled:
            state = "done" if i < 8 else "next"
        else:
            reached = 7 if t.get("submitted_at") else 6
            state = "done" if i < reached else ("next" if i == reached else "off")
        d = detail[i]
        if state == "stop":
            d = (t.get("reject_reason") or d)[:240]
            if t.get("status") == "superseded":
                rerun = _rerun_of(t)
                d += (f" Re-run {rerun['id']}: " + (f"stopped at {rerun.get('stage')}: {rerun.get('reject_reason') or ''}"
                      if rerun.get("status") in ("rejected", "error") else rerun.get("status", ""))
                      if rerun else " Waiting for the re-run.")
                d = d[:400]
        short = _SHORT[i] + (f" {t['score_total']}" if i == 3 and t.get("score_total") is not None else "")
        out.append({"tag": tag, "label": label, "short": short, "state": state, "detail": d,
                    "when": _when(when[i]) if state in ("done", "stop") else ""})
    if stop is None and not filled and not t.get("submitted_at") and t.get("status") not in ("proposed", "submitting", "submitted"):
        out = out[:2]
    return out


def _rerun_of(t: dict) -> dict | None:
    """The newer idea made from the same news after a re-check, if any."""
    if not t.get("news_id"):
        return None
    T = db.trades.c
    return db.one(select(T.id, T.status, T.stage, T.reject_reason).where(
        T.news_id == t["news_id"], T.id != t["id"], T.created_at > (t.get("created_at") or "")).order_by(T.created_at))


def pick_trail(g: dict) -> dict | None:
    """The idea to show as the overview hero: latest bought, else the latest idea that got furthest."""
    trades = g.get("trades") or []
    filled = [t for t in trades if t.get("entry_filled_at")]
    if filled:
        return max(filled, key=lambda t: t.get("entry_filled_at") or "")
    scored = [t for t in trades if t.get("score_total") is not None]
    pool = scored or trades
    return max(pool, key=lambda t: t.get("created_at") or "") if pool else None


def today(g: dict) -> dict:
    """What happened in today's US session (ET date), for the strip at the top of each page."""
    from .timeutil import et_day_start_utc_iso

    d0 = et_day_start_utc_iso(now_et().date())
    T = db.trades.c
    bought = db.rows(select(T.id, T.ticker).where(T.entry_filled_at >= d0).order_by(T.entry_filled_at))
    sold = db.rows(select(T.id, T.ticker, T.ret_pct).where(T.exit_filled_at >= d0).order_by(T.exit_filled_at))
    turned = db.one(select(func.count().label("n")).where(T.created_at >= d0, T.entry_filled_at.is_(None),
                                                          T.status.in_(("rejected", "error"))))
    read = db.one(select(func.count().label("n")).where(db.news_items.c.fetched_at >= d0))
    spend = db.one(select(func.coalesce(func.sum(db.llm_calls.c.cost_usd), 0).label("s")).where(db.llm_calls.c.at >= d0))
    return {"bought": bought, "sold": sold, "turned_down": (turned or {}).get("n", 0),
            "read": (read or {}).get("n", 0), "spend": float((spend or {}).get("s") or 0), "date": now_et().date()}


_PURPOSE = {"triage": "AI screened {n} stor{y}", "thesis": "AI wrote {n} full case{s}", "advocate": "Second AI challenged {n} idea{s}",
            "email": "AI read {n} email{s}", "email_answer": "AI answered {n} email{s}", "theme": "AI picked the weekly theme"}


def pulse(limit: int = 8, minutes: int = 180) -> list[dict]:
    """A short, plain-words feed of what the machine just did, newest first, grouped by minute."""
    since = iso(now_utc() - timedelta(minutes=minutes))
    items: list[tuple[str, str, str]] = []
    buckets: dict = defaultdict(int)
    for r in db.rows(select(db.news_items.c.fetched_at).where(db.news_items.c.fetched_at >= since)):
        buckets[("read", r["fetched_at"][:16])] += 1
    for r in db.rows(select(db.llm_calls.c.at, db.llm_calls.c.purpose).where(db.llm_calls.c.at >= since, db.llm_calls.c.ok.is_(True))):
        buckets[(r["purpose"] or "ai", r["at"][:16])] += 1
    for (kind, minute), n in buckets.items():
        if kind == "read":
            txt = f"Read {n} new stor{'y' if n == 1 else 'ies'}"
        else:
            txt = _PURPOSE.get(kind, "AI made {n} call{s}").format(n=n, s="" if n == 1 else "s", y="y" if n == 1 else "ies")
        items.append((minute, "ai" if kind != "read" else "src", txt))
    T = db.trades.c
    for r in db.rows(select(T.ticker, T.created_at, T.status, T.stage, T.entry_filled_at, T.exit_filled_at, T.exit_reason)
                     .where((T.created_at >= since) | (T.entry_filled_at >= since) | (T.exit_filled_at >= since))):
        if r["exit_filled_at"] and r["exit_filled_at"] >= since:
            items.append((r["exit_filled_at"][:16], "brk", f"Sold {r['ticker']} · {(r['exit_reason'] or '').replace('_', ' ')}"))
        if r["entry_filled_at"] and r["entry_filled_at"] >= since:
            items.append((r["entry_filled_at"][:16], "brk", f"Bought {r['ticker']}"))
        if r["created_at"] >= since and r["status"] in ("rejected", "error"):
            items.append((r["created_at"][:16], "code", f"Passed on {r['ticker']} at {r['stage'] or 'checks'}"))
    for r in db.rows(select(db.events.c.at, db.events.c.kind, db.events.c.message).where(
            db.events.c.at >= since, db.events.c.kind.in_(("report_sent", "conditions_changed", "weekly_theme", "trust_update")))):
        items.append((r["at"][:16], "mail", r["message"][:80]))
    items.sort(key=lambda x: x[0], reverse=True)
    out = []
    for minute, kind, txt in items[:limit]:
        dt = parse_iso(minute + ":00Z") if len(minute) == 16 else parse_iso(minute)
        out.append({"at": f"{dt.astimezone(IST):%H:%M}" if dt else "", "kind": kind, "text": txt})
    return out


def next_check(beats: dict) -> str | None:
    """ISO time the news job is next expected (last heartbeat + 3 min), for the client-side countdown."""
    b = beats.get("think", {}).get("at")
    return iso(b + timedelta(minutes=3)) if b else None
