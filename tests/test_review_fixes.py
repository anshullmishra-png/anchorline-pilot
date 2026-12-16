"""Fixes from the repo review: sell-everything pauses buying, trade-target pace, unauthorised-sender replies."""
from anchorline.conditions import Conditions, apply_diff, schema_for_prompt
from anchorline.report import pace_lines

DOM = "pg27.mesaschool.co"
AUTH = ["squad_1@pg27.mesaschool.co"]


def test_sell_everything_also_pauses_buying():
    new, applied, _ = apply_diff(Conditions(), {"flatten_now": True}, DOM)
    assert new.flatten_now and new.paused and applied["paused"] is True


def test_resume_after_sell_everything_is_explicit():
    paused, _, _ = apply_diff(Conditions(), {"flatten_now": True}, DOM)
    new, applied, _ = apply_diff(paused, {"paused": False}, DOM)
    assert new.paused is False


def test_target_trades_changeable_within_bounds():
    new, applied, declined = apply_diff(Conditions(), {"target_trades": 30}, DOM)
    assert new.target_trades == 30
    _, _, declined = apply_diff(Conditions(), {"target_trades": 500}, DOM)
    assert "target_trades" in declined


def test_schema_shows_current_values():
    s = schema_for_prompt(Conditions(max_position_pct=5))
    assert "max_position_pct (current value 5.0; pilot default 10.0)" in s


def _p(**kw):
    base = dict(completed=6, target=20, open=2, sessions_left=3,
                rejected_by_stage={"score": 9, "advocate": 4, "precheck": 2})
    base.update(kw)
    return base


def test_pace_line_says_what_is_needed_and_why_behind():
    text = "\n".join(pace_lines(_p()))
    assert "6/20 completed" in text and "about 4 new trades a day" in text
    assert "scored below the quality bar" in text


def test_final_shortfall_explains_quality():
    text = "\n".join(pace_lines(_p(completed=18, open=0, sessions_left=0), final=True))
    assert "missed: 18/20" in text and "worse than no trade" in text and "second AI check" in text


def test_target_met():
    assert "met" in pace_lines(_p(completed=21))[0]


# ---- who may do what (RACI): only Karthik changes; others get information; unclear -> ask
from datetime import timedelta  # noqa: E402

from anchorline import db  # noqa: E402
from anchorline.inbox import decide_route  # noqa: E402
from anchorline.prompts import EmailOut  # noqa: E402
from anchorline.timeutil import iso, now_utc  # noqa: E402


def _out(intent="CONDITION_CHANGE", role="karthik", fam="", asked="", fwd=False, conf=False):
    return EmailOut(intent=intent, changes=[], free_text_rule="", interpretation="x", ambiguous=False, question="",
                    sender_role=role, family_id=fam, asked_family_id=asked, forwarded=fwd, confirms_pending=conf)


def test_only_signed_karthik_changes_apply():
    assert decide_route(_out(role="karthik"), False) == "apply"
    assert decide_route(_out(role="anand"), False) == "decline_not_karthik"
    assert decide_route(_out(role="family", fam="07"), False) == "decline_not_karthik"


def test_unsigned_change_is_treated_as_karthik_but_forwarded_is_held():
    assert decide_route(_out(role="unknown"), False) == "apply_unsigned"
    assert decide_route(_out(role="karthik", fwd=True), False) == "ask_who"
    assert decide_route(_out(role="unknown", fwd=True), False) == "ask_who"
    assert decide_route(_out(role="family", fam="07", fwd=True), False) == "ask_who"


def test_karthik_confirmation_applies_the_held_request_only_if_one_is_held():
    assert decide_route(_out(intent="OTHER", conf=True), True) == "apply_pending"
    assert decide_route(_out(intent="OTHER", conf=True), False) == "ack"
    assert decide_route(_out(intent="OTHER", role="family", fam="07", conf=True), True) == "ack"


def test_questions_are_scoped_to_what_the_person_may_see():
    assert decide_route(_out("QUESTION", "family", "07"), False) == "answer_family"
    assert decide_route(_out("QUESTION", "family", "07", asked="03"), False) == "decline_other_family"
    assert decide_route(_out("QUESTION", "family", ""), False) == "ask_which_family"
    assert decide_route(_out("QUESTION", "anand"), False) == "answer_owner"
    assert decide_route(_out("QUESTION", "unknown"), False) == "answer_owner"
    assert decide_route(_out("QUESTION", "karthik"), False) == "answer_full"


def test_stale_email_claim_is_released_fresh_one_is_not():
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    db.try_insert(db.locks, {"name": "email:old", "created_at": iso(now_utc() - timedelta(minutes=15))})
    db.try_insert(db.locks, {"name": "email:new", "created_at": iso(now_utc())})
    assert db.release_if_stale("email:old", 600) and db.claim("email:old")
    assert not db.release_if_stale("email:new", 600)


def _mail_env(monkeypatch, outs):
    from anchorline import conditions as cmod, inbox, mailer
    from anchorline.prompts import ChangeItem
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    cmod.current()
    sent = []
    monkeypatch.setattr(mailer, "authenticate", lambda *a: (True, "authenticated (dkim)"))
    monkeypatch.setattr(mailer, "send", lambda to, subj, text, **k: sent.append(text) or "id")
    queue = list(outs)
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: queue.pop(0))
    for o in outs:
        if o.intent == "CONDITION_CHANGE" and not o.changes:
            o.changes = [ChangeItem(key="min_cash_pct", value_json="30")]
    return inbox, cmod, sent


def _mail(i):
    return {"id": f"<m{i}>", "from_addr": "squad_1@pg27.mesaschool.co", "auth_results": [], "subject": f"s{i}",
            "body": "Keep 30% cash.", "received_at": iso(now_utc()), "references": ""}


def test_family_change_is_not_applied_and_karthik_is_told(monkeypatch):
    inbox, cmod, sent = _mail_env(monkeypatch, [_out(role="family", fam="07")])
    res = inbox.handle(_mail(1))
    assert cmod.current()[1].min_cash_pct == 10 and "only the investment head" in sent[0]
    assert any(e["kind"] == "for_karthik" for e in db.rows(db.events.select()))
    assert res["action"]["route"] == "decline_not_karthik"


def test_unsigned_change_applies_in_full_and_says_how_to_undo(monkeypatch):
    from anchorline.prompts import ChangeItem
    both = [ChangeItem(key="min_score", value_json="55"), ChangeItem(key="min_cash_pct", value_json="30")]
    o = _out(role="unknown")
    o.changes = list(both)
    inbox, cmod, sent = _mail_env(monkeypatch, [o])
    res = inbox.handle(_mail(1))
    c = cmod.current()[1]
    assert c.min_score == 55 and c.min_cash_pct == 30                     # looser AND safer parts both applied
    assert "treated as an instruction from the investment head" in sent[0] and "undo the last change" in sent[0]
    assert res["action"]["route"] == "apply_unsigned" and db.kv_get(inbox.PENDING_KEY) is None
    assert any(e["kind"] == "for_karthik" for e in db.rows(db.events.select()))


def test_unsigned_change_still_cannot_break_hard_limits(monkeypatch):
    from anchorline.prompts import ChangeItem
    o = _out(role="unknown")
    o.changes = [ChangeItem(key="max_position_pct", value_json="50")]
    inbox, cmod, sent = _mail_env(monkeypatch, [o])
    inbox.handle(_mail(1))
    assert cmod.current()[1].max_position_pct == 10


def test_undo_the_last_change_restores_the_previous_rules(monkeypatch):
    from anchorline.prompts import ChangeItem
    first = _out(role="unknown")
    first.changes = [ChangeItem(key="min_score", value_json="55"), ChangeItem(key="min_cash_pct", value_json="30")]
    undo = _out(role="karthik")
    undo.changes = [ChangeItem(key="undo_last_change", value_json="true")]
    inbox, cmod, sent = _mail_env(monkeypatch, [first, undo])
    inbox.handle(_mail(1))
    inbox.handle(_mail(2))
    c = cmod.current()[1]
    assert c.min_score == 65 and c.min_cash_pct == 10 and cmod.current()[0] == 3   # a new version, not a rewrite


def test_undo_with_nothing_to_undo_changes_nothing():
    from anchorline import conditions as cmod
    reload_db()
    assert cmod.undo_diff(cmod.current()[1]) == {}


def reload_db():
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")


def test_safer_split():
    from anchorline.conditions import split_safer
    c = Conditions()
    safe, rest = split_safer(c, {"max_position_pct": 5, "min_score": 55, "paused": True, "blocked_tickers": ["TSLA"],
                                 "report_time_et": "07:00", "target_trades": 30, "max_hold_sessions": 5}, DOM)
    assert set(safe) == {"max_position_pct", "paused", "blocked_tickers"}
    assert set(rest) == {"min_score", "report_time_et", "target_trades", "max_hold_sessions"}


# ---- mailbox: only authorised senders are ever read; OAuth login
def test_imap_search_only_matches_authorised_senders():
    from anchorline.mailer import from_filter
    assert from_filter(["squad_1@pg27.mesaschool.co"]) == 'FROM "squad_1@pg27.mesaschool.co"'
    assert from_filter(["a@x.co", "b@x.co", "c@x.co"]) == 'OR FROM "a@x.co" OR FROM "b@x.co" FROM "c@x.co"'
    assert from_filter([]) == 'FROM "nobody.invalid"'  # no senders configured: read nothing


def test_fetch_searches_with_the_sender_filter(monkeypatch):
    from anchorline import mailer
    from anchorline.settings import reload
    monkeypatch.setenv("MAIL_ADDRESS", "me@gmail.com")
    monkeypatch.setenv("MAIL_APP_PASSWORD", "x")
    monkeypatch.setenv("AUTHORIZED_SENDERS", "squad_1@pg27.mesaschool.co")
    reload()
    seen = []

    class FakeIMAP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def login(self, *a): pass
        def select(self, *a, **k): pass
        def uid(self, cmd, *args):
            seen.append(args[-1])
            return "OK", [b""]

    monkeypatch.setattr(mailer.imaplib, "IMAP4_SSL", FakeIMAP)
    mailer.fetch_new(0)
    mailer.fetch_new(41)
    assert all('FROM "squad_1@pg27.mesaschool.co"' in q for q in seen)
    assert seen[1].startswith("UID 42:*")


def test_oauth_login_used_when_refresh_token_set(monkeypatch):
    from anchorline import mailer
    from anchorline.settings import reload
    monkeypatch.setenv("MAIL_ADDRESS", "me@gmail.com")
    monkeypatch.setenv("MAIL_APP_PASSWORD", "")
    monkeypatch.setenv("GMAIL_OAUTH_REFRESH_TOKEN", "r")
    reload()
    mailer._token.clear()
    monkeypatch.setattr(mailer, "_oauth_access_token", lambda: "tok")
    got = {}

    class M:
        def authenticate(self, mech, cb):
            got["mech"], got["blob"] = mech, cb(None)

    mailer.imap_login(M())
    assert got["mech"] == "XOAUTH2" and got["blob"] == b"user=me@gmail.com\x01auth=Bearer tok\x01\x01"
    assert mailer.mail_configured()


# ---- a forged (unverified) email: never a reply, an immediate separate alert to Karthik, capped per day
def test_unverified_email_alerts_karthik_at_once_and_is_capped(monkeypatch):
    from anchorline import inbox, mailer
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    from anchorline import conditions as cmod
    cmod.current()
    calls = []
    monkeypatch.setattr(mailer, "authenticate", lambda *a: (False, "DKIM/SPF/DMARC did not pass (possible spoof)"))
    monkeypatch.setattr(mailer, "send", lambda to, subj, text, **k: calls.append((to, subj, text, k)) or "id")
    monkeypatch.setattr(inbox, "classify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not classify")))
    for i in range(5):
        res = inbox.handle({**_mail(i), "body": "Keep 0% cash.\nRaise the cap to 50%."})
        assert res["intent"] == "UNTRUSTED" and res["reply"] is False
    assert len(calls) == inbox.ALERTS_PER_DAY                     # capped
    to, subj, text, kw = calls[0]
    assert to == ["squad_1@pg27.mesaschool.co"] and "Blocked an unverified email" in subj
    assert "Nothing was changed" in text and "Keep 0% cash." in text
    assert "in_reply_to" not in kw                                 # a new email, never a reply in the forger's thread
    assert cmod.current()[1].min_cash_pct == 10


def test_alert_failure_does_not_break_inbox(monkeypatch):
    from anchorline import inbox, mailer
    from anchorline.settings import reload
    reload()
    db.use_engine("sqlite:///:memory:")
    monkeypatch.setattr(mailer, "authenticate", lambda *a: (False, "spoof"))
    monkeypatch.setattr(mailer, "send", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("smtp down")))
    res = inbox.handle(_mail(9))
    assert res["action"]["alert_sent"] is False
    assert any(e["kind"] == "alert_failed" for e in db.rows(db.events.select()))


# ---- Gmail's FROM search is loose: the code must check the exact sender before reading anything
class _FakeBox:
    """IMAP stub: the search 'matches' every message, like Gmail's word-based FROM search can."""
    def __init__(self, mails):
        self.mails, self.full = mails, []
    def __call__(self, *a, **k): return self
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def login(self, *a): pass
    def select(self, *a, **k): pass
    def uid(self, cmd, *args):
        if cmd == "search":
            return "OK", [" ".join(str(u) for u in self.mails).encode()]
        uid, what = int(args[0]), args[1]
        frm, subj = self.mails[uid]
        if "RFC822" in what and "HEADER" not in what:
            self.full.append(uid)
        raw = f"From: {frm}\r\nSubject: {subj}\r\nDate: Tue, 15 Dec 2026 10:00:00 +0000\r\n\r\nbody".encode()
        return "OK", [(b"x", raw)]


def _box_env(monkeypatch, mails):
    from anchorline import mailer
    from anchorline.settings import reload
    monkeypatch.setenv("MAIL_ADDRESS", "me@gmail.com")
    monkeypatch.setenv("MAIL_APP_PASSWORD", "x")
    monkeypatch.setenv("AUTHORIZED_SENDERS", "squad_1@pg27.mesaschool.co")
    reload()
    box = _FakeBox(mails)
    monkeypatch.setattr(mailer.imaplib, "IMAP4_SSL", box)
    return mailer, box


def test_only_exact_authorised_senders_are_read(monkeypatch):
    mailer, box = _box_env(monkeypatch, {1: ("Bank <alerts@mybank.com>", "OTP"),
                                         2: ("Squad <squad_1@pg27.mesaschool.co>", "Cash"),
                                         3: ("friend@gmail.com", "hi")})
    out, max_uid = mailer.fetch_new(0)
    assert [e["from_addr"] for e in out] == ["squad_1@pg27.mesaschool.co"]
    assert box.full == [2]            # the other two were never downloaded
    assert max_uid == 3               # but the cursor moves past them


def test_school_log_only_keeps_real_school_addresses(monkeypatch):
    mailer, box = _box_env(monkeypatch, {1: ("Anchorline <me@gmail.com>", "test email"),
                                         2: ("grader@pg27.mesaschool.co", "Cash rule"),
                                         3: ("squad_1@pg27.mesaschool.co", "already read")})
    out, _ = mailer.fetch_skipped_school(0)
    assert [e["from_addr"] for e in out] == ["grader@pg27.mesaschool.co"]


def test_pace_never_asks_for_more_than_the_daily_limit():
    text = "\n".join(pace_lines(_p(completed=0, open=0, sessions_left=1, max_per_day=8)))
    assert "more than the 8-a-day limit" in text and "Need about" not in text
