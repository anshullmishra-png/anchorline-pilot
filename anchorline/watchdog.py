"""Watchdog: tell the investment head when part of the system goes quiet, at most once an hour per problem.

Two layers. Inside: every fast job checks that the think and analyse jobs are still checking in. Outside: a
GitHub Actions workflow restarts the scheduler if it has stopped and calls alert() through /api/cron/alert.
"""
from __future__ import annotations

from datetime import timedelta

from . import db, mailer
from .settings import settings
from .timeutil import iso, now_utc, parse_iso

STALE_AFTER_MIN = 15
QUIET_FOR_MIN = 60  # one email per problem per hour


def alert(kind: str, message: str) -> bool:
    """Email the report recipients about a problem. Returns False if one was sent for this kind within the hour."""
    last = db.kv_get(f"alert_last:{kind}")
    if last and now_utc() - parse_iso(last) < timedelta(minutes=QUIET_FOR_MIN):
        return False
    db.kv_set(f"alert_last:{kind}", iso(now_utc()))
    db.log_event("warn", "watchdog", f"{kind}: {message}")
    s = settings()
    link = f"{s.public_url}/karthik/system" if s.public_url else "the System page of the dashboard"
    mailer.send(s.report_to, f"[Anchorline] Needs a look: {message[:70]}",
                f"{message}\n\nOpen positions are not affected: their stop-loss and take-profit orders sit at the "
                f"broker and work even if our jobs stop.\n\nDetails: {link}\n\n"
                f"You will get at most one email an hour about this.\n\n"
                "Anchorline news-driven pilot (paper account, automated)")
    return True


def check_jobs() -> dict:
    """Run by the fast job: are think and analyse still checking in?"""
    stale = {}
    for job in ("think", "analyse"):
        at = db.kv_get(f"heartbeat:{job}")
        if at:
            mins = (now_utc() - parse_iso(at)).total_seconds() / 60
            if mins > STALE_AFTER_MIN:
                stale[job] = round(mins)
    sent = False
    if stale:
        what = {"think": "reading news", "analyse": "analysing ideas"}
        sent = alert("jobs", "The " + " and ".join(f"{j} job ({what[j]}) has not run for {m} minutes"
                                                    for j, m in stale.items()) + ".")
    return {"stale": stale, "alerted": sent}
