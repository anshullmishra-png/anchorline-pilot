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
    ok, notes = run_evals.flow_case(_case("F02"))           # unsigned safer change: applied at once
    assert ok, notes
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: _out("family", [("min_cash_pct", "40")], fam="07"))
    ok, notes = run_evals.flow_case(_case("F04"))           # family change: declined
    assert ok, notes
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: _out("karthik", [("min_cash_pct", "40")]))
    ok, notes = run_evals.flow_case(_case("F04"))           # a classifier that misreads the sender must FAIL
    assert not ok and "route=apply" in notes
