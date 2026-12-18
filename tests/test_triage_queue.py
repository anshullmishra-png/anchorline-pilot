import threading
import time
from datetime import timedelta

from sqlalchemy import update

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
    # Proof of parallelism that does not depend on the machine's speed: each call waits until all three are
    # running at once. Run one after another, the first call would wait out the timeout and the test fails.
    # (A wall-clock limit used to flake on slow CI runners: 0.54 s against a 0.5 s limit.)
    all_three_running = threading.Barrier(3, timeout=10)

    def fake_one(alp, c):
        seen.append(c["id"])
        all_three_running.wait()
        time.sleep(0.15)  # the wave outlasts the budget's slack, so no second wave starts
        return "rejected"
    monkeypatch.setattr(judge, "analyse_one", fake_one)
    stats = judge.analyse_candidates(None, time.time() + 0.6, per_call_seconds=0.5, workers=3)
    assert stats["rejected"] == 3 and set(seen) == {"n4", "n3", "n2"}   # one parallel wave: the three newest
    left = {r["id"] for r in db.rows(db.news_items.select()) if r["status"] == "candidate"}
    assert left == {"n0", "n1"}


# ---- news ingestion keeps its progress page by page and respects the tick's time budget
def _alp_pages(pages, fail_on=None):
    class A:
        calls = 0
        def news(self, start, page_token=None, limit=50):
            A.calls += 1
            if fail_on and A.calls == fail_on:
                raise TimeoutError("killed mid-run")
            i = A.calls - 1
            return {"news": pages[i], "next_page_token": "t" if i + 1 < len(pages) else None}
    return A()


def _page(n0, hour):
    from anchorline.timeutil import now_utc, iso
    from datetime import timedelta
    t = now_utc() - timedelta(hours=hour)
    return [{"id": n0 + k, "headline": f"Acme signs contract {n0 + k}", "url": f"https://x/{n0 + k}",
             "symbols": ["ACME"], "created_at": iso(t + timedelta(minutes=k)), "content": "c", "summary": "s"}
            for k in range(3)]


def test_cursor_saved_after_each_page_even_if_a_later_page_fails():
    import pytest
    from anchorline import db, news
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    alp = _alp_pages([_page(1, 5), _page(10, 4), _page(20, 3)], fail_on=3)
    with pytest.raises(TimeoutError):
        news.ingest_alpaca(alp)
    cur = db.kv_get("alpaca_news_cursor")
    assert cur is not None and len(db.rows(db.news_items.select())) == 6   # pages 1-2 kept
    assert cur >= _page(10, 4)[-1]["created_at"][:16]


def test_ingest_stops_at_the_deadline():
    import time
    from anchorline import db, news
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    alp = _alp_pages([_page(1, 5), _page(10, 4), _page(20, 3)])
    news.ingest_alpaca(alp, deadline=time.time() - 1)    # already past: one page, then stop
    assert type(alp).calls == 1 and db.kv_get("alpaca_news_cursor")


def test_analyse_tick_screens_news_when_no_idea_is_waiting(monkeypatch):
    from anchorline import db, jobs, judge
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    seen = []
    monkeypatch.setattr(judge, "triage_pending", lambda deadline: seen.append("triage") or 3)
    monkeypatch.setattr(judge, "analyse_candidates", lambda alp, deadline, workers=1: seen.append("analyse") or {})
    monkeypatch.setattr("anchorline.alpaca.Alpaca", lambda: type("Open", (), {"clock": lambda self: {"is_open": True}})())
    res = jobs.analyse_tick()
    assert seen == ["triage", "analyse"] and res["triage"] == 3
    # with a screened idea waiting, it goes straight to analysis
    db.try_insert(db.news_items, {"id": "n1", "source": "x", "source_name": "x", "headline": "h", "url": "u",
                                  "symbols": "[]", "published_at": "2026-12-16T00:00:00Z", "status": "candidate",
                                  "content_hash": "c", "attempts": 0})
    seen.clear()
    jobs.analyse_tick()
    assert seen == ["analyse"]


def test_disallowed_sources_are_skipped_before_any_ai_call(monkeypatch):
    from anchorline import conditions as cmod, db, judge, llm
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    v, c = cmod.current()
    cmod.save(c.model_copy(update={"allowed_sources": ["SEC 8-K"]}), None, "only filings", {})
    db.try_insert(db.news_items, {"id": "n1", "source": "alpaca_news", "source_name": "fiscal.ai", "headline": "h",
                                  "url": "u", "symbols": "[\"ACME\"]", "published_at": "2026-12-16T00:00:00Z",
                                  "status": "pending_triage", "content_hash": "c", "attempts": 0})
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("AI called")))
    import time
    assert judge._triage_batch(time.time() + 60) == 0
    assert db.one(db.news_items.select())["status"] == "prefiltered_out"


# ---- one batch, one run: triage claims what it read before it pays for the model call ----

def test_a_batch_is_claimed_before_the_model_call(monkeypatch, tmp_path):
    """think and analyse both triage. The second run used to read the same batch and pay for it again."""
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'claim.db'}")
    for i in range(3):
        _item(i, 1)
    calls = []

    def fake_call(purpose, kind, system, user, schema, **k):
        calls.append(user)
        if len(calls) == 1:  # a second tick reads the queue while the first is inside its model call
            assert judge._triage_batch(time.time() + 60) == -1
        return TriageOut(items=[]), 0.0
    monkeypatch.setattr(judge.llm, "call_json", fake_call)
    judge.triage_pending(time.time() + 120, max_batches=1)

    assert len(calls) == 1
    assert {r["status"] for r in db.rows(db.news_items.select())} == {"triaged_out"}


def test_a_claim_left_by_a_dead_run_is_given_back(monkeypatch, tmp_path):
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'stale.db'}")
    _item(0, 1)
    db.run(update(db.news_items).values(status="triaging",
                                        claimed_at=iso(now_utc() - timedelta(minutes=judge.TRIAGE_CLAIM_MINUTES + 1))))
    assert judge.release_stale_triage_claims() == 1
    row = db.one(db.news_items.select())
    assert row["status"] == "pending_triage" and row["claimed_at"] is None


def test_a_claim_still_being_worked_on_is_left_alone(tmp_path):
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'live.db'}")
    _item(0, 1)
    db.run(update(db.news_items).values(status="triaging", claimed_at=iso(now_utc())))
    assert judge.release_stale_triage_claims() == 0
    assert db.one(db.news_items.select())["status"] == "triaging"
