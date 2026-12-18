"""End-to-end trade lifecycle against a fake broker and a fake model (no network).

news candidate -> thesis -> code verification -> proposal -> risk check -> bracket order -> fill
-> 3-session time exit -> close -> P&L vs SPY -> source-trust update.
"""
import itertools
import json
import time
from datetime import date, datetime, timedelta

import pytest

from anchorline import db, execution, judge, learning, weekly
from anchorline.prompts import AdvocateOut, Scores, ThesisOut, WatchItem, WeeklyThemeOut
from anchorline.settings import reload
from anchorline.timeutil import ET, iso, now_utc, weekday_sessions

ARTICLE = ("Acme Industrial Corp today raised its full-year 2026 revenue guidance to $4.2 billion, up from $3.9 billion. "
           "The company cited stronger aerospace orders and said demand remained robust into the fourth quarter. " * 3)


class FakeAlpaca:
    def __init__(self):
        self.orders_ = {}
        self.pos = {}
        self.cash = 100_000.0
        self.ids = itertools.count(1)

    # account
    def account(self):
        eq = self.cash + sum(p["qty"] * p["px"] for p in self.pos.values())
        return {"equity": str(eq), "cash": str(self.cash), "last_equity": "100000", "account_number": "PA-FAKE"}

    def positions(self):
        return [{"symbol": s, "market_value": str(p["qty"] * p["px"]), "unrealized_pl": "0", "unrealized_plpc": "0",
                 "qty": str(p["qty"])} for s, p in self.pos.items()]

    def calendar(self, start, end):
        return weekday_sessions(start, end)

    def clock(self):
        return {"is_open": True}

    # data
    def asset(self, s):
        return {"tradable": True, "exchange": "NYSE", "name": "Acme Industrial Corp"}

    def snapshots(self, syms):
        return {s: {"latestTrade": {"p": 51.0}, "latestQuote": {"ap": 51.02}, "dailyBar": {"o": 50.6, "c": 51.0, "v": 1e5}}
                for s in syms}

    def daily_bars(self, s, days=35):
        start = date(2026, 11, 1)
        return [{"t": (start + timedelta(days=i)).isoformat() + "T05:00:00Z", "c": 50.0, "v": 2_000_000}
                for i in range(25)]

    def intraday_bars(self, s, start, end, timeframe="5Min"):
        return [{"t": iso(start), "c": 600.0}, {"t": iso(end - timedelta(minutes=1)), "c": 603.0}]

    def news_for_symbol(self, s, start, limit=20):
        return []

    # orders
    def order_by_client_id(self, cid):
        return next((o for o in self.orders_.values() if o["client_order_id"] == cid), None)

    def submit_bracket_buy(self, symbol, qty, limit_px, stop_px, target_px, client_order_id):
        assert self.order_by_client_id(client_order_id) is None, "duplicate client_order_id"
        oid = f"o{next(self.ids)}"
        self.orders_[oid] = {"id": oid, "client_order_id": client_order_id, "symbol": symbol, "qty": str(qty),
                             "filled_qty": "0", "side": "buy", "status": "new", "limit_price": str(limit_px),
                             "legs": [{"id": oid + "tp", "side": "sell", "type": "limit", "status": "held"},
                                      {"id": oid + "sl", "side": "sell", "type": "stop", "status": "held"}]}
        return self.orders_[oid]

    def fill(self, oid, px, at):
        o = self.orders_[oid]
        o.update(status="filled", filled_qty=o["qty"], filled_avg_price=str(px), filled_at=at)
        self.pos[o["symbol"]] = {"qty": int(o["qty"]), "px": px}
        self.cash -= int(o["qty"]) * px

    def order(self, oid, nested=True):
        return self.orders_[oid]

    def orders(self, status="open", symbols=None, after=None, nested=False, limit=200):
        out = [o for o in self.orders_.values() if (symbols is None or o["symbol"] in symbols)]
        if status == "open":
            return [o for o in out if o["status"] in ("new", "accepted")]
        return [o for o in out if o["status"] == "filled"]

    def cancel_order(self, oid):
        if oid in self.orders_ and self.orders_[oid]["status"] in ("new", "accepted"):
            self.orders_[oid]["status"] = "canceled"

    def close_position(self, symbol):
        p = self.pos.pop(symbol)
        self.cash += p["qty"] * 53.0
        oid = f"o{next(self.ids)}"
        self.orders_[oid] = {"id": oid, "client_order_id": oid, "symbol": symbol, "qty": str(p["qty"]),
                             "filled_qty": str(p["qty"]), "side": "sell", "status": "filled",
                             "filled_avg_price": "53.0", "filled_at": "2026-12-16T20:31:00Z", "limit_price": None}
        return self.orders_[oid]


def fake_thesis(*args, **kw):
    return ThesisOut(
        ticker="ACME", company="Acme Industrial Corp", sector="Industrials", event_type="guidance_raise",
        direction="up", event_summary="it raised full-year revenue guidance 8% above prior",
        quote="Acme Industrial Corp today raised its full-year 2026 revenue guidance to $4.2 billion",
        thesis="Guidance raised well above consensus; post-announcement drift likely. Risk: macro sell-off.",
        scores=Scores(materiality=20, materiality_why="8% raise", surprise=15, surprise_why="above consensus",
                      source_quality=12, source_quality_why="company release", mechanism=12, mechanism_why="drift",
                      price_volume=11, price_volume_why="proportionate", risk_penalty=-2, risk_penalty_why="macro"),
        risk_flags=[], violates_condition=False, violation_note=""), 0.01


ADVOCATE_VERDICT = {"verdict": "proceed"}


def fake_llm(purpose, kind, system, user, schema, **kw):
    """Answer by output schema, like the real model would."""
    if schema is WeeklyThemeOut:
        return WeeklyThemeOut(theme="Guidance raises in aerospace", rationale="Headlines show raised guidance.",
                              watchlist=[WatchItem(ticker="acme", why="Acme raised guidance.")]), 0.01
    if schema is AdvocateOut:
        return AdvocateOut(case_for="Guidance raise is specific and sourced.",
                           case_against="Macro risk could reverse it.", verdict=ADVOCATE_VERDICT["verdict"]), 0.01
    return fake_thesis()


MONDAY = date(2026, 12, 14)


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("PILOT_START", "2026-12-14")
    monkeypatch.setenv("PILOT_END", "2026-12-18")
    monkeypatch.setenv("TRADING_ENABLED", "true")
    reload()
    db.use_engine("sqlite:///:memory:")
    monkeypatch.setattr(judge.llm, "call_json", fake_llm)
    monkeypatch.setattr(judge, "check_url", lambda url: (True, "200"))
    monkeypatch.setattr(judge.companyinfo, "profile", lambda t: {"sector": "Industrials", "sic": "3720",
                                                                 "is_fund": False, "shares_outstanding": 5e8})
    monkeypatch.setattr(weekly, "now_et", lambda: at(MONDAY, 9, 0))
    db.kv_set(f"theme:{weekly.week_key(MONDAY)}",
              {"theme": "Guidance raises in aerospace", "rationale": "x", "watchlist": ["ACME"]})
    return FakeAlpaca()


def at(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def test_full_trade_lifecycle(env, monkeypatch):
    alp = env
    db.try_insert(db.news_items, {"id": "alp:1", "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": "https://example.com/a",
                                  "symbols": json.dumps(["ACME"]), "published_at": iso(datetime.now(ET)),
                                  "content": ARTICLE, "content_hash": "h1", "status": "candidate", "ticker": "ACME",
                                  "event_type": "guidance_raise", "attempts": 0})
    stats = judge.analyse_candidates(alp, time.time() + 100)
    assert stats["proposed"] == 1, stats
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "proposed" and t["score_total"] == 68 and "Link: https://example.com/a" in t["reason_text"]

    # entry at 10:00 ET Monday of the pilot
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 14), 10, 0))
    assert execution.enter_pending(alp)["submitted"] == 1
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "submitted" and t["size_pct"] <= 8 and t["qty"] * t["limit_px"] <= 10_000
    assert execution.enter_pending(alp)["submitted"] == 0  # idempotent: nothing left to submit

    alp.fill(t["entry_order_id"], 51.1, "2026-12-14T15:05:00Z")
    execution.reconcile(alp)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "open" and t["exit_deadline"] == "2026-12-16"

    # Tuesday: nothing to sell yet
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 15), 15, 45))
    assert execution.exits_and_guards(alp)["exits"] == 0
    # Wednesday 15:31 ET: third session -> time exit
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 16), 15, 31))
    assert execution.exits_and_guards(alp)["exits"] == 1
    execution.reconcile(alp)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "closed" and t["exit_reason"] == "time_limit"
    assert t["pnl_usd"] == pytest.approx((53.0 - 51.1) * t["qty"], abs=0.01)
    assert t["abnormal_ret_pct"] == pytest.approx(t["ret_pct"] - 0.5, abs=0.01)
    assert t["trust_updated"]
    assert learning.trust_for("benzinga") > 0.5  # beat SPY -> trust up


def test_fake_quote_is_rejected(env, monkeypatch):
    def bad(*a, **k):
        out, c = fake_thesis()
        out.quote = "Acme Industrial Corp today tripled its full-year revenue guidance to $12 billion"
        return out, c
    monkeypatch.setattr(judge.llm, "call_json", bad)
    db.try_insert(db.news_items, {"id": "alp:2", "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": "https://example.com/b",
                                  "symbols": json.dumps(["ACME"]), "published_at": iso(datetime.now(ET)),
                                  "content": ARTICLE, "content_hash": "h2", "status": "candidate", "ticker": "ACME",
                                  "event_type": "guidance_raise", "attempts": 0})
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "rejected" and "verbatim" in t["reject_reason"]


def test_untracked_position_is_closed(env, monkeypatch):
    env.pos["ROGUE"] = {"qty": 10, "px": 100.0}
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 14), 11, 0))
    execution.exits_and_guards(env)
    assert "ROGUE" not in env.pos


# --- weekly watchlist and devil's advocate ----------------------------------

def _candidate(news_id, url, content_hash):
    db.try_insert(db.news_items, {"id": news_id, "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": url,
                                  "symbols": json.dumps(["ACME"]), "published_at": iso(datetime.now(ET)),
                                  "content": ARTICLE, "content_hash": content_hash, "status": "candidate",
                                  "ticker": "ACME", "event_type": "guidance_raise", "attempts": 0})


def test_ticker_off_this_weeks_watchlist_is_bought_flagged_higher_risk(env):
    db.kv_set(f"theme:{weekly.week_key(MONDAY)}",
              {"theme": "Oil costs", "rationale": "x", "watchlist": ["BETA"]})
    _candidate("alp:10", "https://example.com/c", "h10")
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    # the fake thesis scores 68: enough on the list (65), under the off-list bar (70) but above the floor (50)
    assert t["status"] == "proposed"
    assert t["reason_text"].startswith("HIGHER RISK: score 68 is under the usual bar of 70")
    assert "half the normal size" in t["reason_text"]


def test_off_list_idea_still_trades_when_it_clears_the_higher_bar(env, monkeypatch):
    monkeypatch.setattr(weekly, "OFF_LIST_EXTRA_SCORE", 3)  # bar 68 = the fake thesis score
    db.kv_set(f"theme:{weekly.week_key(MONDAY)}",
              {"theme": "Oil costs", "rationale": "x", "watchlist": ["BETA"]})
    _candidate("alp:15", "https://example.com/h", "h15")
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "proposed" and "off the watchlist; bar 68" in t["reason_text"]


def test_no_theme_yet_means_every_idea_is_flagged_higher_risk(env):
    db.run(db.kv.delete().where(db.kv.c.key == f"theme:{weekly.week_key(MONDAY)}"))
    _candidate("alp:11", "https://example.com/d", "h11")
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    # no theme: the bar is 70, the fake thesis scores 68, so it is bought at half size and flagged
    assert t["status"] == "proposed" and t["reason_text"].startswith("HIGHER RISK:")


def test_idea_below_the_floor_is_still_rejected(env, monkeypatch):
    def low(*a, **k):
        out, c = fake_thesis()
        out.scores = out.scores.model_copy(update={"materiality": 12, "surprise": 10, "source_quality": 10,
                                                   "mechanism": 8, "price_volume": 5, "risk_penalty": 0})
        return out, c
    monkeypatch.setattr(judge.llm, "call_json", low)
    _candidate("alp:17", "https://example.com/j", "h17")
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "rejected" and t["stage"] == "score"
    assert "below the floor 50" in t["reject_reason"]
    assert t["bar_at_reject"] == 65   # the bar it was judged against is recorded for the re-check


def test_devils_advocate_can_stop_a_trade(env, monkeypatch):
    monkeypatch.setitem(ADVOCATE_VERDICT, "verdict", "reject")
    _candidate("alp:12", "https://example.com/e", "h12")
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "rejected" and t["stage"] == "advocate"
    assert "the case against was as strong as the case for" in t["reject_reason"]


def test_proposal_carries_theme_and_advocate_case(env):
    _candidate("alp:13", "https://example.com/f", "h13")
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "proposed"
    assert "Weekly theme: Guidance raises in aerospace (on the watchlist; bar 65)" in t["reason_text"]
    assert "Second check (an AI asked to argue against the trade, by gemini/" in t["reason_text"]
    assert "SAME model family" in t["reason_text"]  # no Mistral/OpenAI key in tests: labelled honestly and "Verdict: proceed" in t["reason_text"]


def test_watchlist_cleaning_and_week_key():
    assert weekly.clean_watchlist([" acme ", "ACME", "bad ticker!", "BRK.B", "x"] + [f"T{i}" for i in range(20)])[:3] == [
        "ACME", "BRK.B", "X"]
    assert len(weekly.clean_watchlist([f"Z{chr(65 + i)}" for i in range(20)])) == 10
    assert weekly.week_key(MONDAY) == "2026-W51"


def test_theme_stores_a_reason_per_ticker(env):
    db.run(db.kv.delete().where(db.kv.c.key == f"theme:{weekly.week_key(MONDAY)}"))
    _candidate("alp:14", "https://example.com/g", "h14")
    assert weekly.ensure_theme() == "set"
    th = weekly.current_theme()
    assert th["watchlist"] == ["ACME"] and th["why"] == {"ACME": "Acme raised guidance."}
    assert weekly.ensure_theme() == "exists"


def test_news_links_get_a_permanent_copy_with_retries(env, monkeypatch):
    from anchorline import news
    from anchorline.report import gather
    db.try_insert(db.trades, dict(id="T-OK", ticker="ACME", status="open", source_url="https://example.com/a", created_at=iso(datetime.now(ET))))
    db.try_insert(db.trades, dict(id="T-REJ", ticker="BETA", status="rejected", source_url="https://example.com/b", created_at=iso(datetime.now(ET))))
    calls = []
    monkeypatch.setattr(news, "archive_url", lambda u: calls.append(u) or None)  # archive is down
    for _ in range(news.ARCHIVE_TRIES + 1):
        news.archive_trades(time.time() + 100)
    assert calls == ["https://example.com/a"] * news.ARCHIVE_TRIES  # rejected ideas skipped; gives up after 3 tries
    db.kv_set("archive:T-OK", {"url": None, "tries": 1})
    monkeypatch.setattr(news, "archive_url", lambda u: "https://web.archive.org/web/2026/" + u)
    assert news.archive_trades(time.time() + 100)["saved"] == 1
    t = next(x for x in gather(since_hours=24)["trades"] if x["id"] == "T-OK")
    assert t["archive_url"] == "https://web.archive.org/web/2026/https://example.com/a"


def test_watchdog_emails_once_an_hour_when_a_job_goes_quiet(env, monkeypatch):
    from datetime import timedelta
    from anchorline import mailer, watchdog
    from anchorline.timeutil import now_utc
    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, text, **kw: sent.append((to, subject, text)))
    db.kv_set("heartbeat:think", iso(now_utc() - timedelta(minutes=40)))
    db.kv_set("heartbeat:analyse", iso(now_utc() - timedelta(minutes=1)))
    r = watchdog.check_jobs()
    assert r["stale"] == {"think": 40} and r["alerted"] and len(sent) == 1
    assert "think job (reading news) has not run for 40 minutes" in sent[0][2] and "stop-loss" in sent[0][2]
    assert watchdog.check_jobs()["alerted"] is False and len(sent) == 1  # quiet for the rest of the hour
    db.kv_set("heartbeat:think", iso(now_utc()))
    assert watchdog.check_jobs() == {"stale": {}, "alerted": False}


def test_repeat_story_about_the_same_company_is_skipped(env):
    _candidate("alp:20", "https://example.com/g", "h20")
    judge.analyse_candidates(env, time.time() + 100)
    _candidate("alp:21", "https://example.com/h", "h21")  # same company, another outlet
    judge.analyse_candidates(env, time.time() + 100)
    rows = sorted(db.rows(db.trades.select()), key=lambda r: r["created_at"])
    assert len(rows) == 2 and "repeat story" in (rows[1]["reject_reason"] or "")


def test_slow_news_link_is_retried_before_rejecting(env, monkeypatch):
    alp = env
    monkeypatch.setattr(judge, "check_url", lambda url: (False, "unreachable: ReadTimeout"))
    db.try_insert(db.news_items, {"id": "alp:9", "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": "https://example.com/slow",
                                  "symbols": json.dumps(["ACME"]), "published_at": iso(datetime.now(ET)),
                                  "content": ARTICLE, "content_hash": "h9", "status": "candidate", "ticker": "ACME",
                                  "event_type": "guidance_raise", "attempts": 0})
    assert judge.analyse_candidates(alp, time.time() + 100)["retry"] == 1
    assert not db.rows(db.trades.select())  # no rejection recorded on a first timeout
    n = db.one(db.news_items.select().where(db.news_items.c.id == "alp:9"))
    assert n["status"] == "candidate" and n["attempts"] == 1


def _score_rejection(tid: str, score: int, bar: int | None, ticker: str = "ACME") -> None:
    """A trade the pipeline rejected on score, as the judge writes it (news item included)."""
    db.try_insert(db.news_items, {"id": f"alp:{tid}", "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": "https://example.com/z",
                                  "symbols": json.dumps([ticker]), "published_at": iso(datetime.now(ET)),
                                  "content": ARTICLE, "content_hash": tid, "status": "analysed", "ticker": ticker,
                                  "event_type": "guidance_raise", "attempts": 0})
    db.try_insert(db.trades, dict(id=tid, news_id=f"alp:{tid}", ticker=ticker, source_name="benzinga",
                                  source_url="https://example.com/z", published_at=iso(datetime.now(ET)),
                                  status="rejected", stage="score", score_total=score, bar_at_reject=bar,
                                  reject_reason=f"score {score} below the floor 50 (usual bar {bar})",
                                  created_at=iso(now_utc()), updated_at=iso(now_utc())))


def test_recheck_leaves_ideas_alone_when_the_bar_has_not_changed(env):
    _score_rejection("T-same", score=60, bar=65)   # judged under the bar in force now
    rc: dict = {}
    assert judge.recheck_after_bar_change(rc) == 0
    assert rc["checked"] == 1
    assert db.rows(db.trades.select())[0]["status"] == "rejected"


def test_recheck_requeues_when_the_bar_has_come_down(env):
    _score_rejection("T-old", score=60, bar=75)    # rejected when the bar was 75; it is 65 now
    assert judge.recheck_after_bar_change() == 1
    row = db.rows(db.trades.select())[0]
    assert row["status"] == "superseded" and "bar of 75" in row["reject_reason"]
    news = db.one(db.news_items.select().where(db.news_items.c.id == "alp:T-old"))
    assert news["status"] == "candidate" and news["attempts"] == 0


def test_recheck_never_requeues_twice_for_the_same_bar(env):
    _score_rejection("T-old", score=60, bar=75)
    assert judge.recheck_after_bar_change() == 1
    # the re-run is rejected again, now judged under today's bar: the bar has not moved since, so it stays put
    _score_rejection("T-again", score=60, bar=65)
    assert judge.recheck_after_bar_change() == 0
    assert db.one(db.trades.select().where(db.trades.c.id == "T-again"))["status"] == "rejected"


def test_recheck_leaves_rejections_with_no_recorded_bar_alone(env):
    _score_rejection("T-legacy", score=60, bar=None)   # judged before the bar was recorded
    rc: dict = {}
    assert judge.recheck_after_bar_change(rc) == 0
    assert rc["no_recorded_bar"] == 1


def test_recheck_does_not_requeue_an_idea_still_under_the_floor(env):
    _score_rejection("T-low", score=45, bar=75)     # the bar fell to 65, but 45 is still under the floor of 50
    assert judge.recheck_after_bar_change() == 0


def test_recheck_is_capped_per_tick(env):
    for i in range(judge.REQUEUE_MAX_PER_TICK + 5):
        _score_rejection(f"T-cap{i:02d}", score=60, bar=75)
    assert judge.recheck_after_bar_change() == judge.REQUEUE_MAX_PER_TICK


def test_higher_risk_trade_is_bought_at_half_size_and_flagged_in_the_report(env, monkeypatch):
    from anchorline import report
    db.kv_set(f"theme:{weekly.week_key(MONDAY)}",
              {"theme": "Oil costs", "rationale": "x", "watchlist": ["BETA"]})
    _candidate("alp:16", "https://example.com/i", "h16")
    judge.analyse_candidates(env, time.time() + 100)
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 14), 10, 0))
    assert execution.enter_pending(env)["submitted"] == 1
    t = db.rows(db.trades.select())[0]
    assert t["size_pct"] < 3      # a normal 68-score buy is about 4-5% of the portfolio
    env.fill(t["entry_order_id"], 51.1, "2026-12-14T15:05:00Z")
    execution.reconcile(env)
    monkeypatch.setattr(report, "_alp", lambda: env)
    _, body = report.build_report("daily")
    assert "RISK FLAG: 1 trade(s) bought under" in body and "[HIGHER RISK, half size]" in body
