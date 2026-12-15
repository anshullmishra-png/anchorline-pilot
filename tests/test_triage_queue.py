import time
from datetime import timedelta

from anchorline import db, judge
from anchorline.prompts import TriageOut
from anchorline.settings import reload
from anchorline.timeutil import iso, now_utc


def _item(i, hours_old, status="pending_triage"):
    db.try_insert(db.news_items, {
        "id": f"n{i}", "source": "alpaca_news", "source_name": "benzinga", "headline": f"h{i}", "summary": "s",
        "url": "u", "symbols": '["AAA"]', "published_at": iso(now_utc() - timedelta(hours=hours_old)),
        "status": status, "attempts": 0})


def test_newest_first_and_stale_expired(monkeypatch, tmp_path):
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'q.db'}")
    for i, h in enumerate([30, 20, 5, 1, 0.1]):
        _item(i, h)
    _item(9, 25, status="candidate")
    seen = []

    def fake_call(purpose, kind, system, user, schema, **k):
        seen.append(user)
        return TriageOut(items=[]), 0.0
    monkeypatch.setattr(judge.llm, "call_json", fake_call)
    monkeypatch.setattr(judge, "TRIAGE_BATCH", 2)
    judge.triage_pending(time.time() + 120)
    status = {r["id"]: (r["status"], r["status_reason"] or "") for r in db.rows(db.news_items.select())}
    assert status["n0"][0] == "prefiltered_out" and "stale" in status["n0"][1]
    assert status["n1"][0] == "prefiltered_out" and status["n9"][0] == "prefiltered_out"
    assert '"n4"' in seen[0] and '"n3"' in seen[0]          # first batch = the two freshest
    assert '"n2"' in seen[1] and len(seen) == 2              # second batch picks up the rest


def test_parallel_analysis_wave_newest_first(monkeypatch, tmp_path):
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'a.db'}")
    for i, h in enumerate([5, 4, 3, 2, 1]):
        _item(i, h, status="candidate")
    seen = []

    def fake_one(alp, c):
        seen.append(c["id"])
        time.sleep(0.2)
        return "rejected"
    monkeypatch.setattr(judge, "analyse_one", fake_one)
    t0 = time.time()
    stats = judge.analyse_candidates(None, time.time() + 0.6, per_call_seconds=0.5, workers=3)
    assert stats["rejected"] == 3 and set(seen) == {"n4", "n3", "n2"}   # one wave: the three newest
    assert time.time() - t0 < 0.5                                       # ran in parallel, not 0.6 s in series
    left = {r["id"] for r in db.rows(db.news_items.select()) if r["status"] == "candidate"}
    assert left == {"n0", "n1"}
