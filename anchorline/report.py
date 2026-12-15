"""Facts for reports and dashboards (one source of truth), and the evening email.

Every number in the email comes from the database or the broker via code. No model writes numbers.
"""
from __future__ import annotations

import html
import json
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import select

from . import conditions as cmod
from . import db, learning, mailer
from .settings import settings
from .timeutil import ET, IST, fmt_both, fmt_et, iso, now_et, now_utc, parse_iso

TARGET_TRADES = 20


def _alp():
    try:
        from .alpaca import Alpaca

        return Alpaca()
    except Exception:
        return None


def cost_by_day() -> list[dict]:
    s = settings()
    by = defaultdict(lambda: {"llm_usd": 0.0, "calls": 0})
    for r in db.rows(select(db.llm_calls.c.at, db.llm_calls.c.cost_usd)):
        d = parse_iso(r["at"]).astimezone(ET).date().isoformat()
        by[d]["llm_usd"] += float(r["cost_usd"] or 0)
        by[d]["calls"] += 1
    out = []
    for d in sorted(by):
        out.append({"day": d, "llm_usd": round(by[d]["llm_usd"], 4), "calls": by[d]["calls"],
                    "hosting_usd": s.hosting_cost_per_day_usd,
                    "total_usd": round(by[d]["llm_usd"] + s.hosting_cost_per_day_usd, 4)})
    return out


def _trade_view(t: dict) -> dict:
    v = dict(t)
    v["scores"] = json.loads(t["scores_json"]) if t.get("scores_json") else None
    v["entry_at_txt"] = fmt_et(parse_iso(t.get("entry_filled_at")))
    v["exit_at_txt"] = fmt_et(parse_iso(t.get("exit_filled_at")))
    v["published_txt"] = fmt_et(parse_iso(t.get("published_at")))
    return v


def gather(since_hours: float = 24.0, since_iso: str | None = None) -> dict:
    s = settings()
    since = since_iso or iso(now_utc() - timedelta(hours=since_hours))
    version, cond = cmod.current()
    alp = _alp()
    account, positions = None, {}
    if alp:
        try:
            a = alp.account()
            account = {"equity": float(a["equity"]), "cash": float(a["cash"]),
                       "last_equity": float(a.get("last_equity") or a["equity"]), "live": True}
            positions = {p["symbol"]: p for p in alp.positions()}
        except Exception:
            account = None
    snaps = db.rows(select(db.snapshots).order_by(db.snapshots.c.day))
    if account is None:
        last = snaps[-1] if snaps else None
        account = {"equity": last["equity"] if last else s.pilot_start_equity,
                   "cash": last["cash"] if last else s.pilot_start_equity,
                   "last_equity": last["equity"] if last else s.pilot_start_equity, "live": False}
    eq = account["equity"]
    account["cash_pct"] = account["cash"] / eq * 100 if eq else 0
    account["day_pnl"] = eq - account["last_equity"]
    account["pilot_pnl"] = eq - s.pilot_start_equity
    account["pilot_ret_pct"] = (eq / s.pilot_start_equity - 1) * 100

    from .news import archive_map

    archived = archive_map()
    trades = [_trade_view(t) for t in db.rows(select(db.trades).order_by(db.trades.c.created_at))]
    for t in trades:
        t["archive_url"] = archived.get(t["id"])
    closed_all = [t for t in trades if t["status"] == "closed"]
    open_ = []
    for t in trades:
        if t["status"] in ("open", "exiting"):
            p = positions.get(t["ticker"])
            if p:
                t["market_value"] = float(p["market_value"])
                t["unrealized_pl"] = float(p["unrealized_pl"])
                t["unrealized_pct"] = float(p["unrealized_plpc"]) * 100
                t["weight_pct"] = float(p["market_value"]) / eq * 100 if eq else 0
            open_.append(t)
    submitted = [t for t in trades if t["status"] in ("submitting", "submitted")]
    opened_since = [t for t in trades if (t.get("entry_filled_at") or "") >= since]
    closed_since = [t for t in closed_all if (t.get("exit_filled_at") or "") >= since]
    rejected = sorted([t for t in trades if t["status"] in ("rejected", "expired", "unfilled") and t["created_at"] >= since],
                      key=lambda t: -(t.get("score_total") or 0))
    waiting = [t for t in trades if t["status"] == "proposed"]

    wins = [t for t in closed_all if (t.get("abnormal_ret_pct") or 0) > 0]
    spy_base = None
    spy_now = None
    try:
        from .execution import spy_baseline

        if alp:
            spy_base = spy_baseline(alp)
            snap = alp.snapshots(["SPY"]).get("SPY") or {}
            spy_now = (snap.get("latestTrade") or {}).get("p")
    except Exception:
        pass
    spy_ret = (spy_now / spy_base - 1) * 100 if spy_base and spy_now else None
    curve = [{"day": r["day"], "equity": r["equity"], "spy": r["spy_close"]} for r in snaps if r["day"] >= s.pilot_start.isoformat()]
    peak, mdd = s.pilot_start_equity, 0.0
    for e in [c["equity"] for c in curve] + [eq]:
        peak = max(peak, e)
        mdd = min(mdd, (e / peak - 1) * 100)
    breaches = db.rows(select(db.events).where(db.events.c.level == "breach").order_by(db.events.c.at))
    pilot = {
        "start": s.pilot_start.isoformat(), "end": s.pilot_end.isoformat(), "start_equity": s.pilot_start_equity,
        "completed": len(closed_all), "target": TARGET_TRADES, "open": len(open_), "pending": len(submitted),
        "hit_rate": (len(wins) / len(closed_all) * 100) if closed_all else None,
        "realized_pnl": sum(t.get("pnl_usd") or 0 for t in closed_all),
        "spy_ret_pct": spy_ret, "excess_ret_pct": (account["pilot_ret_pct"] - spy_ret) if spy_ret is not None else None,
        "max_drawdown_pct": mdd, "breaches": len(breaches),
        "best": max(closed_all, key=lambda t: t.get("pnl_usd") or 0) if closed_all else None,
        "worst": min(closed_all, key=lambda t: t.get("pnl_usd") or 0) if closed_all else None,
    }
    emails = db.rows(select(db.emails).order_by(db.emails.c.received_at.desc()).limit(50))
    for e in emails:
        e["action"] = json.loads(e["action_json"]) if e.get("action_json") else {}
    events = db.rows(select(db.events).where(db.events.c.at >= since).order_by(db.events.c.at.desc()).limit(100))
    trust_updates = db.rows(select(db.trust_updates).order_by(db.trust_updates.c.id.desc()).limit(100))
    jobs = {}
    for r in db.rows(select(db.job_runs).order_by(db.job_runs.c.id.desc()).limit(200)):
        jobs.setdefault(r["job"], r)
    news_counts = defaultdict(int)
    for r in db.rows(select(db.news_items.c.status).where(db.news_items.c.fetched_at >= since)):
        news_counts[r["status"]] += 1
    return {
        "now": now_utc(), "since": since, "account": account, "pilot": pilot, "cond_version": version, "cond": cond,
        "trades": trades, "open": open_, "submitted": submitted, "opened_since": opened_since,
        "closed_since": closed_since, "closed_all": closed_all, "rejected": rejected, "waiting": waiting,
        "emails": emails, "events": events, "trust": learning.table(), "trust_updates": trust_updates,
        "cost_by_day": cost_by_day(), "curve": curve, "jobs": jobs, "news_counts": dict(news_counts),
        "conditions_history": cmod.history(), "spy_base": spy_base, "spy_now": spy_now,
    }


# ---------------- email ----------------

def _money(x: float | None) -> str:
    return "—" if x is None else f"${x:,.2f}"


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x:+.2f}%"


def build_report(kind: str) -> tuple[str, str]:
    s = settings()
    last = db.kv_get("last_report_at")
    g = gather(since_iso=last) if last else gather(since_hours=24)
    a, p, cond = g["account"], g["pilot"], g["cond"]
    today = now_et().date()
    title = {"start": "Pilot start", "final": "Final pilot report", "daily": "Daily report"}[kind]
    subj = f"[Anchorline pilot] {title} — {today:%a %d %b %Y}"
    L: list[str] = []
    L.append(f"Anchorline news-driven pilot · {title} · prepared {fmt_both(now_utc())}")
    L.append("Paper account only (no real money). Not investment advice.")
    L.append("")
    if kind == "start":
        L += ["The pilot starts tonight at the US open (20:00 IST). The system runs on its own until Fri 18 Dec close.",
              "How it decides: it reads SEC 8-K filings and the Alpaca/Benzinga news feed, screens for specific,",
              "new, company-specific positive events, scores each one on a fixed 100-point rubric, and buys only",
              f"above {cond.min_score}/100. Code (not the AI) enforces every limit below and places every order.", ""]
    L.append("PORTFOLIO")
    L.append(f"  Value {_money(a['equity'])}  ({_pct(a['pilot_ret_pct'])} since start; S&P 500 (SPY) {_pct(p['spy_ret_pct'])}; "
             f"difference {_pct(p['excess_ret_pct'])})")
    L.append(f"  Last session {_money(a['day_pnl'])} · cash {a['cash_pct']:.1f}% · max drawdown {p['max_drawdown_pct']:.2f}% · "
             f"rule breaches {p['breaches']}")
    pace = f"{p['completed']}/{p['target']} completed trades"
    hit = "—" if p["hit_rate"] is None else "{:.0f}%".format(p["hit_rate"])
    L.append(f"  {pace}; {p['open']} open; hit rate (beat SPY) {hit}")
    L.append("")
    L.append("BOUGHT SINCE LAST REPORT")
    if g["opened_since"]:
        for t in g["opened_since"]:
            L.append(f"  • {t['ticker']} — {t['qty']} sh @ {_money(t['entry_fill_px'])} ({t['size_pct']:.1f}% of portfolio), "
                     f"{t['entry_at_txt']}; sell by {t['exit_deadline']} 15:30 ET")
            L.append(f"    Why: {t['reason_text']}")
            if t.get("archive_url"):
                L.append(f"    Permanent copy of the news: {t['archive_url']}")
    else:
        L.append("  Nothing bought.")
    L.append("")
    L.append("SOLD SINCE LAST REPORT (what happened to earlier trades)")
    if g["closed_since"]:
        for t in g["closed_since"]:
            L.append(f"  • {t['ticker']} — {t['exit_reason']}: {_money(t['entry_fill_px'])} → {_money(t['exit_fill_px'])} "
                     f"= {_money(t['pnl_usd'])} ({_pct(t['ret_pct'])}; vs SPY {_pct(t['abnormal_ret_pct'])})")
    else:
        L.append("  Nothing sold.")
    L.append("")
    L.append("STILL OPEN")
    if g["open"]:
        for t in g["open"]:
            L.append(f"  • {t['ticker']} {_pct(t.get('unrealized_pct'))} ({t.get('weight_pct', 0):.1f}% of portfolio); "
                     f"bought on {t['source_name']} news; sell by {t['exit_deadline']}")
    else:
        L.append("  No open positions.")
    if not g["opened_since"]:
        L.append("")
        L.append("WHY NO TRADE" if kind != "start" else "WATCHLIST")
        nc = g["news_counts"]
        L.append(f"  News screened: {sum(nc.values())} items; {nc.get('candidate', 0) + nc.get('analysed', 0)} passed "
                 f"the first screen; none met every rule and the {cond.min_score}/100 bar."
                 if kind != "start" else f"  {len(g['waiting'])} proposal(s) queued for the open.")
        for t in g["rejected"][:5]:
            L.append(f"  • {t['ticker']}: {t['reject_reason']}" + (f" (score {t['score_total']})" if t.get("score_total") else ""))
    L.append("")
    L.append(f"CONDITIONS IN FORCE (version {g['cond_version']})")
    L.append(f"  Max {cond.max_position_pct:g}% per stock (new positions ≤{cond.max_entry_pct:g}%), cash ≥{cond.min_cash_pct:g}%, "
             f"hold ≤{cond.max_hold_sessions} sessions, stop {cond.stop_loss_pct:g}% / target {cond.take_profit_pct:g}%, "
             f"min score {cond.min_score}, {'PAUSED' if cond.paused else 'active'}.")
    if cond.blocked_tickers or cond.blocked_sectors or cond.free_text_rules:
        L.append(f"  Blocked: {cond.blocked_tickers + cond.blocked_sectors}; extra rules: {cond.free_text_rules}")
    recent_emails = [e for e in g["emails"] if (e.get("received_at") or "") >= g["since"]]
    if recent_emails:
        L.append("")
        L.append("EMAILS RECEIVED")
        for e in recent_emails:
            act = e["action"]
            L.append(f"  • {e['from_addr']}: \"{e['subject']}\" → {e['intent']}"
                     + (f"; applied {act.get('applied')}" if act.get("applied") else "")
                     + (f"; declined {list(act.get('declined', {}))}" if act.get("declined") else "")
                     + ("; ignored (sender not verified)" if e["intent"] == "UNTRUSTED" else ""))
    ups = [u for u in g["trust_updates"] if (u.get("created_at") or "") >= g["since"]]
    if ups:
        L.append("")
        L.append("LEARNING (source trust after closed trades)")
        for u in ups:
            L.append(f"  • {u['source']}: {u['before']:.2f} → {u['after']:.2f} ({u['outcome']}, {u['trade_id']})")
    from . import weekly
    theme = weekly.current_theme()
    L.append("")
    L.append("THIS WEEK'S THEME AND WATCHLIST")
    if theme:
        L.append(f"  Theme: {theme['theme']}")
        L.append(f"  Why: {theme['rationale']}")
        L.append(f"  Watchlist (these need the normal score; others need 10 points more): {', '.join(theme['watchlist'])}")
        for t, why in (theme.get("why") or {}).items():
            if why:
                L.append(f"    - {t}: {why}")
    else:
        L.append("  No theme set yet, so no entries are allowed (fail closed).")
    if today.weekday() == 4 or kind == "final":
        L.append("")
        L.append("WEEKLY SOURCE SCORECARD (trust moves after each closed trade)")
        L += weekly.scorecard_lines()
    costs = g["cost_by_day"]
    yday = costs[-1] if costs else None
    total = sum(c["total_usd"] for c in costs)
    L.append(f"RUNNING COST  latest day {_money(yday['total_usd'] if yday else 0)} ({yday['calls'] if yday else 0} AI calls); "
             f"to date {_money(total)}")
    warn = [e for e in g["events"] if e["level"] in ("breach", "error")]
    if warn:
        L.append("")
        L.append("SYSTEM ALERTS")
        for e in warn[:8]:
            L.append(f"  • [{e['level']}] {e['message']}")
    if kind == "final":
        L += ["", "VERDICT INPUTS FOR THE COMMITTEE",
              f"  {p['completed']} completed trades, {p['breaches']} rule breaches, return {_pct(a['pilot_ret_pct'])} vs SPY "
              f"{_pct(p['spy_ret_pct'])}. Five days is a small sample: judge the process (reasons, rule-keeping,",
              "  response to changed conditions) at least as much as the profit."]
    if s.public_url:
        L += ["", f"Dashboard: {s.public_url}/karthik"]
    L += ["", "Reply to this email to change the pilot's conditions; the system confirms every change it applies."]
    return subj, "\n".join(L)


def send_report(kind: str) -> str:
    s = settings()
    subj, text = build_report(kind)
    _, cond = cmod.current()
    to = list(dict.fromkeys(s.report_to + cond.extra_report_recipients))
    html_body = ("<pre style=\"font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;white-space:pre-wrap\">"
                 + html.escape(text) + "</pre>")
    mailer.send(to, subj, text, html_body)
    db.kv_set("last_report_at", iso(now_utc()))
    db.log_event("info", "report_sent", f"{kind} report to {to}")
    return subj


def report_kind_for(d: date) -> str | None:
    s = settings()
    if d.weekday() >= 5 and d != s.pilot_end + timedelta(days=1):
        return None
    if d == s.pilot_start:
        return "start"
    if s.pilot_start < d <= s.pilot_end:
        return "daily"
    if d == s.pilot_end + timedelta(days=1):
        return "final"
    return None
