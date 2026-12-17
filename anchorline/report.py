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
from . import db, learning, mailer, risk
from .settings import settings
from .timeutil import ET, IST, fmt_both, fmt_et, iso, now_et, now_utc, parse_iso, weekday_sessions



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


def unit_costs(costs: list[dict], trades: list[dict]) -> dict:
    """What the system costs per result: per completed trade, per idea the AI analysed, AI cost of each trade."""
    total = round(sum(c["total_usd"] for c in costs), 4)
    closed = [t for t in trades if t.get("status") == "closed"]
    analysed = [t for t in trades if (t.get("llm_cost_usd") or 0) > 0]
    ai_closed = [float(t.get("llm_cost_usd") or 0) for t in closed]
    return {
        "total_usd": total, "completed": len(closed), "analysed": len(analysed),
        "per_completed_usd": round(total / len(closed), 4) if closed else None,
        "per_analysed_usd": round(total / len(analysed), 4) if analysed else None,
        "ai_per_trade_usd": round(sum(ai_closed) / len(ai_closed), 4) if ai_closed else None,
        "hosting_per_day_usd": settings().hosting_cost_per_day_usd,
    }


def _trade_view(t: dict) -> dict:
    v = dict(t)
    v["scores"] = json.loads(t["scores_json"]) if t.get("scores_json") else None
    v["entry_at_txt"] = fmt_et(parse_iso(t.get("entry_filled_at")))
    v["exit_at_txt"] = fmt_et(parse_iso(t.get("exit_filled_at")))
    v["published_txt"] = fmt_et(parse_iso(t.get("published_at")))
    v["higher_risk"] = (t.get("reason_text") or "").startswith(risk.HIGHER_RISK_TAG)
    return v


STAGE_WORDS = {
    "score": "scored below the quality bar",
    "advocate": "stopped by the second AI check, which argues against every trade",
    "verify": "failed verification (quote, ticker or link could not be confirmed)",
    "precheck": "failed market checks (already moved too much, too small, illiquid, blocked or a repeat story)",
    "risk": "blocked by the portfolio limits (cash floor, position cap, daily limits)",
    "broker": "refused by the broker",
}


def _plain_reason(t: dict) -> str:
    r = (t.get("reject_reason") or t.get("status") or "").strip()
    if t.get("stage") == "score" and t.get("score_total") is not None:
        return r.replace("score ", "scored ", 1).replace(" below the floor ", ", under the floor ", 1)
    if t.get("stage") == "advocate" and "Against:" in r:
        return "a second AI check argued against it: " + r.split("Against:", 1)[1].strip()
    return r


def _count_by_stage(rows: list[dict]) -> dict:
    out: dict = defaultdict(int)
    for t in rows:
        out[t.get("stage") or "other"] += 1
    return dict(out)


def pace_lines(p: dict, final: bool = False) -> list[str]:
    """The 20-trade target: where we are, what is needed, and, if short, why (quality, not neglect)."""
    done, target, open_n, left = p["completed"], p["target"], p["open"], p["sessions_left"]
    rej = p.get("rejected_by_stage") or {}
    total_rej = sum(rej.values())
    why = [f"    - {n} {STAGE_WORDS.get(k, k)}" for k, n in sorted(rej.items(), key=lambda kv: -kv[1])]
    L = []
    if done >= target:
        return [f"  Trade target met: {done}/{target} completed."]
    if final:
        L.append(f"  Trade target missed: {done}/{target} completed. The committee said a trade without a good reason "
                 "is worse than no trade, so the system did not lower its bar to reach the number.")
        if total_rej:
            L.append(f"  {total_rej} news events were looked at closely and not traded:")
            L += why
        return L
    still = max(0, target - done - open_n)
    per_day = -(-still // left) if left else still
    L.append(f"  Trade target: {done}/{target} completed, {open_n} open (will complete). "
             f"{left} session{'s' if left != 1 else ''} left including today.")
    if still == 0:
        L.append("  On pace: the open positions are enough to reach the target.")
    else:
        cap = p.get("max_per_day")
        if cap and per_day > cap:
            L.append(f"  Reaching {target} would need about {per_day} new trades a day, more than the {cap}-a-day "
                     "limit in force allows. The target can't be met unless that limit is raised by email; "
                     "the system will not break the limit to chase the number.")
        else:
            L.append(f"  Need about {per_day} new trade{'s' if per_day != 1 else ''} a day to reach {target}. "
                     "The quality bar stays where it is unless you change it by email.")
        if total_rej:
            L.append(f"  Why fewer trades so far ({total_rej} events passed on):")
            L += why[:4]
    return L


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
        "completed": len(closed_all), "target": cond.target_trades, "max_per_day": cond.max_new_trades_per_day, "open": len(open_), "pending": len(submitted),
        "hit_rate": (len(wins) / len(closed_all) * 100) if closed_all else None,
        "realized_pnl": sum(t.get("pnl_usd") or 0 for t in closed_all),
        "spy_ret_pct": spy_ret, "excess_ret_pct": (account["pilot_ret_pct"] - spy_ret) if spy_ret is not None else None,
        "max_drawdown_pct": mdd, "breaches": len(breaches),
        "sessions_left": len([d for d in weekday_sessions(now_et().date(), s.pilot_end)]),
        "rejected_by_stage": _count_by_stage([t for t in trades if t["status"] == "rejected"]),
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
        "cost_by_day": cost_by_day(), "unit_costs": unit_costs(cost_by_day(), trades), "curve": curve, "jobs": jobs, "news_counts": dict(news_counts),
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
        L += ["The pilot starts tonight at the US open (20:00 IST). The system runs on its own until the close on "
              f"{s.pilot_end:%a %d %b}.",
              "How it decides: it reads SEC 8-K filings and the Alpaca/Benzinga news feed, screens for specific,",
              "new, company-specific positive events, scores each one on a fixed 100-point rubric, and buys only",
              f"above {risk.risk_floor(cond)}/100 ({cond.min_score}+ at full size; between the floor and the bar, at "
              "half size and flagged higher risk). Code (not the AI) enforces every limit below and places every "
              "order.", ""]
    L.append("PORTFOLIO")
    L.append(f"  Value {_money(a['equity'])}  ({_pct(a['pilot_ret_pct'])} since start; S&P 500 (SPY) {_pct(p['spy_ret_pct'])}; "
             f"difference {_pct(p['excess_ret_pct'])})")
    L.append(f"  Last session {_money(a['day_pnl'])} · cash {a['cash_pct']:.1f}% · max drawdown {p['max_drawdown_pct']:.2f}% · "
             f"rule breaches {p['breaches']}")
    hit = "—" if p["hit_rate"] is None else "{:.0f}%".format(p["hit_rate"])
    L.append(f"  {p['completed']}/{p['target']} completed trades; {p['open']} open; hit rate (beat SPY) {hit}")
    risky = [t for t in g["closed_all"] + g["open"] if t.get("higher_risk")]
    if risky:
        L.append(f"  RISK FLAG: {len(risky)} trade(s) bought under the usual score bar, at half size "
                 f"({', '.join(t['ticker'] for t in risky)}). Judge them separately.")
    L += pace_lines(p, final=(kind == "final"))
    L.append("")
    L.append("BOUGHT SINCE LAST REPORT")
    if g["opened_since"]:
        for t in g["opened_since"]:
            L.append(f"  • {t['ticker']} — {t['qty']} sh @ {_money(t['entry_fill_px'])} ({t['size_pct']:.1f}% of portfolio), "
                     f"{t['entry_at_txt']}; sell by {t['exit_deadline']} 15:30 ET"
                     + (" [HIGHER RISK, half size]" if t.get("higher_risk") else ""))
            L.append(f"    Why: {t['reason_text']}")
            if t.get("archive_url"):
                L.append(f"    Permanent copy of the news: {t['archive_url']}")
    else:
        L.append("  Nothing bought.")
    for e in [e for e in g["events"] if e["kind"] == "partial_fill"]:
        L.append(f"  Note: {e['message']}")
    if g["submitted"]:
        L.append("  Orders placed but not filled yet: " + ", ".join(
            f"{t['ticker']} ({t['qty']} sh)" for t in g["submitted"]))
    L.append("")
    L.append("SOLD SINCE LAST REPORT (what happened to earlier trades)")
    if g["closed_since"]:
        for t in g["closed_since"]:
            L.append(f"  • {t['ticker']} — {t['exit_reason']}: {_money(t['entry_fill_px'])} → {_money(t['exit_fill_px'])} "
                     f"= {_money(t['pnl_usd'])} ({_pct(t['ret_pct'])}; vs SPY {_pct(t['abnormal_ret_pct'])})")
            if "stop" in (t.get("exit_reason") or "") and (t.get("ret_pct") or 0) < -(cond.stop_loss_pct + 1):
                L.append(f"    The price opened below the {cond.stop_loss_pct:g}% stop, so it sold at the first available "
                         "price and the loss was larger than the stop.")
    else:
        L.append("  Nothing sold.")
    L.append("")
    L.append("STILL OPEN")
    if g["open"]:
        for t in g["open"]:
            L.append(f"  • {t['ticker']} {_pct(t.get('unrealized_pct'))} ({t.get('weight_pct', 0):.1f}% of portfolio); "
                     f"bought on {t['source_name']} news; sell by {t['exit_deadline']}"
                     + (" [HIGHER RISK, half size]" if t.get("higher_risk") else ""))
            if t.get("exit_deadline") and t["exit_deadline"] < today.isoformat():
                L.append("    PAST ITS SELL-BY DATE: the sell order has not filled (trading in the stock may be halted). "
                         "The system keeps retrying every few minutes.")
    else:
        L.append("  No open positions." + (" The pilot ended fully in cash." if kind == "final" else ""))
    if not g["opened_since"]:
        L.append("")
        L.append("WHY NO TRADE" if kind != "start" else "WATCHLIST")
        nc = g["news_counts"]
        L.append(f"  News screened: {sum(nc.values())} items; {nc.get('candidate', 0) + nc.get('analysed', 0)} passed "
                 f"the first screen; none met every rule and the {risk.risk_floor(cond)}/100 floor."
                 if kind != "start" else f"  {len(g['waiting'])} proposal(s) queued for the open.")
    passed = [t for t in g["rejected"] if t["status"] == "rejected"]
    if passed:
        L.append("")
        L.append(f"NEWS LOOKED AT AND NOT TRADED SINCE LAST REPORT ({len(passed)})")
        for t in passed[:20]:
            head = (t.get("headline") or "").strip()
            L.append(f"  • {t['ticker']}" + (f" — \"{head[:90]}\"" if head else ""))
            L.append(f"    Why not: {_plain_reason(t)[:300]}")
            if t.get("source_url"):
                L.append(f"    News: {t['source_url']}")
        if len(passed) > 20:
            L.append(f"  …and {len(passed) - 20} more on the dashboard (Karthik view).")
    L.append("")
    L.append(f"CONDITIONS IN FORCE (version {g['cond_version']})")
    L.append(f"  Max {cond.max_position_pct:g}% per stock (new positions ≤{cond.max_entry_pct:g}%), cash ≥{cond.min_cash_pct:g}%, "
             f"hold ≤{cond.max_hold_sessions} sessions, stop {cond.stop_loss_pct:g}% / target {cond.take_profit_pct:g}%, "
             f"min score {cond.min_score} (higher-risk floor {risk.risk_floor(cond)}), {'PAUSED' if cond.paused else 'active'}.")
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
                     + (("; BLOCKED (sender not verified)" + ("; you were alerted at the time" if act.get("alert_sent")
                                                               else "")) if e["intent"] == "UNTRUSTED" else "")
                     + (f"; from {act.get('sender_role')}" if act.get("sender_role") not in (None, "karthik") else "")
                     + ("; HELD, waiting for your confirmation" if act.get("held") else ""))
    unread = [e for e in g["events"] if e["kind"] == "school_email_unread"]
    if unread:
        L.append("")
        L.append("EMAILS FROM A SCHOOL ADDRESS THAT WERE NOT READ")
        for e in unread:
            L.append(f"  • {e['message']}")
        L.append("  If one of these was meant for the pilot, please resend it from the authorised address.")
    asks = [e for e in g["events"] if e["kind"] == "for_karthik"]
    if asks:
        L.append("")
        L.append("REQUESTS FOR YOU (from others, or waiting for your confirmation)")
        for e in asks:
            L.append(f"  • {e['message']}")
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
        L.append(f"  Watchlist (these need the normal score; others need {weekly.OFF_LIST_EXTRA_SCORE} points more, or "
                 f"are bought at half size and flagged higher risk): {', '.join(theme['watchlist'])}")
        for t, why in (theme.get("why") or {}).items():
            if why:
                L.append(f"    - {t}: {why}")
    else:
        L.append("  No theme set yet, so every idea needs a score 10 points above the usual bar.")
    if today.weekday() == 4 or kind == "final":
        L.append("")
        L.append("WEEKLY SOURCE SCORECARD (trust moves after each closed trade)")
        L += weekly.scorecard_lines()
    costs = g["cost_by_day"]
    yday = costs[-1] if costs else None
    total = sum(c["total_usd"] for c in costs)
    L.append(f"RUNNING COST  latest day {_money(yday['total_usd'] if yday else 0)} ({yday['calls'] if yday else 0} AI calls); "
             f"to date {_money(total)}")
    u = g["unit_costs"]
    L.append("  Per completed trade " + ("—" if u["per_completed_usd"] is None else _money(u["per_completed_usd"]))
             + f" ({u['completed']} completed); per idea analysed by the AI "
             + ("—" if u["per_analysed_usd"] is None else _money(u["per_analysed_usd"])) + f" ({u['analysed']} analysed).")
    for e in [e for e in g["events"] if e["kind"] == "llm_budget"]:
        L.append(f"  AI budget reached at {fmt_et(parse_iso(e['at']))}: new analysis paused for the day; "
                 "sells and reports continued.")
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
