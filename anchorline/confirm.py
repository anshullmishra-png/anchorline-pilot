"""The reply Karthik gets after a rule-change email.

It says, in plain words: what changed (before -> after), what that means for the portfolio right now,
what was declined and why, and when it took effect. The portfolio effects are worked out by code from the
same rules the risk engine enforces, so the email never promises something the system will not do.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .conditions import Conditions
from .timeutil import ET, IST, nth_session, parse_iso, weekday_sessions

# key -> (plain label, value kind)
LABELS = {
    "max_position_pct": ("Most in any one stock", "pct"),
    "max_entry_pct": ("Most for a new purchase", "pct"),
    "min_cash_pct": ("Cash always kept aside", "pct"),
    "max_hold_sessions": ("Longest a stock is held", "days"),
    "max_open_positions": ("Most stocks held at once", "int"),
    "max_new_trades_per_day": ("Most new purchases a day", "int"),
    "min_score": ("Score needed to buy", "score"),
    "stop_loss_pct": ("Automatic sell on a fall of", "pct"),
    "take_profit_pct": ("Automatic sell on a gain of", "pct"),
    "min_price": ("Lowest share price bought", "money"),
    "min_avg_dollar_volume": ("Least daily trading volume", "volume"),
    "max_move_pct": ("Skip if already up more than", "pct"),
    "min_move_pct": ("Skip if down more than", "pct"),
    "blocked_tickers": ("Stocks never bought", "list"),
    "blocked_sectors": ("Sectors never bought", "list"),
    "allowed_event_types": ("Kinds of news traded", "list"),
    "entry_start_et": ("First purchase of the day", "time"),
    "entry_cutoff_et": ("Last purchase of the day", "time"),
    "last_day_entry_cutoff_et": ("Last purchase on the final day", "time"),
    "exit_sweep_et": ("Time positions are sold on their last day", "time"),
    "daily_loss_halt_pct": ("Daily loss that stops new purchases", "pct"),
    "total_loss_flatten_pct": ("Total loss that sells everything", "pct"),
    "size_multiplier": ("Purchase size", "mult"),
    "paused": ("New purchases", "paused"),
    "flatten_now": ("Sell everything now", "yesno"),
    "target_trades": ("Completed trades needed", "int"),
    "min_market_cap_usd": ("Minimum company size", "usd"),
    "allowed_sources": ("News sources followed", "list"),
    "report_time_et": ("Daily report time", "time"),
    "extra_report_recipients": ("Extra report recipients", "list"),
    "free_text_rules": ("Extra rules for the AI", "list"),
}


def label(key: str) -> str:
    return LABELS.get(key, (key.replace("_", " ").capitalize(), ""))[0]


def fmt(key: str, v) -> str:
    kind = LABELS.get(key, ("", ""))[1]
    if kind == "pct":
        return f"{float(v):g}%"
    if kind == "days":
        return f"{int(v)} trading day{'' if int(v) == 1 else 's'}"
    if kind == "score":
        return f"{int(v)} out of 100"
    if kind == "money":
        return f"${float(v):,.2f}"
    if kind == "volume":
        return f"${float(v) / 1e6:,.0f}M a day"
    if kind == "usd":
        f = float(v)
        return "no minimum" if f == 0 else (f"${f / 1e9:,.1f} billion" if f >= 1e9 else f"${f / 1e6:,.0f} million")
    if kind == "mult":
        return f"{float(v):g}x normal"
    if kind == "paused":
        return "paused" if v else "running"
    if kind == "yesno":
        return "yes" if v else "no"
    if kind == "time":
        try:
            t = datetime.strptime(str(v), "%H:%M").replace(year=2026, month=12, day=15, tzinfo=ET)
            return f"{t:%H:%M} ET ({t.astimezone(IST):%H:%M} IST)"
        except ValueError:
            return str(v)
    if kind == "list" or isinstance(v, list):
        return ", ".join(str(x) for x in v) if v else "none"
    return str(v)


def impact(old: Conditions, new: Conditions, applied: dict, book: dict, today: date,
           pilot_start: date, pilot_end: date) -> list[str]:
    """What the change means for the portfolio right now, as the risk engine will actually act on it.

    book: {"cash_pct": float, "positions": [{"ticker", "weight_pct", "entry_date": date, "sector"}],
           "waiting": [{"ticker", "score"}]}
    """
    out: list[str] = []
    pos = book.get("positions") or []
    waiting = book.get("waiting") or []
    cash = book.get("cash_pct")
    if "flatten_now" in applied and new.flatten_now:
        out.append(f"All {len(pos)} open position{'' if len(pos) == 1 else 's'} will be sold at the next check "
                   "(within about 2 minutes while the US market is open)." if pos else "Nothing is held, so there is nothing to sell.")
        out.append("New buying is paused until you email to resume (for example: \"You can start trading again\").")
    if "paused" in applied:
        out.append("No new purchases from now. Open positions keep their automatic sells and sell-by dates."
                   if new.paused else "New purchases can resume from the next qualifying news.")
    if "min_cash_pct" in applied and cash is not None:
        if cash >= new.min_cash_pct:
            out.append(f"Cash is {cash:.0f}% of the portfolio, already above the new {new.min_cash_pct:g}% floor. Nothing needs to be sold.")
        else:
            out.append(f"Cash is {cash:.0f}%, below the new {new.min_cash_pct:g}% floor. No new purchases until it is back above "
                       f"{new.min_cash_pct:g}%; nothing is sold early to get there.")
    if "max_position_pct" in applied:
        over = [p for p in pos if (p.get("weight_pct") or 0) > new.max_position_pct - 0.2]
        if over:
            out.append("Over the new cap, so sold at the next check: "
                       + ", ".join(f"{p['ticker']} ({p['weight_pct']:.1f}%)" for p in over) + ".")
        elif new.max_position_pct < old.max_position_pct and not pos:
            out.append("No positions are held, so nothing is over the new cap.")
        elif new.max_position_pct < old.max_position_pct:
            out.append(f"Every current position is already within the new {new.max_position_pct:g}% cap.")
    if "max_hold_sessions" in applied and pos:
        sessions = weekday_sessions(pilot_start - timedelta(days=10), pilot_end)
        due, today_list, later = [], [], []
        for p in pos:
            dl = min(nth_session(sessions, p["entry_date"], new.max_hold_sessions), pilot_end)
            (due if dl < today else today_list if dl == today else later).append((p["ticker"], dl))
        if due:
            out.append("Now past their sell-by date, so sold at the next check: " + ", ".join(t for t, _ in due) + ".")
        if today_list:
            out.append("Sold today at " + fmt("exit_sweep_et", new.exit_sweep_et) + ": "
                       + ", ".join(t for t, _ in today_list) + ".")
        if later:
            out.append("New sell-by dates: " + ", ".join(f"{t} by {d:%a %d %b}" for t, d in later) + ".")
    if "min_score" in applied and new.min_score > old.min_score:
        below = [w for w in waiting if (w.get("score") or 0) < new.min_score]
        if below:
            out.append("Waiting to be bought but now below the bar, so they will not be: "
                       + ", ".join(f"{w['ticker']} ({w['score']})" for w in below) + ".")
    for key, field in (("blocked_tickers", "ticker"), ("blocked_sectors", "sector")):
        if key in applied:
            blocked = {str(x).lower() for x in getattr(new, key)}
            held = sorted({p[field] for p in pos if str(p.get(field) or "").lower() in blocked})
            if held:
                out.append(f"Already held: {', '.join(held)}. Not sold early; it keeps its normal exit, and no more is bought.")
    if any(k in applied for k in ("stop_loss_pct", "take_profit_pct", "size_multiplier", "max_entry_pct")) and pos:
        out.append("Applies to new purchases. The automatic sells already placed for current positions stay as they are.")
    return out


def confirmation(*, received_at: str, effective_at: datetime | None, version: int, interpretation: str,
                 ambiguous: bool, old: Conditions, new: Conditions, applied: dict, declined: dict,
                 effects: list[str]) -> str:
    """Plain-text reply to a rule-change email."""
    L: list[str] = []
    if applied:
        L.append("Done. " + "; ".join(f"{label(k).lower()}: {fmt(k, getattr(old, k, None))} -> {fmt(k, v)}"
                                       if k != "free_text_rules" else "new rule added" for k, v in applied.items())
                 + f". In force now as rules version {version}.")
    else:
        L.append(f"Nothing was changed. Rules version {version} stays in force.")
    L += ["", "What I understood", f"  {interpretation}"]
    if ambiguous:
        L.append("  Your note could be read more than one way, so I applied the more cautious reading. "
                 "If you meant something else, reply in one line and I will change it.")
    if applied:
        L += ["", "What changed"]
        for k, v in applied.items():
            if k == "free_text_rules":
                added = [r for r in v if r not in old.free_text_rules]
                L += [f"  - New rule for the AI: \"{r}\" (applied by AI judgement, not a hard check in code)"
                      for r in added]
            else:
                L.append(f"  - {label(k)}: {fmt(k, getattr(old, k, None))} -> {fmt(k, v)}")
    if effects:
        L += ["", "What it means for the portfolio right now"] + [f"  - {e}" for e in effects]
    if declined:
        L += ["", "Not applied"] + [f"  - {label(k)}: {why}" for k, why in declined.items()]
    rec = parse_iso(received_at)
    L += ["", f"Received {rec.astimezone(IST):%a %d %b %H:%M} IST ({rec.astimezone(ET):%H:%M} ET)."
          + (f" In force from {effective_at.astimezone(IST):%H:%M} IST." if effective_at and applied else "")]
    L += ["If I have misread you, reply with the correction and I will apply it.",
          "", "Anchorline news-driven pilot (paper account, automated)"]
    return "\n".join(L)
