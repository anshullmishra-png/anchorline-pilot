"""The four market prechecks run before the triage model call, and still gate analysis.

Moving them must not change a single decision: the same rules, the same rejection reasons, the same rejection
record. Only the order changes, and the model money spent on ideas that could never have been traded.
"""
import json
import time
from datetime import datetime, timedelta

import pytest

from anchorline import db, judge
from anchorline.prompts import TriageOut
from anchorline.settings import reload
from anchorline.timeutil import ET, iso, now_utc

ARTICLE = "Acme Industrial Corp raised its full-year revenue guidance to $4.2 billion, from $3.9 billion. " * 4


class FakeMarket:
    """Just the market-data calls the prechecks make, with per-symbol overrides."""

    def __init__(self, assets=None, prices=None, bars=None):
        self.assets = assets or {}
        self.prices = prices or {}
        self.bars = bars or {}
        self.asset_calls = 0
        self.snapshot_calls = 0
        self.bars_many_calls = 0
        self.bars_calls = 0

    def asset(self, symbol):
        self.asset_calls += 1
        if symbol in self.assets:
            return self.assets[symbol]
        return {"symbol": symbol, "name": f"{symbol} Industries", "exchange": "NYSE", "tradable": True}

    def snapshots(self, symbols):
        self.snapshot_calls += 1
        return {s: {"latestTrade": {"p": self.prices.get(s, 50.0)}, "latestQuote": {"ap": 50.02},
                    "dailyBar": {"o": 50.0, "c": self.prices.get(s, 50.0), "v": 1e5}} for s in symbols}

    def daily_bars_many(self, symbols, days=35):
        self.bars_many_calls += 1
        return {s: self.bars.get(s, _history(50.0)) for s in symbols}

    def daily_bars(self, symbol, days=35):
        self.bars_calls += 1
        return self.bars.get(symbol, _history(50.0))


def _history(close, volume=2_000_000):
    start = datetime(2026, 11, 1, tzinfo=ET)
    return [{"t": (start + timedelta(days=i)).isoformat() + "T05:00:00Z", "c": close, "v": volume}
            for i in range(25)]


def _item(i, symbols, headline="Acme Industrial raises FY guidance"):
    db.try_insert(db.news_items, {
        "id": f"n{i}", "source": "alpaca_news", "source_name": "benzinga", "headline": headline, "summary": "s",
        "url": f"https://example.com/{i}", "symbols": json.dumps(symbols),
        "published_at": iso(now_utc() - timedelta(minutes=30)), "content": ARTICLE, "content_hash": f"h{i}",
        "status": "pending_triage", "attempts": 0})


def _candidate(i, ticker):
    db.try_insert(db.news_items, {
        "id": f"n{i}", "source": "alpaca_news", "source_name": "benzinga", "headline": "h", "summary": "s",
        "url": f"https://example.com/{i}", "symbols": json.dumps([ticker]),
        "published_at": iso(now_utc() - timedelta(minutes=30)), "content": ARTICLE, "content_hash": f"h{i}",
        "status": "candidate", "ticker": ticker, "event_type": "guidance_raise", "attempts": 0})


def _fresh(tmp_path, name):
    reload()
    db.use_engine(f"sqlite:///{tmp_path / name}")


def _no_ai(monkeypatch):
    """A model call here is the cost this change exists to remove, so any call fails the test."""
    def boom(*a, **k):
        raise AssertionError("the triage model was called for an item a market precheck already rejects")
    monkeypatch.setattr(judge.llm, "call_json", boom)


# The four checks, each with the market facts that trip it, and the reason it must give.
FAILING = {
    "universe": ({"assets": {"OTC1": {"symbol": "OTC1", "exchange": "OTC", "tradable": True}}}, "OTC1",
                 "not tradable on a major US exchange"),
    "price": ({"prices": {"PENY": 3.0}}, "PENY", "price $3.00 below $5.0"),
    "liquidity": ({"bars": {"THIN": _history(50.0, volume=1_000)}}, "THIN", "illiquid"),
    "move": ({"prices": {"JUMP": 70.0}}, "JUMP", "outside [-2.0, 12.0]"),
}


def test_a_market_precheck_rejects_before_the_model_is_called(tmp_path, monkeypatch):
    _fresh(tmp_path, "pre.db")
    _no_ai(monkeypatch)
    _item(1, ["PENY"])
    stats: dict = {}
    assert judge._triage_batch(time.time() + 60, stats, FakeMarket(prices={"PENY": 3.0})) == 0
    news = db.one(db.news_items.select())
    assert news["status"] == "prefiltered_out"
    assert "precheck (price)" in news["status_reason"] and "price $3.00 below $5.0" in news["status_reason"]
    t = db.one(db.trades.select())
    assert (t["status"], t["stage"], t["ticker"]) == ("rejected", "precheck", "PENY")
    assert t["reject_reason"] == "price $3.00 below $5.0"
    assert t["ref_price"] == 3.0
    assert stats["price"] == 1 and stats["checked"] == 1 and stats["kept"] == 0


@pytest.mark.parametrize("check", list(FAILING))
def test_the_two_passes_give_the_same_verdict_and_the_same_words(check, tmp_path, monkeypatch):
    """The check before triage and the check at analysis must not drift: same facts, same reason, same record."""
    market_kwargs, ticker, _ = FAILING[check]

    _fresh(tmp_path, f"pre-{check}.db")
    _no_ai(monkeypatch)
    _item(1, [ticker])
    judge._triage_batch(time.time() + 60, {}, FakeMarket(**market_kwargs))
    early = db.one(db.trades.select())
    news = db.one(db.news_items.select())
    assert early["stage"] == "precheck" and early["status"] == "rejected"
    assert early["reject_reason"] in news["status_reason"]

    _fresh(tmp_path, f"late-{check}.db")
    _candidate(1, ticker)
    assert judge.analyse_one(FakeMarket(**market_kwargs), db.one(db.news_items.select())) == "rejected"
    late = db.one(db.trades.select())
    assert (late["stage"], late["status"]) == ("precheck", "rejected")
    assert late["reject_reason"] == early["reject_reason"]
    for field in ("ref_price", "move_pct", "avg_dollar_volume"):
        assert late[field] == early[field], field


def test_each_check_is_counted_and_only_the_workable_item_reaches_the_model(tmp_path, monkeypatch):
    _fresh(tmp_path, "counts.db")
    seen: list[str] = []

    def fake_call(purpose, kind, system, user, schema, **k):
        seen.append(user)
        return TriageOut(items=[]), 0.0
    monkeypatch.setattr(judge.llm, "call_json", fake_call)
    market = FakeMarket(assets={"OTC1": {"symbol": "OTC1", "exchange": "OTC", "tradable": True}},
                        prices={"PENY": 3.0, "JUMP": 70.0},
                        bars={"THIN": _history(50.0, volume=1_000)})
    for i, sym in enumerate(["OTC1", "PENY", "THIN", "JUMP", "GOOD"]):
        _item(i, [sym])
    stats: dict = {}
    judge.triage_pending(time.time() + 120, 1, stats, market)
    assert {k: stats[k] for k in judge.PRECHECKS} == {"universe": 1, "price": 1, "liquidity": 1, "move": 1}
    assert stats["checked"] == 5 and stats["kept"] == 1
    assert len(seen) == 1 and '"n4"' in seen[0] and '"n1"' not in seen[0]   # only GOOD went to triage
    log = [e for e in db.rows(db.events.select()) if e["kind"] == "precheck"]
    assert log and "removed 4 item(s)" in log[-1]["message"] and "price 1" in log[-1]["message"]


def test_an_item_with_one_workable_ticker_still_goes_to_triage(tmp_path, monkeypatch):
    """Triage picks the ticker, so an item is only dropped when no choice of ticker could pass."""
    _fresh(tmp_path, "multi.db")
    seen: list[str] = []
    monkeypatch.setattr(judge.llm, "call_json",
                        lambda purpose, kind, system, user, schema, **k: (seen.append(user), (TriageOut(items=[]), 0.0))[1])
    _item(1, ["PENY", "GOOD"])
    stats: dict = {}
    judge._triage_batch(time.time() + 60, stats, FakeMarket(prices={"PENY": 3.0}))
    assert len(seen) == 1 and stats["kept"] == 1 and stats["price"] == 0
    assert db.one(db.news_items.select())["status"] != "prefiltered_out"


def test_market_data_that_could_not_be_fetched_is_not_a_verdict(tmp_path, monkeypatch):
    _fresh(tmp_path, "nodata.db")
    seen: list[str] = []
    monkeypatch.setattr(judge.llm, "call_json",
                        lambda purpose, kind, system, user, schema, **k: (seen.append(user), (TriageOut(items=[]), 0.0))[1])

    class Broken(FakeMarket):
        def asset(self, symbol):
            raise RuntimeError("alpaca said 503")

    _item(1, ["FLKY"])
    stats: dict = {}
    judge._triage_batch(time.time() + 60, stats, Broken())
    assert len(seen) == 1 and stats["skipped_no_data"] == 1 and stats["kept"] == 1
    assert db.one(db.news_items.select())["status"] != "prefiltered_out"


def test_without_a_broker_the_checks_are_skipped_and_triage_carries_on(tmp_path, monkeypatch):
    _fresh(tmp_path, "nobroker.db")   # conftest strips the Alpaca keys, so no client can be built
    seen: list[str] = []
    monkeypatch.setattr(judge.llm, "call_json",
                        lambda purpose, kind, system, user, schema, **k: (seen.append(user), (TriageOut(items=[]), 0.0))[1])
    _item(1, ["ACME"])
    stats: dict = {}
    assert judge._triage_batch(time.time() + 60, stats, None) == 0
    assert len(seen) == 1 and stats["skipped_no_broker"] == 1


def test_a_whole_batch_costs_two_data_calls_not_three_per_symbol(tmp_path):
    """The saving is model money, so the checks themselves must stay cheap: batched snapshots and bars."""
    _fresh(tmp_path, "cheap.db")
    market = FakeMarket()
    for i, sym in enumerate(["AAA", "BBB", "CCC", "DDD"]):
        _item(i, [sym])
    judge._triage_batch(time.time() + 60, {}, market)
    assert market.snapshot_calls == 1 and market.bars_many_calls == 1
    assert market.bars_calls == 0 and market.asset_calls == 4
