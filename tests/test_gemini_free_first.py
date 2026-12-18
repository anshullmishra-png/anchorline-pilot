"""The free-tier Gemini key is tried first; the paid key takes over for a model only when the free one is refused.

Free calls are logged at $0 under "<model> (free tier)". A per-minute limit moves the model to the paid key for about
a minute, a per-day limit until Pacific midnight. The daily budget caps paid spend only.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from anchorline import db, llm
from anchorline.settings import reload
from anchorline.timeutil import now_utc, parse_iso


class Ping(BaseModel):
    answer: str


class Models:
    def __init__(self, error=None):
        self.error, self.seen = error, []

    def generate_content(self, model, contents, config):
        self.seen.append(model)
        if self.error:
            raise RuntimeError(self.error)
        um = SimpleNamespace(prompt_token_count=1_000_000, candidates_token_count=0, thoughts_token_count=0)
        return SimpleNamespace(parsed=Ping(answer="OK"), text='{"answer":"OK"}', usage_metadata=um)


PER_MINUTE = "429 RESOURCE_EXHAUSTED. quotaId: GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
PER_DAY = "429 RESOURCE_EXHAUSTED. quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"
MODEL = "gemini-3.5-flash-lite"


@pytest.fixture()
def keys(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "paid")
    monkeypatch.setenv("GEMINI_FREE_API_KEY", "free")
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'t.db'}")
    llm._unavailable.clear(); llm._thinking_disabled.clear()

    def use(free_error=None):
        free, paid = Models(free_error), Models()
        monkeypatch.setattr(llm, "_free_client", SimpleNamespace(models=free))
        monkeypatch.setattr(llm, "_client", SimpleNamespace(models=paid))
        return free, paid
    yield use
    monkeypatch.setattr(llm, "_free_client", None)
    monkeypatch.setattr(llm, "_client", None)


def last_call():
    return db.one(db.llm_calls.select().order_by(db.llm_calls.c.id.desc()).limit(1))


def test_free_key_first_logged_at_zero(keys):
    free, paid = keys()
    out, cost = llm.call_json("t", "fast", "s", "u", Ping)
    assert out.answer == "OK" and cost == 0 and free.seen == [MODEL] and paid.seen == []
    assert last_call()["model"] == f"{MODEL} (free tier)" and last_call()["cost_usd"] == 0


def test_per_minute_limit_moves_to_paid_for_about_a_minute(keys):
    free, paid = keys(PER_MINUTE)
    out, cost = llm.call_json("t", "fast", "s", "u", Ping)
    assert out.answer == "OK" and cost > 0 and free.seen == [MODEL] and paid.seen == [MODEL]
    until = parse_iso(db.kv_get(f"gemini_free_off_until:{MODEL}"))
    assert timedelta(seconds=30) < until - now_utc() < timedelta(minutes=2)
    free.error = None
    llm.call_json("t", "fast", "s", "u", Ping)          # still inside the minute: straight to paid
    assert free.seen == [MODEL] and paid.seen == [MODEL, MODEL]


def test_per_day_limit_waits_for_pacific_midnight(keys):
    keys(PER_DAY)
    llm.call_json("t", "fast", "s", "u", Ping)
    until = parse_iso(db.kv_get(f"gemini_free_off_until:{MODEL}"))
    assert until - now_utc() > timedelta(minutes=2)
    assert until.astimezone(__import__("zoneinfo").ZoneInfo("America/Los_Angeles")).strftime("%H:%M") == "00:01"


@pytest.mark.parametrize("error", [
    "503 UNAVAILABLE. This model is currently experiencing high demand.",
    "500 INTERNAL", "400 API_KEY_INVALID"])
def test_other_refusals_are_not_a_lockout(keys, error):
    """Only a free-tier limit moves a model to the paid key for a while. An overload sends one call to paid."""
    free, paid = keys(error)
    out, cost = llm.call_json("t", "fast", "s", "u", Ping)
    assert out.answer == "OK" and paid.seen == [MODEL]                     # this call: paid, not lost
    assert db.kv_get(f"gemini_free_off_until:{MODEL}") is None           # no lockout stored
    free.error = None
    llm.call_json("t", "fast", "s", "u", Ping)
    assert free.seen == [MODEL, MODEL] and paid.seen == [MODEL]            # next call: free again


def test_free_key_used_again_once_the_quota_resets(keys):
    free, paid = keys()
    db.kv_set(f"gemini_free_off_until:{MODEL}", (now_utc() - timedelta(seconds=1)).isoformat())
    llm.call_json("t", "fast", "s", "u", Ping)
    assert free.seen == [MODEL] and paid.seen == []


def test_budget_caps_paid_spend_only(keys, monkeypatch):
    monkeypatch.setattr(llm, "spend_today", lambda: 999.0)
    free, paid = keys()
    assert llm.call_json("t", "fast", "s", "u", Ping)[0].answer == "OK"   # free: still allowed
    free.error = PER_MINUTE
    with pytest.raises(llm.BudgetExceeded):                                # paid: capped
        llm.call_json("t", "fast", "s", "u", Ping)
    assert paid.seen == []


def test_without_a_free_key_only_the_paid_key_is_used(keys, monkeypatch):
    monkeypatch.delenv("GEMINI_FREE_API_KEY")
    reload()
    free, paid = keys()
    llm.call_json("t", "fast", "s", "u", Ping)
    assert free.seen == [] and paid.seen == [MODEL]
