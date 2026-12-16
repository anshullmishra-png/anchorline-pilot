"""Email authentication (Critical) and dashboard/report smoke tests on a seeded local database."""
import email
import os

import pytest

os.environ.setdefault("CRON_SECRET", "test-secret")
os.environ["ALPACA_API_KEY_ID"] = ""  # no broker in tests -> dashboards fall back to snapshots

from anchorline import db  # noqa: E402
from anchorline.mailer import authenticate, body_text  # noqa: E402
from anchorline.settings import reload  # noqa: E402

AUTH = ["squad_1@pg27.mesaschool.co"]
GOOD = ("mx.google.com; dkim=pass header.i=@pg27.mesaschool.co header.s=google header.b=abc; "
        "spf=pass (google.com: domain of squad_1@pg27.mesaschool.co designates 1.2.3.4 as permitted sender) "
        "smtp.mailfrom=squad_1@pg27.mesaschool.co; dmarc=pass (p=NONE) header.from=pg27.mesaschool.co")


def test_authentic_sender_passes():
    ok, why = authenticate("Squad_1@pg27.mesaschool.co", [GOOD], AUTH)
    assert ok, why


def test_unknown_sender_rejected():
    assert not authenticate("anand.owner@gmail.com", [GOOD], AUTH)[0]


def test_spoofed_from_rejected():
    spoof = "mx.google.com; dkim=fail header.i=@pg27.mesaschool.co; spf=softfail smtp.mailfrom=x@evil.com; dmarc=fail header.from=pg27.mesaschool.co"
    assert not authenticate("squad_1@pg27.mesaschool.co", [spoof], AUTH)[0]


def test_only_our_server_header_is_trusted():
    forged_lower = "evil.example; dkim=pass header.i=@pg27.mesaschool.co"
    real_top = "mx.google.com; dkim=none; spf=fail smtp.mailfrom=x@evil.com; dmarc=fail header.from=pg27.mesaschool.co"
    assert not authenticate("squad_1@pg27.mesaschool.co", [real_top, forged_lower], AUTH)[0]


def test_quoted_history_is_dropped():
    raw = ("From: a@b.c\nContent-Type: text/plain\n\nKeep 30% cash from now on.\n\n"
           "On Mon, 14 Dec 2026, Pilot wrote:\n> old instruction: go all in\n")
    text = body_text(email.message_from_string(raw))
    assert "30% cash" in text and "all in" not in text


@pytest.fixture()
def client(monkeypatch):
    # the test data is stamped "now", so the pilot window must already have started
    from anchorline.timeutil import now_et as _now
    monkeypatch.setenv("PILOT_START", (_now().date().replace(day=1)).isoformat())
    reload()
    db.use_engine("sqlite:///:memory:")
    from anchorline.timeutil import iso, now_utc
    now = iso(now_utc())
    db.try_insert(db.snapshots, {"day": "2026-12-14", "equity": 100_420.0, "cash": 61_000.0, "spy_close": 600.0, "created_at": now})
    db.try_insert(db.trades, dict(
        id="T20261214-ABC-aaaaaa", news_id="alp:1", ticker="ABC", company="Acme Corp", sector="Industrials",
        source_name="benzinga", source_url="https://example.com/acme", published_at=now, event_type="guidance_raise",
        headline="Acme raises FY guidance", quote="Acme Corp today raised its full-year revenue guidance to $4.2 billion",
        thesis="Guidance raised 8%; drift likely.", reason_text="Bought ABC because ...", scores_json=None,
        score_total=78, trust_at_entry=0.5, conditions_version=1, qty=100, size_pct=5.0, entry_fill_px=50.0,
        entry_filled_at=now, exit_fill_px=52.0, exit_filled_at=now, status="closed", exit_reason="take_profit",
        pnl_usd=200.0, ret_pct=4.0, spy_ret_pct=0.5, abnormal_ret_pct=3.5, created_at=now, updated_at=now))
    db.try_insert(db.trades, dict(id="T-REJ", news_id="alp:2", ticker="XYZ", source_name="SEC 8-K",
                                  source_url="https://www.sec.gov/x", status="rejected", stage="score",
                                  reject_reason="score 58 below minimum 65", score_total=58, created_at=now, updated_at=now))
    from fastapi.testclient import TestClient
    from anchorline.web import app
    return TestClient(app)


@pytest.mark.parametrize("path", ["/", "/karthik", "/family/07", "/owner", "/health"])
def test_pages_render(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]


def test_family_view_shows_only_its_share(client):
    r = client.get("/family/07")
    assert "6.5%" in r.text and "Family 01" not in r.text


def test_vercel_rewrite_path_restored(client):
    r = client.get("/api/index?__p=/family/07&t=x")
    assert r.status_code == 200 and "Family 07" in r.text
    assert client.get("/api/index?__p=/").status_code == 200
    assert client.get("/api/index?__p=/health").json()["paper_only"] is True


def test_cron_requires_secret(client):
    assert client.get("/api/cron/fast").status_code == 401
    assert client.get("/api/cron/fast", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_report_builds_from_db(client):
    from anchorline.report import build_report
    subj, text = build_report("daily")
    assert "Daily report" in subj and "PORTFOLIO" in text and "CONDITIONS IN FORCE" in text


def test_admin_endpoints_need_secret(client):
    assert client.get("/api/admin/check").status_code in (401, 503)
    assert client.post("/api/admin/lock-account").status_code in (401, 503)
    assert client.get("/api/admin/evals").status_code in (401, 503)


def test_eval_cases_load():
    from evals.run_evals import all_cases
    kinds = {k for k, _ in all_cases()}
    assert kinds == {"email", "news"} and len(all_cases()) >= 28


TERMINAL = ["/karthik", "/karthik/portfolio", "/karthik/desk", "/karthik/desk?w=pilot", "/karthik/intel?w=7d",
            "/karthik/risk", "/karthik/committee", "/karthik/performance", "/karthik/audit", "/karthik/system",
            "/karthik/classic", "/karthik/idea/T20261214-ABC-aaaaaa", "/karthik/idea/T-REJ"]


@pytest.mark.parametrize("path", TERMINAL)
def test_terminal_pages_render(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]
    assert "anchorline" in r.text.lower()


def test_terminal_shows_real_rejection_and_trade(client):
    assert "score 58 below minimum 65" in client.get("/karthik/desk?w=pilot").text
    memo = client.get("/karthik/idea/T20261214-ABC-aaaaaa").text
    assert "Acme Corp today raised its full-year revenue guidance" in memo and "take profit" in memo


def test_dashboards_have_no_write_controls(client):
    """The redesign is read-only: no forms or POST actions that could change rules or place orders."""
    for path in TERMINAL + ["/", "/owner", "/family/07"]:
        html = client.get(path).text.lower()
        assert "<form" not in html and 'method="post"' not in html, path


def test_unknown_idea_404(client):
    assert client.get("/karthik/idea/nope").status_code == 404


def test_curve_api_falls_back_to_snapshots(client):
    d = client.get("/karthik/api/curve?range=1D").json()
    assert d["points"][0]["equity"] > 0 and d["points"][-1]["t"] == "Now"


def test_command_page_shows_weekly_theme_and_reasons(client):
    from anchorline import db, weekly
    from anchorline.timeutil import now_et
    db.kv_set(f"theme:{weekly.week_key(now_et().date())}",
              {"theme": "Jet fuel squeezes airlines", "rationale": "Oil is up.", "watchlist": ["DAL"],
               "why": {"DAL": "Fuel is a big share of Delta's costs."}})
    from anchorline.timeutil import iso, now_utc
    db.try_insert(db.trades, dict(id="T-NOSCORE", ticker="ZZZ", status="rejected", stage="precheck",
                                  reject_reason="price below $5", created_at=iso(now_utc())))
    r = client.get("/karthik")
    assert r.status_code == 200, r.text[:300]  # an unscored rejection must not break sorting
    html = r.text
    assert "Latest idea" in html or "Latest trade" in html
    rules = client.get("/karthik/risk").text  # the theme lives with the rules it changes
    assert "Jet fuel squeezes airlines" in rules and "Fuel is a big share of Delta" in rules



def test_voyage_pins_trades_on_the_pilot_line():
    from datetime import datetime
    from anchorline import views
    from anchorline.timeutil import ET, iso
    d = views.pilot_days()[0]["d"]
    at = lambda h, m: iso(datetime(d.year, d.month, d.day, h, m, tzinfo=ET))
    g = {"curve": [], "spy_base": None, "account": {"equity": 100500.0},
         "trades": [{"ticker": "ACME", "entry_filled_at": at(10, 0), "exit_filled_at": at(15, 0), "pnl_usd": -40.0,
                     "entry_fill_px": 10.0, "exit_fill_px": 9.6}]}
    v = views.voyage(g)
    assert [p["kind"] for p in v["pins"]] == ["buy", "loss"] and v["pins"][1]["label"] == "-$40"
    assert v["pins"][0]["x"] < v["pins"][1]["x"] < v["days"][1]["x"]
    g["trades"].append({"ticker": "BETA", "entry_filled_at": at(10, 0), "exit_filled_at": at(15, 0), "pnl_usd": 90.0,
                        "entry_fill_px": 5.0, "exit_fill_px": 5.9})
    v = views.voyage(g)  # same-minute trades share one pin
    assert [(p["kind"], p["label"]) for p in v["pins"]] == [("buy", "ACME, BETA"), ("win", "-$40 / +$90")]
    r = views.ribbon([900, 40, 3, 0, 0])
    assert len(r["points"].split()) == 20


def test_owner_and_family_can_switch_back_to_the_main_dashboard(client):
    for path in ("/owner", "/family/07"):
        html = client.get(path).text
        assert 'href="/karthik' in html and "Main dashboard" in html
        assert 'href="/owner' in html and 'href="/family/07' in html


def test_main_dashboard_switches_between_all_three_views(client):
    for path in ("/karthik", "/karthik/portfolio"):
        html = client.get(path).text
        assert "Switch view" in html and 'href="/owner' in html and 'href="/family/07' in html


def test_guided_tour_loads_once_per_page(client):
    for path in ("/karthik", "/karthik/portfolio", "/owner", "/family/07"):
        assert client.get(path).text.count("var PAGES=[") == 1, path


def test_daily_bars_give_each_days_own_return(monkeypatch):
    from datetime import date, datetime
    from anchorline import views
    from anchorline.timeutil import ET
    d1, d2, d3 = date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)
    monkeypatch.setattr(views, "pilot_days", lambda now=None: [{"d": d1, "state": "past"}, {"d": d2, "state": "today"},
                                                               {"d": d3, "state": "next"}])
    monkeypatch.setattr(views, "now_et", lambda: datetime(2026, 12, 15, 12, 0, tzinfo=ET))
    monkeypatch.setattr(views, "settings", lambda: type("S", (), {"pilot_start_equity": 100000.0})())
    g = {"curve": [{"day": "2026-12-14", "equity": 101000.0, "spy": 101.0}], "spy_base": 100.0,
         "spy_now": 99.99, "account": {"equity": 99990.0}}
    b = views.daily_bars(g)
    assert [x["state"] for x in b] == ["past", "today", "next"]
    assert round(b[0]["us"], 6) == 1.0 and round(b[0]["spy"], 6) == 1.0
    assert round(b[1]["us"], 2) == -1.0 and round(b[1]["spy"], 2) == -1.0  # today is measured from yesterday's close
    assert b[2]["us"] is None and b[2]["spy"] is None


def test_front_door_opens_even_if_live_data_fails(client, monkeypatch):
    from anchorline import web

    def boom():
        raise RuntimeError("broker down")
    monkeypatch.setattr(web, "_data", boom)
    r = client.get("/")
    assert r.status_code == 200 and "Three views, one system" in r.text and 'href="/karthik' in r.text


def test_favicon_served_and_linked_on_every_view(client):
    for path in ("/favicon.svg", "/favicon.ico"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml") and "<svg" in r.text
    for path in ("/", "/karthik", "/karthik/portfolio", "/owner", "/family/07"):
        assert 'rel="icon" href="/favicon.svg?v=3"' in client.get(path).text, path


def test_after_the_us_close_the_next_session_is_tonight(monkeypatch):
    """Tue 10:00 IST is still Mon 23:30 in New York: Monday is done, Tuesday is tonight (the bug users saw)."""
    from datetime import date, datetime
    from anchorline import views
    from anchorline.timeutil import ET, IST
    monkeypatch.setattr(views, "settings", lambda: type("S", (), {"pilot_start": date(2026, 12, 14), "pilot_end": date(2026, 12, 18)})())
    tue_morning_ist = datetime(2026, 12, 15, 10, 0, tzinfo=IST)
    assert views.active_session(tue_morning_ist) == date(2026, 12, 15)
    days = {d["d"].strftime("%a"): (d["state"], d["when"]) for d in views.pilot_days(tue_morning_ist)}
    assert days["Mon"][0] == "past" and days["Tue"] == ("today", "tonight") and days["Wed"][0] == "next"
    assert views.pilot_days(datetime(2026, 12, 15, 11, 0, tzinfo=ET))[1]["when"] == "live"  # Tue 11:00 ET, market open
    assert views.active_session(datetime(2026, 12, 18, 16, 30, tzinfo=ET)) is None  # after the last close: pilot over


def test_alert_endpoint_needs_the_cron_secret(client):
    r = client.post("/api/cron/alert", json={"kind": "x", "message": "test"})
    assert r.status_code in (401, 403)


def test_async_cron_starts_the_job_and_answers_at_once(client, monkeypatch):
    import httpx
    from anchorline.settings import reload
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    monkeypatch.setenv("PUBLIC_URL", "https://example.test")
    reload()
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append((url, headers))
        raise httpx.ReadTimeout("job still running")
    monkeypatch.setattr(httpx, "get", fake_get)
    auth = {"Authorization": "Bearer s3cret"}
    for job in ("think", "analyse"):
        r = client.get(f"/api/cron/{job}?async=1", headers=auth)
        assert r.status_code == 200 and r.json()["dispatched"] is True
    # the second call goes to the plain endpoint (no async flag, so no loop) with the secret
    assert [c[0] for c in calls] == ["https://example.test/api/cron/think", "https://example.test/api/cron/analyse"]
    assert calls[0][1] == auth
    assert client.get("/api/cron/think?async=1").status_code == 401          # still needs the secret


def test_async_cron_reports_a_failed_start(client, monkeypatch):
    import httpx
    from anchorline.settings import reload
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    monkeypatch.setenv("PUBLIC_URL", "https://example.test")
    reload()
    monkeypatch.setattr(httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
    r = client.get("/api/cron/think?async=1", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 502 and r.json()["dispatched"] is False


def test_home_survives_an_open_trade_without_a_fill_time(client):
    from anchorline import db
    from anchorline.timeutil import iso, now_utc
    db.try_insert(db.trades, dict(id="T-NOFILL", ticker="NOF", status="open", stage="executed", created_at=iso(now_utc())))
    db.try_insert(db.trades, dict(id="T-FILL", ticker="FIL", status="closed", stage="executed", created_at=iso(now_utc()),
                                  entry_filled_at=iso(now_utc()), entry_fill_px=10.0, qty=5,
                                  exit_filled_at=iso(now_utc()), exit_fill_px=10.1, exit_reason="take_profit", ret_pct=1.0))
    r = client.get("/karthik")
    assert r.status_code == 200 and "NOF" in r.text and "FIL" in r.text


NAV = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


def test_a_browser_opening_home_gets_the_loading_screen_first(client):
    r = client.get("/", headers=NAV)
    assert r.status_code == 200 and 'id="al-loader"' in r.text and "X-Al-Full" in r.text
    assert "Three views, one system" not in r.text and r.headers["cache-control"] == "no-store"


def test_the_loading_screen_fetch_and_scripts_get_the_full_home_page(client):
    for headers, path in ((dict(NAV, **{"X-Al-Full": "1"}), "/"), ({}, "/"), (NAV, "/?full=1")):
        r = client.get(path, headers=headers)
        assert r.status_code == 200 and "Three views, one system" in r.text and 'id="al-loader"' not in r.text


def test_first_session_a_day_away_is_not_tonight(monkeypatch):
    """Wed 16 Dec 19:00 IST, pilot starts Thu 17 Dec: Thursday is next, not tonight (tonight is Wednesday's session)."""
    from datetime import date, datetime
    from anchorline import views
    from anchorline.timeutil import ET, IST
    monkeypatch.setattr(views, "settings", lambda: type("S", (), {"pilot_start": date(2026, 12, 17), "pilot_end": date(2026, 12, 24)})())
    days = views.pilot_days(datetime(2026, 12, 16, 19, 0, tzinfo=IST))
    assert (days[0]["state"], days[0]["when"]) == ("today", "next")
    # Thu 17 Dec 10:00 IST is Wed 23:30 ET: Thursday's session opens in 10 h, so it is tonight
    assert views.pilot_days(datetime(2026, 12, 17, 10, 0, tzinfo=IST))[0]["when"] == "tonight"
    assert views.pilot_days(datetime(2026, 12, 17, 10, 0, tzinfo=ET))[0]["when"] == "live"
