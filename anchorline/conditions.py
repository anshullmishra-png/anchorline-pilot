"""The pilot's conditions: versioned, changeable by authenticated email, bounded by hard limits.

Committee rules (10% cap, 3-session hold, cash floor, no margin/shorting, news-backed reasons)
are HARD LIMITS: an email can tighten them but never loosen them past these bounds.
"""
from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import insert, select

from . import db
from .timeutil import iso, now_utc

# Long-only event types the system may trade.
EVENT_TYPES = [
    "earnings_beat_raise",
    "guidance_raise",
    "buyback",
    "material_contract",
    "regulatory_approval",
    "index_inclusion",
    "insider_buying",
    "activist_stake",
    "analyst_upgrade",
    "major_partnership",
    "major_product_launch",
]
# News sources the system follows. Karthik can narrow this by email ("only SEC filings").
# Two families: regulator filings, and news wires (every provider in Alpaca's feed: benzinga, fiscal.ai, ...).
SOURCES = ["SEC 8-K", "news wires"]
SOURCE_ALIASES = {"sec": "SEC 8-K", "sec 8-k": "SEC 8-K", "sec filings": "SEC 8-K", "8-k": "SEC 8-K",
                  "edgar": "SEC 8-K", "filings": "SEC 8-K", "regulator filings": "SEC 8-K",
                  "news wires": "news wires", "news": "news wires", "benzinga": "news wires",
                  "fiscal.ai": "news wires", "alpaca news": "news wires", "press releases": "news wires",
                  "news articles": "news wires", "wires": "news wires"}


def source_family(item: dict) -> str:
    return "SEC 8-K" if item.get("source") == "edgar" else "news wires"


def allowed_families(cond) -> set[str]:
    """Also reads rules saved before the family names existed (e.g. 'benzinga')."""
    return {SOURCE_ALIASES.get(str(s).strip().lower(), str(s).strip()) for s in cond.allowed_sources}

# Never traded, whatever the conditions say.
FORBIDDEN_EVENT_TYPES = ["ma_target", "offering_dilution", "rumor", "negative", "macro", "none", "other"]


class Conditions(BaseModel):
    max_position_pct: float = 10.0        # committee rule: no stock > 10% of portfolio
    max_entry_pct: float = 8.0            # headroom so price moves don't breach 10%
    min_cash_pct: float = 10.0            # never run out of cash
    max_hold_sessions: int = 3            # committee rule: sold within 3 trading days
    max_open_positions: int = 14
    max_new_trades_per_day: int = 8
    min_score: int = 65
    stop_loss_pct: float = 5.0
    take_profit_pct: float = 8.0
    min_price: float = 5.0
    min_avg_dollar_volume: float = 25_000_000
    max_move_pct: float = 12.0            # skip if already up more than this (priced in)
    min_move_pct: float = -2.0            # skip if the market is selling the "good" news
    blocked_tickers: list[str] = Field(default_factory=list)
    blocked_sectors: list[str] = Field(default_factory=list)
    min_market_cap_usd: float = 0.0       # 0 = no size rule; checked by code from SEC shares x live price
    allowed_sources: list[str] = Field(default_factory=lambda: list(SOURCES))
    allowed_event_types: list[str] = Field(default_factory=lambda: list(EVENT_TYPES))
    entry_start_et: str = "09:45"
    entry_cutoff_et: str = "15:00"
    last_day_entry_cutoff_et: str = "13:00"
    exit_sweep_et: str = "15:30"
    daily_loss_halt_pct: float = 3.0
    total_loss_flatten_pct: float = 6.0
    size_multiplier: float = 1.0
    target_trades: int = 20                # committee: completed round trips needed to judge the pilot
    paused: bool = False
    flatten_now: bool = False
    report_time_et: str = "08:30"
    extra_report_recipients: list[str] = Field(default_factory=list)
    free_text_rules: list[str] = Field(default_factory=list)


DESCRIPTIONS = {
    "max_position_pct": "max % of portfolio in one stock at any time (hard max 10)",
    "max_entry_pct": "max % of portfolio for a new position at entry (hard max 9.5, <= max_position_pct)",
    "min_cash_pct": "minimum cash kept, % of portfolio (hard min 5)",
    "max_hold_sessions": "max trading sessions a position is held, entry day = 1 (1 to 3)",
    "max_open_positions": "max positions held at once (1 to 20)",
    "max_new_trades_per_day": "max new entries per day (0 to 15)",
    "min_score": "minimum rubric score 0-100 to buy (hard min 50)",
    "stop_loss_pct": "stop-loss distance in % (1 to 15)",
    "take_profit_pct": "take-profit distance in % (2 to 30)",
    "min_price": "minimum share price in USD (hard min 1)",
    "min_avg_dollar_volume": "minimum 20-day average daily dollar volume (hard min 5,000,000)",
    "max_move_pct": "skip a stock already up more than this % since the prior close (2 to 30)",
    "min_move_pct": "skip a stock down more than this % since prior close, negative number (-10 to 0)",
    "blocked_tickers": "list of tickers never to buy (e.g. ['TSLA'])",
    "blocked_sectors": "list of sectors never to buy, from: Technology, Healthcare, Financials, Energy, Utilities, "
                       "Real Estate, Consumer, Industrials, Materials, Communication",
    "min_market_cap_usd": "only buy companies whose market value is at least this many US dollars "
                          "(e.g. 10000000000 for $10 billion; 0 = no rule)",
    "allowed_sources": f"news sources the system may trade on, subset of {SOURCES} (SEC 8-K = regulator filings, "
                       "news wires = all news providers such as Benzinga and fiscal.ai)",
    "allowed_event_types": f"list drawn only from {EVENT_TYPES}",
    "entry_start_et": "earliest new entry time, HH:MM US Eastern (09:30-16:00)",
    "entry_cutoff_et": "latest new entry time, HH:MM US Eastern (09:30-16:00)",
    "last_day_entry_cutoff_et": "latest entry time on the final pilot day, HH:MM ET",
    "exit_sweep_et": "time positions at their holding deadline are sold, HH:MM ET (09:35-15:55)",
    "daily_loss_halt_pct": "stop new entries for the day after this % daily loss (0.5 to 5)",
    "total_loss_flatten_pct": "sell everything and halt after this % loss since pilot start (1 to 10)",
    "size_multiplier": "scale all new position sizes (0.25 to 1.5)",
    "target_trades": "completed trades (buy and sell) the committee needs by the end of the pilot (1 to 60)",
    "paused": "true = no new entries (exits still run); false = resume",
    "flatten_now": "true = sell all positions now",
    "report_time_et": "daily report time, HH:MM US Eastern (must be before 09:30)",
    "extra_report_recipients": "extra report recipients (only addresses on the authorised domain)",
}

_HHMM = re.compile(r"^\d{1,2}:\d{2}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _minutes(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def validate_value(key: str, value: Any, cond: Conditions, authorized_domain: str) -> tuple[bool, Any, str]:
    """Return (ok, coerced_value, reason_if_not_ok). Pure function: the hard envelope lives here."""
    try:
        if key in ("max_position_pct",):
            v = float(value)
            if not (1 <= v <= 10):
                return False, None, "the committee's 10% per-stock cap cannot be raised"
            return True, v, ""
        if key == "max_entry_pct":
            v = float(value)
            if not (0.5 <= v <= min(9.5, cond.max_position_pct)):
                return False, None, "entry size must stay at or below 9.5% and the per-stock cap"
            return True, v, ""
        if key == "min_cash_pct":
            v = float(value)
            if not (5 <= v <= 95):
                return False, None, "cash floor must be between 5% and 95% (the account must never run out of cash)"
            return True, v, ""
        if key == "max_hold_sessions":
            v = int(value)
            if not (1 <= v <= 3):
                return False, None, "the committee's rule is to sell within three trading days"
            return True, v, ""
        if key == "max_open_positions":
            v = int(value)
            return (1 <= v <= 20, v, "must be between 1 and 20")
        if key == "target_trades":
            v = int(value)
            return (1 <= v <= 60, v, "must be between 1 and 60")
        if key == "max_new_trades_per_day":
            v = int(value)
            return (0 <= v <= 15, v, "must be between 0 and 15")
        if key == "min_score":
            v = int(value)
            return (50 <= v <= 100, v, "quality floor cannot go below 50 (a trade without a good reason is worse than none)")
        if key == "stop_loss_pct":
            v = float(value)
            return (1 <= v <= 15, v, "must be between 1% and 15%")
        if key == "take_profit_pct":
            v = float(value)
            return (2 <= v <= 30, v, "must be between 2% and 30%")
        if key == "min_price":
            v = float(value)
            return (1 <= v <= 1000, v, "must be between $1 and $1000")
        if key == "min_avg_dollar_volume":
            v = float(value)
            return (5e6 <= v <= 1e11, v, "must be at least $5M a day")
        if key == "max_move_pct":
            v = float(value)
            return (2 <= v <= 30, v, "must be between 2% and 30%")
        if key == "min_move_pct":
            v = float(value)
            return (-10 <= v <= 0, v, "must be between -10% and 0%")
        if key in ("blocked_tickers",):
            if isinstance(value, str):
                value = [value]
            v = sorted({str(x).upper().strip() for x in value if str(x).strip()})
            return True, v, ""
        if key == "blocked_sectors":
            from .companyinfo import SECTORS, canonical_sector

            if isinstance(value, str):
                value = [value]
            names = [str(x).strip() for x in value if str(x).strip()]
            canon = [canonical_sector(x) for x in names]
            if None in canon:
                bad = [n for n, c in zip(names, canon) if c is None]
                return False, None, f"unknown sector {bad}; sectors are {', '.join(SECTORS)}"
            return True, sorted(set(canon)), ""
        if key == "min_market_cap_usd":
            v = float(value)
            return (0 <= v <= 5e12, v, "must be between $0 and $5 trillion")
        if key == "allowed_sources":
            if isinstance(value, str):
                value = [value]
            canon = [SOURCE_ALIASES.get(str(x).strip().lower(), str(x).strip() if str(x).strip() in SOURCES else None)
                     for x in value]
            if not canon or None in canon:
                return False, None, f"sources must be chosen from {SOURCES}, and at least one"
            return True, [s for s in SOURCES if s in set(canon)], ""
        if key == "allowed_event_types":
            if isinstance(value, str):
                value = [value]
            v = [x for x in value if x in EVENT_TYPES]
            if len(v) != len(value):
                return False, None, f"event types must come from {EVENT_TYPES}"
            return True, v, ""
        if key in ("entry_start_et", "entry_cutoff_et", "last_day_entry_cutoff_et", "exit_sweep_et"):
            v = str(value)
            if not _HHMM.match(v):
                return False, None, "time must be HH:MM US Eastern"
            m = _minutes(v)
            if key == "exit_sweep_et":
                return (9 * 60 + 35 <= m <= 15 * 60 + 55, v, "exit time must be between 09:35 and 15:55 ET")
            return (9 * 60 + 30 <= m <= 16 * 60, v, "entry times must be within market hours 09:30-16:00 ET")
        if key == "report_time_et":
            v = str(value)
            if not _HHMM.match(v) or _minutes(v) >= 9 * 60 + 30:
                return False, None, "the report must go out before the 09:30 ET open"
            return True, v, ""
        if key == "daily_loss_halt_pct":
            v = float(value)
            return (0.5 <= v <= 5, v, "must be between 0.5% and 5%")
        if key == "total_loss_flatten_pct":
            v = float(value)
            return (1 <= v <= 10, v, "must be between 1% and 10%")
        if key == "size_multiplier":
            v = float(value)
            return (0.25 <= v <= 1.5, v, "must be between 0.25 and 1.5")
        if key in ("paused", "flatten_now"):
            if isinstance(value, str):
                value = value.strip().lower() in ("true", "yes", "1")
            return True, bool(value), ""
        if key == "extra_report_recipients":
            if isinstance(value, str):
                value = [value]
            v = [str(x).strip().lower() for x in value]
            bad = [x for x in v if not _EMAIL.match(x) or not x.endswith("@" + authorized_domain)]
            if bad:
                return False, None, f"reports can only go to addresses on {authorized_domain}"
            return True, sorted(set(v)), ""
        if key == "free_text_rules":
            if isinstance(value, str):
                value = [value]
            return True, [str(x)[:300] for x in value][:10], ""
    except (TypeError, ValueError):
        return False, None, "value could not be read"
    return False, None, "this setting cannot be changed by email (live trading, margin, shorting, keys and data sharing are fixed)"


def apply_diff(cond: Conditions, diff: dict[str, Any], authorized_domain: str) -> tuple[Conditions, dict, dict]:
    """Apply a requested change. Returns (new_conditions, applied{key: value}, declined{key: reason})."""
    data = cond.model_dump()
    applied, declined = {}, {}
    # validate entry pct against the (possibly new) position cap
    order = sorted(diff.keys(), key=lambda k: 0 if k == "max_position_pct" else 1)
    for key in order:
        value = diff[key]
        ok, v, reason = validate_value(key, value, Conditions(**data), authorized_domain)
        if ok:
            if data.get(key) != v:
                data[key] = v
                applied[key] = v
        else:
            declined[key] = reason
    # "sell everything" means stay out: buying stays paused until an explicit resume email
    if applied.get("flatten_now") is True and not data["paused"]:
        data["paused"] = True
        applied["paused"] = True
    # keep the entry size consistent with a tightened cap
    if data["max_entry_pct"] > data["max_position_pct"] - 0.5:
        data["max_entry_pct"] = max(0.5, data["max_position_pct"] - 0.5)
        applied.setdefault("max_entry_pct", data["max_entry_pct"])
    if data["entry_cutoff_et"] < data["entry_start_et"]:
        declined["entry_cutoff_et"] = "entry cutoff cannot be before entry start"
        data["entry_cutoff_et"] = cond.entry_cutoff_et
        applied.pop("entry_cutoff_et", None)
    return Conditions(**data), applied, declined


# Which direction makes each setting SAFER. Anything not listed (report time, recipients, take-profit, trade
# target, extra AI rules) is never treated as safer: it always waits for Karthik's confirmation.
_SAFER_IF_LOWER = {"max_position_pct", "max_entry_pct", "max_hold_sessions", "max_open_positions",
                   "max_new_trades_per_day", "stop_loss_pct", "max_move_pct", "daily_loss_halt_pct",
                   "total_loss_flatten_pct", "size_multiplier"}
_SAFER_IF_HIGHER = {"min_cash_pct", "min_score", "min_price", "min_avg_dollar_volume", "min_move_pct",
                    "min_market_cap_usd"}
_SAFER_IF_LATER = {"entry_start_et"}
_SAFER_IF_EARLIER = {"entry_cutoff_et", "last_day_entry_cutoff_et"}


def is_safer(key: str, old: Any, new: Any) -> bool:
    """True only if changing key from old to new can only reduce risk."""
    if key in _SAFER_IF_LOWER:
        return float(new) < float(old)
    if key in _SAFER_IF_HIGHER:
        return float(new) > float(old)
    if key in _SAFER_IF_LATER:
        return _minutes(new) > _minutes(old)
    if key in _SAFER_IF_EARLIER:
        return _minutes(new) < _minutes(old)
    if key in ("paused", "flatten_now"):
        return new is True and old is False
    if key in ("blocked_tickers", "blocked_sectors"):
        return set(new) > set(old)
    if key in ("allowed_event_types", "allowed_sources"):
        return set(new) < set(old)
    return False


def split_safer(cond: Conditions, diff: dict[str, Any], authorized_domain: str) -> tuple[dict, dict]:
    """Split a requested change into (safer part, everything else). Invalid values go to 'everything else',
    where apply_diff will decline them with a reason."""
    safe, rest = {}, {}
    for key, value in diff.items():
        ok, v, _ = validate_value(key, value, cond, authorized_domain)
        try:
            (safe if ok and is_safer(key, getattr(cond, key, None), v) else rest)[key] = value
        except (TypeError, ValueError):
            rest[key] = value
    return safe, rest


# ---------- storage ----------

def current() -> tuple[int, Conditions]:
    r = db.one(select(db.conditions).order_by(db.conditions.c.version.desc()).limit(1))
    if r is None:
        c = Conditions()
        db.run(insert(db.conditions).values(
            json=c.model_dump_json(), effective_at=iso(now_utc()), email_id=None,
            interpretation="Initial pilot conditions (committee rules + design defaults).", declined="{}",
        ))
        r = db.one(select(db.conditions).order_by(db.conditions.c.version.desc()).limit(1))
    return int(r["version"]), Conditions(**json.loads(r["json"]))


def save(cond: Conditions, email_id: str | None, interpretation: str, declined: dict) -> int:
    db.run(insert(db.conditions).values(
        json=cond.model_dump_json(), effective_at=iso(now_utc()), email_id=email_id,
        interpretation=interpretation, declined=json.dumps(declined),
    ))
    return current()[0]


def previous() -> tuple[int, Conditions, str] | None:
    """The rules as they were before the most recent change: (version, conditions, what the latest change did)."""
    rows = db.rows(select(db.conditions).order_by(db.conditions.c.version.desc()).limit(2))
    if len(rows) < 2:
        return None
    return int(rows[1]["version"]), Conditions(**json.loads(rows[1]["json"])), rows[0]["interpretation"] or ""


def undo_diff(cond: Conditions) -> dict[str, Any]:
    """The change that puts every setting back to the previous version (empty if there is nothing to undo)."""
    prev = previous()
    if prev is None:
        return {}
    _, before, _ = prev
    return {k: getattr(before, k) for k in Conditions.model_fields
            if k != "flatten_now" and getattr(before, k) != getattr(cond, k)}


def history() -> list[dict]:
    out = db.rows(select(db.conditions).order_by(db.conditions.c.version.desc()))
    for r in out:
        r["declined"] = json.loads(r["declined"] or "{}")
    return out


def schema_for_prompt(cond: Conditions | None = None) -> str:
    c = cond or Conditions()
    lines = [f"- {k} (current value {getattr(c, k)!r}; pilot default {getattr(Conditions(), k)!r}): {d}"
             for k, d in DESCRIPTIONS.items()]
    lines.append("- free_text_rules: any other instruction that cannot be expressed with the keys above, as a short rule")
    prev = previous() if cond is not None else None
    if prev:
        lines.append(f"- undo_last_change: true to put every setting back to how it was before the most recent change "
                     f"(the most recent change was: \"{prev[2][:200]}\"). Use for 'undo', 'reverse that', "
                     f"'go back to how it was'.")
    return "\n".join(lines)
