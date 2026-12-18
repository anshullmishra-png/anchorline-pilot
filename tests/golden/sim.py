"""Golden-scenario simulator: replays a scripted trading week through the REAL scheduled jobs.

    scenario (JSON)  ->  simulated clock + scripted broker + scripted AI  ->  jobs.think_tick / analyse_tick / fast_tick
                     ->  trades, news statuses, events, broker fills  ->  checked against the scenario's expectations

What is real: every line of anchorline (news pre-filters, triage handling, market pre-checks, verification, risk
sizing, bracket orders, reconciliation, exits, guards, reports, learning). What is scripted: the clock, prices and
order fills (SimBroker), the AI's answers (ScriptedAI), SEC company facts and link checks.

Safety: no network, no real keys, no real database, no email. All env keys are blanked, the database is an in-memory
SQLite, httpx is blocked, the Gemini client refuses to start, and mail is captured in memory.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

D1 = date(2026, 12, 14)  # a Monday: "D1 10:00" is 10:00 US Eastern on Mon 14 Dec 2026, "D5" is Friday
_ENV_PREFIXES = ("ALPACA_", "GEMINI_", "GMAIL_", "MISTRAL_", "OPENAI_", "MAIL_", "SMTP_", "IMAP_", "PILOT_", "REPORT_",
                 "AUTHORIZED_", "DATABASE_", "POSTGRES_", "NEON_", "CRON_", "DASHBOARD_", "PUBLIC_", "SEC_", "DAILY_",
                 "HOSTING_", "TICK_", "TRADING_", "USD_")


# ---------------------------------------------------------------- time notation

def day(token: str) -> date:
    """'D3' -> Wed 16 Dec 2026."""
    m = re.fullmatch(r"D(-?\d+)", token.strip())
    if not m:
        raise ValueError(f"bad day token {token!r} (use D1..D5)")
    return D1 + timedelta(days=int(m.group(1)) - 1)


def at(spec: str) -> datetime:
    """'D2 10:05' -> aware datetime, US Eastern."""
    from anchorline.timeutil import ET
    d, hm = spec.split()
    h, m = map(int, hm.split(":"))
    return datetime.combine(day(d), dtime(h, m), tzinfo=ET)


def label(dt: datetime | None) -> str:
    """Inverse of at(): aware datetime -> 'D2 10:05' (US Eastern)."""
    if dt is None:
        return "-"
    from anchorline.timeutil import ET
    e = dt.astimezone(ET)
    return f"D{(e.date() - D1).days + 1} {e:%H:%M}"


# ---------------------------------------------------------------- patching

class Patcher:
    """setattr with undo, usable from pytest and from the command line."""

    def __init__(self) -> None:
        self._undo: list[tuple[Any, str, Any, bool]] = []

    def set(self, obj, name: str, value) -> None:
        had = hasattr(obj, name)
        self._undo.append((obj, name, getattr(obj, name, None), had))
        setattr(obj, name, value)

    def undo(self) -> None:
        for obj, name, old, had in reversed(self._undo):
            if had:
                setattr(obj, name, old)
            else:
                delattr(obj, name)
        self._undo.clear()


class NetworkBlocked(RuntimeError):
    pass


def _blocked(*a, **k):
    raise NetworkBlocked("network access is blocked inside the simulator")


# ---------------------------------------------------------------- the scripted broker

@dataclass
class Ticker:
    symbol: str
    name: str
    exchange: str = "NYSE"
    tradable: bool = True
    prev_close: float = 50.0
    avg_dollar_volume: float = 120e6
    spread_pct: float = 0.04
    path: list[tuple[datetime, float]] = field(default_factory=list)
    entry: str = "normal"          # normal | never | partial:0.4
    submit: str = "normal"         # normal | reject_403 | error_500_once | error_500_after_create
    close_fails: int = 0           # close_position raises 500 this many times
    sec: dict = field(default_factory=dict)

    def price(self, now: datetime) -> float:
        px = self.prev_close
        for t, p in self.path:
            if t <= now:
                px = p
            else:
                break
        return px


class SimBroker:
    """Implements the subset of anchorline.alpaca.Alpaca the jobs use, against a scripted market."""

    def __init__(self, sim: "Simulation", tickers: dict[str, Ticker], cash: float, holidays: set[date],
                 early_close: dict[date, str], spy_path: list[tuple[datetime, float]]):
        self.sim = sim
        self.tk = tickers
        self.cash = cash
        self.holidays = holidays
        self.early_close = early_close
        self.spy = Ticker("SPY", "SPDR S&P 500 ETF Trust", "ARCA", prev_close=600.0, avg_dollar_volume=30e9,
                          path=spy_path)
        self.pos: dict[str, dict] = {}          # symbol -> {qty, cost}
        self.orders_: dict[str, dict] = {}      # id -> order (entry orders carry legs)
        self.n = 0
        self.last_equity = cash
        self._day: date | None = None
        self.fills: list[dict] = []             # ledger of every fill (for the report and invariants)
        self.submits: list[dict] = []
        self.violations: list[str] = []
        self._failed_once: set[str] = set()
        self._close_failures: dict[str, int] = {}
        self.news_feed: list[dict] = []

    # -- helpers
    def now(self) -> datetime:
        return self.sim.now

    def _px(self, sym: str) -> float:
        if sym == "SPY":
            return self.spy.price(self.now())
        if sym in self.tk:
            return self.tk[sym].price(self.now())
        return self.sim.manual_px.get(sym, 10.0)

    def _id(self, prefix="o") -> str:
        self.n += 1
        return f"{prefix}{self.n}"

    def is_session(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def close_hhmm(self, d: date) -> str | None:
        return self.early_close.get(d, "16:00") if self.is_session(d) else None

    def market_open(self) -> bool:
        from anchorline.timeutil import ET
        e = self.now().astimezone(ET)
        c = self.close_hhmm(e.date())
        return bool(c) and dtime(9, 30) <= e.time() < dtime(*map(int, c.split(":")))

    def equity(self) -> float:
        return self.cash + sum(p["qty"] * self._px(s) for s, p in self.pos.items())

    # -- the market moves: fills and bracket legs (called once per step, before the jobs run)
    def advance(self) -> None:
        from anchorline.timeutil import ET, iso
        e = self.now().astimezone(ET)
        if self._day != e.date() and e.time() < dtime(9, 30):
            self._day = e.date()
            self.last_equity = self.equity()  # yesterday's close: the base of today's P&L
        if not self.market_open():
            return
        now_iso = iso(self.now())
        for o in list(self.orders_.values()):
            sym = o["symbol"]
            px = self._px(sym)
            if o["side"] == "buy" and o["status"] in ("new", "partially_filled"):
                t = self.tk.get(sym)
                if not t or t.entry == "never" or px > float(o["limit_price"]):
                    continue
                qty = int(o["qty"])
                if t.entry.startswith("partial"):
                    if o["status"] == "partially_filled":
                        continue
                    frac = float(t.entry.split(":")[1]) if ":" in t.entry else 0.5
                    qty = max(1, math.floor(qty * frac))
                    o["status"] = "partially_filled"
                else:
                    o["status"] = "filled"
                fill = min(px, float(o["limit_price"]))
                o.update(filled_qty=str(qty), filled_avg_price=str(fill), filled_at=now_iso)
                for leg in o["legs"]:
                    leg["status"] = "new"
                    leg["qty"] = str(qty)
                self._buy(sym, qty, fill, o["client_order_id"])
            elif o["side"] == "buy" and o["status"] in ("filled", "canceled") and float(o["filled_qty"] or 0) > 0:
                live = [leg for leg in o["legs"] if leg["status"] == "new"]
                if not live or sym not in self.pos:
                    continue
                tp = next(leg for leg in o["legs"] if leg["type"] == "limit")
                sl = next(leg for leg in o["legs"] if leg["type"] == "stop")
                hit = sl if px <= float(sl["stop_price"]) else tp if px >= float(tp["limit_price"]) else None
                if hit is None or hit["status"] != "new":
                    continue
                qty = self.pos[sym]["qty"]
                hit.update(status="filled", filled_qty=str(qty), filled_avg_price=str(px), filled_at=now_iso)
                other = tp if hit is sl else sl
                other["status"] = "canceled"
                self._sell(sym, qty, px, "stop" if hit is sl else "target")

    def _buy(self, sym, qty, px, cid) -> None:
        eq_before = self.equity()
        p = self.pos.setdefault(sym, {"qty": 0, "cost": 0.0})
        p["qty"] += qty
        p["cost"] += qty * px
        self.cash -= qty * px
        self.fills.append({"at": self.now(), "side": "buy", "symbol": sym, "qty": qty, "px": px, "cid": cid})
        mv = p["qty"] * px
        if eq_before > 0 and mv > eq_before * 0.10 + 0.01:
            self.violations.append(f"{label(self.now())}: bought {sym} to {mv / eq_before * 100:.2f}% of the "
                                   "portfolio (hard cap 10%)")
        if self.cash < -0.01:
            self.violations.append(f"{label(self.now())}: cash went negative (${self.cash:,.2f}) buying {sym}")
        from anchorline import conditions as cmod
        floor = self.equity() * cmod.current()[1].min_cash_pct / 100
        if self.cash < floor - 1:
            self.violations.append(f"{label(self.now())}: buying {sym} left ${self.cash:,.0f} in cash, below the "
                                   f"${floor:,.0f} cash floor")

    def _sell(self, sym, qty, px, why) -> None:
        p = self.pos.pop(sym)
        self.cash += qty * px
        self.fills.append({"at": self.now(), "side": "sell", "symbol": sym, "qty": qty, "px": px, "why": why})

    # -- Alpaca API surface
    def account(self) -> dict:
        eq = self.equity()
        return {"equity": str(eq), "cash": str(self.cash), "last_equity": str(self.last_equity),
                "account_number": "PA-SIM", "status": "ACTIVE"}

    def positions(self) -> list[dict]:
        out = []
        for s, p in self.pos.items():
            px = self._px(s)
            mv = p["qty"] * px
            out.append({"symbol": s, "qty": str(p["qty"]), "market_value": str(mv),
                        "avg_entry_price": str(p["cost"] / p["qty"]), "current_price": str(px),
                        "unrealized_pl": str(mv - p["cost"]), "unrealized_plpc": str(mv / p["cost"] - 1)})
        return out

    def clock(self) -> dict:
        return {"is_open": self.market_open(), "timestamp": self.now().isoformat()}

    def calendar(self, start: date, end: date) -> list[date]:
        out, d = [], start
        while d <= end:
            if self.is_session(d):
                out.append(d)
            d += timedelta(days=1)
        return out

    def close_time(self, d: date) -> str | None:
        return self.close_hhmm(d)

    def asset(self, symbol: str) -> dict | None:
        t = self.tk.get(symbol)
        if t is None:
            return None
        return {"symbol": symbol, "name": t.name, "exchange": t.exchange, "tradable": t.tradable}

    def snapshots(self, symbols: list[str]) -> dict:
        from anchorline.timeutil import ET
        out = {}
        for s in symbols:
            t = self.spy if s == "SPY" else self.tk.get(s)
            if t is None:
                continue
            px = t.price(self.now())
            today_open = t.price(datetime.combine(self.now().astimezone(ET).date(), dtime(9, 30), tzinfo=ET))
            out[s] = {"latestTrade": {"p": px}, "latestQuote": {"ap": round(px * (1 + t.spread_pct / 100), 4)},
                      "dailyBar": {"o": today_open, "c": px, "v": 1e5}}
        return out

    def daily_bars(self, symbol: str, days: int = 35) -> list[dict]:
        from anchorline.timeutil import ET
        t = self.spy if symbol == "SPY" else self.tk.get(symbol)
        if t is None:
            return []
        today = self.now().astimezone(ET).date()
        bars, d = [], today - timedelta(days=days)
        while d <= today:
            if self.is_session(d):
                close = t.price(datetime.combine(d, dtime(16, 0), tzinfo=ET))
                bars.append({"t": f"{d.isoformat()}T05:00:00Z", "c": close, "v": t.avg_dollar_volume / close})
            d += timedelta(days=1)
        return bars

    def intraday_bars(self, symbol, start, end, timeframe="5Min") -> list[dict]:
        from anchorline.timeutil import iso
        t = self.spy if symbol == "SPY" else self.tk[symbol]
        return [{"t": iso(start), "c": t.price(start)}, {"t": iso(end - timedelta(minutes=1)), "c": t.price(end)}]

    def news(self, start, page_token=None, limit=50) -> dict:
        return {"news": [n for n in self.news_feed if n["_arrives"] <= self.now()], "next_page_token": None}

    def news_for_symbol(self, symbol, start, limit=20) -> list[dict]:
        return []

    # orders
    def order_by_client_id(self, cid: str) -> dict | None:
        return next((o for o in self.orders_.values() if o["client_order_id"] == cid), None)

    def submit_bracket_buy(self, symbol, qty, limit_px, stop_px, target_px, client_order_id) -> dict:
        from anchorline.alpaca import AlpacaError
        t = self.tk[symbol]
        self.submits.append({"at": self.now(), "symbol": symbol, "qty": qty, "limit": limit_px, "cid": client_order_id})
        if self.order_by_client_id(client_order_id) is not None:
            self.violations.append(f"{label(self.now())}: the same order ({client_order_id}) was sent twice")
            raise AlpacaError(422, "client_order_id must be unique")
        if not self.market_open():
            self.violations.append(f"{label(self.now())}: buy order for {symbol} sent while the market was closed")
        if t.submit == "reject_403":
            raise AlpacaError(403, '{"code":40310000,"message":"insufficient buying power"}')
        if t.submit == "error_500_once" and symbol not in self._failed_once:
            self._failed_once.add(symbol)
            raise AlpacaError(500, "internal server error")
        oid = self._id()
        o = {"id": oid, "client_order_id": client_order_id, "symbol": symbol, "qty": str(qty), "filled_qty": "0",
             "side": "buy", "type": "limit", "status": "new", "limit_price": str(limit_px),
             "filled_avg_price": None, "filled_at": None, "order_class": "bracket",
             "legs": [{"id": oid + "-tp", "symbol": symbol, "side": "sell", "type": "limit", "status": "held",
                       "limit_price": str(target_px), "qty": str(qty), "filled_avg_price": None, "filled_at": None},
                      {"id": oid + "-sl", "symbol": symbol, "side": "sell", "type": "stop", "status": "held",
                       "stop_price": str(stop_px), "qty": str(qty), "filled_avg_price": None, "filled_at": None}]}
        self.orders_[oid] = o
        if t.submit == "error_500_after_create" and symbol not in self._failed_once:
            self._failed_once.add(symbol)  # the order WAS placed, but the reply was lost
            raise AlpacaError(500, "gateway timeout")
        return o

    def order(self, oid: str, nested: bool = True) -> dict:
        from anchorline.alpaca import AlpacaError
        if oid in self.orders_:
            return self.orders_[oid]
        raise AlpacaError(404, "order not found")

    def _all_orders(self):
        for o in self.orders_.values():
            yield o
            yield from o.get("legs") or []

    def orders(self, status="open", symbols=None, after=None, nested=False, limit=200) -> list[dict]:
        out = [o for o in self._all_orders() if symbols is None or o["symbol"] in symbols]
        if status == "open":
            return [o for o in out if o["status"] in ("new", "accepted", "partially_filled")]
        return [o for o in out if o["status"] in ("filled", "canceled", "expired")]

    def cancel_order(self, oid: str) -> None:
        for o in self._all_orders():
            if o["id"] == oid and o["status"] in ("new", "accepted", "partially_filled", "held"):
                o["status"] = "canceled"
                for leg in o.get("legs") or []:
                    if o["side"] == "buy" and float(o.get("filled_qty") or 0) == 0:
                        leg["status"] = "canceled"

    def close_position(self, symbol: str) -> dict:
        from anchorline.alpaca import AlpacaError
        from anchorline.timeutil import iso
        if symbol not in self.pos:
            raise AlpacaError(404, "position not found")
        t = self.tk.get(symbol)
        n = self._close_failures.get(symbol, 0)
        if t and n < t.close_fails:
            self._close_failures[symbol] = n + 1
            raise AlpacaError(500, "internal server error")
        qty = self.pos[symbol]["qty"]
        px = self._px(symbol)
        oid = self._id()
        o = {"id": oid, "client_order_id": oid, "symbol": symbol, "qty": str(qty), "filled_qty": str(qty),
             "side": "sell", "type": "market", "status": "filled", "filled_avg_price": str(px),
             "filled_at": iso(self.now()), "limit_price": None, "legs": []}
        self.orders_[oid] = o
        for leg in (leg for e in self.orders_.values() for leg in e.get("legs") or [] if e["symbol"] == symbol):
            if leg["status"] in ("new", "held"):
                leg["status"] = "canceled"
        self._sell(symbol, qty, px, "market")
        return o


# ---------------------------------------------------------------- the scripted AI

CAPS = [("materiality", 25), ("surprise", 20), ("source_quality", 15), ("mechanism", 15), ("price_volume", 15)]


def scores_for(total: int):
    from anchorline.prompts import Scores
    v, left = {}, max(0, total)
    for k, cap in CAPS:
        v[k] = min(cap, left)
        left -= v[k]
    return Scores(**v, risk_penalty=0, materiality_why="scripted", surprise_why="scripted",
                  source_quality_why="scripted", mechanism_why="scripted", price_volume_why="scripted",
                  risk_penalty_why="scripted")


class ScriptedAI:
    """Answers each call from the scenario script, by output schema, like the real model would."""

    def __init__(self, sim: "Simulation"):
        self.sim = sim
        self.calls: list[str] = []

    def _check_budget(self):
        from anchorline import llm
        if self.sim.ai.get("budget_exceeded"):
            raise llm.BudgetExceeded("daily AI spend cap reached (scripted)")

    def call_json(self, purpose, kind, system, user, schema, *, ref=None, prompt_version="v1", **kw):
        from anchorline.prompts import AdvocateOut, ThesisOut, TriageItem, TriageOut, WeeklyThemeOut
        self._check_budget()
        self.calls.append(purpose)
        if schema is TriageOut:
            ids = re.findall(r'"id": "([^"]+)"', user)
            items = []
            for nid in ids:
                n = self.sim.news_by_id.get(nid)
                spec = n.get("triage", {}) if n else {}
                if spec == "down":
                    return None, 0.0
                if spec == "omit":
                    continue
                items.append(TriageItem(id=nid, candidate=spec.get("candidate", True),
                                        ticker=spec.get("ticker", n["ticker"] if n else ""),
                                        event_type=spec.get("event_type", n.get("event_type", "guidance_raise")),
                                        direction=spec.get("direction", "up"), why=spec.get("why", "scripted")))
            return TriageOut(items=items), 0.0005
        if schema is ThesisOut:
            n = self.sim.news_by_id[ref]
            spec = n.get("thesis", {})
            if spec == "down":
                return None, 0.0
            return ThesisOut(
                ticker=spec.get("ticker", n["ticker"]), company=spec.get("company", n["_company"]),
                sector=spec.get("sector", "Industrials"), event_type=spec.get("event_type", n["event_type"]),
                direction=spec.get("direction", "up"), event_summary=spec.get("summary", n["headline"].lower()),
                quote=spec.get("quote", n["headline"]), thesis=spec.get("thesis", "Scripted thesis: drift after the news."),
                scores=scores_for(spec.get("score", 72)), risk_flags=[],
                violates_condition=spec.get("violates", False), violation_note=spec.get("violation_note", "")), 0.004
        if schema is AdvocateOut:
            v = self.sim.news_by_id[ref].get("advocate", "proceed")
            if v == "none":
                return None, 0.0
            return AdvocateOut(case_for="Specific, sourced event.", case_against="Market could ignore it.",
                               verdict=v), 0.002
        if schema is WeeklyThemeOut:
            from anchorline.prompts import WatchItem
            return WeeklyThemeOut(theme="Scripted theme", rationale="scripted",
                                  watchlist=[WatchItem(ticker=t, why="scripted") for t in self.sim.watchlist]), 0.001
        raise AssertionError(f"scripted AI has no answer for {schema.__name__} ({purpose})")

    def second_opinion(self, purpose, system, user, schema, *, ref=None, prompt_version="v1"):
        out, cost = self.call_json(purpose, "strong", system, user, schema, ref=ref)
        return out, cost, "sim/advocate", True


# ---------------------------------------------------------------- the simulation

FILLER = ("The company said the update reflects demand it has already contracted for, and that it would discuss the "
          "details with investors on a call. Management added that the change was not driven by one-off items and "
          "that it continued to expect healthy margins for the rest of the year.")


@dataclass
class Result:
    scenario: dict
    trades: list[dict]
    news: list[dict]
    events: list[dict]
    fills: list[dict]
    submits: list[dict]
    violations: list[str]
    mails: list[dict]
    orders: list[dict]
    ai_calls: list[str]
    final_rules: dict
    broker_positions: dict
    final_equity: float
    failures: list[str] = field(default_factory=list)
    seconds: float = 0.0


class Simulation:
    def __init__(self, sc: dict, defaults: dict | None = None):
        self.sc = sc
        self.defaults = defaults or {}
        self.now: datetime = at(sc.get("start", "D1 07:00"))
        self.end: datetime = at(sc.get("until", "D5 16:30"))
        self.ai = sc.get("ai", {})
        self.manual_px: dict[str, float] = {}
        self.mails: list[dict] = []
        self.p = Patcher()
        tick_defaults = self.defaults.get("ticker", {})
        sc = self.sc = _expand_bulk(sc)
        self.tickers: dict[str, Ticker] = {}
        for sym, spec in (sc.get("market") or {}).items():
            spec = {**tick_defaults, **spec}
            path = sorted((at(k), float(v)) for k, v in spec.get("path", []))
            self.tickers[sym] = Ticker(symbol=sym, name=spec.get("name", f"{sym.title()} Holdings Inc."),
                                       exchange=spec.get("exchange", "NYSE"), tradable=spec.get("tradable", True),
                                       prev_close=float(spec.get("prev_close", 50.0)),
                                       avg_dollar_volume=float(spec.get("avg_dollar_volume", 120e6)),
                                       spread_pct=float(spec.get("spread_pct", 0.04)), path=path,
                                       entry=spec.get("entry", "normal"), submit=spec.get("submit", "normal"),
                                       close_fails=int(spec.get("close_fails", 0)),
                                       sec={"sector": "Industrials", "sic": "3720", "is_fund": False,
                                            "shares_outstanding": 5e8, **spec.get("sec", {})})
        self.watchlist = sc.get("watchlist", list(self.tickers))
        self.news_by_id: dict[str, dict] = {}
        for i, n in enumerate(sc.get("news", [])):
            n = dict(n)
            n.setdefault("id", f"n{i + 1}")
            n.setdefault("ticker", (n.get("symbols") or [next(iter(self.tickers), "")])[0])
            n.setdefault("symbols", [n["ticker"]])
            n.setdefault("source", "benzinga")
            n.setdefault("event_type", "guidance_raise")
            n["_company"] = self.tickers[n["ticker"]].name if n["ticker"] in self.tickers else n["ticker"]
            n.setdefault("article", f"{n['headline']}. {n['_company']} {FILLER}")
            if "url" not in n:
                n["url"] = f"https://news.example.com/{n['id']}"
            n["_published"] = at(n["at"])
            n["_arrives"] = at(n.get("arrives", n["at"]))
            key = n["id"] if n["source"] == "edgar" else f"alp:{n['id']}"
            n["_key"] = key
            self.news_by_id[key] = n
        sessions_spec = sc.get("calendar", {})
        self.broker = SimBroker(self, self.tickers, float(sc.get("cash", 100_000)),
                                {day(x) for x in sessions_spec.get("holidays", [])},
                                {day(k): v for k, v in sessions_spec.get("early_close", {}).items()},
                                sorted((at(k), float(v)) for k, v in sc.get("spy_path", [])))
        self.broker.news_feed = [
            {"id": n["id"], "headline": n["headline"], "summary": n.get("summary", ""), "content": n["article"],
             "url": n["url"], "symbols": n["symbols"], "source": n["source"],
             "created_at": n["_published"].astimezone().isoformat(), "_arrives": n["_arrives"]}
            for n in self.news_by_id.values() if n["source"] != "edgar"]
        self.ai_script = ScriptedAI(self)
        self.events = sorted(((at(e["at"]), e) for e in sc.get("events", [])), key=lambda x: x[0])

    # -- environment
    def _isolate(self) -> None:
        for k in list(os.environ):
            if k.startswith(_ENV_PREFIXES):
                os.environ.pop(k, None)
        pilot = self.sc.get("pilot", ["D1", "D5"])
        os.environ.update({
            "PILOT_START": day(pilot[0]).isoformat(), "PILOT_END": day(pilot[1]).isoformat(),
            "TRADING_ENABLED": "true", "DATABASE_URL": "sqlite:///:memory:", "CRON_SECRET": "sim",
            "PILOT_START_EQUITY": str(self.sc.get("cash", 100_000)), "REPORT_TO": "committee@sim.invalid",
        })
        from anchorline.settings import reload
        reload()

    def _patch(self) -> None:
        import httpx

        import anchorline
        from anchorline import alpaca, companyinfo, db, inbox, judge, llm, mailer, news, timeutil, watchdog
        from anchorline import execution

        self.p.set(httpx, "Client", _blocked)
        self.p.set(httpx, "get", _blocked)
        self.p.set(httpx, "post", _blocked)
        clock = lambda: self.now.astimezone(timeutil.UTC)  # noqa: E731
        for name, mod in list(sys.modules.items()):
            if (name == "anchorline" or name.startswith("anchorline.")) and getattr(mod, "now_utc", None) is not None:
                self.p.set(mod, "now_utc", clock)
        broker = self.broker
        self.p.set(alpaca, "Alpaca", lambda *a, **k: broker)
        self.p.set(llm, "client", _blocked)
        self.p.set(llm, "call_json", self.ai_script.call_json)
        self.p.set(llm, "call_json_second_opinion", self.ai_script.second_opinion)
        self.p.set(mailer, "send", lambda to, subject, text, html=None, **k: self.mails.append(
            {"at": self.now, "to": to, "subject": subject, "text": text}) or "sim-msg")
        self.p.set(inbox, "process_inbox", lambda *a, **k: {"sim": "inbox off"})
        self.p.set(watchdog, "check_jobs", lambda *a, **k: {"sim": "watchdog off"})
        self.p.set(news, "ingest_edgar", self._ingest_edgar)
        self.p.set(news, "enrich_edgar", lambda *a, **k: 0)
        self.p.set(news, "archive_url", lambda u: None)
        self.p.set(judge, "check_url", self._check_url)
        self.p.set(companyinfo, "profile", self._profile)
        self.p.set(execution, "time", _NoSleep())  # sell retries happen instantly
        db.use_engine("sqlite:///:memory:")
        del anchorline

    def _check_url(self, url: str):
        n = next((x for x in self.news_by_id.values() if x["url"] == url), None)
        return (False, "404 Not Found") if n and n.get("link_dead") else (True, "200")

    def _profile(self, ticker: str) -> dict:
        t = self.tickers.get(ticker)
        return dict(t.sec) if t else {}

    def _ingest_edgar(self) -> int:
        """SEC 8-K items are stored the way news.ingest_edgar stores them (after it parsed the filing)."""
        from anchorline import news
        from anchorline.textutil import content_hash
        from anchorline.timeutil import iso
        added = 0
        for n in self.news_by_id.values():
            if n["source"] != "edgar" or n["_arrives"] > self.now:
                continue
            added += news._store({"id": n["_key"], "source": "edgar", "source_name": "SEC 8-K",
                                  "headline": n["headline"], "summary": n["article"][:600], "url": n["url"],
                                  "symbols": json.dumps(n["symbols"]), "published_at": iso(n["_published"]),
                                  "content": n["article"], "content_hash": content_hash(n["headline"])})
        return added

    def _setup_db(self) -> None:
        from anchorline import conditions as cmod
        from anchorline import db, weekly
        from anchorline.settings import settings
        rules = self.sc.get("rules")
        if rules:
            _, cur = cmod.current()
            new, applied, declined = cmod.apply_diff(cur, rules, settings().authorized_domain)
            if declined:
                raise ValueError(f"scenario rules declined by the system: {declined}")
            cmod.save(new, None, "simulation: starting rules", {})
        db.kv_set(f"theme:{weekly.week_key(D1)}", {"theme": "Scripted theme", "rationale": "scripted",
                                                   "watchlist": self.watchlist})
        for sym, pos in (self.sc.get("holdings") or {}).items():
            self.broker.pos[sym] = {"qty": pos["qty"], "cost": pos["qty"] * pos["px"]}
            self.broker.cash -= pos["qty"] * pos["px"]
            self.manual_px[sym] = pos["px"]

    def _apply_event(self, e: dict) -> None:
        from anchorline import conditions as cmod
        from anchorline.settings import settings
        if "rules" in e:
            _, cur = cmod.current()
            new, applied, declined = cmod.apply_diff(cur, e["rules"], settings().authorized_domain)
            if declined:
                raise ValueError(f"event rules declined by the system: {declined}")
            cmod.save(new, None, f"simulation event: {e['rules']}", {})
        if "manual_buy" in e:
            mb = e["manual_buy"]
            self.manual_px[mb["symbol"]] = mb["px"]
            self.broker.pos[mb["symbol"]] = {"qty": mb["qty"], "cost": mb["qty"] * mb["px"]}
            self.broker.cash -= mb["qty"] * mb["px"]

    # -- the loop
    def _busy(self) -> bool:
        from sqlalchemy import select

        from anchorline import db
        if any(n["_arrives"] > self.now for n in self.news_by_id.values()):
            return True
        if any(t > self.now for t, _ in self.events):
            return True
        if self.broker.pos or any(o["status"] in ("new", "partially_filled") for o in self.broker._all_orders()):
            return True
        live = ("pending_triage", "candidate", "claimed", "needs_content")
        if db.one(select(db.news_items.c.id).where(db.news_items.c.status.in_(live)).limit(1)):
            return True
        return bool(db.one(select(db.trades.c.id).where(db.trades.c.status.in_(
            ("proposed", "submitting", "submitted", "open", "exiting"))).limit(1)))

    def _step_minutes(self) -> int:
        from anchorline.timeutil import ET
        e = self.now.astimezone(ET)
        busy_hours = dtime(8, 25) <= e.time() <= dtime(16, 10) and self.broker.is_session(e.date())
        soon = any(timedelta(0) <= n["_arrives"] - self.now <= timedelta(minutes=60) for n in self.news_by_id.values())
        return int(self.sc.get("step_minutes", 10)) if busy_hours or soon else 30

    def run(self) -> Result:
        t0 = _time.time()
        self._isolate()
        try:
            self._patch()
            self._setup_db()
            from anchorline import jobs
            ev = list(self.events)
            idle_rounds = 0
            while self.now <= self.end:
                while ev and ev[0][0] <= self.now:
                    self._apply_event(ev.pop(0)[1])
                self.broker.advance()
                jobs.think_tick()
                jobs.analyse_tick(workers=1)
                jobs.fast_tick()
                self.broker.advance()  # orders sent this step can fill at this step's price
                idle_rounds = 0 if self._busy() else idle_rounds + 1
                if idle_rounds >= 3 and not self.sc.get("full_run"):
                    break
                self.now += timedelta(minutes=self._step_minutes())
            return self._collect(_time.time() - t0)
        finally:
            self.p.undo()

    def _collect(self, seconds: float) -> Result:
        from sqlalchemy import select

        from anchorline import conditions as cmod
        from anchorline import db
        trades = sorted(db.rows(select(db.trades)), key=lambda r: (r["created_at"] or "", r["id"]))
        news = db.rows(select(db.news_items))
        events = db.rows(select(db.events))
        _, cond = cmod.current()
        return Result(scenario=self.sc, trades=trades, news=news, events=events, fills=self.broker.fills,
                      submits=self.broker.submits, violations=list(self.broker.violations), mails=self.mails,
                      orders=list(self.broker.orders_.values()),
                      ai_calls=self.ai_script.calls, final_rules=cond.model_dump(),
                      broker_positions={s: p["qty"] for s, p in self.broker.pos.items()},
                      final_equity=self.broker.equity(), seconds=seconds)


def _expand_bulk(sc: dict) -> dict:
    """'bulk': {"count": 13, "prefix": "B", "at": "D1 10:00", "score": 88, "path": [...]} adds that many
    look-alike stocks, each with one good story, so limits that need many trades can be tested."""
    b = sc.get("bulk")
    if not b:
        return sc
    sc = json.loads(json.dumps(sc))
    sc.setdefault("market", {})
    sc.setdefault("news", [])
    for i in range(1, int(b["count"]) + 1):
        sym = f"{b.get('prefix', 'B')}{i:02d}"
        name = f"{sym} Industries Inc."
        sc["market"][sym] = {"name": name, "prev_close": b.get("prev_close", 50.0),
                             "path": b.get("path", [["D1 09:30", 50.6]])}
        sc["news"].append({"id": f"bulk{i}", "ticker": sym, "at": b.get("at", "D1 10:00"),
                           "headline": f"{name} raises full-year revenue guidance above expectations",
                           "thesis": {"score": b.get("score", 72)}})
    return sc


class _NoSleep:
    """Stands in for the time module inside execution: retries between sells happen instantly."""

    def __getattr__(self, name):
        return getattr(_time, name)

    @staticmethod
    def sleep(_s):
        return None


# ---------------------------------------------------------------- expectations

def _pnl_sign(v) -> str:
    if v is None:
        return "none"
    return "+" if v > 0.005 else "-" if v < -0.005 else "0"


def check(res: Result) -> list[str]:
    """Compare a run with the scenario's 'expect' block. Returns readable failures (empty = pass)."""
    from anchorline.timeutil import parse_iso
    exp = res.scenario.get("expect", {})
    f: list[str] = []
    by_ticker: dict[str, list[dict]] = {}
    for t in res.trades:
        by_ticker.setdefault(t["ticker"], []).append(t)

    def want(field_name, got, expected, who):
        ok = got in expected if isinstance(expected, list) else got == expected
        if not ok:
            f.append(f"{who}: {field_name} is {got!r}, expected {expected!r}")

    for i, e in enumerate(exp.get("trades", [])):
        lst = by_ticker.get(e["ticker"], [])
        nth = e.get("nth", 1)
        who = f"trade {e['ticker']}#{nth}"
        if len(lst) < nth:
            f.append(f"{who}: no such trade (found {len(lst)} for {e['ticker']})")
            continue
        t = lst[nth - 1]
        for k in ("status", "stage", "exit_reason"):
            if k in e:
                want(k, t[k], e[k], who)
        if "reason_has" in e:
            text = f"{t.get('reject_reason') or ''} {t.get('reason_text') or ''}"
            for s in ([e["reason_has"]] if isinstance(e["reason_has"], str) else e["reason_has"]):
                if s.lower() not in text.lower():
                    f.append(f"{who}: reason does not mention {s!r} (got: {text.strip()[:220]!r})")
        if "pnl" in e:
            want("profit sign", _pnl_sign(t["pnl_usd"]), e["pnl"], who)
        if "ret_pct_between" in e:
            lo, hi = e["ret_pct_between"]
            r = t.get("ret_pct")
            if r is None or not (lo <= r <= hi):
                f.append(f"{who}: return {r}% outside [{lo}, {hi}]%")
        if "max_size_pct" in e and (t["size_pct"] or 0) > e["max_size_pct"]:
            f.append(f"{who}: size {t['size_pct']}% above {e['max_size_pct']}%")
        if "min_size_pct" in e and (t["size_pct"] or 0) < e["min_size_pct"]:
            f.append(f"{who}: size {t['size_pct']}% below {e['min_size_pct']}%")
        if "qty_frac" in e and t["qty"]:
            sub = next((s for s in res.submits if s["cid"] == t["id"]), None)
            if sub and abs(t["qty"] / sub["qty"] - e["qty_frac"]) > 0.05:
                f.append(f"{who}: kept {t['qty']} of {sub['qty']} shares, expected about {e['qty_frac']:.0%}")
        if "entered_after" in e:
            s = parse_iso(t["submitted_at"])
            if s is None or s < at(e["entered_after"]):
                f.append(f"{who}: order sent at {label(s)}, expected not before {e['entered_after']}")
        if "entered_before" in e:
            s = parse_iso(t["submitted_at"])
            if s is None or s > at(e["entered_before"]):
                f.append(f"{who}: order sent at {label(s)}, expected by {e['entered_before']}")
        for k, cmp in (("exited_before", lambda x, y: x <= y), ("exited_after", lambda x, y: x >= y)):
            if k in e:
                s = parse_iso(t["exit_filled_at"])
                if s is None or not cmp(s, at(e[k])):
                    f.append(f"{who}: sold at {label(s)}, expected {k.replace('_', ' ')} {e[k]}")
    if "trade_count" in exp:
        for tk, n in exp["trade_count"].items():
            got = len(by_ticker.get(tk, [])) if tk != "*" else len(res.trades)
            if got != n:
                f.append(f"{tk}: {got} trade records, expected {n}")
    if exp.get("no_trades") and res.trades:
        f.append(f"expected no trade records, found {[(t['ticker'], t['status'], t['stage']) for t in res.trades]}")
    if "status_counts" in exp:
        counts: dict[str, int] = {}
        for t in res.trades:
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        for st, n in exp["status_counts"].items():
            if counts.get(st, 0) != n:
                f.append(f"{counts.get(st, 0)} trades {st}, expected {n} (all: {counts})")
    news_by_key = {n["id"]: n for n in res.news}
    for e in exp.get("news", []):
        n = news_by_key.get(e["id"]) or news_by_key.get(f"alp:{e['id']}")
        if n is None:
            f.append(f"news {e['id']}: never stored")
            continue
        if "status" in e:
            want("status", n["status"], e["status"], f"news {e['id']}")
        if "reason_has" in e and e["reason_has"].lower() not in (n["status_reason"] or "").lower():
            f.append(f"news {e['id']}: reason does not mention {e['reason_has']!r} (got {n['status_reason']!r})")
    kinds = [ev.get("kind") for ev in res.events]
    for k in exp.get("events_has", []):
        if k not in kinds:
            f.append(f"no {k!r} event logged (logged: {sorted(set(kinds))})")
    for k in exp.get("events_not", []):
        if k in kinds:
            f.append(f"unexpected {k!r} event logged")
    if "rules_final" in exp:
        for k, v in exp["rules_final"].items():
            if res.final_rules.get(k) != v:
                f.append(f"rule {k} ended as {res.final_rules.get(k)!r}, expected {v!r}")
    if "flat_at_end" in exp and exp["flat_at_end"] and res.broker_positions:
        f.append(f"still holding {res.broker_positions} at the end")
    if "orders_sent" in exp:
        for tk, n in exp["orders_sent"].items():
            got = len([s for s in res.submits if s["symbol"] == tk])
            if got != n:
                f.append(f"{tk}: {got} buy orders sent to the broker, expected {n}")
    if "orders_placed" in exp:
        for tk, n in exp["orders_placed"].items():
            got = len([o for o in res.orders if o["symbol"] == tk and o["side"] == "buy"])
            if got != n:
                f.append(f"{tk}: {got} buy orders accepted by the broker, expected {n}")
    if "mail_count" in exp and len(res.mails) != exp["mail_count"]:
        f.append(f"{len(res.mails)} emails sent, expected {exp['mail_count']} ({[m['subject'] for m in res.mails]})")
    for want_subj in exp.get("mail_subjects_have", []):
        if not any(want_subj.lower() in m["subject"].lower() for m in res.mails):
            f.append(f"no email with {want_subj!r} in the subject (sent: {[m['subject'] for m in res.mails]})")
    if "ai_calls_max" in exp and len(res.ai_calls) > exp["ai_calls_max"]:
        f.append(f"{len(res.ai_calls)} AI calls, expected at most {exp['ai_calls_max']}")
    if "mail_subject_has" in exp:
        if not any(exp["mail_subject_has"].lower() in m["subject"].lower() for m in res.mails):
            f.append(f"no email with {exp['mail_subject_has']!r} in the subject "
                     f"(sent: {[m['subject'] for m in res.mails]})")
    # invariants that hold in every scenario, whatever it tests
    f += [f"INVARIANT: {v}" for v in res.violations]
    for t in res.trades:
        if t["status"] in ("open", "submitted", "exiting"):
            f.append(f"INVARIANT: trade {t['ticker']} still {t['status']} when the simulation ended")
    for ev in res.events:
        if ev.get("kind") == "rule_breach" and not exp.get("allow_breach"):
            f.append(f"INVARIANT: rule breach logged: {ev.get('message')}")
        if ev.get("kind", "").startswith("step_") and not exp.get("allow_step_errors"):
            f.append(f"INVARIANT: a job step crashed ({ev['kind']}): {(ev.get('message') or '')[:300]}")
    out: list[str] = []
    for msg in f:  # the same problem on every tick is one finding, with a count
        if msg not in out:
            out.append(msg)
    return [m + (f" (x{f.count(m)})" if f.count(m) > 1 else "") for m in out]


# ---------------------------------------------------------------- loading and running

def load_scenarios(path: Path | None = None) -> tuple[list[dict], dict]:
    data = json.loads((path or HERE / "scenarios.json").read_text(encoding="utf-8"))
    return data["scenarios"], data.get("defaults", {})


def run_scenario(sc: dict, defaults: dict | None = None) -> Result:
    res = Simulation(sc, defaults).run()
    res.failures = check(res)
    return res
