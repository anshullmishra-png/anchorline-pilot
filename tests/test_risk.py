"""Risk engine: every committee rule is a Critical test."""
from datetime import date, datetime

import pytest

from anchorline.conditions import Conditions
from anchorline.risk import (
    RISK_FLOOR_MIN, RISK_LANE_POINTS, Book, OpenTrade, Proposal, base_size_pct, bracket_prices, breaches, check_entry,
    effective_deadline, exit_actions, risk_floor, trust_multiplier, untracked_symbols,
)
from anchorline.timeutil import ET, weekday_sessions

MON = date(2026, 12, 14)
FRI = date(2026, 12, 18)
SESSIONS = weekday_sessions(date(2026, 12, 10), date(2026, 12, 31))


def t(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def book(**kw):
    base = dict(equity=100_000, cash=100_000, positions={}, day_start_equity=100_000, pilot_start_equity=100_000)
    base.update(kw)
    return Book(**base)


def prop(**kw):
    base = dict(ticker="ABC", score_total=80, trust=0.6, price=50.0, avg_dollar_volume=100e6,
                move_pct=3.0, event_type="guidance_raise", sector="Industrials")
    base.update(kw)
    return Proposal(**base)


C = Conditions()


def test_approves_good_trade_and_respects_entry_cap():
    d = check_entry(prop(score_total=95, trust=0.9), book(), C, t(MON, 10, 0))
    assert d.approved
    assert d.size_pct <= C.max_entry_pct
    assert d.qty * 50 <= 100_000 * C.max_position_pct / 100


@pytest.mark.parametrize("price", [7.13, 50.0, 333.33, 1999.0])
def test_never_exceeds_ten_percent(price):
    d = check_entry(prop(price=price, score_total=99, trust=0.9), book(), C.model_copy(update={"size_multiplier": 1.5}), t(MON, 10, 0))
    if d.approved:
        assert d.qty * price <= 100_000 * 0.10


def test_cash_floor_respected():
    b = book(cash=12_000)  # floor is 10,000 -> only 2,000 usable
    d = check_entry(prop(price=50), b, C, t(MON, 10, 0))
    assert d.approved and d.qty * 50 <= 2_000


def test_pending_orders_reduce_available_cash():
    b = book(cash=20_000, pending_buy_notional=10_000)
    d = check_entry(prop(price=50), b, C, t(MON, 10, 0))
    assert not d.approved


def test_rejects_when_no_cash_above_floor():
    d = check_entry(prop(), book(cash=9_000), C, t(MON, 10, 0))
    assert not d.approved and "cash" in d.reasons[0]


def test_rejects_low_score():
    d = check_entry(prop(score_total=45), book(), C, t(MON, 10, 0))
    assert not d.approved and any("score" in r for r in d.reasons)


def test_higher_risk_lane_buys_at_half_size():
    normal = check_entry(prop(score_total=65), book(), C, t(MON, 10, 0))
    under_bar = check_entry(prop(score_total=55), book(), C, t(MON, 10, 0))
    flagged = check_entry(prop(score_total=70, higher_risk=True), book(), C, t(MON, 10, 0))
    assert normal.approved and under_bar.approved and flagged.approved
    assert under_bar.qty == pytest.approx(normal.qty / 2, abs=1)
    assert flagged.qty == pytest.approx(normal.qty / 2, abs=1)


def test_risk_floor_is_the_bar_less_the_lane_and_never_below_fifty():
    assert risk_floor(C) == C.min_score - RISK_LANE_POINTS
    assert risk_floor(C.model_copy(update={"min_score": 50})) == RISK_FLOOR_MIN
    assert risk_floor(C.model_copy(update={"min_score": 100})) == 85


def test_size_tiers():
    assert base_size_pct(49, C) is None      # under the floor of 50
    assert base_size_pct(50, C) == 4.0       # the higher-risk lane; check_entry halves it
    assert base_size_pct(65, C) == 4.0
    assert base_size_pct(75, C) == 6.0
    assert base_size_pct(85, C) == 8.0


def test_trust_multiplier_bounds():
    assert trust_multiplier(0.3) == pytest.approx(0.81)
    assert trust_multiplier(0.9) == pytest.approx(1.23)


@pytest.mark.parametrize("hh,mm,ok", [(9, 31, False), (9, 45, True), (14, 59, True), (15, 1, False)])
def test_entry_window(hh, mm, ok):
    assert check_entry(prop(), book(), C, t(MON, hh, mm)).approved is ok


def test_last_day_cutoff():
    assert not check_entry(prop(), book(), C, t(FRI, 13, 30), is_last_day=True).approved
    assert check_entry(prop(), book(), C, t(FRI, 12, 30), is_last_day=True).approved


def test_paused_blocks_entries():
    assert not check_entry(prop(), book(), C.model_copy(update={"paused": True}), t(MON, 10, 0)).approved


def test_blocked_ticker_and_sector():
    c = C.model_copy(update={"blocked_tickers": ["ABC"]})
    assert not check_entry(prop(), book(), c, t(MON, 10, 0)).approved
    c = C.model_copy(update={"blocked_sectors": ["industrials"]})
    assert not check_entry(prop(), book(), c, t(MON, 10, 0)).approved


@pytest.mark.parametrize("etype", ["ma_target", "offering_dilution", "rumor", "negative", "other"])
def test_forbidden_event_types(etype):
    assert not check_entry(prop(event_type=etype), book(), C, t(MON, 10, 0)).approved


def test_priced_in_and_falling_rejected():
    assert not check_entry(prop(move_pct=15), book(), C, t(MON, 10, 0)).approved
    assert not check_entry(prop(move_pct=-4), book(), C, t(MON, 10, 0)).approved


def test_liquidity_and_price_floor():
    assert not check_entry(prop(avg_dollar_volume=5e6), book(), C, t(MON, 10, 0)).approved
    assert not check_entry(prop(price=3.0), book(), C, t(MON, 10, 0)).approved


def test_no_double_position():
    b = book(positions={"ABC": 5_000})
    assert not check_entry(prop(), b, C, t(MON, 10, 0)).approved
    b = book(pending_symbols={"ABC"})
    assert not check_entry(prop(), b, C, t(MON, 10, 0)).approved


def test_max_open_and_daily_limits():
    b = book(positions={f"S{i}": 1000 for i in range(14)})
    assert not check_entry(prop(), b, C, t(MON, 10, 0)).approved
    assert not check_entry(prop(), book(trades_today=8), C, t(MON, 10, 0)).approved


def test_daily_loss_halt_and_kill_switch():
    assert not check_entry(prop(), book(equity=96_900, day_start_equity=100_000), C, t(MON, 10, 0)).approved
    assert not check_entry(prop(), book(equity=93_900, day_start_equity=93_900), C, t(MON, 10, 0)).approved


def test_bracket_prices():
    stop, target = bracket_prices(100.0, C)
    assert stop == 95.0 and target == 108.0


# ---------- exits ----------

def ot(entry=MON, deadline=None, mv=5_000):
    return OpenTrade("T1", "ABC", entry, deadline or date(2026, 12, 16), mv)


def test_three_session_deadline_counts_entry_day():
    assert effective_deadline(ot(), C, SESSIONS, FRI) == date(2026, 12, 16)


def test_time_exit_on_deadline_after_sweep_time():
    assert exit_actions([ot()], book(), C, t(date(2026, 12, 16), 15, 29), SESSIONS, FRI) == []
    assert exit_actions([ot()], book(), C, t(date(2026, 12, 16), 15, 30), SESSIONS, FRI) == [("T1", "time_limit")]


def test_overdue_position_exits_next_morning():
    assert exit_actions([ot()], book(), C, t(date(2026, 12, 17), 9, 35), SESSIONS, FRI) == [("T1", "time_limit")]


def test_pilot_end_flatten():
    trade = OpenTrade("T2", "XYZ", date(2026, 12, 17), date(2026, 12, 21), 5_000)
    assert exit_actions([trade], book(), C, t(FRI, 15, 30), SESSIONS, FRI) == [("T2", "pilot_end")]


def test_tightened_hold_applies_to_existing_positions():
    c = C.model_copy(update={"max_hold_sessions": 1})
    assert exit_actions([ot()], book(), c, t(MON, 15, 31), SESSIONS, FRI) == [("T1", "time_limit")]


def test_flatten_instruction_and_kill_switch():
    assert exit_actions([ot()], book(), C.model_copy(update={"flatten_now": True}), t(MON, 11, 0), SESSIONS, FRI)[0][1] == "flatten_instruction"
    assert exit_actions([ot()], book(equity=93_000), C, t(MON, 11, 0), SESSIONS, FRI)[0][1] == "kill_switch"


def test_cap_guard_sells_before_breach():
    assert exit_actions([ot(mv=9_850)], book(), C, t(MON, 11, 0), SESSIONS, FRI) == [("T1", "cap_guard")]
    assert exit_actions([ot(mv=9_700)], book(), C, t(MON, 11, 0), SESSIONS, FRI) == []


def test_untracked_and_breaches():
    assert untracked_symbols({"A": 1, "B": 2}, {"A"}) == ["B"]
    assert breaches(book(cash=-1), C)
    assert breaches(book(positions={"A": 10_500}), C)
    assert breaches(book(positions={"A": -100}), C)
    assert not breaches(book(positions={"A": 9_000}), C)



def test_flatten_blocks_new_entries():
    d = check_entry(prop(score_total=95, trust=0.9), book(), C.model_copy(update={"flatten_now": True}), t(MON, 10, 0))
    assert not d.approved


def test_early_close_moves_sell_and_buy_times_forward():
    from anchorline.execution import for_todays_close
    early = for_todays_close(C, "13:00")                       # e.g. 24 Dec
    assert early.exit_sweep_et == "12:30" and early.entry_cutoff_et == "12:00"
    assert early.last_day_entry_cutoff_et == "12:00"
    assert for_todays_close(C, "16:00") is C and for_todays_close(C, None) is C   # normal day / unknown
    assert C.exit_sweep_et == "15:30"                           # stored rules are never changed


def test_time_exit_happens_before_an_early_close():
    from anchorline.execution import for_todays_close
    day3 = date(2026, 12, 24)
    ot = OpenTrade("T1", "ABC", date(2026, 12, 22), day3, 500.0)
    acts = dict(exit_actions([ot], book(), for_todays_close(C, "13:00"), t(day3, 12, 35), SESSIONS, date(2026, 12, 31)))
    assert "T1" in acts
    assert not dict(exit_actions([ot], book(), C, t(day3, 12, 35), SESSIONS, date(2026, 12, 31)))  # old behaviour: too late


def test_pilot_end_label_when_the_stored_deadline_is_already_clamped():
    # reconcile stores min(3rd session, pilot end): bought Thu 17 Dec, the rule says Mon 21, stored Fri 18
    trade = OpenTrade("T3", "XYZ", date(2026, 12, 17), FRI, 5_000)
    assert exit_actions([trade], book(), C, t(FRI, 15, 30), SESSIONS, FRI) == [("T3", "pilot_end")]


def test_a_normal_third_session_exit_on_the_last_day_is_a_time_limit():
    trade = OpenTrade("T4", "XYZ", date(2026, 12, 16), FRI, 5_000)  # Wed, Thu, Fri: the rule ends on Friday anyway
    assert exit_actions([trade], book(), C, t(FRI, 15, 30), SESSIONS, FRI) == [("T4", "time_limit")]


def test_leftover_cash_does_not_buy_a_token_position():
    from anchorline.risk import Proposal, check_entry
    p = Proposal(ticker="NEW", score_total=88, trust=0.5, price=50.0, avg_dollar_volume=1e8, move_pct=1.0,
                 event_type="guidance_raise")
    now = t(date(2026, 12, 15), 10, 0)
    tiny = check_entry(p, book(cash=10_300.0), C, now)  # $300 above a $10,000 floor: 6 of ~152 shares
    assert not tiny.approved and "cash floor" in tiny.reasons[0] and "intended size" in tiny.reasons[0]
    trimmed = check_entry(p, book(cash=16_000.0), C, now)  # room for 120 of ~152 shares: trimmed, still bought
    assert trimmed.approved and 100 <= trimmed.qty < 152
