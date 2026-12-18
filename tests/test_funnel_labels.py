"""The funnel counts ideas, and each stage's label says what the system actually did.

Three things were wrong on 17 Dec: an idea stopped by the second AI was counted as "Risk approved", a pre-check
that runs before triage wrote a rejection for an item that never became a candidate (so "Opportunities analysed"
came out above "Relevant events", 998 against 756), and an approved order that never filled was labelled rejected.
"""
import json
from datetime import timedelta

from anchorline import db, views
from anchorline.settings import reload
from anchorline.timeutil import iso, now_utc


def _db(tmp_path):
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'funnel.db'}")
    return iso(now_utc() - timedelta(hours=24))


def _news(nid: str, status: str = "candidate", triaged: bool = True) -> None:
    db.try_insert(db.news_items, {
        "id": nid, "source": "alpaca_news", "source_name": "benzinga", "headline": "h", "summary": "s", "url": "u",
        "symbols": json.dumps(["ACME"]), "published_at": iso(now_utc() - timedelta(hours=2)),
        "fetched_at": iso(now_utc()), "status": status, "attempts": 0,
        "triage_json": '{"candidate": true}' if triaged else None})


def _trade(tid: str, nid: str, **kw) -> None:
    base = dict(id=tid, news_id=nid, ticker="ACME", source_name="benzinga", source_url="u",
                published_at=iso(now_utc() - timedelta(hours=2)), created_at=iso(now_utc()),
                updated_at=iso(now_utc()), status="rejected")
    base.update(kw)
    db.try_insert(db.trades, base)


# ---- reached(): where an idea actually stopped ----

def test_an_advocate_rejection_is_not_risk_approved():
    """All three ideas that cleared the bar died at the second AI; the funnel called all three risk approved."""
    assert views.reached({"stage": "advocate", "status": "rejected"}) == 6      # cleared the score bar
    assert views.reached({"stage": "risk", "status": "rejected"}) == 6          # the risk engine said no
    assert views.reached({"stage": "broker", "status": "rejected"}) == 7        # an order was sent and refused
    assert views.reached({"status": "submitted"}) == 7
    assert views.reached({"status": "unfilled"}) == 7
    assert views.reached({"status": "expired"}) == 6                            # never reached the broker
    assert views.reached({"status": "submitted", "entry_filled_at": iso(now_utc())}) == 8


def test_an_unfilled_order_is_not_a_rejection():
    label, cls = views.decision({"status": "unfilled"})
    assert label.split(" ")[0] == "Approved" and cls == "ok"
    assert views.decision({"status": "rejected", "stage": "advocate"})[0] == "Rejected"


# ---- funnel(): counts that can never exceed the stage above ----

def test_a_precheck_before_triage_is_not_an_opportunity(tmp_path):
    """The item was dropped before triage ever looked at it, so it was never a relevant event or an idea."""
    since = _db(tmp_path)
    _news("n1")                                    # relevant, stopped by the second AI
    _news("n2")                                    # relevant, approved, order never filled
    _news("n3", status="pending_triage", triaged=False)
    _trade("T1", "n1", stage="advocate", score_total=62)
    _trade("T2", "n2", status="unfilled", score_total=71)
    _trade("T3", "n3", stage="precheck", reject_reason="price $3.10 below $5")

    stages = {s["key"]: s["n"] for s in views.funnel(since)}
    assert stages["relevant"] == 2
    assert stages["analysed"] == 2                 # not 3: the pre-triage drop is not an idea
    assert stages["scored"] == 2
    assert stages["approved"] == 1                 # only the order that went out
    assert stages["executed"] == 0


def test_the_same_news_worked_twice_is_one_idea(tmp_path):
    """Two rows for one story (the double-screened batch) is one opportunity, not two."""
    since = _db(tmp_path)
    _news("n1")
    _trade("T1", "n1", stage="advocate", score_total=62)
    _trade("T2", "n1", stage="score", score_total=62)
    stages = {s["key"]: s["n"] for s in views.funnel(since)}
    assert stages["analysed"] == 1 and stages["scored"] == 1


def test_no_stage_shows_more_than_the_one_above_it(tmp_path):
    since = _db(tmp_path)
    _news("n1")
    _news("n2")
    _news("n3", status="pending_triage", triaged=False)
    _trade("T1", "n1", stage="advocate", score_total=62)
    _trade("T2", "n2", status="submitted", score_total=78)
    _trade("T3", "n3", stage="precheck", reject_reason="illiquid")
    counts = [s["n"] for s in views.funnel(since)]
    assert all(b <= a for a, b in zip(counts, counts[1:])), counts


def test_an_idea_whose_item_has_moved_on_is_still_a_relevant_event(tmp_path):
    """An item that expired out of the queue still produced an idea: analysed can never sit above relevant."""
    since = _db(tmp_path)
    _news("n1")
    _news("n2", status="error")                    # triaged, analysed, then left behind as an error
    _trade("T1", "n1", stage="advocate", score_total=62)
    _trade("T2", "n2", stage="score", score_total=48)
    stages = {s["key"]: s["n"] for s in views.funnel(since)}
    assert stages["relevant"] == 2 and stages["analysed"] == 2
    counts = [s["n"] for s in views.funnel(since)]
    assert all(b <= a for a, b in zip(counts, counts[1:])), counts
