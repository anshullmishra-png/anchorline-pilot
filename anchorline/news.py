"""News ingestion: Alpaca News API (Benzinga, ticker-tagged) and SEC EDGAR 8-K filings.

Everything is normalised into news_items, deduplicated, freshness-checked and pre-filtered by code
before any model sees it (the model is the biggest cost, so we control its input).
"""
from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET_XML
from datetime import timedelta

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select, update

from . import db
from .alpaca import Alpaca
from .settings import settings
from .textutil import content_hash, html_to_text, truncate
from .timeutil import iso, now_utc, parse_iso

MAX_AGE_HOURS = 18
NOISE = re.compile(
    r"(shares are trading|stock is (moving|trading|falling|rising|soaring|sliding)|why .{0,40}(shares|stock)|"
    r"what's going on|options activity|unusual options|whale|52-week|stocks moving|movers|mid-day|midday|"
    r"pre-?market|after-?hours|top gainers|top losers|biggest|earnings preview|ahead of earnings|technical|"
    r"short interest|insider sell|insider sold|crypto|bitcoin|here's|maintains|reiterates|price over earnings|"
    r"p/e ratio|market clubhouse|trading recap|futures|etf|dividend|ex-dividend|analyst ratings? for|"
    r"(top|best) \d+ |(should you|is it time to) buy|stock of the day|earnings call transcript|conference call)",
    re.I,
)
EDGAR_ITEMS = {"1.01": "Entry into a Material Definitive Agreement", "2.02": "Results of Operations",
               "7.01": "Regulation FD Disclosure", "8.01": "Other Events"}
EDGAR_FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb=&owner=include"
              "&start=0&count=100&output=atom")


def _store(item: dict) -> bool:
    """Insert a normalised item, applying dedupe/freshness/pre-filter. Returns True if new."""
    if db.one(select(db.news_items.c.id).where(db.news_items.c.id == item["id"])):
        return False
    status, reason = item.pop("_status", "pending_triage"), item.pop("_reason", None)
    published = parse_iso(item["published_at"])
    symbols = json.loads(item["symbols"])
    if status == "pending_triage":
        if published is None or now_utc() - published > timedelta(hours=MAX_AGE_HOURS):
            status, reason = "prefiltered_out", "stale (older than 18h)"
        elif not (1 <= len(symbols) <= 3):
            status, reason = "prefiltered_out", f"{len(symbols)} symbols tagged (roundup, not a single-company event)"
        elif NOISE.search(item["headline"] or ""):
            status, reason = "prefiltered_out", "headline is commentary/mover/noise, not an event"
        elif db.one(select(db.news_items.c.id).where(db.news_items.c.content_hash == item["content_hash"])):
            status, reason = "duplicate", "same headline already seen (possible republished story)"
    item.update(status=status, status_reason=reason, fetched_at=iso(now_utc()), attempts=0)
    return db.try_insert(db.news_items, item)


def ingest_alpaca(alp: Alpaca, max_pages: int = 6, deadline: float | None = None) -> int:
    """Fetch new Alpaca/Benzinga news. Progress is saved after every page and the step stops at the deadline,
    so a slow or interrupted run never loses what it already stored (and never blocks triage forever)."""
    last = parse_iso(db.kv_get("alpaca_news_cursor")) or (now_utc() - timedelta(hours=MAX_AGE_HOURS))
    start = max(last, now_utc() - timedelta(hours=MAX_AGE_HOURS)) - timedelta(minutes=2)
    token, added, newest = None, 0, last
    for _ in range(max_pages):
        data = alp.news(start, page_token=token)
        for n in data.get("news", []):
            content = html_to_text(n.get("content") or "")
            headline = n.get("headline") or ""
            item = {
                "id": f"alp:{n['id']}",
                "source": "alpaca_news",
                "source_name": (n.get("source") or "benzinga").lower(),
                "headline": headline,
                "summary": html_to_text(n.get("summary") or "")[:1500],
                "url": n.get("url") or "",
                "symbols": json.dumps(n.get("symbols") or []),
                "published_at": iso(parse_iso(n.get("created_at"))) if n.get("created_at") else iso(now_utc()),
                "content": truncate(content, 20000),
                "content_hash": content_hash(headline),
            }
            if not item["url"]:
                item.update(_status="prefiltered_out", _reason="no public link to check")
            added += _store(item)
            ts = parse_iso(n.get("created_at"))
            if ts and ts > newest:
                newest = ts
        if newest and newest != last:
            db.kv_set("alpaca_news_cursor", iso(newest))  # saved per page: a timeout keeps this progress
        token = data.get("next_page_token")
        if not token:
            break
        if deadline is not None and time.time() > deadline:
            break
    return added


# ---------------- SEC EDGAR ----------------

def _sec_client() -> httpx.Client:
    return httpx.Client(timeout=20, headers={"User-Agent": settings().sec_user_agent,
                                             "Accept-Encoding": "gzip, deflate"}, follow_redirects=True)


def cik_ticker_map() -> dict[str, str]:
    cached = db.kv_get("sec_cik_map")
    if cached and cached.get("_date") == now_utc().date().isoformat():
        return cached
    with _sec_client() as c:
        data = c.get("https://www.sec.gov/files/company_tickers.json").json()
    m: dict[str, str] = {"_date": now_utc().date().isoformat()}
    for row in data.values():
        m.setdefault(str(row["cik_str"]).zfill(10), row["ticker"].upper())
    db.kv_set("sec_cik_map", m)
    return m


EDGAR_RETRY_PAUSE_S = 2


def _fetch_edgar_feed() -> httpx.Response | None:
    """The SEC feed, retried once. sec.gov is sometimes slow (a 20 s read timeout about once a day). Missing one
    fetch loses nothing: the feed always lists the latest 100 filings and the next run, 3 minutes later, reads them
    all. So a second failure is a warning, not an error, and the run carries on."""
    last = None
    for attempt in (1, 2):
        try:
            with _sec_client() as c:
                r = c.get(EDGAR_FEED)
            if r.status_code < 500:
                r.raise_for_status()
                return r
            last = f"HTTP {r.status_code}"
        except httpx.TransportError as e:  # timeouts, dropped connections
            last = f"{e.__class__.__name__}: {e}" if str(e) else e.__class__.__name__
        if attempt == 1:
            time.sleep(EDGAR_RETRY_PAUSE_S)
    db.log_event("warn", "edgar_slow", f"sec.gov did not answer after 2 tries ({last}); "
                 "skipped this fetch, the next run reads the same filings")
    return None


def ingest_edgar() -> int:
    ns = "{http://www.w3.org/2005/Atom}"
    r = _fetch_edgar_feed()
    if r is None:
        return 0
    root = ET_XML.fromstring(r.content)
    ciks = cik_ticker_map()
    added = 0
    for e in root.findall(f"{ns}entry"):
        title = (e.findtext(f"{ns}title") or "").strip()
        if not title.startswith("8-K -") or "(Filer)" not in title:
            continue
        m = re.search(r"\((\d{10})\)", title)
        ticker = ciks.get(m.group(1)) if m else None
        summary = e.findtext(f"{ns}summary") or ""
        items = sorted(set(re.findall(r"Item (\d\.\d\d)", summary)))
        link_el = e.find(f"{ns}link")
        link = link_el.get("href") if link_el is not None else ""
        acc = (e.findtext(f"{ns}id") or link).split("accession-number=")[-1]
        company = re.sub(r"^8-K - ", "", title).split(" (")[0]
        relevant = [i for i in items if i in EDGAR_ITEMS]
        item = {
            "id": f"sec:{acc}",
            "source": "edgar",
            "source_name": "SEC 8-K",
            "headline": f"{company} 8-K: " + "; ".join(f"Item {i} {EDGAR_ITEMS.get(i, '')}".strip() for i in items),
            "summary": "",
            "url": link,
            "symbols": json.dumps([ticker] if ticker else []),
            "published_at": iso(parse_iso(e.findtext(f"{ns}updated"))),
            "content": "",
            "content_hash": content_hash(acc),
        }
        if not ticker:
            item.update(_status="prefiltered_out", _reason="no listed ticker for this filer")
        elif not relevant:
            item.update(_status="prefiltered_out", _reason=f"8-K items {items} not event items we trade")
        else:
            item.update(_status="needs_content")
        added += _store(item)
    return added


def fetch_edgar_document(index_url: str) -> tuple[str, str]:
    """From a filing index page, return (document_url, text) preferring the EX-99.1 press release."""
    with _sec_client() as c:
        idx = c.get(index_url)
        idx.raise_for_status()
        soup = BeautifulSoup(idx.text, "html.parser")
        best, main = None, None
        for tr in soup.select("table.tableFile tr"):
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue
            a = tds[2].find("a")
            if not a or not a.get("href"):
                continue
            href = a["href"].replace("/ix?doc=", "")
            typ = tds[3].get_text(strip=True).upper()
            if typ.startswith("EX-99") and best is None:
                best = href
            if typ == "8-K" and main is None:
                main = href
        href = best or main
        if not href:
            return index_url, ""
        url = href if href.startswith("http") else "https://www.sec.gov" + href
        doc = c.get(url)
        doc.raise_for_status()
        return url, html_to_text(doc.text)


def enrich_edgar(limit: int = 6) -> int:
    done = 0
    for r in db.rows(select(db.news_items).where(db.news_items.c.status == "needs_content").limit(limit)):
        try:
            url, text = fetch_edgar_document(r["url"])
        except Exception as e:  # transient: retry next tick, give up after 3
            att = (r["attempts"] or 0) + 1
            db.run(update(db.news_items).where(db.news_items.c.id == r["id"]).values(
                attempts=att, status="error" if att >= 3 else "needs_content", status_reason=str(e)[:300]))
            continue
        db.run(update(db.news_items).where(db.news_items.c.id == r["id"]).values(
            url=url, content=truncate(text, 20000), summary=text[:1500],
            status="pending_triage" if text else "prefiltered_out",
            status_reason=None if text else "filing document empty"))
        done += 1
    return done


def check_url(url: str) -> tuple[bool, str]:
    """Is the link public and alive? Anti-bot 403/429 counts as alive (a browser can open it)."""
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; AnchorlinePilot/1.0)"}
        if "sec.gov" in url:
            headers = {"User-Agent": settings().sec_user_agent}
        with httpx.Client(timeout=12, follow_redirects=True, headers=headers) as c:
            r = c.get(url)
        if r.status_code < 400 or r.status_code in (403, 429):
            return True, str(r.status_code)
        return False, f"HTTP {r.status_code}"
    except Exception as e:
        return False, f"unreachable: {e.__class__.__name__}"


# ---------------- permanent copies of the news behind trades ----------------

ARCHIVE_STATUSES = ("proposed", "submitting", "submitted", "open", "exiting", "closed")
ARCHIVE_TRIES = 5


def archive_url(url: str) -> str | None:
    """Return a permanent Internet Archive copy of `url`, saving one if needed; None if that failed.

    Looks for an existing copy first (cheap, and finds saves that finished after an earlier timeout),
    then asks for a new save. Bounded to about 45 s so a job stays inside the 60 s function limit.
    """
    import time

    def lookup(c) -> str | None:
        snap = ((c.get("https://archive.org/wayback/available", params={"url": url}, timeout=8).json()
                 .get("archived_snapshots") or {}).get("closest") or {})
        return snap.get("url") if snap.get("available") else None

    t0 = time.time()
    try:
        with httpx.Client(timeout=30, follow_redirects=True,
                          headers={"User-Agent": "AnchorlinePilot/1.0 (paper-trading audit trail)"}) as c:
            try:
                found = lookup(c)
                if found:
                    return found
            except Exception:
                pass
            try:
                r = c.get(f"https://web.archive.org/save/{url}")
                loc = r.headers.get("content-location") or ""
                if loc.startswith("/web/"):
                    return "https://web.archive.org" + loc
                if "/web/" in str(r.url):
                    return str(r.url)
            except httpx.TimeoutException:
                pass  # the save usually completes on their side; the next attempt's lookup finds it
            return lookup(c) if time.time() - t0 < 36 else None
    except Exception:
        return None


def archive_map() -> dict[str, str]:
    """trade id -> permanent copy of its news link, for every trade archived so far."""
    out = {}
    for r in db.rows(select(db.kv.c.key, db.kv.c.value).where(db.kv.c.key.like("archive:%"))):
        try:
            url = json.loads(r["value"]).get("url")
        except Exception:
            url = None
        if url:
            out[r["key"][len("archive:"):]] = url
    return out


def archive_trades(deadline: float, limit: int = 1) -> dict:
    """Archive the news link of every trade the system acted on, a few per tick, retrying failures."""
    import time

    tried = {r["key"][len("archive:"):]: json.loads(r["value"]) for r in
             db.rows(select(db.kv.c.key, db.kv.c.value).where(db.kv.c.key.like("archive:%")))}
    todo = [t for t in db.rows(select(db.trades.c.id, db.trades.c.source_url)
                                .where(db.trades.c.status.in_(ARCHIVE_STATUSES))
                                .where(db.trades.c.source_url.is_not(None))
                                .order_by(db.trades.c.created_at.desc()))
            if not tried.get(t["id"], {}).get("url") and tried.get(t["id"], {}).get("tries", 0) < ARCHIVE_TRIES]
    saved = failed = 0
    for t in todo[:limit]:
        if time.time() > deadline - 46:  # one save needs up to ~45 s
            break
        url = archive_url(t["source_url"])
        prev = tried.get(t["id"], {})
        db.kv_set(f"archive:{t['id']}", {"url": url, "tries": prev.get("tries", 0) + 1, "at": iso(now_utc())})
        saved, failed = (saved + 1, failed) if url else (saved, failed + 1)
    return {"saved": saved, "failed": failed, "waiting": max(0, len(todo) - saved - failed)}
