"""The risk engine: plain, deterministic code that owns every buy and sell decision.

The LLM proposes; this module disposes. Pure functions only (no I/O) so every rule is unit-tested.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime

from .conditions import FORBIDDEN_EVENT_TYPES, Conditions
from .timeutil import ET, at_et, hhmm, nth_session


@dataclass
class Book:
    equity: float
    cash: float
    positions: dict[str, float]            # symbol -> market value (USD)
    pending_buy_notional: float = 0.0      # open buy orders not yet filled
    pending_symbols: set[str] = field(default_factory=set)
    day_start_equity: float = 0.0
    pilot_start_equity: float = 100_000.0
    trades_today: int = 0


@dataclass
class Proposal:
    ticker: str
    score_total: int
    trust: float
    price: float                 # limit price to be used
    avg_dollar_volume: float
    move_pct: float
    event_type: str
    sector: str = ""
    higher_risk: bool = False     # scored under the usual bar: bought at half size, flagged everywhere


@dataclass
class EntryDecision:
    approved: bool
    size_pct: float = 0.0
    qty: int = 0
    reasons: list[str] = field(default_factory=list)


MIN_SHARE_OF_INTENDED_SIZE = 0.25  # a buy trimmed by the cash floor must keep a quarter of its intended size

# Higher-risk lane (ported from the source project's 16 Dec change): an idea that scores below the usual bar but at
# or above the floor is bought at half size and flagged, instead of being rejected, so the pilot keeps trading on
# thin news days. It still has to pass the devil's advocate and every risk limit. RISK_LANE_POINTS sets how far under
# the bar the lane reaches; RISK_FLOOR_MIN is the lowest score that can be bought at all, whatever the bar is set to.
RISK_LANE_POINTS = 15
RISK_FLOOR_MIN = 50
HIGHER_RISK_TAG = "HIGHER RISK:"   # every higher-risk trade's reason starts with this; code reads it back


def risk_floor(cond: Conditions) -> int:
    """The lowest score that can be bought at all: the usual bar less the lane, never below RISK_FLOOR_MIN."""
    return max(RISK_FLOOR_MIN, cond.min_score - RISK_LANE_POINTS)


def base_size_pct(score: int, cond: Conditions) -> float | None:
    if score < risk_floor(cond):
        return None
    if score < 75:
        return 4.0
    if score < 85:
        return 6.0
    return 8.0


def trust_multiplier(trust: float) -> float:
    return 0.6 + 0.7 * max(0.0, min(1.0, trust))


def daily_pnl_pct(book: Book) -> float:
    if book.day_start_equity <= 0:
        return 0.0
    return (book.equity / book.day_start_equity - 1) * 100


def total_pnl_pct(book: Book) -> float:
    if book.pilot_start_equity <= 0:
        return 0.0
    return (book.equity / book.pilot_start_equity - 1) * 100


def in_entry_window(now: datetime, cond: Conditions, is_last_day: bool) -> bool:
    t = now.astimezone(ET).time()
    cutoff = cond.last_day_entry_cutoff_et if is_last_day else cond.entry_cutoff_et
    return hhmm(cond.entry_start_et) <= t <= hhmm(cutoff)


def check_entry(p: Proposal, book: Book, cond: Conditions, now: datetime,
                is_last_day: bool = False, macro_day: bool = False) -> EntryDecision:
    reasons: list[str] = []
    if cond.paused:
        reasons.append("pilot paused by instruction")
    if cond.flatten_now:
        reasons.append("sell-everything instruction in progress")
    if not in_entry_window(now, cond, is_last_day):
        reasons.append("outside the entry window")
    if daily_pnl_pct(book) <= -cond.daily_loss_halt_pct:
        reasons.append(f"daily loss halt ({daily_pnl_pct(book):.2f}% today)")
    if total_pnl_pct(book) <= -cond.total_loss_flatten_pct:
        reasons.append(f"pilot loss kill switch ({total_pnl_pct(book):.2f}% since start)")
    if p.ticker.upper() in {t.upper() for t in cond.blocked_tickers}:
        reasons.append(f"{p.ticker} is blocked by instruction")
    if p.sector and p.sector.lower() in {s.lower() for s in cond.blocked_sectors}:
        reasons.append(f"sector {p.sector} is blocked by instruction")
    if p.event_type in FORBIDDEN_EVENT_TYPES or p.event_type not in cond.allowed_event_types:
        reasons.append(f"event type '{p.event_type}' is not allowed")
    base = base_size_pct(p.score_total, cond)
    if base is None:
        reasons.append(f"score {p.score_total} below the floor {risk_floor(cond)} (usual bar {cond.min_score})")
    if p.price < cond.min_price:
        reasons.append(f"price ${p.price:.2f} below ${cond.min_price:.2f}")
    if p.avg_dollar_volume < cond.min_avg_dollar_volume:
        reasons.append(f"avg dollar volume ${p.avg_dollar_volume/1e6:.1f}M below ${cond.min_avg_dollar_volume/1e6:.0f}M")
    if p.move_pct > cond.max_move_pct:
        reasons.append(f"already up {p.move_pct:.1f}% (priced in; max {cond.max_move_pct}%)")
    if p.move_pct < cond.min_move_pct:
        reasons.append(f"down {p.move_pct:.1f}% despite the news (market disagrees)")
    if p.ticker in book.positions or p.ticker in book.pending_symbols:
        reasons.append(f"already holding or buying {p.ticker}")
    if len(book.positions) + len(book.pending_symbols - set(book.positions)) >= cond.max_open_positions:
        reasons.append(f"max open positions ({cond.max_open_positions}) reached")
    if book.trades_today >= cond.max_new_trades_per_day:
        reasons.append(f"max new trades per day ({cond.max_new_trades_per_day}) reached")
    if book.equity <= 0 or p.price <= 0:
        reasons.append("invalid equity or price")
    if reasons:
        return EntryDecision(False, reasons=reasons)

    size = base * trust_multiplier(p.trust) * cond.size_multiplier * (0.5 if macro_day else 1.0)
    if p.higher_risk or p.score_total < cond.min_score:   # higher-risk lane: half the normal size
        size *= 0.5
    size = min(size, cond.max_entry_pct, cond.max_position_pct - 0.5)
    qty = math.floor(book.equity * size / 100 / p.price)

    cash_floor = book.equity * cond.min_cash_pct / 100
    available = book.cash - book.pending_buy_notional - cash_floor
    intended = qty
    if qty * p.price > available:
        qty = math.floor(max(available, 0) / p.price)
        # leftover cash must not turn a full-size idea into a token trade (a 6-share position would still count
        # as one of the committee's trades): below a quarter of the intended size, wait for cash instead
        if qty < intended * MIN_SHARE_OF_INTENDED_SIZE:
            return EntryDecision(False, reasons=[
                f"not enough cash above the cash floor (room for {qty} of {intended} shares; "
                f"under {MIN_SHARE_OF_INTENDED_SIZE:.0%} of the intended size)"])
    # absolute cap re-check (belt and braces)
    while qty > 0 and qty * p.price > book.equity * cond.max_position_pct / 100:
        qty -= 1
    if qty < 1:
        return EntryDecision(False, reasons=["not enough cash above the cash floor"])
    return EntryDecision(True, size_pct=round(qty * p.price / book.equity * 100, 2), qty=qty)


def bracket_prices(limit_px: float, cond: Conditions) -> tuple[float, float]:
    stop = round(limit_px * (1 - cond.stop_loss_pct / 100), 2)
    target = round(limit_px * (1 + cond.take_profit_pct / 100), 2)
    return stop, target


# ---------------- exits ----------------

@dataclass
class OpenTrade:
    trade_id: str
    symbol: str
    entry_date: date
    deadline: date
    market_value: float | None = None


def effective_deadline(t: OpenTrade, cond: Conditions, sessions: list[date], pilot_end: date) -> date:
    by_rule = nth_session(sessions, t.entry_date, cond.max_hold_sessions)
    return min(t.deadline, by_rule, pilot_end)


def exit_actions(open_trades: list[OpenTrade], book: Book, cond: Conditions, now: datetime,
                 sessions: list[date], pilot_end: date) -> list[tuple[str, str]]:
    """Which tracked positions must be sold now, and why."""
    now = now.astimezone(ET)
    out: list[tuple[str, str]] = []
    kill = total_pnl_pct(book) <= -cond.total_loss_flatten_pct
    for t in open_trades:
        dl = effective_deadline(t, cond, sessions, pilot_end)
        sweep_at = at_et(dl, cond.exit_sweep_et)
        if cond.flatten_now:
            out.append((t.trade_id, "flatten_instruction"))
        elif kill:
            out.append((t.trade_id, "kill_switch"))
        elif now >= sweep_at or now.date() > dl:
            # 'pilot_end' when the pilot's last day cut the hold short. The stored deadline is already clamped to
            # the pilot's end when the buy fills, so compare with the holding rule itself.
            by_rule = nth_session(sessions, t.entry_date, cond.max_hold_sessions)
            cut_short = dl == pilot_end and (by_rule > pilot_end or t.deadline > pilot_end)
            out.append((t.trade_id, "pilot_end" if cut_short else "time_limit"))
        elif t.market_value is not None and book.equity > 0 and \
                t.market_value > book.equity * (cond.max_position_pct - 0.2) / 100:
            out.append((t.trade_id, "cap_guard"))
    return out


def untracked_symbols(positions: dict[str, float], tracked: set[str]) -> list[str]:
    return sorted(s for s in positions if s not in tracked)


def breaches(book: Book, cond: Conditions) -> list[str]:
    """Hard-rule violations visible in the live book (should always be empty)."""
    out = []
    if book.cash < 0:
        out.append(f"cash is negative (${book.cash:,.2f})")
    for s, mv in book.positions.items():
        if mv < 0:
            out.append(f"short position in {s}")
        elif book.equity > 0 and mv > book.equity * cond.max_position_pct / 100:
            out.append(f"{s} is {mv / book.equity * 100:.2f}% of the portfolio (cap {cond.max_position_pct}%)")
    return out
