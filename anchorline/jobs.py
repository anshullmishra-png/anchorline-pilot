"""The two scheduled ticks. Both are safe to run concurrently or twice (claims + idempotent orders).

fast tick (every 2 min):  inbox -> reconcile -> exits/guards -> entries -> snapshot -> report
think tick (every 3 min): ingest news -> fetch filings -> triage -> analyse what time is left
analyse tick (every 2 min): analyse the newest candidates, several in parallel

AI work (triage, analysis, the weekly theme) runs only while the market is open: off-hours ideas cannot be bought
until the next session anyway, and the schedulers tick around the clock. Off-hours, think still collects news (free)
and both jobs still check in, so the watchdogs see a healthy system and send no alerts. AI_OFF_HOURS=true restores
around-the-clock analysis. The fast tick (inbox, daily report, end-of-day snapshot) is unchanged.
"""
from __future__ import annotations

import time
import traceback
from datetime import time as dtime

from sqlalchemy import insert, select, update

from . import db
from .settings import settings
from .timeutil import at_et, iso, now_et, now_utc


def _budget_notice(e: Exception) -> None:
    """The daily AI spend cap is a planned stop, not a failure: one notice a day, never an error."""
    if db.claim(f"budget:{now_et().date()}"):
        db.log_event("warn", "llm_budget", f"{e}: no new AI work today (exits, guards and reports continue)")


def _step(results: dict, name: str, fn, *args):
    from . import llm

    try:
        results[name] = fn(*args)
    except llm.BudgetExceeded as e:  # not "ERROR": the run is healthy, it just has no AI budget left today
        results[name] = f"skipped: {e}"
        _budget_notice(e)
    except Exception as e:  # one failing step never blocks the others
        results[name] = f"ERROR {e.__class__.__name__}: {e}"
        db.log_event("error", f"step_{name}", f"{e}\n{traceback.format_exc()[-1500:]}")


def _ai_allowed(alp) -> bool:
    """True while the market is open (the broker's clock, so holidays count), or always with AI_OFF_HOURS=true.
    If the clock cannot be read, no AI is spent: nothing could be bought then anyway."""
    if settings().ai_off_hours:
        return True
    try:
        return bool(alp.clock().get("is_open"))
    except Exception:
        return False


def _record(job: str, started: str, results: dict) -> None:
    ok = not any(isinstance(v, str) and v.startswith("ERROR") for v in results.values())
    db.run(insert(db.job_runs).values(job=job, started_at=started, finished_at=iso(now_utc()), ok=ok,
                                      detail=str(results)[:4000]))
    db.kv_set(f"heartbeat:{job}", iso(now_utc()))


def fast_tick() -> dict:
    from . import conditions as cmod
    from . import execution, inbox, report
    from .alpaca import Alpaca

    started = iso(now_utc())
    t0 = time.time()
    res: dict = {}
    _step(res, "inbox", inbox.process_inbox)
    try:
        alp = Alpaca()
        clock = alp.clock()
    except Exception as e:
        res["broker"] = f"ERROR {e}"
        db.log_event("error", "broker_unreachable", str(e))
        _record("fast", started, res)
        return res
    now = now_et()
    if clock.get("is_open"):
        _step(res, "reconcile", execution.reconcile, alp)
        _step(res, "exits", execution.exits_and_guards, alp)
        _step(res, "entries", execution.enter_pending, alp)
    elif now.time() >= dtime(16, 5) and now.weekday() < 5:
        _step(res, "reconcile", execution.reconcile, alp)
        if db.claim(f"snapshot:{now.date()}"):
            _step(res, "snapshot", execution.snapshot_eod, alp)
    # evening report (before the 20:00 IST open), exactly once per day
    _, cond = cmod.current()
    kind = report.report_kind_for(now.date())
    if kind and now >= at_et(now.date(), cond.report_time_et):
        name = f"report:{now.date()}"
        if db.claim(name):
            try:
                res["report"] = report.send_report(kind)
            except Exception as e:
                db.release(name)  # retry next tick
                res["report"] = f"ERROR {e}"
                db.log_event("error", "report_failed", str(e))
    from . import watchdog

    _step(res, "watchdog", watchdog.check_jobs)
    # permanent copies of the news behind trades; only when the tick has time to spare
    if time.time() - t0 < 12:
        from . import news

        _step(res, "archive", news.archive_trades, time.time() + 47)
    _record("fast", started, res)
    return res


def think_tick() -> dict:
    from . import judge, llm, news, weekly
    from .alpaca import Alpaca

    s = settings()
    t0 = time.time()
    deadline = t0 + s.tick_budget_seconds
    started = iso(now_utc())
    res: dict = {}
    try:
        alp = Alpaca()
    except Exception as e:
        res["broker"] = f"ERROR {e}"
        _record("think", started, res)
        return res
    _step(res, "ingest_alpaca", news.ingest_alpaca, alp, 6, t0 + 20)  # at most ~20 s of news per tick
    _step(res, "ingest_edgar", news.ingest_edgar)
    if time.time() < deadline - 10:
        _step(res, "enrich_edgar", news.enrich_edgar)
    if not _ai_allowed(alp):
        res["ai"] = "skipped: market closed (news collected, no AI calls)"
        res["seconds"] = round(time.time() - t0, 1)
        _record("think", started, res)
        return res
    _step(res, "weekly_theme", weekly.ensure_theme)  # once per ISO week; sets the watchlist
    try:
        if time.time() < deadline - 15:
            pre: dict = {}
            _step(res, "triage", judge.triage_pending, deadline, 2, pre, alp)
            res["precheck"] = pre   # how many items each market check removed before any model call
        res["analyse"] = judge.analyse_candidates(alp, deadline)
    except llm.BudgetExceeded as e:
        res["budget"] = str(e)
        _budget_notice(e)
    except Exception as e:
        res["analyse"] = f"ERROR {e}"
        db.log_event("error", "step_analyse", str(e))
    res["seconds"] = round(time.time() - t0, 1)
    _record("think", started, res)
    return res


def analyse_tick(workers: int = 4) -> dict:
    """Thesis + verification for the newest candidates. Separate from think so triage never starves it."""
    from . import judge, llm
    from .alpaca import Alpaca

    s = settings()
    t0 = time.time()
    deadline = t0 + s.tick_budget_seconds
    started = iso(now_utc())
    res: dict = {}
    try:
        alp = Alpaca()
    except Exception as e:
        res["broker"] = f"ERROR {e}"
        _record("analyse", started, res)
        return res
    if not _ai_allowed(alp):
        res["ai"] = "skipped: market closed (no AI calls)"
        _record("analyse", started, res)
        return res
    try:
        # Screening (triage) used to run only at the end of the think tick, which news reading often filled,
        # so nothing got screened. Here: when no screened idea is waiting, screen first, then analyse.
        rc: dict = {}
        res["recheck"] = {"requeued": judge.recheck_after_bar_change(rc), **rc}
        if not db.one(select(db.news_items.c.id).where(db.news_items.c.status == "candidate").limit(1)):
            res["triage"] = judge.triage_pending(deadline)
        res["analyse"] = judge.analyse_candidates(alp, deadline, workers=workers)
    except llm.BudgetExceeded as e:
        res["budget"] = str(e)
        _budget_notice(e)
    except Exception as e:
        res["analyse"] = f"ERROR {e}"
        db.log_event("error", "step_analyse", str(e))
    res["seconds"] = round(time.time() - t0, 1)
    _record("analyse", started, res)
    return res
