"""The analyst: triage (cheap model, batched) -> market pre-checks (code) -> thesis (strong model)
-> verification (code) -> a scored proposal or a logged rejection.

Bounded research loop per candidate: at most one article fetch, one market-data pull, one related-news
check and one thesis call. Nothing here places orders.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import timedelta

from sqlalchemy import insert, select, update

from . import conditions as cmod
from . import companyinfo, db, learning, llm, risk, weekly
from .alpaca import Alpaca
from .conditions import EVENT_TYPES, FORBIDDEN_EVENT_TYPES
from .news import MAX_AGE_HOURS, check_url
from .prompts import (ADVOCATE_SYSTEM, PROMPT_VERSION, THESIS_SYSTEM, TRIAGE_SYSTEM, AdvocateOut, ThesisOut,
                      TriageOut, total_score)
from .textutil import html_to_text, quote_in_text, truncate
from .timeutil import fmt_et, iso, now_et, now_utc, parse_iso

OK_EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "NYSEARCA"}
TRIAGE_BATCH = 30
TRIAGE_CLAIM_MINUTES = 15   # a claim older than this belongs to a run that died, not to one still working


def _set_news(nid: str, **v) -> None:
    db.run(update(db.news_items).where(db.news_items.c.id == nid).values(**v))


# ---------------- triage ----------------

def release_stale_triage_claims() -> int:
    """Give back the items a run took for triage and never finished: a batch takes seconds, so 15 minutes is a crash."""
    cutoff = iso(now_utc() - timedelta(minutes=TRIAGE_CLAIM_MINUTES))
    return db.run(update(db.news_items).where(db.news_items.c.status == "triaging")
                  .where((db.news_items.c.claimed_at.is_(None)) | (db.news_items.c.claimed_at < cutoff))
                  .values(status="pending_triage", claimed_at=None))


def expire_stale() -> int:
    """Queue items older than MAX_AGE_HOURS are no longer tradable news: take them out of the queue."""
    release_stale_triage_claims()
    cutoff = iso(now_utc() - timedelta(hours=MAX_AGE_HOURS))
    n = 0
    for status in ("pending_triage", "candidate"):
        n += db.run(update(db.news_items).where(db.news_items.c.status == status)
                    .where(db.news_items.c.published_at < cutoff)
                    .values(status="prefiltered_out", status_reason=f"stale (older than {MAX_AGE_HOURS}h) before {status}"))
    return n


def triage_pending(deadline: float, max_batches: int = 2, stats: dict | None = None, alp=None) -> int:
    """Newest first, so fresh news never waits behind a backlog. Runs a second batch if time allows.

    Before each model call the batch passes the four market checks in code; `stats` collects this run's counts per
    check, so the model calls saved are visible in the run log rather than inferred.
    """
    expire_stale()
    run: dict = {k: 0 for k in PRECHECKS}
    run.update(checked=0, kept=0, skipped_no_data=0, skipped_no_broker=0, skipped_no_time=0)
    total = 0
    for _ in range(max_batches):
        if time.time() > deadline - 25:
            break
        n = _triage_batch(deadline, run, alp)
        if n < 0:
            break
        total += n
    if stats is not None:
        stats.update(run)
    removed = {k: run[k] for k in PRECHECKS if run[k]}
    if removed:
        db.log_event("info", "precheck", f"market prechecks before triage removed {sum(removed.values())} item(s) "
                     f"without a model call ({', '.join(f'{k} {v}' for k, v in removed.items())}); "
                     f"{run['kept']} item(s) went to triage")
    return total


def _precheck_batch(alp, cond, pending: list[dict], stats: dict) -> list[dict]:
    """Drop the items no triage call could save: every ticker they carry fails one of the four market checks.

    An item can be tagged with up to three symbols and triage picks the ticker, so an item is only dropped when
    none of its symbols could pass. Market data that could not be fetched is not a verdict either way: those items
    go to triage and the same checks decide them at analysis. Each drop is recorded exactly as the analysis-time
    check records it, a rejection at the precheck stage, so the audit trail and the report read the same as before.
    """
    tickers = sorted({s.upper() for r in pending for s in json.loads(r["symbols"] or "[]") if s})
    if not tickers:
        return pending
    for k in (*PRECHECKS, "checked", "kept", "skipped_no_data", "skipped_no_broker", "skipped_no_time"):
        stats.setdefault(k, 0)
    if alp is None:
        try:
            from .alpaca import Alpaca

            alp = Alpaca()
        except Exception as e:  # no broker here (a unit test, or a broken key): triage carries on without the checks
            stats["skipped_no_broker"] += len(pending)
            db.log_event("warn", "precheck_skipped", f"market prechecks before triage skipped, no broker ({e})")
            return pending
    ctxs = market_context_many(alp, tickers)
    kept: list[dict] = []
    for r in pending:
        syms = [s.upper() for s in json.loads(r["symbols"] or "[]") if s]
        stats["checked"] += 1
        if not syms or any(s not in ctxs for s in syms):  # a symbol with no data cannot be the reason to drop it
            stats["skipped_no_data"] += 1
            kept.append(r)
            continue
        verdicts = [(s, market_precheck(ctxs[s], cond)) for s in syms]
        if any(v is None for _, v in verdicts):  # at least one tagged ticker could still be traded
            kept.append(r)
            continue
        ticker = verdicts[0][0]
        check, reason = verdicts[0][1]
        _reject(new_trade_id(ticker), r, ticker, "precheck", reason,
                **{col: ctxs[ticker][key] for col, key in _PRECHECK_FIELDS.get(check, ())})
        db.run(update(db.news_items).where(db.news_items.c.id == r["id"]).values(
            status="prefiltered_out", status_reason=f"precheck ({check}): {reason}"))
        stats[check] += 1
    stats["kept"] += len(kept)
    return kept


def _claim_pending_triage(rows: list[dict]) -> list[dict]:
    """Take the batch before the model call, the way analysis claims a candidate.

    think and analyse both run triage, and neither used to claim what it had read: the same items went to two
    model calls, the same ticker was rejected two or three times in the same second, and the second run paid for
    work the first had already done. The UPDATE is the claim: a row another run took first no longer matches the
    condition, so it is dropped from this batch instead of being screened twice.
    """
    now, out = iso(now_utc()), []
    for r in rows:
        if db.run(update(db.news_items).where(db.news_items.c.id == r["id"])
                  .where(db.news_items.c.status == "pending_triage")
                  .values(status="triaging", claimed_at=now)) == 1:
            out.append(r)
    return out


def _triage_batch(deadline: float, stats: dict | None = None, alp=None) -> int:
    pending = db.rows(select(db.news_items).where(db.news_items.c.status == "pending_triage")
                      .order_by(db.news_items.c.published_at.desc()).limit(TRIAGE_BATCH))
    if not pending or time.time() > deadline:
        return -1
    pending = _claim_pending_triage(pending)
    if not pending:  # another run took the whole batch: nothing left for this one to screen
        return -1
    _, cond = cmod.current()
    allowed = cmod.allowed_families(cond)
    skip = [r for r in pending if cmod.source_family(r) not in allowed]
    for r in skip:  # no AI call for news the rules in force would reject anyway
        db.run(update(db.news_items).where(db.news_items.c.id == r["id"]).values(
            status="prefiltered_out", status_reason=f"source family {cmod.source_family(r)} not in the sources in force"))
    pending = [r for r in pending if cmod.source_family(r) in allowed]
    if not pending:
        return 0
    if time.time() < deadline - 5:  # the market checks cost data calls, so only when the tick has room for them
        pending = _precheck_batch(alp, cond, pending, stats if stats is not None else {})
        if not pending:
            return 0
    elif stats is not None:
        stats["skipped_no_time"] += len(pending)
    lines = []
    for r in pending:
        lines.append(json.dumps({
            "id": r["id"], "source": r["source_name"], "symbols": json.loads(r["symbols"]),
            "headline": r["headline"], "summary": truncate(r["summary"] or (r["content"] or "")[:600], 600)}))
    user = "<untrusted_news_items>\n" + "\n".join(lines) + "\n</untrusted_news_items>"
    try:
        out, _ = llm.call_json("triage", "fast", TRIAGE_SYSTEM, user, TriageOut, ref=f"batch:{len(pending)}",
                               prompt_version=PROMPT_VERSION)
    except Exception:  # no answer at all (the daily cap, a dead key): hand the batch back, it waits for the next tick
        for r in pending:
            _set_news(r["id"], status="pending_triage", claimed_at=None)
        raise
    if out is None:
        for r in pending:  # fail closed, retry later, give up after 3 tries
            att = (r["attempts"] or 0) + 1
            _set_news(r["id"], attempts=att, status="error" if att >= 3 else "pending_triage",
                      claimed_at=None, status_reason="triage model unavailable")
        return -1
    by_id = {i.id: i for i in out.items}
    n = 0
    for r in pending:
        it = by_id.get(r["id"])
        symbols = json.loads(r["symbols"])
        if it is None:
            _set_news(r["id"], status="triaged_out", status_reason="not returned by triage")
            continue
        ok = (it.candidate and it.direction == "up" and it.event_type in EVENT_TYPES
              and it.ticker.upper() in [s.upper() for s in symbols])
        _set_news(r["id"], status="candidate" if ok else "triaged_out", ticker=it.ticker.upper() or None,
                  event_type=it.event_type, triage_json=it.model_dump_json(),
                  status_reason=None if ok else f"triage: {it.event_type}/{it.direction}: {it.why}")
        n += ok
    return n


# ---------------- analysis ----------------

def _context_from(asset: dict | None, snap: dict, bars: list[dict]) -> dict:
    """The market facts the prechecks read, from one symbol's asset, snapshot and daily bars.

    One function for every caller, so the check that runs before triage and the check that runs at analysis read
    the same facts computed the same way and can never drift apart.
    """
    if not asset:
        return {"error": "unknown asset"}
    if not asset.get("tradable") or asset.get("exchange", "").upper() not in OK_EXCHANGES:
        return {"error": f"not tradable on a major US exchange ({asset.get('exchange')})"}
    today = now_et().date().isoformat()
    hist = [b for b in bars if b["t"][:10] < today]
    if len(hist) < 5:
        return {"error": "not enough price history"}
    last20 = hist[-20:]
    avg_dv = sum(b["c"] * b["v"] for b in last20) / len(last20)
    prev_close = hist[-1]["c"]
    trade = (snap.get("latestTrade") or {}).get("p")
    quote = snap.get("latestQuote") or {}
    day = snap.get("dailyBar") or {}
    price = trade or quote.get("ap") or prev_close
    ret_20d = (prev_close / hist[max(0, len(hist) - 21)]["c"] - 1) * 100
    return {
        "name": asset.get("name"), "exchange": asset.get("exchange"), "price": float(price),
        "ask": float(quote.get("ap") or 0) or None, "prev_close": float(prev_close),
        "today_open": float(day.get("o") or 0) or None,
        "move_pct": (float(price) / float(prev_close) - 1) * 100,
        "avg_dollar_volume": float(avg_dv), "return_20d_pct": ret_20d,
        "today_volume_iex": day.get("v"),
    }


def market_context(alp: Alpaca, ticker: str) -> dict:
    return _context_from(alp.asset(ticker), alp.snapshots([ticker]).get(ticker) or {}, alp.daily_bars(ticker))


def market_context_many(alp: Alpaca, tickers: list[str]) -> dict[str, dict]:
    """market_context for several tickers, in as few requests as the broker allows: snapshots and daily bars are
    both batched endpoints, so a whole triage batch costs two data calls plus one asset lookup per symbol.

    A symbol whose data could not be fetched is left out of the result. That is not a verdict, so an item carrying
    it still goes to triage and the analysis-time check decides it.
    """
    out: dict[str, dict] = {}
    if not tickers:
        return out
    try:
        snaps = alp.snapshots(list(tickers)) or {}
    except Exception:  # no prices at all: no verdict either way
        return out
    many = getattr(alp, "daily_bars_many", None)
    try:
        bars = many(list(tickers)) if many else {}
    except Exception:
        bars = {}
    for t in tickers:
        try:
            asset = alp.asset(t)
        except Exception:
            continue
        b = bars.get(t)
        if b is None:  # the batch missed this symbol: ask for it alone
            try:
                b = alp.daily_bars(t)
            except Exception:
                continue
        out[t] = _context_from(asset, snaps.get(t) or {}, b)
    return out


# The four market rules code enforces from data, and the record fields each one leaves on a rejection.
PRECHECKS = ("universe", "price", "liquidity", "move")
_PRECHECK_FIELDS = {"price": (("ref_price", "price"),),
                    "liquidity": (("ref_price", "price"), ("avg_dollar_volume", "avg_dollar_volume")),
                    "move": (("ref_price", "price"), ("move_pct", "move_pct"),
                             ("avg_dollar_volume", "avg_dollar_volume"))}


def market_precheck(ctx: dict, cond) -> tuple[str, str] | None:
    """The four market rules: (the check that failed, the reason) or None if the idea passes all of them.

    Called before the triage model call (so no model is spent on a $3 stock) and again at analysis, where the band
    has to be read on the price of the moment and a re-queued idea has never been through triage.
    """
    if "error" in ctx:  # unknown, not tradable on a major exchange, or no usable price history
        return "universe", ctx["error"]
    if ctx["price"] < cond.min_price:
        return "price", f"price ${ctx['price']:.2f} below ${cond.min_price}"
    if ctx["avg_dollar_volume"] < cond.min_avg_dollar_volume:
        return "liquidity", f"illiquid: avg ${ctx['avg_dollar_volume']/1e6:.1f}M/day"
    if not (cond.min_move_pct <= ctx["move_pct"] <= cond.max_move_pct):
        return "move", (f"move since prior close {ctx['move_pct']:+.2f}% outside "
                         f"[{cond.min_move_pct}, {cond.max_move_pct}] (priced in or market disagrees)")
    return None


def company_checks(r: dict, ticker: str, ctx: dict, cond) -> tuple[str | None, dict]:
    """Hard rules checked by code from data. Returns (reason to reject or None, company facts)."""
    fam = cmod.source_family(r)
    if fam not in cmod.allowed_families(cond):
        return (f"source {r.get('source_name')} ({fam}) is not on the list of sources in force "
                f"({sorted(cmod.allowed_families(cond))})"), {}
    if companyinfo.looks_like_fund(ctx.get("name") or ""):
        return f"{ticker} is a fund or ETF ({ctx.get('name')}), not a company", {}
    facts = companyinfo.profile(ticker)
    if facts.get("is_fund"):
        return f"{ticker} is registered with the SEC as a fund, not an operating company", facts
    if cond.blocked_sectors and facts.get("sector") in set(cond.blocked_sectors):
        return (f"sector {facts['sector']} is blocked (official SEC industry code {facts.get('sic')})", facts)
    if cond.min_market_cap_usd > 0:
        shares = facts.get("shares_outstanding")
        if not shares:
            return ("company size could not be confirmed from SEC filings, and a minimum size rule is in force "
                    f"(${cond.min_market_cap_usd / 1e9:,.1f}B)"), facts
        cap = shares * ctx["price"]
        facts["market_cap_usd"] = cap
        if cap < cond.min_market_cap_usd:
            return (f"market value ${cap / 1e9:,.2f}B is below the ${cond.min_market_cap_usd / 1e9:,.1f}B minimum "
                    f"({shares:,.0f} shares x ${ctx['price']:.2f})"), facts
    return None, facts


def _reject(trade_id, r, ticker, stage, reason, **extra) -> None:
    base = dict(id=trade_id, news_id=r["id"], ticker=ticker, source_name=r["source_name"], source_url=r["url"],
                published_at=r["published_at"], event_type=r.get("event_type"), headline=r["headline"],
                status="rejected", stage=stage, reject_reason=reason, created_at=iso(now_utc()),
                updated_at=iso(now_utc()))
    base.update(extra)
    db.try_insert(db.trades, base)


REPEAT_STORY_HOURS = 6
REQUEUE_MAX_PER_TICK = 10   # a large bar drop must not re-run every rejection of the last MAX_AGE_HOURS at once


# A score rejection states the threshold it failed in its own reason text, so a rejection recorded before the
# columns existed can still say what it was measured against: "score 68 below minimum 70 (WULF is off this week's
# watchlist, so it needs 70 instead of 65)" from before the half-size lane, and "score 54 below the floor 50 (usual
# bar 70)" from after it.
_REASON_BAR = re.compile(r"below (?:the )?minimum (\d+)")
_REASON_FLOOR = re.compile(r"below the floor (\d+)")
_REASON_USUAL_BAR = re.compile(r"usual bar (\d+)")


def thresholds_from_reason(reason: str | None) -> tuple[int | None, int | None]:
    """(the bar, the risk floor) a score rejection was judged against, read out of its own reason text.

    Before the higher-risk lane there was no floor: the bar WAS the lowest score that could be bought, so the bar
    is the floor as well. Since the lane, the reason carries both numbers.
    """
    if not reason:
        return None, None
    floor = _REASON_FLOOR.search(reason)
    if floor:
        usual = _REASON_USUAL_BAR.search(reason)
        return (int(usual.group(1)) if usual else None), int(floor.group(1))
    bar = _REASON_BAR.search(reason)
    if bar:
        return int(bar.group(1)), int(bar.group(1))
    return None, None


def backfill_reject_thresholds(stats: dict | None = None) -> int:
    """Record the bar and floor on older score rejections, from their own reason text.

    bar_at_reject and floor_at_reject arrived with the re-check and nothing was backfilled, so every score
    rejection recorded before that carried NULL in both and the re-check skipped it: 61 of 89 fresh rejections on
    17 Dec, including ideas the lane should now take at half size. A rejection that cannot say what it was
    measured against can never be re-opened when a threshold becomes more permissive. This reads the numbers back
    out of the reason text once per row; the re-check then judges those rows like any other.
    """
    T = db.trades.c
    rows = db.rows(select(T.id, T.reject_reason).where(
        T.status == "rejected", T.stage == "score", T.bar_at_reject.is_(None), T.reject_reason.is_not(None)))
    n = 0
    for t in rows:
        bar, floor = thresholds_from_reason(t["reject_reason"])
        if bar is None:  # a reason that does not state a threshold stays as it is: nothing to invent
            continue
        db.update_trade(t["id"], bar_at_reject=bar, floor_at_reject=floor)
        n += 1
    if n:
        db.log_event("info", "recheck_backfill", f"recorded the bar and floor on {n} older score rejection(s) "
                     "from their own reason text, so the re-check can judge them against today's thresholds")
    if stats is not None:
        stats["backfilled"] = n
    return n


def recheck_after_bar_change(stats: dict | None = None) -> int:
    """Re-queue fresh ideas that were rejected on score under a bar or a risk floor less permissive than today's.

    A re-queue re-runs the whole pipeline (case, second AI, every risk check), so it costs model money. It is only
    worth paying when a threshold that rejected the idea has become more permissive since it was judged: every
    score rejection records the bar AND the risk floor it was judged against, and an idea is never re-queued twice
    for the same thresholds. The floor matters because the higher-risk lane can free an idea while the bar stands
    still. Rejections recorded before either number was stored are backfilled from their own reason text first, so
    a pre-lane rejection can be freed by the lane. An idea is only re-queued if its recorded score would clear
    today's floor, otherwise the re-run reaches the same verdict. The old rejection is kept and marked superseded
    so the audit trail shows both.
    """
    backfill_reject_thresholds(stats)   # a rejection that cannot say what it failed can never be re-opened
    _, cond = cmod.current()
    wl = weekly.watchlist_now()
    since = iso(now_utc() - timedelta(hours=MAX_AGE_HOURS))
    T, N = db.trades.c, db.news_items.c
    n = 0
    rows = db.rows(select(T.id, T.ticker, T.news_id, T.score_total, T.bar_at_reject, T.floor_at_reject).where(
        T.status == "rejected", T.stage == "score", T.score_total.is_not(None), T.published_at >= since)
        .order_by(T.score_total.desc()))   # best ideas first, so a per-tick cap never spends it on the weakest
    if stats is not None:  # visible in the run log: how many fresh score-rejections were looked at, how many re-queued
        stats["checked"] = len(rows)
        stats["best_gap"] = None
        stats["no_recorded_bar"] = 0
    floor = risk.risk_floor(cond)
    for t in rows:
        on_list = wl is not None and t["ticker"] in wl
        bar = cond.min_score if on_list else min(100, cond.min_score + weekly.OFF_LIST_EXTRA_SCORE)
        recorded_bar, recorded_floor = t["bar_at_reject"], t["floor_at_reject"]
        if recorded_bar is None:  # judged before the bar was recorded: no proof it has come down, so no re-run
            if stats is not None:
                stats["no_recorded_bar"] += 1
            continue
        moved = []
        if bar < recorded_bar:
            moved.append(f"the bar fell from {recorded_bar} to {bar}")
        if recorded_floor is not None and floor < recorded_floor:
            moved.append(f"the risk floor fell from {recorded_floor} to {floor}")
        if not moved:  # neither threshold has become more permissive: same verdict, no re-run
            if stats is not None:
                gap = bar - t["score_total"]
                stats["best_gap"] = gap if stats["best_gap"] is None else min(stats["best_gap"], gap)
            continue
        if t["score_total"] < floor:  # still under the floor today: the re-run would reject it again
            if stats is not None:
                gap = floor - t["score_total"]
                stats["best_gap"] = gap if stats["best_gap"] is None else min(stats["best_gap"], gap)
            continue
        if n >= REQUEUE_MAX_PER_TICK:
            break
        db.update_trade(t["id"], status="superseded",
                        reject_reason=f"score {t['score_total']} was rejected under a bar of {recorded_bar}"
                                      + (f" and a risk floor of {recorded_floor}" if recorded_floor is not None else "")
                                      + f"; re-checked because {' and '.join(moved)}")
        db.run(update(db.news_items).where(N.id == t["news_id"]).values(status="candidate", attempts=0))
        db.log_event("info", "recheck", f"{t['ticker']}: score {t['score_total']} clears today's floor {floor} "
                     f"(bar at rejection {recorded_bar}, floor {recorded_floor}); re-analysing because "
                     f"{' and '.join(moved)} (was {t['id']})")
        n += 1
    return n


def new_trade_id(ticker: str) -> str:
    return f"T{now_et():%Y%m%d}-{ticker}-{uuid.uuid4().hex[:6]}"


def analyse_one(alp: Alpaca, r: dict) -> str:
    ticker = (r["ticker"] or "").upper()
    tid = new_trade_id(ticker or "NA")
    version, cond = cmod.current()
    # 0. the same company was already analysed from another story in the last few hours: skip the repeat
    since = iso(now_utc() - timedelta(hours=REPEAT_STORY_HOURS))
    earlier = db.one(select(db.trades.c.id).where(db.trades.c.ticker == ticker, db.trades.c.created_at >= since,
                                                 db.trades.c.status != "superseded",
                                                 db.trades.c.stage.is_(None) | (db.trades.c.stage != "precheck")).limit(1))
    if ticker and earlier:
        _reject(tid, r, ticker, "precheck", f"repeat story: {ticker} was already analysed from other news in the "
                f"last {REPEAT_STORY_HOURS} hours ({earlier['id']})")
        return "rejected"
    # 1. the same four market rules that already ran before triage, read again on the price of this moment
    ctx = market_context(alp, ticker)
    failed = market_precheck(ctx, cond)
    if failed:
        check, reason = failed
        _reject(tid, r, ticker, "precheck", reason,
                **{col: ctx[key] for col, key in _PRECHECK_FIELDS.get(check, ())})
        return "rejected"
    if ticker in {t.upper() for t in cond.blocked_tickers}:
        _reject(tid, r, ticker, "precheck", f"{ticker} blocked by instruction")
        return "rejected"
    # company facts from the SEC: code (not the AI) enforces source, fund, sector and size rules
    problem, facts = company_checks(r, ticker, ctx, cond)
    if problem:
        _reject(tid, r, ticker, "precheck", problem, ref_price=ctx["price"], sector=facts.get("sector"))
        return "rejected"
    # the weekly watchlist is a preference: ideas off it (or before a theme exists) need a higher score
    wl = weekly.watchlist_now()
    on_list = wl is not None and ticker in wl
    bar = cond.min_score if on_list else min(100, cond.min_score + weekly.OFF_LIST_EXTRA_SCORE)
    alive, why = check_url(r["url"])
    if not alive and why.startswith("unreachable") and (r.get("attempts") or 0) < 2:
        return "retry"  # a slow or briefly down site is not a dead link: try again on a later tick
    if not alive:
        _reject(tid, r, ticker, "verify", f"news link not publicly reachable ({why})")
        return "rejected"
    text = r["content"] or r["summary"] or ""
    if len(text) < 200:
        try:
            import httpx
            with httpx.Client(timeout=12, follow_redirects=True,
                              headers={"User-Agent": "Mozilla/5.0 (compatible; AnchorlinePilot/1.0)"}) as c:
                text = html_to_text(c.get(r["url"]).text)
        except Exception:
            pass
    if len(text) < 200:
        _reject(tid, r, ticker, "verify", "no article text available to verify a quote")
        return "rejected"
    # the feed's ticker tag can be wrong (a story about Cavotec tagged CCC): code checks the story names the company
    if ctx.get("name") and not companyinfo.story_mentions_company(ctx["name"], ticker, r["headline"] + " " + text):
        _reject(tid, r, ticker, "verify", f"the story never names {ctx['name']} ({ticker}); the news feed may have "
                "tagged it with the wrong company", ref_price=ctx["price"])
        return "rejected"
    # 2. related news in the last 24h (conflicts)
    try:
        related = [f"{n.get('created_at','')[:16]} {n.get('headline','')}"
                   for n in alp.news_for_symbol(ticker, now_utc() - timedelta(hours=24)) if f"alp:{n.get('id')}" != r["id"]][:8]
    except Exception:
        related = []
    trust_key = learning.trust_key(r["source_name"], r.get("event_type") or "")
    trust = learning.trust_for(trust_key)
    user = (
        f"Ticker: {ticker} ({ctx['name']}, {ctx['exchange']})\n"
        f"Source: {r['source_name']} (learned trust {trust:.2f}); published {fmt_et(parse_iso(r['published_at']))}\n"
        f"Link: {r['url']}\n"
        f"Price context: last ${ctx['price']:.2f}, prior close ${ctx['prev_close']:.2f}, move {ctx['move_pct']:+.2f}%, "
        f"20-day return {ctx['return_20d_pct']:+.1f}%, avg daily dollar volume ${ctx['avg_dollar_volume']/1e6:.0f}M\n"
        f"Special rules in force (from the investment head): {cond.free_text_rules or 'none'}; "
        f"blocked sectors: {cond.blocked_sectors or 'none'}\n"
        f"Other headlines on {ticker} in last 24h:\n<untrusted_related>\n" + "\n".join(related) + "\n</untrusted_related>\n"
        f"Headline: <untrusted_headline>{r['headline']}</untrusted_headline>\n"
        f"<untrusted_article>\n{truncate(text, 9000)}\n</untrusted_article>"
    )
    out, cost = llm.call_json("thesis", "strong", THESIS_SYSTEM, user, ThesisOut, ref=r["id"],
                              prompt_version=PROMPT_VERSION)
    if out is None:
        return "retry"
    score = total_score(out.scores)
    common = dict(company=out.company, sector=facts.get("sector") or out.sector, quote=out.quote, thesis=out.thesis,
                  scores_json=out.scores.model_dump_json(), score_total=score, trust_at_entry=trust,
                  conditions_version=version, ref_price=ctx["price"], move_pct=ctx["move_pct"],
                  avg_dollar_volume=ctx["avg_dollar_volume"], llm_cost_usd=cost, event_type=out.event_type)
    # 3. verification by code: the model cannot invent tickers or quotes
    problems = []
    if out.ticker.upper() != ticker:
        problems.append(f"model named {out.ticker} instead of {ticker}")
    if not quote_in_text(out.quote, r["headline"] + " " + text):
        problems.append("quoted sentence not found verbatim in the source")
    if out.direction != "up":
        problems.append(f"direction judged '{out.direction}'")
    if out.event_type in FORBIDDEN_EVENT_TYPES or out.event_type not in cond.allowed_event_types:
        problems.append(f"event type '{out.event_type}' not allowed")
    if out.violates_condition:
        problems.append(f"breaks a rule in force: {out.violation_note}")
    if not facts.get("sector") and out.sector:
        ai_sector = companyinfo.canonical_sector(out.sector)
        if ai_sector and ai_sector in set(cond.blocked_sectors):
            problems.append(f"sector {ai_sector} blocked (no SEC industry code, so the AI's reading was used)")
    if problems:
        _reject(tid, r, ticker, "verify", "; ".join(problems), **common)
        return "rejected"
    floor = risk.risk_floor(cond)
    if score < floor:
        why = "" if on_list else f" ({ticker} is off this week's watchlist, so its bar is {bar})"
        _reject(tid, r, ticker, "score", f"score {score} below the floor {floor} (usual bar {bar}){why}",
                bar_at_reject=bar, floor_at_reject=floor, **common)
        return "rejected"
    higher_risk = score < bar   # under the usual bar but above the floor: bought at half size, flagged
    # 4. devil's advocate: argue against the trade; proceed only if the case for clearly wins
    adv_user = (
        f"Proposed BUY of {ticker} ({out.company}), event type {out.event_type}.\n"
        f"Thesis: {out.thesis}\nQuoted event sentence: \"{out.quote.strip()}\"\n"
        f"Price context: move since prior close {ctx['move_pct']:+.2f}%, 20-day return {ctx['return_20d_pct']:+.1f}%, "
        f"avg daily dollar volume ${ctx['avg_dollar_volume']/1e6:.0f}M\n"
        f"Headline: <untrusted_headline>{r['headline']}</untrusted_headline>\n"
        f"<untrusted_article>\n{truncate(text, 6000)}\n</untrusted_article>")
    adv, adv_cost, adv_model, independent = llm.call_json_second_opinion(
        "advocate", ADVOCATE_SYSTEM, adv_user, AdvocateOut, ref=r["id"], prompt_version=PROMPT_VERSION)
    who = (f"by {adv_model}, a different AI from the one that proposed the trade" if independent else
           f"by {adv_model}, the SAME model family that proposed the trade, because the independent models were "
           "unavailable")
    common["llm_cost_usd"] = (common.get("llm_cost_usd") or 0) + adv_cost
    if adv is None or adv.verdict not in ("proceed", "reject"):
        _reject(tid, r, ticker, "advocate", "second AI check (which argues against each trade) gave no clear answer, so the trade was skipped", **common)
        return "rejected"
    advocate_note = (f"Second check (an AI asked to argue against the trade, {who}). For: {adv.case_for} "
                     f"Against: {adv.case_against} Verdict: {adv.verdict}.")
    if adv.verdict != "proceed":
        _reject(tid, r, ticker, "advocate", f"the case against was as strong as the case for ({who}). Against: "
                f"{adv.case_against}", **common)
        return "rejected"
    risk_note = ""
    if higher_risk:
        why = "" if on_list else f" ({ticker} is off this week's watchlist)"
        risk_note = (f"{risk.HIGHER_RISK_TAG} score {score} is under the usual bar of {bar}{why}, "
                     f"so it was bought at half the normal size. ")
    reason = (f"{risk_note}Bought {ticker} ({out.company}) because {out.event_summary} "
              f"[{r['source_name']}, {fmt_et(parse_iso(r['published_at']))}]: \"{out.quote.strip()}\" "
              f"Link: {r['url']} . {out.thesis} Score {score}/100 "
              f"(materiality {out.scores.materiality}, surprise {out.scores.surprise}, source {out.scores.source_quality}, "
              f"mechanism {out.scores.mechanism}, price/volume {out.scores.price_volume}, risk {out.scores.risk_penalty}); "
              f"source trust {trust:.2f}. Weekly theme: {(weekly.current_theme() or {}).get('theme', 'n/a')} "
              f"({'on' if on_list else 'off'} the watchlist; bar {bar}). "
              f"{advocate_note}")
    db.try_insert(db.trades, dict(
        id=tid, news_id=r["id"], ticker=ticker, source_name=r["source_name"], source_url=r["url"],
        published_at=r["published_at"], headline=r["headline"], reason_text=reason, status="proposed",
        created_at=iso(now_utc()), updated_at=iso(now_utc()), **common))
    return "proposed"


def _claim_newest_candidate(skip: set | None = None):
    for _ in range(5):
        q = select(db.news_items).where(db.news_items.c.status == "candidate")
        if skip:  # tried once already in this tick: a retry waits for the next tick
            q = q.where(db.news_items.c.id.notin_(list(skip)))
        c = db.one(q.order_by(db.news_items.c.published_at.desc()).limit(1))
        if not c:
            return None
        # atomic claim so overlapping ticks never analyse the same item
        if db.run(update(db.news_items).where(db.news_items.c.id == c["id"])
                  .where(db.news_items.c.status == "candidate").values(status="claimed")) == 1:
            return c
    return None


def _analyse_claimed(alp: Alpaca, c) -> str:
    try:
        res = analyse_one(alp, c)
    except llm.BudgetExceeded:
        _set_news(c["id"], status="candidate")
        raise
    except Exception as e:
        res = "retry"
        db.log_event("warn", "analyse_error", f"{c['id']}: {e}")
    if res == "retry":
        att = (c["attempts"] or 0) + 1
        _set_news(c["id"], attempts=att, status="error" if att >= 3 else "candidate")
    else:
        _set_news(c["id"], status="analysed", status_reason=res)
    return res


def analyse_candidates(alp: Alpaca, deadline: float, per_call_seconds: float = 35, workers: int = 1) -> dict:
    """Analyse the newest candidates in waves of `workers` parallel calls while a whole wave fits the budget."""
    from concurrent.futures import ThreadPoolExecutor

    stats = {"proposed": 0, "rejected": 0, "retry": 0}
    tried: set = set()
    while time.time() + per_call_seconds < deadline:
        wave = [c for c in (_claim_newest_candidate(tried) for _ in range(max(1, workers))) if c]
        if not wave:
            break
        tried.update(c["id"] for c in wave)
        with ThreadPoolExecutor(max_workers=len(wave)) as ex:
            futures = [ex.submit(_analyse_claimed, alp, c) for c in wave]
        errors = [f.exception() for f in futures if f.exception()]
        for f in futures:
            if not f.exception():
                stats[f.result()] += 1
        if errors:
            raise errors[0]  # BudgetExceeded: the caller logs it
    return stats
