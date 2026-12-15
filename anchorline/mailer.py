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


# ---------- login: Gmail OAuth (XOAUTH2) if configured, else app password ----------

_token: dict = {}


def mail_configured() -> bool:
    s = settings()
    return bool(s.mail_address and (s.mail_password or s.gmail_refresh_token))


def _oauth_access_token() -> str:
    """Exchange the stored refresh token for a short-lived access token (cached until a minute before expiry)."""
    import httpx

    if _token.get("value") and _token.get("exp", 0) > time.time() + 60:
        return _token["value"]
    s = settings()
    r = httpx.post("https://oauth2.googleapis.com/token", timeout=20, data={
        "client_id": s.gmail_client_id, "client_secret": s.gmail_client_secret,
        "refresh_token": s.gmail_refresh_token, "grant_type": "refresh_token"})
    if r.status_code != 200:
        raise RuntimeError(f"Gmail OAuth refresh failed ({r.status_code}): {r.text[:200]} "
                           "(in Testing mode Google expires refresh tokens after 7 days: run scripts/gmail_oauth.py again)")
    j = r.json()
    _token.update(value=j["access_token"], exp=time.time() + int(j.get("expires_in", 3600)))
    return _token["value"]


def _xoauth2(addr: str) -> str:
    return f"user={addr}\x01auth=Bearer {_oauth_access_token()}\x01\x01"


def imap_login(m) -> None:
    s = settings()
    if s.gmail_refresh_token:
        auth = _xoauth2(s.mail_address)
        m.authenticate("XOAUTH2", lambda _: auth.encode())
    else:
        m.login(s.mail_address, s.mail_password)


def smtp_login(srv) -> None:
    import base64

    s = settings()
    if s.gmail_refresh_token:
        srv.ehlo()
        code, resp = srv.docmd("AUTH", "XOAUTH2 " + base64.b64encode(_xoauth2(s.mail_address).encode()).decode())
        if code != 235:
            raise smtplib.SMTPAuthenticationError(code, resp)
    else:
        srv.login(s.mail_address, s.mail_password)


def from_filter(senders: list[str]) -> str:
    """IMAP search terms that match ONLY mail from the authorised senders, so nothing else in the mailbox
    is ever fetched, stored, shown on the dashboard or replied to."""
    addrs = [a.strip() for a in senders if a.strip()]
    if not addrs:
        return 'FROM "nobody.invalid"'
    term = f'FROM "{addrs[-1]}"'
    for a in reversed(addrs[:-1]):
        term = f'OR FROM "{a}" {term}'
    return term


def _peek_from(m, uid: int) -> str:
    """The sender address only (headers peeked, nothing marked read, no body fetched)."""
    typ, d = m.uid("fetch", str(uid), "(BODY.PEEK[HEADER.FIELDS (FROM)])")
    if not d or not isinstance(d[0], tuple):
        return ""
    return parseaddr(email.message_from_bytes(d[0][1]).get("From", ""))[1].lower().strip()


def is_authorised_sender(addr: str, senders: list[str]) -> bool:
    """Exact address match. Gmail's IMAP FROM search matches loosely (by words), so it is only a pre-filter."""
    return (addr or "").lower().strip() in {a.lower().strip() for a in senders if a.strip()}


def is_school_sender(addr: str, domain: str, senders: list[str]) -> bool:
    a = (addr or "").lower().strip()
    return bool(domain) and a.endswith("@" + domain.lower()) and not is_authorised_sender(a, senders)


def fetch_new(last_uid: int) -> tuple[list[dict], int]:
    s = settings()
    out, max_uid = [], last_uid
    with imaplib.IMAP4_SSL(s.imap_host, 993, ssl_context=ssl.create_default_context()) as m:
        imap_login(m)
        m.select("INBOX", readonly=True)
        only = from_filter(s.authorized_senders)
        since = s.mail_since.strftime("%d-%b-%Y")
        if last_uid > 0:
            typ, data = m.uid("search", None, f"UID {last_uid + 1}:* SINCE {since} {only}")
        else:
            typ, data = m.uid("search", None, f"SINCE {since} {only}")
        uids = [int(x) for x in (data[0] or b"").split() if int(x) > last_uid]
        for uid in uids[:25]:
            max_uid = max(max_uid, uid)
            if not is_authorised_sender(_peek_from(m, uid), s.authorized_senders):
                continue  # matched Gmail's loose search but is not an authorised sender: never read it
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


def school_search(domain: str, senders: list[str], since: str, after_uid: int) -> str:
    """IMAP search for mail from the school domain that is NOT from an authorised sender. Nothing else in the
    mailbox (a personal inbox) is ever matched."""
    terms = [f"UID {after_uid + 1}:*"] if after_uid > 0 else []
    terms += [f"SINCE {since}", f'FROM "@{domain}"'] + [f'NOT FROM "{a.strip()}"' for a in senders if a.strip()]
    return " ".join(terms)


def fetch_skipped_school(last_uid: int) -> tuple[list[dict], int]:
    """Senders and subjects (never bodies) of school-domain mail that the pilot does not read, e.g. a grader writing
    from their own school address. Headers are peeked, so nothing is marked as read."""
    s = settings()
    out, max_uid = [], last_uid
    if not s.authorized_domain:
        return out, max_uid
    with imaplib.IMAP4_SSL(s.imap_host, 993, ssl_context=ssl.create_default_context()) as m:
        imap_login(m)
        m.select("INBOX", readonly=True)
        q = school_search(s.authorized_domain, s.authorized_senders, s.mail_since.strftime("%d-%b-%Y"), last_uid)
        typ, data = m.uid("search", None, q)
        for uid in [int(x) for x in (data[0] or b"").split() if int(x) > last_uid][:25]:
            typ, msg_data = m.uid("fetch", str(uid), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if msg_data and isinstance(msg_data[0], tuple):
                h = email.message_from_bytes(msg_data[0][1])
                addr = parseaddr(h.get("From", ""))[1].lower()
                if is_school_sender(addr, s.authorized_domain, s.authorized_senders):
                    out.append({"uid": uid, "from_addr": addr, "subject": _decode(h.get("Subject"))[:200]})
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
                smtp_login(srv)
                srv.send_message(msg)
            return msg["Message-ID"]
        except Exception as e:
            last = e
            time.sleep(2 ** i)
    raise RuntimeError(f"email send failed after retries: {last}")
