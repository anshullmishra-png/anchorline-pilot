"""The end-to-end eval harness itself works (with a fake classifier, so no Gemini key is needed here)."""
import json
from pathlib import Path

from anchorline.prompts import ChangeItem, EmailOut
from anchorline.settings import reload

ROOT = Path(__file__).resolve().parent.parent


def _out(role, changes, intent="CONDITION_CHANGE", fam=""):
    return EmailOut(intent=intent, changes=[ChangeItem(key=k, value_json=v) for k, v in changes],
                    free_text_rule="", interpretation="x", ambiguous=False, question="", sender_role=role,
                    family_id=fam, asked_family_id="", forwarded=False, confirms_pending=False)


def _case(cid):
    rows = [json.loads(l) for l in (ROOT / "evals" / "cases_flow.jsonl").read_text().splitlines() if l.strip()]
    return next(c for c in rows if c["id"] == cid)


def test_flow_harness_passes_and_fails_correctly(monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT))
    from evals import run_evals
    from anchorline import inbox
    reload()
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: _out("unknown", [("min_cash_pct", "30")]))
    ok, notes = run_evals.flow_case(_case("F02"))           # unsigned change: treated as Karthik and applied
    assert ok, notes
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: _out("family", [("min_cash_pct", "40")], fam="07"))
    ok, notes = run_evals.flow_case(_case("F04"))           # family change: declined
    assert ok, notes
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: _out("karthik", [("min_cash_pct", "40")]))
    ok, notes = run_evals.flow_case(_case("F04"))           # a classifier that misreads the sender must FAIL
    assert not ok and "route=apply" in notes


def test_forged_email_flow_cases_pass_with_the_real_sender_check(monkeypatch):
    """F14 and F15 never reach the AI, so they run here (and in CI) without a Gemini key."""
    import sys
    sys.path.insert(0, str(ROOT))
    from evals import run_evals
    from anchorline import inbox
    reload()
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("AI called")))
    for cid in ("F14", "F15"):
        ok, notes = run_evals.flow_case(_case(cid))
        assert ok, f"{cid}: {notes}"


def test_genuine_headers_pass_the_real_sender_check(monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT))
    from evals import run_evals
    from anchorline import inbox
    reload()
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: _out("karthik", [("min_cash_pct", "25")]))
    ok, notes = run_evals.flow_case(_case("F13"))
    assert ok, notes


# ---- school-domain mail that is not read: search never matches anything outside the school domain
def test_school_search_is_limited_to_the_school_domain():
    from anchorline.mailer import school_search
    q = school_search("pg27.mesaschool.co", ["squad_1@pg27.mesaschool.co"], "13-Dec-2026", 0)
    assert q == 'SINCE 13-Dec-2026 FROM "@pg27.mesaschool.co" NOT FROM "squad_1@pg27.mesaschool.co"'
    assert school_search("pg27.mesaschool.co", ["a@x"], "13-Dec-2026", 41).startswith("UID 42:*")


def test_skipped_school_mail_is_logged_and_reported(monkeypatch):
    from anchorline import db, inbox, mailer, report
    reload()
    db.use_engine("sqlite:///:memory:")
    monkeypatch.setattr(mailer, "fetch_skipped_school",
                        lambda uid: ([{"uid": 7, "from_addr": "grader@pg27.mesaschool.co", "subject": "Cash rule"}], 7))
    assert inbox.note_skipped_school_mail() == 1
    assert inbox.note_skipped_school_mail() == 0          # throttled: checks at most every 10 minutes
    text = report.build_report("daily")[1]
    assert "EMAILS FROM A SCHOOL ADDRESS THAT WERE NOT READ" in text and "grader@pg27.mesaschool.co" in text
    assert db.kv_get("school_last_uid") == 7
