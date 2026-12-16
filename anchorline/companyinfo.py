"""Facts about a company from the SEC (free), so CODE can enforce sector, size and stock-vs-fund rules.

- Sector: from the company's official SIC industry code (data.sec.gov/submissions), mapped to 10 broad sectors.
- Size: shares outstanding (dei:EntityCommonStockSharesOutstanding, latest filing) x live price.
- Fund or operating company: a name check plus the SEC filing record (industry code, fund forms), so ETFs and
  trusts are never bought. SEC's "entityType" alone can't decide: it labels every foreign company "other", the
  same as an ETF, which wrongly turned TotalEnergies, Equinor and STMicroelectronics into "funds".
Results are cached per company per day. Any lookup can fail: callers decide whether that fails open or closed.
"""
from __future__ import annotations

import re

from . import db
from .timeutil import now_utc

SECTORS = ["Technology", "Healthcare", "Financials", "Energy", "Utilities", "Real Estate",
           "Consumer", "Industrials", "Materials", "Communication"]

SECTOR_ALIASES = {
    "tech": "Technology", "technology": "Technology", "information technology": "Technology", "it": "Technology",
    "software": "Technology", "semiconductors": "Technology", "semis": "Technology", "chips": "Technology",
    "health": "Healthcare", "healthcare": "Healthcare", "health care": "Healthcare", "pharma": "Healthcare",
    "biotech": "Healthcare", "pharmaceuticals": "Healthcare", "medical": "Healthcare",
    "financials": "Financials", "financial": "Financials", "finance": "Financials", "banks": "Financials",
    "banking": "Financials", "insurance": "Financials",
    "energy": "Energy", "oil": "Energy", "oil and gas": "Energy",
    "utilities": "Utilities", "utility": "Utilities",
    "real estate": "Real Estate", "reits": "Real Estate", "reit": "Real Estate", "property": "Real Estate",
    "consumer": "Consumer", "retail": "Consumer", "consumer discretionary": "Consumer",
    "consumer staples": "Consumer", "food": "Consumer", "restaurants": "Consumer",
    "industrials": "Industrials", "industrial": "Industrials", "aerospace": "Industrials", "defence": "Industrials",
    "defense": "Industrials", "transport": "Industrials", "airlines": "Industrials",
    "materials": "Materials", "mining": "Materials", "chemicals": "Materials", "metals": "Materials",
    "communication": "Communication", "communications": "Communication", "telecom": "Communication",
    "media": "Communication", "communication services": "Communication",
}

# (low, high, sector) on SIC codes; first match wins, so the narrow ranges come first.
_SIC_RANGES = [
    (2830, 2836, "Healthcare"), (3841, 3851, "Healthcare"), (8000, 8099, "Healthcare"), (5122, 5122, "Healthcare"),
    (3570, 3579, "Technology"), (3600, 3699, "Technology"), (3810, 3829, "Technology"), (7370, 7379, "Technology"),
    (1300, 1399, "Energy"), (2900, 2999, "Energy"), (4610, 4619, "Energy"),
    (4900, 4999, "Utilities"),
    (6500, 6553, "Real Estate"), (6798, 6798, "Real Estate"),
    (6000, 6799, "Financials"),
    (4800, 4899, "Communication"), (2700, 2799, "Communication"), (7810, 7819, "Communication"),
    (1000, 1499, "Materials"), (2400, 2499, "Materials"), (2600, 2699, "Materials"), (2800, 2899, "Materials"),
    (3200, 3399, "Materials"),
    (1500, 1799, "Industrials"), (3400, 3569, "Industrials"), (3580, 3599, "Industrials"),
    (3700, 3799, "Industrials"), (3800, 3899, "Industrials"), (4000, 4799, "Industrials"), (7380, 7389, "Industrials"),
    (8700, 8799, "Industrials"),
    (100, 999, "Consumer"), (2000, 2399, "Consumer"), (2500, 2599, "Consumer"), (3000, 3199, "Consumer"),
    (3900, 3999, "Consumer"), (5000, 5999, "Consumer"), (7000, 7369, "Consumer"), (7390, 7999, "Consumer"),
    (8100, 8699, "Consumer"), (8800, 8999, "Consumer"),
]

FUND_NAME = re.compile(r"\b(ETF|ETN|FUND|ISHARES|SPDR|PROSHARES|DIREXION|VANGUARD|INVESCO QQQ|ULTRAPRO|LEVERAGED)\b",
                       re.I)


def canonical_sector(name: str) -> str | None:
    """'tech' -> 'Technology'. None if the name is not a known sector."""
    n = (name or "").strip().lower()
    if n in SECTOR_ALIASES:
        return SECTOR_ALIASES[n]
    return next((s for s in SECTORS if s.lower() == n), None)


def sector_from_sic(sic) -> str | None:
    try:
        code = int(sic)
    except (TypeError, ValueError):
        return None
    return next((s for lo, hi, s in _SIC_RANGES if lo <= code <= hi), None)


def looks_like_fund(name: str) -> bool:
    return bool(FUND_NAME.search(name or ""))


# SIC codes of pooled vehicles (commodity trusts, open-end funds, investment offices, unit trusts)
FUND_SIC = {"6221", "6722", "6726", "6792"}
# forms only investment companies file (annual census, monthly portfolio, fund prospectus, shareholder reports).
# Not N-PX: since 2024 every institutional manager files proxy votes on it (Alibaba does).
FUND_FORMS = ("N-CEN", "NPORT", "N-CSR", "N-1A", "485", "N-2")


def is_fund_registrant(sub: dict) -> bool:
    """From a data.sec.gov submissions record: True for a fund, ETF or trust, False for an operating company.
    An operating company (US or foreign) has an industry code that isn't a fund code and files no fund forms."""
    et = (sub.get("entityType") or "").lower()
    if et == "investment":
        return True
    sic = str(sub.get("sic") or "").strip()
    forms = ((sub.get("filings") or {}).get("recent") or {}).get("form") or []
    if any(f.startswith(FUND_FORMS) for f in forms):
        return True
    if not sic or sic in FUND_SIC:
        return True
    return looks_like_fund(sub.get("name") or "")


# Legal-form and share-class words that say nothing about WHICH company it is.
_NAME_FILLER = {"the", "inc", "incorporated", "corp", "corporation", "co", "company", "companies", "holdings",
                "holding", "group", "ltd", "limited", "plc", "sa", "nv", "ag", "se", "lp", "llc", "class", "a", "b",
                "c", "common", "stock", "shares", "share", "ordinary", "ads", "adr", "depositary", "american",
                "new", "de", "&"}


# Industry words shared by many companies: on their own they do not identify one ("Intelligent Solutions").
_GENERIC = {"solutions", "systems", "technologies", "technology", "intelligent", "industries", "industrial",
            "international", "global", "energy", "financial", "services", "therapeutics", "pharmaceuticals",
            "capital", "partners", "motors", "power", "resources", "brands", "networks", "software", "health",
            "healthcare", "medical", "communications", "entertainment", "enterprises", "products", "materials",
            "bancorp", "bank", "trust", "investment", "investments", "properties", "realty", "logistics", "foods",
            "airlines", "semiconductor", "semiconductors", "biosciences", "sciences", "labs", "laboratories",
            "united", "national", "first", "general", "american", "north", "south", "western", "eastern"}


def name_keys(company_name: str) -> list[str]:
    """Words that identify a company in a story: always its first distinctive word, plus any other word of 5+
    letters that is not an industry word. 'CCC Intelligent Solutions Holdings Inc.' -> ['ccc'];
    'The Walt Disney Company' -> ['walt', 'disney']; 'AT&T Inc.' -> ['at&t']."""
    words = [w.strip(".'-") for w in re.findall(r"[a-z0-9][a-z0-9&'.\-]*", (company_name or "").lower())]
    words = [w for w in words if w and w not in _NAME_FILLER and len(w) >= 2]
    if not words:
        return []
    return [words[0]] + [w for w in words[1:] if len(w) >= 5 and w not in _GENERIC]


def story_mentions_company(company_name: str, ticker: str, text: str) -> bool:
    """True if the story names the company behind the ticker: its distinctive name word, or the ticker written
    the way news and filings write it ('(NYSE: CCC)', 'NASDAQ:CCC', '$CCC', or a stand-alone 'CCC' of 3+ letters).
    Catches feeds that tag a story with the wrong company (a story about Cavotec tagged CCC)."""
    text = text or ""
    low = text.lower()
    for k in name_keys(company_name):
        if len(k) <= 3:  # 'ON', 'CCC', '3M': match as the company writes it, so the word 'on' does not count
            orig = next((w for w in re.findall(r"[A-Za-z0-9&]+", company_name) if w.lower() == k), k.upper())
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(orig)}(?![A-Za-z0-9])", text):
                return True
        elif re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", low):
            return True
    t = re.escape((ticker or "").upper())
    if not t:
        return False
    if re.search(rf"(?:NYSE|NASDAQ|AMEX|ARCA|BATS|CBOE)[A-Za-z ]*:\s*{t}\b|\${t}\b", text):
        return True
    return len(ticker) >= 3 and bool(re.search(rf"(?<![A-Za-z0-9]){t}(?![A-Za-z0-9])", text))


def _cik_for(ticker: str) -> str | None:
    from .news import cik_ticker_map

    t = ticker.upper()
    return next((cik for cik, tk in cik_ticker_map().items() if cik != "_date" and tk == t), None)


def _sec_json(url: str) -> dict | None:
    from .news import _sec_client

    with _sec_client() as c:
        r = c.get(url)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def latest_shares_outstanding(concept: dict | None) -> float | None:
    """Sum all share classes reported in the most recently filed cover page."""
    rows = ((concept or {}).get("units") or {}).get("shares") or []
    if not rows:
        return None
    latest = max(rows, key=lambda x: (x.get("filed") or "", x.get("end") or ""))
    same = {(x.get("end"), x.get("val")) for x in rows if x.get("accn") == latest.get("accn")}
    total = sum(float(v) for _, v in same if v)
    return total or None


def profile(ticker: str) -> dict:
    """{'cik','name','sic','sector','entity_type','is_fund','shares_outstanding'}; missing facts are None."""
    key = f"company:v2:{ticker.upper()}"  # v2: fund test no longer trusts entityType alone
    cached = db.kv_get(key)
    today = now_utc().date().isoformat()
    if cached and cached.get("_date") == today:
        return cached
    out = {"_date": today, "ticker": ticker.upper(), "cik": None, "name": None, "sic": None, "sector": None,
           "entity_type": None, "is_fund": None, "shares_outstanding": None, "error": None}
    try:
        cik = _cik_for(ticker)
        out["cik"] = cik
        if cik:
            sub = _sec_json(f"https://data.sec.gov/submissions/CIK{cik}.json") or {}
            out.update(name=sub.get("name"), sic=sub.get("sic") or None, entity_type=sub.get("entityType"))
            out["sector"] = sector_from_sic(out["sic"])
            out["is_fund"] = is_fund_registrant(sub)
            concept = _sec_json(f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/dei/"
                                "EntityCommonStockSharesOutstanding.json")
            out["shares_outstanding"] = latest_shares_outstanding(concept)
    except Exception as e:  # SEC slow or down: leave the facts empty, callers decide
        out["error"] = f"{e.__class__.__name__}: {str(e)[:120]}"
    if not out["error"]:
        db.kv_set(key, out)
    return out
