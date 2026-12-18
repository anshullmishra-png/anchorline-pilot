"""The re-check reads the risk floor as well as the score bar.

The half-size lane added a second threshold. An idea rejected under an old floor is not re-examined when the floor
moves but the bar stands still, so a score rejection now records both, and either one becoming more permissive
frees the idea. The per-tick cap still applies, and an idea is never re-queued twice for the same thresholds.
"""
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, inspect, text

from anchorline import conditions as cmod, db, judge, risk
from anchorline.settings import reload
from anchorline.timeutil import iso, now_utc


def _fresh(tmp_path, name="floor.db"):
    reload()
    db.use_engine(f"sqlite:///{tmp_path / name}")


def _set_min_score(value: int) -> None:
    _, cond = cmod.current()
    cmod.save(cond.model_copy(update={"min_score": value}), None, "test: the bar moved", {})


def _rejection(tid: str, score: int, bar: int | None, floor: int | None, ticker: str = "ACME",
               reason: str | None = None) -> None:
    """A trade the pipeline rejected on score, with the thresholds it was judged against."""
    db.try_insert(db.news_items, {"id": f"alp:{tid}", "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": "https://example.com/z",
                                  "symbols": json.dumps([ticker]), "published_at": iso(now_utc() - timedelta(hours=2)),
                                  "content": "x", "content_hash": tid, "status": "analysed", "ticker": ticker,
                                  "event_type": "guidance_raise", "attempts": 0})
    db.try_insert(db.trades, dict(id=tid, news_id=f"alp:{tid}", ticker=ticker, source_name="benzinga",
                                  source_url="https://example.com/z", published_at=iso(now_utc() - timedelta(hours=2)),
                                  status="rejected", stage="score", score_total=score, bar_at_reject=bar,
                                  floor_at_reject=floor,
                                  reject_reason=reason or f"score {score} below the floor {floor}",
                                  created_at=iso(now_utc()), updated_at=iso(now_utc())))


def test_an_idea_freed_by_a_floor_move_is_requeued_once(tmp_path, monkeypatch):
    """Rejected at 57 under a floor of 70; the floor moves to 55 and the bar does not move: one re-queue, not two."""
    _fresh(tmp_path)
    _set_min_score(85)                                  # bar 85, and a floor of 85 - 15 = 70
    _, cond = cmod.current()
    assert (cond.min_score, risk.risk_floor(cond)) == (85, 70)
    _rejection("T-57", score=57, bar=85, floor=70)

    assert judge.recheck_after_bar_change() == 0        # nothing has moved yet: the idea stays rejected

    monkeypatch.setattr(risk, "RISK_LANE_POINTS", 30)   # the lane widens: floor 55, bar still 85
    assert risk.risk_floor(cmod.current()[1]) == 55
    assert judge.recheck_after_bar_change() == 1

    row = db.one(db.trades.select())
    assert row["status"] == "superseded"
    assert "a risk floor of 70" in row["reject_reason"] and "risk floor fell from 70 to 55" in row["reject_reason"]
    assert "the bar fell" not in row["reject_reason"]
    news = db.one(db.news_items.select())
    assert news["status"] == "candidate" and news["attempts"] == 0

    assert judge.recheck_after_bar_change() == 0        # never a second time for the same move


def test_a_floor_that_has_not_moved_leaves_the_idea_alone(tmp_path):
    _fresh(tmp_path)
    _set_min_score(85)
    _rejection("T-57", score=57, bar=85, floor=70)
    assert judge.recheck_after_bar_change() == 0
    assert db.one(db.trades.select())["status"] == "rejected"


def test_a_floor_that_moved_the_other_way_does_not_requeue(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _set_min_score(85)
    _rejection("T-57", score=57, bar=85, floor=50)      # judged when the floor was lower than it is now
    monkeypatch.setattr(risk, "RISK_LANE_POINTS", 10)   # floor 75: stricter, not more permissive
    assert risk.risk_floor(cmod.current()[1]) == 75
    assert judge.recheck_after_bar_change() == 0


def test_a_rejection_with_no_recorded_floor_still_answers_to_the_bar(tmp_path):
    """Rejections recorded before the floor was stored carry no proof of a floor move, so only the bar can free them."""
    _fresh(tmp_path)
    _set_min_score(65)                                  # bar 65
    _rejection("T-old", score=60, bar=75, floor=None)    # judged under a bar of 75
    assert judge.recheck_after_bar_change() == 1
    # ACME is off this week's watchlist, so today's bar is 65 + the 5-point off-list surcharge
    assert "bar fell from 75 to 70" in db.one(db.trades.select())["reject_reason"]


def test_the_per_tick_cap_still_holds_when_the_floor_moves(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _set_min_score(85)
    for i in range(judge.REQUEUE_MAX_PER_TICK + 4):
        _rejection(f"T-cap{i:02d}", score=57, bar=85, floor=70, ticker=f"ACME{i}")
    monkeypatch.setattr(risk, "RISK_LANE_POINTS", 30)
    assert judge.recheck_after_bar_change() == judge.REQUEUE_MAX_PER_TICK


def test_the_floor_column_reaches_a_database_that_already_exists(tmp_path):
    """The live database predates the column, and create_all() never adds one to an existing table."""
    from anchorline import db as dbmod

    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    dbmod.md.create_all(eng)
    with eng.begin() as c:
        c.execute(text("ALTER TABLE trades DROP COLUMN floor_at_reject"))
    assert "floor_at_reject" not in {c["name"] for c in inspect(eng).get_columns("trades")}

    dbmod._add_late_columns(eng)
    assert "floor_at_reject" in {c["name"] for c in inspect(eng).get_columns("trades")}
    dbmod._add_late_columns(eng)   # idempotent


# ---- rejections recorded before the bar and floor were stored (the half-size lane's stranded ideas) ----

@pytest.mark.parametrize("reason,expected", [
    # the wording before the lane: the bar was also the lowest score that could be bought
    ("score 68 below minimum 70 (WULF is off this week's watchlist, so it needs 70 instead of 65)", (70, 70)),
    ("score 65 below minimum 65", (65, 65)),
    # the wording since the lane: both numbers are stated
    ("score 54 below the floor 50 (usual bar 70)", (70, 50)),
    ("score 40 below the floor 50 (usual bar 65) (ACME is off this week's watchlist)", (65, 50)),
    ("the case against was as strong as the case for", (None, None)),
    ("", (None, None)),
])
def test_the_thresholds_a_rejection_failed_are_read_from_its_reason_text(reason, expected):
    assert judge.thresholds_from_reason(reason) == expected


def test_a_pre_lane_rejection_is_recheckable_from_its_own_reason_text(tmp_path):
    """WULF 68 was rejected before the lane existed: no bar, no floor, but the reason says "below minimum 70".

    That bar was also the lowest score that could be bought then, so today's floor of 50 frees it: one re-queue,
    and the row now records what it was judged against.
    """
    _fresh(tmp_path)
    _, cond = cmod.current()
    assert (cond.min_score, risk.risk_floor(cond)) == (65, 50)
    _rejection("T-68", score=68, bar=None, floor=None, ticker="WULF",
               reason="score 68 below minimum 70 (WULF is off this week's watchlist, so it needs 70 instead of 65)")

    assert judge.recheck_after_bar_change() == 1

    row = db.one(db.trades.select())
    assert row["status"] == "superseded"
    assert (row["bar_at_reject"], row["floor_at_reject"]) == (70, 70)   # backfilled from the reason text
    assert "the risk floor fell from 70 to 50" in row["reject_reason"]
    assert db.one(db.news_items.select())["status"] == "candidate"


def test_a_pre_lane_rejection_below_todays_floor_stays_rejected(tmp_path):
    """SNPS at 56 is freed by the lane; an idea at 40 is still under the floor of 50, so the re-run is not paid for."""
    _fresh(tmp_path)
    _rejection("T-40", score=40, bar=None, floor=None, ticker="SNPS", reason="score 40 below minimum 70")
    assert judge.recheck_after_bar_change() == 0
    row = db.one(db.trades.select())
    assert row["status"] == "rejected" and (row["bar_at_reject"], row["floor_at_reject"]) == (70, 70)


def test_a_rejection_that_states_no_threshold_is_left_alone(tmp_path):
    """Nothing is invented: a reason with no threshold in it keeps its NULLs and is not re-queued."""
    _fresh(tmp_path)
    _rejection("T-68", score=68, bar=None, floor=None, ticker="WULF",
               reason="score 68 was rejected for another reason entirely")
    assert judge.recheck_after_bar_change() == 0
    row = db.one(db.trades.select())
    assert row["status"] == "rejected" and row["bar_at_reject"] is None
