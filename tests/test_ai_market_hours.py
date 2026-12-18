"""AI work runs only while the market is open; off-hours the jobs collect news and check in, with no AI calls.

The schedulers tick around the clock. Before this, two thirds of the Gemini spend fell while the market was shut, on
ideas that could not be bought until the next session. The heartbeats must stay fresh off-hours, or the watchdogs
would read the quiet as an outage, start the backup scheduler and email the committee.
"""
import pytest

from anchorline import db, jobs, judge, llm, news, weekly
from anchorline.settings import reload


class Clock:
    def __init__(self, is_open):
        self.is_open = is_open

    def clock(self):
        if self.is_open is None:
            raise RuntimeError("broker down")
        return {"is_open": self.is_open}


@pytest.fixture()
def seen(monkeypatch):
    reload()
    db.use_engine("sqlite:///:memory:")
    calls = []
    monkeypatch.setattr(news, "ingest_alpaca", lambda *a: calls.append("ingest") or 0)
    monkeypatch.setattr(news, "ingest_edgar", lambda *a: calls.append("edgar") or 0)
    monkeypatch.setattr(news, "enrich_edgar", lambda *a: 0)
    monkeypatch.setattr(weekly, "ensure_theme", lambda *a: calls.append("AI:theme"))
    monkeypatch.setattr(judge, "triage_pending", lambda *a, **k: calls.append("AI:triage") or 0)
    monkeypatch.setattr(judge, "analyse_candidates", lambda *a, **k: calls.append("AI:analyse") or {})
    monkeypatch.setattr(judge, "recheck_after_bar_change", lambda *a, **k: calls.append("AI:recheck") or 0)
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: calls.append("AI:call") or (None, 0.0))
    return calls


def _use(monkeypatch, is_open):
    monkeypatch.setattr("anchorline.alpaca.Alpaca", lambda: Clock(is_open))


@pytest.mark.parametrize("is_open", [False, None])   # closed, or the clock cannot be read
def test_off_hours_collects_news_and_checks_in_without_ai(monkeypatch, seen, is_open):
    _use(monkeypatch, is_open)
    think, analyse = jobs.think_tick(), jobs.analyse_tick()
    assert "ingest" in seen and "edgar" in seen
    assert not [c for c in seen if c.startswith("AI:")]
    assert think["ai"].startswith("skipped") and analyse["ai"].startswith("skipped")
    assert db.kv_get("heartbeat:think") and db.kv_get("heartbeat:analyse")   # watchdogs see a healthy system


def test_market_open_runs_the_ai_work(monkeypatch, seen):
    _use(monkeypatch, True)
    jobs.think_tick()
    jobs.analyse_tick()
    assert {"AI:theme", "AI:analyse"} <= set(seen)


def test_ai_off_hours_setting_restores_around_the_clock_analysis(monkeypatch, seen):
    monkeypatch.setenv("AI_OFF_HOURS", "true")
    reload()
    _use(monkeypatch, False)
    jobs.analyse_tick()
    assert "AI:analyse" in seen
