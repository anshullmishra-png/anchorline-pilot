"""The Postgres pool must fail fast on a dead connection instead of hanging until Vercel's 60 s limit."""
from anchorline import db


def _captured(monkeypatch, url):
    seen = {}

    def fake_create_engine(u, **kw):
        seen.update(kw, url=u)
        return object()

    monkeypatch.setattr(db, "create_engine", fake_create_engine)
    db._pooled(url)
    return seen


def test_postgres_connections_time_out_and_keep_alive(monkeypatch):
    kw = _captured(monkeypatch, "postgresql+psycopg://u:p@host-pooler.example/db?sslmode=require")
    args = kw["connect_args"]
    assert args["connect_timeout"] <= 15
    assert args["keepalives"] == 1 and args["keepalives_idle"] <= 30
    # a dead connection is given up well inside Vercel's 60 s request limit
    assert args["keepalives_idle"] + args["keepalives_interval"] * args["keepalives_count"] < 60
    assert args["tcp_user_timeout"] < 60_000
    assert kw["pool_pre_ping"] and kw["pool_timeout"] <= 15


def test_other_databases_get_no_postgres_options(monkeypatch):
    assert _captured(monkeypatch, "sqlite:///local.db")["connect_args"] == {}
