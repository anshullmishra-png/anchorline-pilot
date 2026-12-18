"""The entry check's "already up / down" rule measures from the last close before today, not from the stored one.

An idea written after Thursday's close stores Thursday's move against Wednesday's close. At Friday's open the old
code derived Wednesday's close back from those and measured two sessions of movement against a one-session limit,
so an idea up 8% on Thursday and 6% more at Friday's open (14.5% in total) was rejected for good as "already up".
"""
from datetime import date, datetime

import pytest

from anchorline import db, execution
from anchorline.settings import reload
from anchorline.timeutil import ET, UTC, iso, weekday_sessions

THURSDAY = date(2026, 12, 17)
FRIDAY = date(2026, 12, 18)


class Broker:
    """A flat book, Friday's price, and daily bars ending with Wednesday (92.59) and Thursday (100.00)."""

    def __init__(self, price: float, bars: list[dict] | None):
        self.price, self.bars, self.submitted = price, bars, []

    def calendar(self, start, end):
        return weekday_sessions(start, end)

    def account(self):
        return {"equity": "100000", "cash": "100000", "last_equity": "100000", "account_number": "PA-FAKE"}

    def positions(self):
        return []

    def orders(self, status="open", symbols=None, after=None, nested=False, limit=200):
        return []

    def snapshots(self, syms):
        return {s: {"latestTrade": {"p": self.price}, "latestQuote": {"ap": self.price}} for s in syms}

    def daily_bars(self, symbol, days=35):
        if self.bars is None:
            raise RuntimeError("data API down")
        return self.bars

    def order_by_client_id(self, cid):
        return None

    def submit_bracket_buy(self, symbol, qty, limit_px, stop_px, target_px, cid):
        self.submitted.append(symbol)
        return {"id": f"o-{cid}"}


BARS = [{"t": f"2026-12-{d:02d}T05:00:00Z", "c": 90.0} for d in (10, 11, 14, 15)] + [
    {"t": "2026-12-16T05:00:00Z", "c": 92.59}, {"t": "2026-12-17T05:00:00Z", "c": 100.0}]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("PILOT_START", "2026-12-14")
    monkeypatch.setenv("PILOT_END", "2026-12-31")
    monkeypatch.setenv("TRADING_ENABLED", "true")
    reload()
    db.use_engine("sqlite:///:memory:")
    moment = datetime(FRIDAY.year, FRIDAY.month, FRIDAY.day, 10, 0, tzinfo=ET)
    monkeypatch.setattr(execution, "now_et", lambda: moment)
    monkeypatch.setattr(execution, "now_utc", lambda: moment.astimezone(UTC))
    born = datetime(THURSDAY.year, THURSDAY.month, THURSDAY.day, 22, 52, tzinfo=ET)
    # written Thursday night: last $100.00, up 8% on Wednesday's close
    db.try_insert(db.trades, dict(id="T-WULF", ticker="WULF", status="proposed", score_total=72, ref_price=100.0,
                                  move_pct=8.0, avg_dollar_volume=50_000_000.0, event_type="guidance_raise",
                                  sector="Industrials", created_at=iso(born), updated_at=iso(born)))


def trade() -> dict:
    return db.one(db.trades.select().where(db.trades.c.id == "T-WULF"))


def test_friday_move_is_measured_from_thursdays_close():
    alp = Broker(price=106.0, bars=BARS)             # +6% on Thursday's close, +14.5% on Wednesday's
    stats = execution.enter_pending(alp)
    assert stats["submitted"] == 1, trade()["reject_reason"]
    assert alp.submitted == ["WULF"]


def test_a_real_move_over_the_limit_is_still_rejected():
    alp = Broker(price=113.0, bars=BARS)             # +13% on Thursday's close: over the 12% limit
    execution.enter_pending(alp)
    t = trade()
    assert t["status"] == "rejected" and "already up 13.0%" in t["reject_reason"]


def test_without_bars_the_stored_base_is_used():
    alp = Broker(price=106.0, bars=None)             # no data: falls back to the old base, fails closed
    execution.enter_pending(alp)
    t = trade()
    assert t["status"] == "rejected" and "already up 14.5%" in t["reject_reason"]


def test_prior_close_ignores_todays_bar():
    bars = BARS + [{"t": "2026-12-18T05:00:00Z", "c": 120.0}]
    assert execution.prior_close(Broker(0, bars), "WULF", FRIDAY, 1.0) == 100.0
    assert execution.prior_close(Broker(0, []), "WULF", FRIDAY, 1.0) == 1.0
