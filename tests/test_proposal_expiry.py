"""The 20-hour proposal TTL runs on wall time but is only swept at the market open, so it has to be market-aware.

A proposal born on Friday evening is 65 hours old by Monday's open. The sweep used to expire it there, before the
entry loop ever looked at it, so the weekend gap decided its fate instead of the TTL. It now gets its first session
first; the TTL itself is unchanged and applies from the session after that.
"""
from datetime import date, datetime

import pytest

from anchorline import db, execution, views
from anchorline.settings import reload
from anchorline.timeutil import ET, UTC, iso, weekday_sessions

FRIDAY = date(2026, 12, 18)
MONDAY = date(2026, 12, 21)
TUESDAY = date(2026, 12, 22)
THURSDAY = date(2026, 12, 17)


def at(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


class QuietAlpaca:
    """Just enough broker for enter_pending: a calendar, an empty book, a flat quote, no orders."""

    def calendar(self, start, end):
        return weekday_sessions(start, end)

    def account(self):
        return {"equity": "100000", "cash": "100000", "last_equity": "100000", "account_number": "PA-FAKE"}

    def positions(self):
        return []

    def orders(self, status="open", symbols=None, after=None, nested=False, limit=200):
        return []

    def snapshots(self, syms):
        return {s: {"latestTrade": {"p": 50.0}, "latestQuote": {"ap": 50.01}} for s in syms}


@pytest.fixture()
def alp(monkeypatch):
    monkeypatch.setenv("PILOT_START", "2026-12-14")
    monkeypatch.setenv("PILOT_END", "2026-12-31")
    monkeypatch.setenv("TRADING_ENABLED", "true")
    reload()
    db.use_engine("sqlite:///:memory:")
    return QuietAlpaca()


def freeze(monkeypatch, moment: datetime) -> None:
    """Pin both clocks enter_pending reads: the ET one it decides with, and the UTC one the TTL cutoff comes from."""
    monkeypatch.setattr(execution, "now_et", lambda: moment)
    monkeypatch.setattr(execution, "now_utc", lambda: moment.astimezone(UTC))


def propose(tid: str, born: datetime) -> None:
    db.try_insert(db.trades, dict(id=tid, ticker="ACME", status="proposed", score_total=70, ref_price=50.0,
                                  avg_dollar_volume=50_000_000.0, event_type="guidance_raise", sector="Industrials",
                                  created_at=iso(born), updated_at=iso(born)))


def trade(tid: str) -> dict:
    return db.one(db.trades.select().where(db.trades.c.id == tid))


def test_the_ttl_itself_is_unchanged():
    assert execution.PROPOSAL_TTL_HOURS == 20


def test_a_friday_evening_proposal_is_not_expired_at_the_monday_open(alp, monkeypatch):
    propose("T-FRI", at(FRIDAY, 18, 0))            # 65 hours old by Monday's open
    freeze(monkeypatch, at(MONDAY, 9, 31))
    stats = execution.enter_pending(alp)
    assert stats["expired"] == 0, stats
    t = trade("T-FRI")
    # Not expired, and not untouched either: the entry loop looked at it and kept it waiting for the 09:45 window.
    assert t["status"] == "proposed"
    assert t["reject_reason"] == "waiting: outside the entry window"


def test_the_same_proposal_expires_at_the_next_session(alp, monkeypatch):
    propose("T-FRI", at(FRIDAY, 18, 0))
    freeze(monkeypatch, at(TUESDAY, 9, 31))
    assert execution.enter_pending(alp)["expired"] == 1
    t = trade("T-FRI")
    assert t["status"] == "expired" and "20h" in t["reject_reason"]


def test_a_proposal_that_already_had_its_own_session_still_expires(alp, monkeypatch):
    # Born Friday 14:00, inside Friday's entry window, so the entry loop looked at it from 14:02 that day.
    propose("T-FRI-PM", at(FRIDAY, 14, 0))
    freeze(monkeypatch, at(MONDAY, 9, 31))
    assert execution.enter_pending(alp)["expired"] == 1
    assert trade("T-FRI-PM")["status"] == "expired"


def test_an_ordinary_weekday_proposal_is_not_stretched_past_its_ttl(alp, monkeypatch):
    # Born Thursday 10:00 during the session; 20h runs out Friday 06:00, so Friday's open expires it as before.
    propose("T-THU", at(THURSDAY, 10, 0))
    freeze(monkeypatch, at(FRIDAY, 9, 31))
    assert execution.enter_pending(alp)["expired"] == 1
    assert trade("T-THU")["status"] == "expired"


def test_a_fresh_proposal_is_never_expired(alp, monkeypatch):
    propose("T-NEW", at(MONDAY, 9, 0))
    freeze(monkeypatch, at(MONDAY, 9, 31))
    assert execution.enter_pending(alp)["expired"] == 0
    assert trade("T-NEW")["status"] == "proposed"


def test_proposed_says_it_is_waiting_for_the_entry_window():
    # The risk engine has never seen a 'proposed' idea: its only caller runs at the open, so the old label was a lie.
    assert views.decision({"status": "proposed"}) == ("Waiting for the entry window", "pend")
