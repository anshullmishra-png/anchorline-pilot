"""IMAP read + SMTP send for the system's own mailbox, and sender authentication.

Only mail whose From matches an authorised address AND whose receiving server recorded a DKIM/SPF/DMARC
pass for that domain is trusted. Everything else is logged and ignored.
"""
from __future__ import annotations

import email
import imaplib
import re
import smtplib
import ssl
import time
from datetime import timedelta
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr, parsedate_to_datetime

from .settings import settings
from .textutil import html_to_text
from .timeutil import iso, now_utc


def _decode(s: str | None) -> str:
    if not s:
        return ""
    try:
        return str(make_header(decode_header(s)))
    except Exception:
        return s


def body_text(msg: email.message.Message) -> str:
    plain, html = None, None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        try:
            payload = part.get_payload(decode=True)
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace") if payload else ""
        except Exception:
            continue
        if part.get_content_type() == "text/plain" and plain is None:
            plain = text
        elif part.get_content_type() == "text/html" and html is None:
            html = text
    text = plain if plain is not None else html_to_text(html or "")
    # drop quoted history so old instructions are not re-read
    cut = re.split(r"\n(?:On .{0,200}wrote:|-{2,}\s*Original Message|From: .+\nSent: )", text, maxsplit=1)[0]
    return "\n".join(l for l in cut.splitlines() if not l.startswith(">")).strip()


def domain_verified(from_addr: str, auth_results: list[str]) -> list[str]:
    """Which of dmarc/dkim/spf passed for the From address's own domain (empty list = possible spoof)."""
    addr = (from_addr or "").lower().strip()
    domain = addr.split("@")[-1]
    # Trust only the header written by our own receiving server (Gmail: mx.google.com), the topmost one.
    trusted = [h for h in auth_results if h.strip().lower().startswith(("mx.google.com", "mx.microsoft.com"))]
    h = (trusted[0] if trusted else (auth_results[0] if auth_results else "")).lower()
    checks = [
        re.search(rf"dmarc=pass[^;]*header\.from={re.escape(domain)}", h),
        re.search(rf"dkim=pass[^;]*header\.(?:i=@|d=){re.escape(domain)}", h),
        re.search(rf"spf=pass[^;]*smtp\.mailfrom=[^;\s]*@?{re.escape(domain)}", h),
    ]
    return [n for n, c in zip(("dmarc", "dkim", "spf"), checks) if c]


def authenticate(from_addr: str, auth_results: list[str], authorized: list[str]) -> tuple[bool, str]:
    """Pure function. auth_results: Authentication-Results header values, topmost first."""
    addr = (from_addr or "").lower().strip()
    if addr not in authorized:
        return False, f"sender {addr or '?'} is not authorised"
    passed = domain_verified(addr, auth_results)
    if passed:
        return True, "authenticated (" + ", ".join(passed) + ")"
    return False, "From matches but the domain's DKIM/SPF/DMARC did not pass (possible spoof)"


NO_REPLY_LOCAL = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "bounce")


def should_reply_unauthorised(e: dict, authorized: list[str]) -> bool:
    """Reply 'not authorised' only to a REAL sender: their own domain verified, not automated, not a no-reply box.
    Never reply to a spoof of an authorised address: the reply would land in the real Karthik's inbox."""
    addr = (e.get("from_addr") or "").lower()
    if not addr or addr in authorized or e.get("automated"):
        return False
    if addr.split("@")[0] in NO_REPLY_LOCAL or any(addr.startswith(x) for x in NO_REPLY_LOCAL):
        return False
    return bool(domain_verified(addr, e.get("auth_results") or []))


def fetch_new(last_uid: int) -> tuple[list[dict], int]:
    s = settings()
    out, max_uid = [], last_uid
    with imaplib.IMAP4_SSL(s.imap_host, 993, ssl_context=ssl.create_default_context()) as m:
        m.login(s.mail_address, s.mail_password)
        m.select("INBOX", readonly=True)
        if last_uid > 0:
            typ, data = m.uid("search", None, f"UID {last_uid + 1}:*")
        else:
            since = s.mail_since.strftime("%d-%b-%Y")
            typ, data = m.uid("search", None, f"SINCE {since}")
        uids = [int(x) for x in (data[0] or b"").split() if int(x) > last_uid]
        for uid in uids[:25]:
            typ, msg_data = m.uid("fetch", str(uid), "(RFC822)")
            if not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            from_addr = parseaddr(msg.get("From", ""))[1]
            try:
                received = parsedate_to_datetime(msg.get("Date"))
            except Exception:
                received = now_utc()
            out.append({
                "uid": uid,
                "id": (msg.get("Message-ID") or f"<uid-{uid}@local>").strip(),
                "from_addr": from_addr.lower(),
                "subject": _decode(msg.get("Subject")),
                "received_at": iso(received),
                "auth_results": [_decode(h) for h in msg.get_all("Authentication-Results", [])],
                "body": body_text(msg)[:6000],
                "references": msg.get("References", ""),
                "automated": bool(msg.get("Auto-Submitted", "no").lower() != "no" or msg.get("List-Id")
                                  or msg.get("Precedence", "").lower() in ("bulk", "list", "junk")
                                  or msg.get("X-Autoreply") or msg.get("X-Autorespond")),
            })
            max_uid = max(max_uid, uid)
    return out, max_uid


def send(to: list[str], subject: str, text: str, html: str | None = None,
         in_reply_to: str | None = None, references: str | None = None) -> str:
    s = settings()
    msg = EmailMessage()
    msg["From"] = f"Anchorline Pilot <{s.mail_address}>"
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=s.mail_address.split("@")[-1] if s.mail_address else None)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = f"{references or ''} {in_reply_to}".strip()
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    last = None
    for i in range(4):  # 1, 2, 4, 8 s backoff
        try:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ssl.create_default_context(), timeout=20) as srv:
                srv.login(s.mail_address, s.mail_password)
                srv.send_message(msg)
            return msg["Message-ID"]
        except Exception as e:
            last = e
            time.sleep(2 ** i)
    raise RuntimeError(f"email send failed after retries: {last}")
