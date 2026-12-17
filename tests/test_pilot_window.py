"""One pilot window: every view reads pilot_start and pilot_end from settings, and no page invents its own dates.

The window is 16-31 December 2026. The landing page, the terminal, the family view and the owner view must all show
that same window, and no template may carry a hardcoded month or year.
"""
import re
from pathlib import Path

import pytest

from anchorline import db
from anchorline.settings import reload


@pytest.fixture()
def win_client(monkeypatch):
    monkeypatch.setenv("PILOT_START", "2026-12-16")
    monkeypatch.setenv("PILOT_END", "2026-12-31")
    reload()
    db.use_engine("sqlite:///:memory:")
    from anchorline.timeutil import iso, now_utc

    now = iso(now_utc())
    db.try_insert(db.snapshots, {"day": "2026-12-16", "equity": 100_000.0, "cash": 100_000.0, "spy_close": 600.0,
                                 "created_at": now})
    db.try_insert(db.trades, dict(
        id="T20261216-ABC-aaaaaa", news_id="alp:1", ticker="ABC", company="Acme Corp", sector="Industrials",
        source_name="benzinga", source_url="https://example.com/acme", published_at=now, event_type="guidance_raise",
        headline="Acme raises FY guidance", quote="Acme Corp today raised its full-year revenue guidance to $4.2 billion",
        thesis="Guidance raised 8%; drift likely.", reason_text="Bought ABC because ...", scores_json=None,
        score_total=78, trust_at_entry=0.5, conditions_version=1, qty=100, size_pct=5.0, entry_fill_px=50.0,
        entry_filled_at=now, exit_fill_px=52.0, exit_filled_at=now, status="closed", exit_reason="take_profit",
        pnl_usd=200.0, ret_pct=4.0, spy_ret_pct=0.5, abnormal_ret_pct=3.5, created_at=now, updated_at=now))
    from fastapi.testclient import TestClient
    from anchorline.web import app

    return TestClient(app)


VIEWS = ["/", "/karthik", "/family/07", "/owner"]


@pytest.mark.parametrize("path", VIEWS)
def test_every_view_shows_the_same_window(win_client, path):
    from anchorline.settings import settings

    s = settings()
    html = win_client.get(path).text
    assert f"{s.pilot_end:%d %b}" in html, f"{path} does not show the window's end date"
    assert f"{s.pilot_start:%d}" in html, f"{path} does not show the window's start date"
    # the old defaults must not survive anywhere as a window: 17-24 December
    assert "24 Dec 2026" not in html, f"{path} still shows an old window"


def test_the_settings_are_the_only_source_of_the_window():
    from anchorline.settings import settings

    s = settings()
    assert (s.pilot_start.isoformat(), s.pilot_end.isoformat()) == ("2026-12-16", "2026-12-31")


def test_no_template_hardcodes_a_window_date():
    """A date written into a template is the bug this guards against: every page must read the window from settings."""
    here = Path(__file__).resolve().parent.parent
    month = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
    hardcoded = re.compile(rf"\b\d{{1,2}}\s+{month}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b")
    offenders = []
    for path in sorted((here / "anchorline" / "templates").glob("*.html")):
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if hardcoded.search(line):
                offenders.append(f"{path.relative_to(here)}:{i}: {line.strip()[:90]}")
    assert not offenders, "hardcoded dates in templates:\n  " + "\n  ".join(offenders)
