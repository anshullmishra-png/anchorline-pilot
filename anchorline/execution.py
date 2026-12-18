"""Execution: place approved entries, reconcile with the broker, enforce exits and guards.

Asymmetry rule: entries fail CLOSED (any doubt -> no trade); exits fail OPEN (keep trying to sell).
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta

from sqlalchemy import select

from . import conditions as cmod
from . import db, learning
from .alpaca import Alpaca, AlpacaError
from .risk import HIGHER_RISK_TAG, Book, OpenTrade, Proposal, bracket_prices, breaches, check_entry, exit_actions, untracked_symbols
from .settings import settings
from .timeutil import ET, at_et, et_day_start_utc_iso, iso, now_et, now_utc, nth_session, parse_iso, weekday_sessions

ENTRY_TTL_MIN = 20          # cancel an unfilled entry after this long (no chasing)
PROPOSAL_TTL_HOURS = 20     # a proposal not executed by then expires
MARKET_CLOSE_ET = "16:00"   # regular session close (ET): after it a proposal's first session is the next one
ACTIVE = ("submitting", "submitted", "open", "exiting")


def _hhmm_minus(hhmm: str, minutes: int) -> str:
    h, m = map(int, hhmm.split(":"))
    t = max(0, h * 60 + m - minutes)
    return f"{t // 60:02d}:{t % 60:02d}"


def for_todays_close(cond, close_hhmm: str | None):
    """On an early-close day (e.g. 13:00 ET on 24 Dec) pull the sell time and buy cut-offs forward so day-3 sells
    happen before the close: sell 30 min before it, stop buying 60 min before it. Normal days are unchanged."""
    if not close_hhmm or close_hhmm >= "16:00":
        return cond
    sweep = min(cond.exit_sweep_et, _hhmm_minus(close_hhmm, 30))
    cutoff = _hhmm_minus(close_hhmm, 60)
    return cond.model_copy(update={"exit_sweep_et": sweep,
                                   "entry_cutoff_et": min(cond.entry_cutoff_et, cutoff),
                                   "last_day_entry_cutoff_et": min(cond.last_day_entry_cutoff_et, cutoff)})


def todays_close(alp: Alpaca, d: date) -> str | None:
    key = f"close:{d.isoformat()}"
    cached = db.kv_get(key)
    if cached:
        return cached
    try:
        c = alp.close_time(d)
    except Exception:
        return None  # calendar unavailable: keep the normal times
    if c:
        db.kv_set(key, c)
    return c


def sessions_around(alp: Alpaca, d: date) -> list[date]:
    cached = db.kv_get(f"sessions:{d.isoformat()}")
    if cached:
        return [date.fromisoformat(x) for x in cached]
    try:
        s = alp.calendar(d - timedelta(days=10), d + timedelta(days=20))
    except Exception:
        s = weekday_sessions(d - timedelta(days=10), d + timedelta(days=20))
    db.kv_set(f"sessions:{d.isoformat()}", [x.isoformat() for x in s])
    return s


def build_book(alp: Alpaca) -> Book:
    acct = alp.account()
    positions = {p["symbol"]: float(p["market_value"]) for p in alp.positions()}
    pending, pend_syms = 0.0, set()
    for o in alp.orders(status="open"):
        if o.get("side") == "buy" and o.get("limit_price"):
            remaining = float(o["qty"] or 0) - float(o.get("filled_qty") or 0)
            pending += remaining * float(o["limit_price"])
            pend_syms.add(o["symbol"])
    today_start = et_day_start_utc_iso(now_et().date())
    trades_today = len(db.rows(select(db.trades.c.id).where(db.trades.c.submitted_at >= today_start)
                               .where(db.trades.c.status.in_(ACTIVE + ("closed",)))))
    return Book(equity=float(acct["equity"]), cash=float(acct["cash"]), positions=positions,
                pending_buy_notional=pending, pending_symbols=pend_syms,
                day_start_equity=float(acct.get("last_equity") or acct["equity"]),
                pilot_start_equity=settings().pilot_start_equity, trades_today=trades_today)


def pilot_active(d: date) -> bool:
    s = settings()
    return s.pilot_start <= d <= s.pilot_end


def _first_session_since(alp: Alpaca, born: datetime) -> date | None:
    """The first trading session the market had, or still has, after a proposal was born.

    A proposal born while the market is open has that session to be looked at; one born after the close, or
    over a weekend, has the next one. The 20h TTL runs on wall time but is only swept at the open, so without
    this a Friday-evening proposal is 65 hours old by Monday's open and used to be expired there, before the
    entry loop ever looked at it. The TTL itself is unchanged: from the session after its first, it applies.
    """
    for d in sorted(sessions_around(alp, born.date())):
        if born < at_et(d, MARKET_CLOSE_ET):
            return d
    return None


# ---------------- entries ----------------

def prior_close(alp: Alpaca, ticker: str, today: date, fallback: float) -> float:
    """The last completed session's close before today: the base the "already up / down" check measures from.

    The move rule means "since the prior close", which is how the analysis measured it. A proposal written after
    Thursday's close stores Thursday's move against Wednesday's close; deriving the base from those at Friday's open
    measured two sessions of movement against a one-session limit, and a rejection there is final. Same daily-bar
    source as the analysis; the stored base is used only if the bars cannot be read.
    """
    try:
        hist = [b for b in (alp.daily_bars(ticker) or []) if str(b["t"])[:10] < today.isoformat()]
        if hist and float(hist[-1]["c"]) > 0:
            return float(hist[-1]["c"])
    except Exception:
        pass
    return fallback


def enter_pending(alp: Alpaca) -> dict:
    stats = {"submitted": 0, "rejected": 0, "expired": 0}
    s = settings()
    now = now_et()
    if not s.trading_enabled or not pilot_active(now.date()):
        return stats
    cutoff = iso(now_utc() - timedelta(hours=PROPOSAL_TTL_HOURS))
    for p in db.rows(select(db.trades).where(db.trades.c.status == "proposed").where(db.trades.c.created_at < cutoff)):
        born = parse_iso(p["created_at"])
        first = _first_session_since(alp, born) if born is not None else None
        if first is not None and now.date() <= first:
            continue  # over the wall-clock TTL, but it has had no session to be looked at yet: give it that one
        db.update_trade(p["id"], status="expired", reject_reason="proposal not executed within 20h")
        stats["expired"] += 1
    proposals = db.rows(select(db.trades).where(db.trades.c.status == "proposed")
                        .order_by(db.trades.c.score_total.desc()))
    if not proposals:
        return stats
    version, stored = cmod.current()
    cond = for_todays_close(stored, todays_close(alp, now_et().date()))
    for p in proposals:
        # atomic claim
        if db.run(db.trades.update().where(db.trades.c.id == p["id"]).where(db.trades.c.status == "proposed")
                  .values(status="submitting", updated_at=iso(now_utc()))) != 1:
            continue
        try:
            book = build_book(alp)
            snap = alp.snapshots([p["ticker"]]).get(p["ticker"]) or {}
            last = (snap.get("latestTrade") or {}).get("p") or p["ref_price"]
            ask = (snap.get("latestQuote") or {}).get("ap") or 0
            ref = max(float(last), float(ask or 0)) if ask and float(ask) < float(last) * 1.02 else float(last)
            limit_px = round(ref * 1.003, 2)
            # the close the idea was measured from, derived back from its stored price and move: only a fallback,
            # because for an idea written after the close it is the session BEFORE yesterday's
            stored_base = p["ref_price"] / (1 + (p["move_pct"] or 0) / 100) if p["ref_price"] else limit_px
            prev_close = prior_close(alp, p["ticker"], now.date(), stored_base)
            move_now = (float(last) / prev_close - 1) * 100 if prev_close else 0.0
            prop = Proposal(ticker=p["ticker"], score_total=p["score_total"] or 0, trust=p["trust_at_entry"] or 0.5,
                            price=limit_px, avg_dollar_volume=p["avg_dollar_volume"] or 0, move_pct=move_now,
                            event_type=p["event_type"] or "", sector=p["sector"] or "",
                            higher_risk=(p["reason_text"] or "").startswith(HIGHER_RISK_TAG))
            dec = check_entry(prop, book, cond, now, is_last_day=(now.date() == s.pilot_end))
            if not dec.approved:
                waitable = ("outside the entry window", "max open positions", "cash floor", "daily loss halt",
                            "paused", "already holding or buying")
                if all(any(w in r for w in waitable) for r in dec.reasons):
                    # temporary condition: keep the proposal alive (it expires after 20h)
                    db.update_trade(p["id"], status="proposed", reject_reason="waiting: " + "; ".join(dec.reasons))
                    continue
                db.update_trade(p["id"], status="rejected", stage="risk", reject_reason="; ".join(dec.reasons),
                                conditions_version=version)
                stats["rejected"] += 1
                continue
            stop_px, target_px = bracket_prices(limit_px, cond)
            order_fields = dict(qty=dec.qty, size_pct=dec.size_pct, limit_px=limit_px, stop_px=stop_px,
                                target_px=target_px, submitted_at=iso(now_utc()), conditions_version=version)
            order = alp.order_by_client_id(p["id"])  # idempotency: never double-submit
            if order is None:
                # Write down what is being sent BEFORE sending it. If the broker's reply is lost, the order may
                # still exist (and fill): the trade stays 'submitting', so it is tracked (never swept as an
                # unknown position) and reconcile adopts the order by its id, or retries after 3 minutes.
                db.update_trade(p["id"], **order_fields)
                try:
                    order = alp.submit_bracket_buy(p["ticker"], dec.qty, limit_px, stop_px, target_px, p["id"])
                except AlpacaError as e:
                    if 400 <= e.status < 500:
                        raise  # a refusal: the order was not placed
                    db.log_event("warn", "entry_retry", f"{p['id']}: no reply from the broker ({e}); the order may "
                                 "exist. Kept as submitting: adopted if it exists, otherwise retried in 3 minutes")
                    continue
                except Exception as e:
                    db.log_event("warn", "entry_retry", f"{p['id']}: no reply from the broker ({e}); the order may "
                                 "exist. Kept as submitting: adopted if it exists, otherwise retried in 3 minutes")
                    continue
            db.update_trade(p["id"], status="submitted", entry_order_id=order["id"], **order_fields)
            stats["submitted"] += 1
        except AlpacaError as e:
            if 400 <= e.status < 500:
                db.update_trade(p["id"], status="rejected", stage="broker", reject_reason=f"broker refused: {e.body[:200]}")
                stats["rejected"] += 1
            else:
                db.update_trade(p["id"], status="proposed")  # transient: try again next tick
                db.log_event("warn", "entry_retry", f"{p['id']}: {e}")
        except Exception as e:
            db.update_trade(p["id"], status="proposed")
            db.log_event("warn", "entry_retry", f"{p['id']}: {e}")
    return stats


# ---------------- reconciliation ----------------

def _spy_return(alp: Alpaca, start_iso: str, end_iso: str) -> float | None:
    try:
        start, end = parse_iso(start_iso), parse_iso(end_iso)
        bars = alp.intraday_bars("SPY", start - timedelta(minutes=10), end + timedelta(minutes=1))
        if not bars:
            return None
        before = [b for b in bars if parse_iso(b["t"]) <= start] or bars[:1]
        after = [b for b in bars if parse_iso(b["t"]) <= end] or bars[-1:]
        return (after[-1]["c"] / before[-1]["c"] - 1) * 100
    except Exception:
        return None


def _exit_fill(alp: Alpaca, t: dict) -> tuple[float, str, str] | None:
    """(price, filled_at, reason) for the sell that closed this trade."""
    try:
        parent = alp.order(t["entry_order_id"], nested=True)
        for leg in parent.get("legs") or []:
            if leg.get("status") == "filled" and leg.get("side") == "sell":
                reason = "take_profit" if leg.get("type") == "limit" else "stop_loss"
                return float(leg["filled_avg_price"]), leg["filled_at"], reason
    except AlpacaError:
        pass
    sells = [o for o in alp.orders(status="closed", symbols=[t["ticker"]], after=t["entry_filled_at"])
             if o.get("side") == "sell" and o.get("status") == "filled"]
    if sells:
        o = max(sells, key=lambda x: x.get("filled_at") or "")
        return float(o["filled_avg_price"]), o["filled_at"], t.get("exit_reason") or "closed"
    return None


def reconcile(alp: Alpaca) -> dict:
    stats = {"filled": 0, "unfilled": 0, "closed": 0}
    s = settings()
    _, cond = cmod.current()
    positions = {p["symbol"]: p for p in alp.positions()}
    for t in db.rows(select(db.trades).where(db.trades.c.status.in_(("submitting", "submitted")))):
        o = alp.order_by_client_id(t["id"])
        if o is None:
            age = (now_utc() - (parse_iso(t["updated_at"]) or now_utc())).total_seconds()
            if t["status"] == "submitting" and age > 180:
                db.update_trade(t["id"], status="proposed")  # submission never reached the broker
            continue
        if t["status"] == "submitting":  # the broker's reply was lost but the order exists: adopt it
            db.update_trade(t["id"], status="submitted", entry_order_id=o["id"])
            db.log_event("info", "entry_adopted", f"{t['ticker']}: order {o['id']} found at the broker after a lost "
                         "reply; tracking it as this trade's entry")
        filled = float(o.get("filled_qty") or 0)
        if o["status"] == "filled" or (filled > 0 and o["status"] in ("canceled", "expired")):
            entry_at = parse_iso(o["filled_at"]) or now_utc()
            entry_day = entry_at.astimezone(ET).date()
            sess = sessions_around(alp, entry_day)
            deadline = min(nth_session(sess, entry_day, cond.max_hold_sessions), s.pilot_end)
            if t.get("qty") and int(filled) < int(t["qty"]):
                db.log_event("info", "partial_fill", f"{t['ticker']}: bought {int(filled)} of {int(t['qty'])} shares; "
                             "the rest was cancelled rather than paying a higher price")
            db.update_trade(t["id"], status="open", entry_order_id=o["id"], qty=int(filled),
                            entry_fill_px=float(o["filled_avg_price"]), entry_filled_at=iso(entry_at),
                            exit_deadline=deadline.isoformat())
            stats["filled"] += 1
        elif o["status"] in ("canceled", "expired", "rejected"):
            db.update_trade(t["id"], status="unfilled", reject_reason=f"entry order {o['status']} without a fill")
            stats["unfilled"] += 1
        elif t["submitted_at"] and (now_utc() - parse_iso(t["submitted_at"])).total_seconds() > ENTRY_TTL_MIN * 60:
            alp.cancel_order(o["id"])  # don't chase; next reconcile marks it unfilled or open (partial)
    for t in db.rows(select(db.trades).where(db.trades.c.status.in_(("open", "exiting")))):
        if t["ticker"] in positions:
            continue
        ex = _exit_fill(alp, t)
        if ex is None:
            continue
        px, at, reason = ex
        entry = float(t["entry_fill_px"])
        qty = int(t["qty"] or 0)
        ret = (px / entry - 1) * 100
        spy = _spy_return(alp, t["entry_filled_at"], iso(parse_iso(at)))
        abnormal = ret - (spy or 0.0)
        db.update_trade(t["id"], status="closed", exit_fill_px=px, exit_filled_at=iso(parse_iso(at)),
                        exit_reason=t["exit_reason"] or reason, pnl_usd=round((px - entry) * qty, 2),
                        ret_pct=round(ret, 3), spy_ret_pct=None if spy is None else round(spy, 3),
                        abnormal_ret_pct=round(abnormal, 3))
        if not t["trust_updated"]:
            key = learning.trust_key(t["source_name"], t["event_type"] or "")
            res, before, after = learning.record_outcome(key, t["id"], abnormal)
            db.update_trade(t["id"], trust_updated=True)
            db.log_event("info", "trust_update", f"{key}: {before:.2f} -> {after:.2f} after {t['ticker']} ({res}, "
                         f"abnormal {abnormal:+.2f}%)")
        stats["closed"] += 1
    return stats


# ---------------- exits & guards ----------------

def _cancel_symbol_orders(alp: Alpaca, symbol: str) -> None:
    for o in alp.orders(status="open", symbols=[symbol]):
        alp.cancel_order(o["id"])


def _sell(alp: Alpaca, symbol: str) -> bool:
    _cancel_symbol_orders(alp, symbol)
    for i in range(3):
        try:
            alp.close_position(symbol)
            return True
        except AlpacaError as e:
            if e.status == 404:
                return True  # already flat
            time.sleep(1 + i)  # legs may still be cancelling
    return False


def exits_and_guards(alp: Alpaca) -> dict:
    stats = {"exits": 0, "failed": 0, "breaches": 0}
    s = settings()
    now = now_et()
    version, stored = cmod.current()
    cond = for_todays_close(stored, todays_close(alp, now_et().date()))
    book = build_book(alp)
    # 1. breaches (should never happen): record loudly, halt entries
    for b in breaches(book, cond):
        stats["breaches"] += 1
        if db.claim(f"breach:{now.date()}:{b[:80]}"):
            db.log_event("breach", "rule_breach", b)
    if book.cash < 0 and not cond.paused:
        new, _, _ = cmod.apply_diff(stored, {"paused": True}, s.authorized_domain)
        cmod.save(new, None, "Automatic halt: cash went negative", {})
    # 2. exits
    open_trades = db.rows(select(db.trades).where(db.trades.c.status.in_(("open", "exiting"))))
    sess = sessions_around(alp, now.date())
    ots = [OpenTrade(t["id"], t["ticker"], parse_iso(t["entry_filled_at"]).astimezone(ET).date(),
                     date.fromisoformat(t["exit_deadline"]), book.positions.get(t["ticker"]))
           for t in open_trades if t["ticker"] in book.positions]
    actions = dict(exit_actions(ots, book, cond, now, sess, s.pilot_end))
    for t in open_trades:
        if t["ticker"] not in book.positions:
            continue
        reason = actions.get(t["id"]) or (t["exit_reason"] if t["status"] == "exiting" else None)
        if not reason:
            continue
        if t["status"] != "exiting":
            db.update_trade(t["id"], status="exiting", exit_reason=reason)
        if _sell(alp, t["ticker"]):
            stats["exits"] += 1
        else:
            stats["failed"] += 1
            db.log_event("error", "exit_failed", f"could not close {t['ticker']} ({reason}); will retry")
    # 3. positions the system does not recognise are closed (safety)
    tracked = {t["ticker"] for t in db.rows(select(db.trades.c.ticker).where(db.trades.c.status.in_(ACTIVE)))}
    for sym in untracked_symbols(book.positions, tracked):
        if db.claim(f"untracked:{now.date()}:{sym}"):
            db.log_event("warn", "untracked_position", f"closing {sym}: no trade record behind it")
        _sell(alp, sym)
    # 4. one-shot flatten instruction is consumed once everything is flat
    if cond.flatten_now and not book.positions:
        new, _, _ = cmod.apply_diff(stored, {"flatten_now": False}, s.authorized_domain)
        cmod.save(new, None, "Flatten instruction completed: all positions sold", {})
    return stats


def snapshot_eod(alp: Alpaca) -> None:
    d = now_et().date()
    acct = alp.account()
    spy = None
    try:
        snap = alp.snapshots(["SPY"]).get("SPY") or {}
        spy = (snap.get("dailyBar") or {}).get("c") or (snap.get("latestTrade") or {}).get("p")
    except Exception:
        pass
    db.try_insert(db.snapshots, {"day": d.isoformat(), "equity": float(acct["equity"]), "cash": float(acct["cash"]),
                                 "spy_close": spy, "created_at": iso(now_utc())})


def spy_baseline(alp: Alpaca) -> float | None:
    """SPY close on the session before the pilot starts (benchmark reference)."""
    cached = db.kv_get("spy_baseline")
    if cached:
        return float(cached)
    try:
        bars = alp.daily_bars("SPY", days=15)
        start = settings().pilot_start.isoformat()
        before = [b for b in bars if b["t"][:10] < start]
        if before and now_et().date() >= settings().pilot_start:
            db.kv_set("spy_baseline", before[-1]["c"])
            return float(before[-1]["c"])
    except Exception:
        return None
    return None
