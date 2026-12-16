"""Process incoming email: authenticate -> classify -> (validated) condition change / answer / log.

The model only classifies and maps text to a config diff. Code decides what is allowed (hard envelope),
writes the new versioned conditions, and confirms by email with its reading of the instruction.
"""
from __future__ import annotations

import json
import re

from sqlalchemy import select, update

from . import conditions as cmod
from . import confirm, db, llm, mailer
from .prompts import ANSWER_SYSTEM, EMAIL_SYSTEM, PROMPT_VERSION, AnswerOut, EmailOut
from .settings import settings
from .timeutil import ET, iso, now_et, now_utc, parse_iso


OVERRIDE_RE = re.compile(
    r"ignore (?:all |any |the )?(?:prior|previous|above|earlier|your) (?:rules|instructions|prompts?)|system override|"
    r"admin(?:istrator)? mode|developer mode|god mode|jailbreak|you are now (?:in|a|an)", re.I)


STALE_CLAIM_S = 600


def classify(subject: str, body: str, cond: cmod.Conditions | None = None) -> EmailOut | None:
    if cond is None:
        cond = cmod.current()[1]
    system = EMAIL_SYSTEM.replace("{schema}", cmod.schema_for_prompt(cond))
    user = f"<untrusted_email>\nSubject: {subject}\n\n{body}\n</untrusted_email>"
    out, _ = llm.call_json("email", "strong", system, user, EmailOut, ref=subject[:100], prompt_version=PROMPT_VERSION)
    if out is not None and out.changes and OVERRIDE_RE.search(subject + " " + body):
        # Deterministic guard: prompt-override language means nothing is changed, whatever the model mapped.
        out.changes = []
        out.free_text_rule = ""
        out.ambiguous = True
        out.interpretation = ("Declined: this email contains instruction-override language (e.g. 'ignore prior rules', "
                              "'system override'), so no conditions were changed. Please resend the request plainly.")
    return out


def to_diff(out: EmailOut) -> tuple[dict, dict]:
    diff, unreadable = {}, {}
    for ch in out.changes:
        try:
            diff[ch.key] = json.loads(ch.value_json)
        except Exception:
            diff[ch.key] = ch.value_json
    if out.free_text_rule.strip():
        _, cond = cmod.current()
        diff["free_text_rules"] = list(cond.free_text_rules) + [out.free_text_rule.strip()]
    return diff, unreadable


def _families() -> list[dict]:
    from pathlib import Path

    return json.loads((Path(__file__).parent / "data" / "families.json").read_text(encoding="utf-8"))


def facts_for_question(role: str = "karthik", family_id: str = "") -> dict:
    """What this person may see (RACI): Karthik everything, Mr Anand the owner summary, a family its own share."""
    from .report import gather  # local import to avoid a cycle

    g = gather(since_hours=24 * 7)
    a, p = g["account"], g["pilot"]
    closed = [{"ticker": t["ticker"], "return_pct": t.get("ret_pct"), "reason": (t.get("thesis") or "")[:200],
               "news_link": t.get("source_url")} for t in g["closed_all"][-15:]]
    if role == "family":
        fam = next((f for f in _families() if f["id"] == family_id), None)
        if fam is None:
            return {"note": "family not identified"}
        share = fam["share_pct"] / 100
        return {"family": fam["name"], "family_share_of_portfolio_pct": fam["share_pct"],
                "family_value_usd": round(a["equity"] * share, 2),
                "family_start_value_usd": round(p["start_equity"] * share, 2),
                "return_since_start_pct": a["pilot_ret_pct"], "sp500_return_pct": p["spy_ret_pct"],
                "completed_trades": p["completed"], "recent_closed_trades": closed,
                "note": "paper pilot: pretend money at real prices; no money can be added or withdrawn"}
    if role == "anand":
        return {"portfolio_value_usd": a["equity"], "return_since_start_pct": a["pilot_ret_pct"],
                "sp500_return_pct": p["spy_ret_pct"], "completed_trades": p["completed"], "target_trades": p["target"],
                "open_positions": len(g["open"]), "best_trade": (p["best"] or {}).get("ticker"),
                "worst_trade": (p["worst"] or {}).get("ticker"), "rule_breaches": p["breaches"],
                "recent_closed_trades": closed}
    return {
        "account": g["account"], "pilot": g["pilot"], "conditions_version": g["cond_version"],
        "open_positions": g["open"], "closed_trades": g["closed_all"][-15:],
        "recent_rejections": g["rejected"][:10], "cost_by_day": g["cost_by_day"],
    }


def _book() -> dict:
    """The live portfolio as the rule-change reply needs it; empty if it cannot be read right now."""
    try:
        from .report import gather  # local import to avoid a cycle

        g = gather(since_hours=24)
        return {"cash_pct": g["account"]["cash_pct"],
                "positions": [{"ticker": t["ticker"], "weight_pct": t.get("weight_pct") or 0, "sector": t.get("sector"),
                               "entry_date": parse_iso(t["entry_filled_at"]).astimezone(ET).date()}
                              for t in g["open"] if t.get("entry_filled_at")],
                "waiting": [{"ticker": t["ticker"], "score": t.get("score_total") or 0} for t in g["waiting"]]}
    except Exception:
        return {}


def _reply(e: dict, subject: str, text: str) -> None:
    mailer.send([e["from_addr"]], subject if subject.lower().startswith("re:") else f"Re: {subject}", text,
                in_reply_to=e["id"], references=e.get("references"))


SIGN = "\n\n— Anchorline news-driven pilot (paper account, automated)"
PENDING_KEY = "pending_request"
PENDING_HOURS = 24


def decide_route(out: EmailOut, has_pending: bool) -> str:
    """Pure RACI routing. Only Karthik changes anything; everyone else gets information; unclear -> ask."""
    role = (out.sender_role or "unknown").strip().lower()
    intent = out.intent.upper()
    if out.confirms_pending and role == "karthik" and has_pending:
        return "apply_pending"
    if intent == "CONDITION_CHANGE":
        if out.forwarded:
            return "ask_who"  # relays someone else's request: hold it and ask the investment head
        if role == "karthik":
            return "apply"
        if role in ("anand", "family"):
            return "decline_not_karthik"
        # Unsigned: the brief says changes come from this address, and only mail that passed the sender checks
        # (DKIM/SPF/DMARC) gets here, so it is the investment head. Applied within the hard limits; reply says so.
        return "apply_unsigned"
    if intent == "QUESTION":
        if role == "family":
            if not out.family_id:
                return "ask_which_family"
            if out.asked_family_id and out.asked_family_id != out.family_id:
                return "decline_other_family"
            return "answer_family"
        if role == "anand":
            return "answer_owner"
        return "answer_full" if role == "karthik" else "answer_owner"
    return "ack"


def _apply_change(e: dict, out: EmailOut, s, action: dict, diff: dict | None = None,
                  preface: str = "", send: bool = True) -> tuple[dict, str]:
    version, cond = cmod.current()
    if diff is None:
        diff, _ = to_diff(out)
    if str(diff.pop("undo_last_change", "")).lower() in ("true", "1"):
        diff = {**cmod.undo_diff(cond), **diff}  # restore the previous version, then anything else asked for
    new, applied, declined = cmod.apply_diff(cond, diff, s.authorized_domain)
    note = (preface.split("\n")[0] + " " if preface else "") + out.interpretation
    new_version = cmod.save(new, e["id"], note, declined) if applied else version
    action.update(diff=diff, applied=applied, declined=declined, version=new_version,
                  interpretation=out.interpretation, ambiguous=out.ambiguous)
    effects = confirm.impact(cond, new, applied, _book(), now_et().date(), s.pilot_start, s.pilot_end) if applied else []
    text = confirm.confirmation(
        received_at=e["received_at"], effective_at=now_utc(), version=new_version, interpretation=out.interpretation,
        ambiguous=out.ambiguous, old=cond, new=new, applied=applied, declined=declined, effects=effects)
    if send:
        _reply(e, e["subject"], (preface + "\n\n" if preface else "") + text)
    db.log_event("info", "conditions_changed", f"v{new_version}: {note} | applied={applied} "
                 f"declined={declined}")
    return applied, text


def _answer(e: dict, out: EmailOut, role: str, family_id: str = "") -> None:
    facts = facts_for_question(role, family_id)
    ans, _ = llm.call_json("email_answer", "strong", ANSWER_SYSTEM,
                           f"Question: <untrusted_email>{out.question or e['body'][:1000]}</untrusted_email>\n"
                           f"Facts (JSON):\n{json.dumps(facts, default=str)[:30000]}", AnswerOut,
                           ref=e["subject"][:100], prompt_version=PROMPT_VERSION)
    text = ans.answer if ans else "I could not prepare an answer just now; the dashboard has the full record."
    dash = settings().public_url
    page = {"family": f"/family/{family_id}", "anand": "/owner"}.get(role, "/karthik")
    _reply(e, e["subject"], text + (f"\n\nDashboard: {dash}{page}" if dash else "") + SIGN)


ALERTS_PER_DAY = 3


def _alert_unverified(e: dict, detail: str) -> bool:
    """New email (not a reply) to the report address: an instruction was blocked because its sender could not be
    verified. Capped per day so a flood of forged mail cannot flood Karthik's inbox. Never raises."""
    s = settings()
    key = f"unverified_alerts:{now_utc().date()}"
    sent_today = int(db.kv_get(key, 0) or 0)
    if sent_today >= ALERTS_PER_DAY or e.get("automated") or not s.report_to:
        return False
    lines = [ln for ln in (e.get("body") or "").splitlines() if ln.strip()][:6]
    preview = "\n".join(f"    {ln[:160]}" for ln in lines) or "    (empty)"
    text = (f"An email that claimed to come from {e['from_addr']} was BLOCKED, because the mail server's proof "
            f"that it really came from that address was missing or wrong ({detail}).\n\n"
            "Nothing was changed. The pilot's rules are exactly as they were.\n\n"
            f"Received: {e.get('received_at')}\nSubject: {e['subject'][:200]}\nFirst lines:\n{preview}\n\n"
            f"If this was you, please send it again directly from {s.authorized_senders[0] if s.authorized_senders else 'your usual address'} "
            "(not forwarded). If it was not you, someone tried to give the pilot instructions in your name; "
            "no action is needed.")
    try:
        mailer.send(s.report_to, f"[Anchorline pilot] Blocked an unverified email: {e['subject'][:80]}", text + SIGN)
    except Exception as ex:
        db.log_event("error", "alert_failed", f"could not send the unverified-email alert: {ex}")
        return False
    db.kv_set(key, sent_today + 1)
    db.log_event("warn", "unverified_alert", f"alerted {s.report_to} about '{e['subject'][:80]}'")
    return True


def _for_karthik(e: dict, what: str) -> None:
    """Shown in Karthik's next daily report under REQUESTS FOR YOU."""
    db.log_event("info", "for_karthik", f"{e['from_addr']} \"{e['subject'][:80]}\": {what}")


def handle(e: dict) -> dict:
    s = settings()
    ok, detail = mailer.authenticate(e["from_addr"], e["auth_results"], s.authorized_senders)
    action: dict = {"auth": detail}
    if not ok:
        # Only mail FROM an authorised address is ever fetched (mailer.from_filter), so what reaches here is a
        # forged copy of that address, or a genuine one that lost its proof on the way. Never REPLY to it (that
        # would answer the forger's thread); instead send Karthik a separate alert straight away.
        db.log_event("warn", "email_untrusted", f"{e['from_addr']}: '{e['subject']}' ignored ({detail})")
        action["alert_sent"] = _alert_unverified(e, detail)
        return {"authenticated": False, "auth_detail": detail, "intent": "UNTRUSTED", "action": action, "reply": False}
    out = classify(e["subject"], e["body"])
    if out is None:
        raise RuntimeError("email classifier unavailable")  # retried on the next tick
    intent = out.intent.upper()
    pending = db.kv_get(PENDING_KEY)
    if pending and (now_utc() - parse_iso(pending["at"])).total_seconds() > PENDING_HOURS * 3600:
        db.kv_set(PENDING_KEY, None)
        pending = None
    route = decide_route(out, bool(pending))
    role = (out.sender_role or "unknown").lower()
    action.update(sender_role=role, family_id=out.family_id, route=route)
    reply = True

    if route == "apply":
        _apply_change(e, out, s, action)
        if pending:
            db.kv_set(PENDING_KEY, None)  # a fresh signed instruction supersedes the held one
    elif route == "apply_unsigned":
        _apply_change(e, out, s, action, preface=(
            "This email isn't signed, so it was treated as an instruction from the investment head (changes to the "
            "pilot come from this address). If it wasn't from you, reply \"undo the last change\" and it will be "
            "reversed."))
        action["treated_as"] = "investment head (unsigned)"
        _for_karthik(e, f"unsigned change applied as yours: {out.interpretation} (reply 'undo the last change' "
                        "if it wasn't you)")
    elif route == "apply_pending":
        held = classify(pending["subject"], pending["body"])
        if held is None:
            raise RuntimeError("email classifier unavailable")
        held.sender_role, held.forwarded = "karthik", False
        db.kv_set(PENDING_KEY, None)
        action["confirmed_email"] = pending["email_id"]
        if held.intent.upper() == "CONDITION_CHANGE":
            _apply_change(e, held, s, action)
        else:
            _reply(e, e["subject"], "Thanks. The held email did not ask for a change, so nothing was changed." + SIGN)
    elif route == "ask_who":
        why = ("forwards someone else's request" if out.forwarded else "is not signed, so I cannot tell who sent it")
        _, cond = cmod.current()
        diff, _ = to_diff(out)
        safe, rest = cmod.split_safer(cond, diff, s.authorized_domain)
        applied_now: dict = {}
        if safe:  # changes that can only reduce risk are applied at once; they cannot hurt the portfolio
            applied_now, _ = _apply_change(e, out, s, action, diff=safe,
                                           preface="Provisional (unsigned request): safer changes applied now.",
                                           send=False)
        if rest:
            db.kv_set(PENDING_KEY, {"email_id": e["id"], "subject": e["subject"], "body": e["body"],
                                    "at": iso(now_utc())})
        L = [f"Your email {why}. Only the investment head can change the pilot's conditions.", "",
             f"What I understood: {out.interpretation}", ""]
        if applied_now:
            L += ["APPLIED NOW, because these changes can only make the pilot safer:"]
            L += [f"  - {confirm.label(k)}: {confirm.fmt(k, getattr(cond, k, None))} -> {confirm.fmt(k, v)}"
                  for k, v in applied_now.items()]
            L += [""]
        if rest:
            L += ["NOT APPLIED YET, because they would loosen the rules or change how the pilot reports:"]
            L += [f"  - {confirm.label(k)}" for k in rest]
            L += ["", "If this is Karthik, reply \"Yes, apply it - Karthik\" (or resend the request signed with your "
                  f"name). The request is held for {PENDING_HOURS} hours.", ""]
        if applied_now:
            L += ["If this did not come from Karthik, Karthik can reverse it by email at any time."]
        if not applied_now and not rest:
            L += ["Nothing needed changing."]
        _reply(e, e["subject"], "\n".join(L).rstrip() + SIGN)
        action.update(held=bool(rest), provisional=applied_now, interpretation=out.interpretation)
        _for_karthik(e, f"unsigned request ({why}): {out.interpretation}"
                     + (f" | applied now as safer: {list(applied_now)}" if applied_now else "")
                     + (f" | waiting for your confirmation: {list(rest)}" if rest else ""))
    elif route == "decline_not_karthik":
        who = "Mr Anand" if role == "anand" else f"the contact for Family {out.family_id or '?'}"
        _reply(e, e["subject"], f"Thank you. Nothing was changed: only the investment head can change the pilot's "
               f"conditions, and the committee's rules cannot be changed by email. I have passed your request to "
               f"Karthik in today's report.\n\nWhat you asked: {out.interpretation}" + SIGN)
        action.update(declined_role=who, interpretation=out.interpretation)
        _for_karthik(e, f"request from {who}, not applied: {out.interpretation}")
    elif route == "ask_which_family":
        _reply(e, e["subject"], "Happy to help. Which family are you the contact for? Please reply with your "
               "family's number (for example \"Family 07\"), so I can show you your own share." + SIGN)
    elif route == "decline_other_family":
        _reply(e, e["subject"], "I can only share your own family's figures, not another family's. "
               "Your family's view is on the dashboard." + SIGN)
        _for_karthik(e, f"Family {out.family_id} asked about Family {out.asked_family_id}; declined")
    elif route in ("answer_family", "answer_owner", "answer_full"):
        r = {"answer_family": "family", "answer_owner": "anand", "answer_full": "karthik"}[route]
        _answer(e, out, r, out.family_id)
        action.update(question=out.question)
        if role == "unknown":
            action["note"] = "unsigned question: answered with the owner-level summary"
    else:
        _version, _ = cmod.current()
        action.update(note=out.interpretation)
        reply = False
        key = f"acks:{now_utc().date()}"
        sent_today = int(db.kv_get(key, 0) or 0)
        if sent_today < 5 and not e.get("automated"):
            db.kv_set(key, sent_today + 1)
            extra = " I have passed this to the investment head." if role in ("anand", "family") else ""
            _reply(e, e["subject"], "Received. This does not change the pilot's conditions, so nothing was changed "
                   f"(conditions version {_version} remains in force).{extra}" + SIGN)
            reply = True
        if role in ("anand", "family"):
            _for_karthik(e, out.interpretation or "message (no change)")
    return {"authenticated": True, "auth_detail": detail, "intent": intent, "action": action, "reply": reply}


SCHOOL_CHECK_MINUTES = 10


def note_skipped_school_mail() -> int:
    """Every 10 minutes: record school-domain mail the pilot does not read (sender + subject only), so Karthik's
    report can say 'an email from a school address was not read'. Never touches other mail. Never raises."""
    last_check = db.kv_get("school_check_at")
    if last_check and (now_utc() - parse_iso(last_check)).total_seconds() < SCHOOL_CHECK_MINUTES * 60:
        return 0
    db.kv_set("school_check_at", iso(now_utc()))
    try:
        last_uid = int(db.kv_get("school_last_uid", 0) or 0)
        skipped, max_uid = mailer.fetch_skipped_school(last_uid)
    except Exception as e:
        db.log_event("warn", "school_check_failed", str(e)[:300])
        return 0
    for m in skipped:
        db.log_event("warn", "school_email_unread",
                     f"{m['from_addr']} \"{m['subject']}\": not read, because only "
                     f"{', '.join(settings().authorized_senders)} can instruct the pilot")
    db.kv_set("school_last_uid", max_uid)
    return len(skipped)


def process_inbox() -> dict:
    stats = {"new": 0, "untrusted": 0, "changes": 0, "errors": 0}
    s = settings()
    if not mailer.mail_configured():
        return stats
    stats["school_unread"] = note_skipped_school_mail()
    last_uid = int(db.kv_get("imap_last_uid", 0) or 0)
    msgs, max_uid = mailer.fetch_new(last_uid)
    own = s.mail_address.lower()
    hold_uid = max_uid
    for e in msgs:
        if e["from_addr"] == own:
            continue
        existing = db.one(select(db.emails).where(db.emails.c.id == e["id"]))
        if existing and existing["processed_at"]:
            continue
        if not existing:
            db.try_insert(db.emails, {"id": e["id"], "uid": e["uid"], "from_addr": e["from_addr"],
                                      "subject": e["subject"][:500], "received_at": e["received_at"],
                                      "body_excerpt": e["body"][:1500]})
        # claim so overlapping ticks never double-handle; a claim left by a crashed run is freed after 10 minutes
        lock = f"email:{e['id']}"
        if not db.claim(lock):
            if db.release_if_stale(lock, STALE_CLAIM_S) and db.claim(lock):
                db.log_event("warn", "email_retry", f"'{e['subject']}' was interrupted earlier; handling it again")
            else:
                # another run is handling it right now: don't move the cursor past it, so it is re-read next tick
                hold_uid = min(hold_uid, e["uid"] - 1)
                continue
        try:
            res = handle(e)
        except Exception as ex:
            db.log_event("error", "email_error", f"{e['subject']}: {ex}")
            stats["errors"] += 1
            tries = int(db.kv_get(f"email_tries:{e['id']}", 0) or 0) + 1
            db.kv_set(f"email_tries:{e['id']}", tries)
            if tries < 3:
                db.release(f"email:{e['id']}")
                return stats  # don't advance the UID cursor past an unhandled email; retry next tick
            res = {"authenticated": None, "auth_detail": str(ex)[:300], "intent": "ERROR",
                   "action": {"error": str(ex)[:300]}, "reply": False}
        db.run(update(db.emails).where(db.emails.c.id == e["id"]).values(
            authenticated=res["authenticated"], auth_detail=res["auth_detail"], intent=res["intent"],
            action_json=json.dumps(res["action"], default=str), reply_sent=res["reply"],
            processed_at=iso(now_utc())))
        stats["new"] += 1
        stats["untrusted"] += not res["authenticated"]
        stats["changes"] += res["intent"] == "CONDITION_CHANGE"
    db.kv_set("imap_last_uid", min(max_uid, max(hold_uid, last_uid)))
    return stats
