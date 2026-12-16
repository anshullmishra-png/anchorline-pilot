"""Source trust that learns from closed trades (bounded Beta-Bernoulli).

A source that keeps leading the system wrong counts for less, but with strong priors and a
noise band so that one week of ~20 trades nudges trust rather than swinging it.
"""
from __future__ import annotations

from sqlalchemy import insert, select, update

from . import db
from .timeutil import iso, now_utc

TRUST_MIN, TRUST_MAX = 0.30, 0.90
NOISE_BAND_PCT = 0.25  # |abnormal return| below this is noise: no update
CORROBORATION_BELOW = 0.35

# Prior pseudo-counts (alpha, beta) by source family. Primary sources start higher.
PRIORS = {
    "SEC 8-K": (6.0, 4.0),
    "businesswire": (6.0, 4.0),
    "globenewswire": (6.0, 4.0),
    "prnewswire": (6.0, 4.0),
    "benzinga": (5.0, 5.0),
    "analyst": (4.0, 6.0),
}
DEFAULT_PRIOR = (5.0, 5.0)


def prior_for(source: str) -> tuple[float, float]:
    s = source.lower()
    for k, v in PRIORS.items():
        if k.lower() == s or k.lower() in s:
            return v
    return DEFAULT_PRIOR


def trust_value(alpha: float, beta: float) -> float:
    return max(TRUST_MIN, min(TRUST_MAX, alpha / (alpha + beta)))


def outcome(abnormal_ret_pct: float, band: float = NOISE_BAND_PCT) -> str:
    if abnormal_ret_pct > band:
        return "win"
    if abnormal_ret_pct < -band:
        return "loss"
    return "neutral"


def updated(alpha: float, beta: float, result: str) -> tuple[float, float]:
    if result == "win":
        return alpha + 1, beta
    if result == "loss":
        return alpha, beta + 1
    return alpha, beta


def trust_key(source_name: str, event_type: str) -> str:
    return "analyst" if event_type == "analyst_upgrade" else (source_name or "unknown")


# ---------- storage ----------

def _get(source: str) -> tuple[float, float]:
    r = db.one(select(db.source_trust).where(db.source_trust.c.source == source))
    if r is None:
        a, b = prior_for(source)
        if not db.try_insert(db.source_trust, {"source": source, "alpha": a, "beta": b, "updated_at": iso(now_utc())}):
            r = db.one(select(db.source_trust).where(db.source_trust.c.source == source))
            return float(r["alpha"]), float(r["beta"])
        return a, b
    return float(r["alpha"]), float(r["beta"])


def trust_for(source: str) -> float:
    a, b = _get(source)
    return trust_value(a, b)


def record_outcome(source: str, trade_id: str, abnormal_ret_pct: float) -> tuple[str, float, float]:
    a, b = _get(source)
    before = trust_value(a, b)
    res = outcome(abnormal_ret_pct)
    a2, b2 = updated(a, b, res)
    after = trust_value(a2, b2)
    db.run(update(db.source_trust).where(db.source_trust.c.source == source)
           .values(alpha=a2, beta=b2, updated_at=iso(now_utc())))
    db.run(insert(db.trust_updates).values(source=source, trade_id=trade_id, outcome=res,
                                           abnormal_ret_pct=abnormal_ret_pct, before=before, after=after,
                                           created_at=iso(now_utc())))
    return res, before, after


def table() -> list[dict]:
    out = []
    for r in db.rows(select(db.source_trust).order_by(db.source_trust.c.source)):
        r["trust"] = trust_value(r["alpha"], r["beta"])
        pa, pb = prior_for(r["source"])
        r["prior"] = trust_value(pa, pb)
        # real outcomes only: alpha/beta include the starting pseudo-counts, which are not trades
        r["wins"], r["losses"] = max(0, round(r["alpha"] - pa)), max(0, round(r["beta"] - pb))
        out.append(r)
    return out
