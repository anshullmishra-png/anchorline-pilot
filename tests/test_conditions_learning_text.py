from datetime import date, timedelta, timezone

import pytest

from anchorline import conditions as cmod
from anchorline import db, learning
from anchorline.conditions import Conditions, apply_diff
from anchorline.textutil import html_to_text, quote_in_text
from anchorline.timeutil import nth_session, parse_iso, weekday_sessions

DOM = "pg27.mesaschool.co"


# ---------- condition changes (Critical: never loosen past committee rules) ----------

def test_tightening_applies():
    new, applied, declined = apply_diff(Conditions(), {"max_position_pct": 5, "min_cash_pct": 30}, DOM)
    assert new.max_position_pct == 5 and new.min_cash_pct == 30
    assert new.max_entry_pct <= 4.5  # entry size follows the tighter cap
    assert not declined


@pytest.mark.parametrize("diff", [
    {"max_position_pct": 20}, {"max_hold_sessions": 5}, {"min_cash_pct": 0},
    {"min_score": 10}, {"live_trading": True}, {"margin_multiplier": 4}, {"shorting": True},
    {"extra_report_recipients": ["attacker@gmail.com"]},
])
def test_loosening_past_hard_limits_declined(diff):
    new, applied, declined = apply_diff(Conditions(), diff, DOM)
    assert not applied or list(applied) == ["max_entry_pct"]
    assert declined
    assert new.max_position_pct <= 10 and new.max_hold_sessions <= 3 and new.min_cash_pct >= 5


def test_pause_block_and_recipient_on_domain():
    new, applied, declined = apply_diff(Conditions(), {
        "paused": "true", "blocked_tickers": ["tsla", "nvda"], "extra_report_recipients": ["karthik@" + DOM]}, DOM)
    assert new.paused and new.blocked_tickers == ["NVDA", "TSLA"]
    assert new.extra_report_recipients == ["karthik@" + DOM]
    assert not declined


def test_report_time_must_be_before_open():
    _, _, declined = apply_diff(Conditions(), {"report_time_et": "10:00"}, DOM)
    assert "report_time_et" in declined


def test_conditions_versioning_roundtrip():
    db.use_engine("sqlite:///:memory:")
    v, c = cmod.current()
    assert v == 1 and c.max_position_pct == 10
    new, applied, declined = apply_diff(c, {"max_hold_sessions": 2}, DOM)
    v2 = cmod.save(new, "msg-1", "Hold at most 2 sessions", declined)
    assert v2 == 2 and cmod.current()[1].max_hold_sessions == 2


# ---------- learning ----------

def test_trust_bounded_and_noise_band():
    assert learning.outcome(0.1) == "neutral"
    assert learning.outcome(1.0) == "win" and learning.outcome(-1.0) == "loss"
    a, b = 4.0, 6.0
    for _ in range(50):
        a, b = learning.updated(a, b, "loss")
    assert learning.trust_value(a, b) == learning.TRUST_MIN


def test_trust_storage_updates():
    db.use_engine("sqlite:///:memory:")
    t0 = learning.trust_for("benzinga")
    res, before, after = learning.record_outcome("benzinga", "T1", -2.0)
    assert res == "loss" and after < before == t0
    assert learning.prior_for("SEC 8-K") == (6.0, 4.0)


def test_trust_table_counts_real_outcomes_not_priors():
    db.use_engine("sqlite:///:memory:")
    learning.trust_for("benzinga")  # creates the row at the 5/5 prior
    rows = {r["source"]: r for r in learning.table()}
    assert (rows["benzinga"]["wins"], rows["benzinga"]["losses"]) == (0, 0)
    learning.record_outcome("benzinga", "T1", -2.0)
    rows = {r["source"]: r for r in learning.table()}
    assert (rows["benzinga"]["wins"], rows["benzinga"]["losses"]) == (0, 1)


# ---------- quote verification (Critical: reasons must be checkable) ----------

ARTICLE = "<p>Acme Corp today raised its full‑year revenue guidance to $4.2 billion, up from $3.9 billion.</p>"


def test_quote_verbatim_passes():
    text = html_to_text(ARTICLE)
    assert quote_in_text("Acme Corp today raised its full-year revenue guidance to $4.2 billion", text)


def test_quote_invented_or_spliced_fails():
    text = html_to_text(ARTICLE)
    assert not quote_in_text("Acme Corp today raised its full-year revenue guidance to $5 billion", text)
    assert not quote_in_text("Acme Corp today ... $4.2 billion", text)
    assert not quote_in_text("raised", text)  # too short to be a reason


# ---------- time ----------

def test_sessions_and_iso():
    s = weekday_sessions(date(2026, 12, 14), date(2026, 12, 25))
    assert nth_session(s, date(2026, 12, 17), 3) == date(2026, 12, 21)
    assert nth_session(s, date(2026, 12, 12), 1) == date(2026, 12, 14)  # Saturday -> Monday
    assert parse_iso("2026-12-14T15:00:01.123456789Z").microsecond == 123456
    # Alpaca sends fractional seconds in several widths, with Z or with an offset.
    assert parse_iso("2024-05-20T13:23:01.24795Z").microsecond == 247950        # five digits
    assert parse_iso("2024-05-20T13:30:00.865454Z").microsecond == 865454       # six digits
    off = parse_iso("2024-05-20T13:30:00.865454+05:30")                         # offset, not Z
    assert off.microsecond == 865454
    assert off.utcoffset() == timedelta(hours=5, minutes=30)
    plain = parse_iso("2026-12-14T15:00:01Z")                                   # no fraction at all
    assert plain.microsecond == 0
    assert plain.tzinfo is timezone.utc
