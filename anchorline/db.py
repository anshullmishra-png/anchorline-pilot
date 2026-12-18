"""Database schema and small helpers (SQLAlchemy Core).

Postgres (e.g. Neon) in production, SQLite locally and in tests. Every piece of state the
system relies on lives here, never in process memory, so a serverless restart loses nothing.
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    delete,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from .settings import settings
from .timeutil import iso, now_utc, parse_iso

md = MetaData()

news_items = Table(
    "news_items", md,
    Column("id", String(200), primary_key=True),
    Column("source", String(40)),          # alpaca_news | edgar
    Column("source_name", String(80)),     # e.g. benzinga, SEC 8-K
    Column("headline", Text),
    Column("summary", Text),
    Column("url", Text),
    Column("symbols", Text),               # JSON list
    Column("published_at", String(25), index=True),
    Column("content", Text),
    Column("content_hash", String(64), index=True),
    Column("fetched_at", String(25)),
    Column("status", String(24), index=True),
    Column("status_reason", Text),
    Column("ticker", String(12)),
    Column("event_type", String(40)),
    Column("triage_json", Text),
    Column("attempts", Integer, default=0),
    Column("claimed_at", String(25)),      # when a run took this item for triage, so two runs never screen it twice
)

trades = Table(
    "trades", md,
    Column("id", String(80), primary_key=True),   # also Alpaca client_order_id
    Column("news_id", String(200), index=True),
    Column("ticker", String(12), index=True),
    Column("company", Text),
    Column("sector", String(80)),
    Column("source_name", String(80)),
    Column("source_url", Text),
    Column("published_at", String(25)),
    Column("event_type", String(40)),
    Column("headline", Text),
    Column("quote", Text),
    Column("thesis", Text),
    Column("reason_text", Text),
    Column("scores_json", Text),
    Column("score_total", Integer),
    Column("trust_at_entry", Float),
    Column("conditions_version", Integer),
    Column("ref_price", Float),
    Column("move_pct", Float),
    Column("avg_dollar_volume", Float),
    Column("size_pct", Float),
    Column("qty", Integer),
    Column("limit_px", Float),
    Column("stop_px", Float),
    Column("target_px", Float),
    Column("entry_order_id", String(64)),
    Column("submitted_at", String(25)),
    Column("entry_fill_px", Float),
    Column("entry_filled_at", String(25)),
    Column("exit_deadline", String(10)),
    # proposed | submitting | submitted | open | exiting | closed | rejected | unfilled | expired
    Column("status", String(16), index=True),
    Column("stage", String(16)),           # where a rejection happened: precheck | verify | score | risk | broker
    Column("bar_at_reject", Integer),      # the score bar in force when a score rejection was recorded
    Column("floor_at_reject", Integer),    # and the risk floor in force then: either can free the idea later
    Column("reject_reason", Text),
    Column("exit_reason", String(40)),
    Column("exit_fill_px", Float),
    Column("exit_filled_at", String(25)),
    Column("pnl_usd", Float),
    Column("ret_pct", Float),
    Column("spy_ret_pct", Float),
    Column("abnormal_ret_pct", Float),
    Column("trust_updated", Boolean, default=False),
    Column("llm_cost_usd", Float, default=0.0),
    Column("created_at", String(25), index=True),
    Column("updated_at", String(25)),
)

conditions = Table(
    "conditions", md,
    Column("version", Integer, primary_key=True, autoincrement=True),
    Column("json", Text),
    Column("effective_at", String(25)),
    Column("email_id", String(300)),
    Column("interpretation", Text),
    Column("declined", Text),
)

source_trust = Table(
    "source_trust", md,
    Column("source", String(80), primary_key=True),
    Column("alpha", Float),
    Column("beta", Float),
    Column("updated_at", String(25)),
)

trust_updates = Table(
    "trust_updates", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("source", String(80)),
    Column("trade_id", String(80)),
    Column("outcome", String(10)),
    Column("abnormal_ret_pct", Float),
    Column("before", Float),
    Column("after", Float),
    Column("created_at", String(25)),
)

llm_calls = Table(
    "llm_calls", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String(25), index=True),
    Column("model", String(60)),
    Column("purpose", String(40)),
    Column("prompt_version", String(40)),
    Column("tokens_in", Integer),
    Column("tokens_out", Integer),
    Column("cost_usd", Float),
    Column("ref", String(200)),
    Column("ok", Boolean),
    Column("error", Text),
    Column("latency_s", Float),
)

emails = Table(
    "emails", md,
    Column("id", String(300), primary_key=True),   # Message-ID
    Column("uid", Integer),
    Column("from_addr", String(200)),
    Column("subject", Text),
    Column("received_at", String(25)),
    Column("authenticated", Boolean),
    Column("auth_detail", Text),
    Column("intent", String(30)),
    Column("action_json", Text),
    Column("reply_sent", Boolean, default=False),
    Column("body_excerpt", Text),
    Column("processed_at", String(25)),
)

job_runs = Table(
    "job_runs", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job", String(40), index=True),
    Column("started_at", String(25)),
    Column("finished_at", String(25)),
    Column("ok", Boolean),
    Column("detail", Text),
)

snapshots = Table(
    "snapshots", md,
    Column("day", String(10), primary_key=True),
    Column("equity", Float),
    Column("cash", Float),
    Column("spy_close", Float),
    Column("created_at", String(25)),
)

kv = Table(
    "kv", md,
    Column("key", String(100), primary_key=True),
    Column("value", Text),
    Column("updated_at", String(25)),
)

locks = Table(
    "locks", md,
    Column("name", String(120), primary_key=True),
    Column("created_at", String(25)),
)

events = Table(  # human-readable audit log: breaches, halts, errors, notable actions
    "events", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String(25), index=True),
    Column("level", String(10)),   # info | warn | breach | error
    Column("kind", String(40)),
    Column("message", Text),
)

_engine: Engine | None = None

# create_all() only creates missing tables, never missing columns, so a column added after the first deploy would
# be absent from the live database and every insert naming it would fail. Add those on the way in.
_LATE_COLUMNS = {"trades": {"bar_at_reject": "INTEGER", "floor_at_reject": "INTEGER"},
                 "news_items": {"claimed_at": "VARCHAR(25)"}}


def _add_late_columns(eng: Engine) -> None:
    for table, columns in _LATE_COLUMNS.items():
        try:
            have = {c["name"] for c in inspect(eng).get_columns(table)}
        except Exception:  # table not created yet (create_all runs first): nothing to add
            continue
        for name, ddl in columns.items():
            if name in have:
                continue
            try:
                with eng.begin() as c:
                    c.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
            except Exception:  # another instance added it first, or no DDL rights: the insert reports it loudly
                pass


def _normalise_url(url: str) -> str:
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def engine() -> Engine:
    global _engine
    if _engine is None:
        url = _normalise_url(settings().database_url)
        if url.startswith("sqlite") and ":memory:" in url:
            _engine = create_engine(url, poolclass=StaticPool, connect_args={"check_same_thread": False})
        else:
            _engine = _pooled(url)
        md.create_all(_engine)
        _add_late_columns(_engine)
    return _engine


# A connection that dies silently (a half-open socket after a network blip or a Neon restart) used to make the next
# query wait until Vercel killed the request at 60 s: a page that never loads, or a job that never finishes.
# These make a dead connection fail within ~20 s instead, so the request errors and the next tick reconnects.
# (A server-side statement_timeout is not set here: Neon's pooler shares sessions between clients, so a
# per-connection setting would not reliably apply.)
PG_CONNECT_ARGS = {
    "connect_timeout": 10,        # seconds to open a connection
    "keepalives": 1,              # probe a quiet connection ...
    "keepalives_idle": 10,        # ... after 10 s of silence
    "keepalives_interval": 5,     # ... every 5 s
    "keepalives_count": 3,        # ... and give up after 3 unanswered probes
    "tcp_user_timeout": 20000,    # ms: drop the connection if sent data goes unacknowledged this long
}


def _pooled(url: str) -> Engine:
    """Reuse connections within a warm function instance. Opening a new TLS connection to Neon for every query
    cost ~0.1-0.2 s each (a 50-item news page took ~20 s). pre_ping drops connections Neon closed while the
    compute scaled to zero; recycle keeps them younger than Neon's idle timeout."""
    args = dict(PG_CONNECT_ARGS) if url.startswith("postgresql") else {}
    return create_engine(url, pool_size=3, max_overflow=7, pool_pre_ping=True, pool_recycle=240, pool_timeout=10,
                         connect_args=args)


def use_engine(url: str) -> Engine:
    """For tests and scripts: point the module at another database."""
    global _engine
    _engine = None
    url = _normalise_url(url)
    if ":memory:" in url:
        _engine = create_engine(url, poolclass=StaticPool, connect_args={"check_same_thread": False})
    else:
        _engine = _pooled(url)
    md.create_all(_engine)
    _add_late_columns(_engine)
    return _engine


def rows(stmt) -> list[dict[str, Any]]:
    with engine().connect() as c:
        return [dict(r._mapping) for r in c.execute(stmt)]


def one(stmt) -> dict[str, Any] | None:
    r = rows(stmt)
    return r[0] if r else None


def run(stmt) -> int:
    with engine().begin() as c:
        res = c.execute(stmt)
        return res.rowcount if res.rowcount is not None else 0


def try_insert(table: Table, values: dict) -> bool:
    try:
        with engine().begin() as c:
            c.execute(insert(table).values(**values))
        return True
    except IntegrityError:
        return False


def kv_get(key: str, default: Any = None) -> Any:
    r = one(select(kv.c.value).where(kv.c.key == key))
    if r is None:
        return default
    try:
        return json.loads(r["value"])
    except Exception:
        return r["value"]


def kv_set(key: str, value: Any) -> None:
    val = json.dumps(value)
    n = run(update(kv).where(kv.c.key == key).values(value=val, updated_at=iso(now_utc())))
    if n == 0 and not try_insert(kv, {"key": key, "value": val, "updated_at": iso(now_utc())}):
        run(update(kv).where(kv.c.key == key).values(value=val, updated_at=iso(now_utc())))


def claim(name: str) -> bool:
    """Once-only lock (e.g. 'report:2026-12-14'). True if this caller got it."""
    return try_insert(locks, {"name": name, "created_at": iso(now_utc())})


def release_if_stale(name: str, older_than_s: float) -> bool:
    """Free a lock left behind by a crashed run. True if it was stale and has been removed."""
    r = one(select(locks).where(locks.c.name == name))
    if r is None:
        return False
    age = (now_utc() - (parse_iso(r["created_at"]) or now_utc())).total_seconds()
    if age < older_than_s:
        return False
    release(name)
    return True


def release(name: str) -> None:
    run(delete(locks).where(locks.c.name == name))


def log_event(level: str, kind: str, message: str) -> None:
    try_insert(events, {"at": iso(now_utc()), "level": level, "kind": kind, "message": message[:4000]})


def update_trade(trade_id: str, **values) -> None:
    values["updated_at"] = iso(now_utc())
    run(update(trades).where(trades.c.id == trade_id).values(**values))
