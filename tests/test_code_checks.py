"""Rules enforced by code from data (not by the AI), the independent second check, and cost per trade."""
import pytest

from anchorline import companyinfo, judge, llm
from anchorline.conditions import Conditions, apply_diff, split_safer
from anchorline.report import unit_costs

DOM = "pg27.mesaschool.co"
CTX = {"name": "Acme Industrial Corp", "price": 50.0}
NEWS = {"source_name": "benzinga"}


def _facts(monkeypatch, **kw):
    base = {"sector": "Industrials", "sic": "3720", "is_fund": False, "shares_outstanding": 1e8}
    base.update(kw)
    monkeypatch.setattr(companyinfo, "profile", lambda t: base)


# ---- sector from the official SEC industry code
def test_sic_codes_map_to_sectors():
    assert companyinfo.sector_from_sic("7372") == "Technology"      # software
    assert companyinfo.sector_from_sic("3674") == "Technology"      # semiconductors
    assert companyinfo.sector_from_sic("2834") == "Healthcare"      # pharma
    assert companyinfo.sector_from_sic("6022") == "Financials"      # banks
    assert companyinfo.sector_from_sic("6798") == "Real Estate"     # REITs
    assert companyinfo.sector_from_sic("1311") == "Energy"          # oil and gas
    assert companyinfo.sector_from_sic("3721") == "Industrials"     # aircraft
    assert companyinfo.sector_from_sic("5812") == "Consumer"        # restaurants
    assert companyinfo.sector_from_sic(None) is None


def test_email_sector_names_are_made_official_or_declined():
    new, applied, _ = apply_diff(Conditions(), {"blocked_sectors": ["tech", "Banks"]}, DOM)
    assert new.blocked_sectors == ["Financials", "Technology"]
    _, _, declined = apply_diff(Conditions(), {"blocked_sectors": ["crypto"]}, DOM)
    assert "unknown sector" in declined["blocked_sectors"]


def test_blocked_sector_rejected_by_code(monkeypatch):
    _facts(monkeypatch, sector="Technology", sic="7372")
    why, _ = judge.company_checks(NEWS, "ACME", CTX, Conditions(blocked_sectors=["Technology"]))
    assert "sector Technology is blocked" in why and "7372" in why


# ---- company size
def test_market_cap_rule(monkeypatch):
    _facts(monkeypatch, shares_outstanding=1e8)          # 100M shares x $50 = $5B
    why, _ = judge.company_checks(NEWS, "ACME", CTX, Conditions(min_market_cap_usd=1e10))
    assert "below the $10.0B minimum" in why
    why, facts = judge.company_checks(NEWS, "ACME", CTX, Conditions(min_market_cap_usd=1e9))
    assert why is None and facts["market_cap_usd"] == 5e9


def test_market_cap_rule_fails_closed_without_data(monkeypatch):
    _facts(monkeypatch, shares_outstanding=None)
    why, _ = judge.company_checks(NEWS, "ACME", CTX, Conditions(min_market_cap_usd=1e10))
    assert "could not be confirmed" in why
    assert judge.company_checks(NEWS, "ACME", CTX, Conditions())[0] is None  # no rule: no data needed


def test_shares_outstanding_sums_classes_of_latest_filing():
    concept = {"units": {"shares": [
        {"end": "2026-06-30", "val": 900, "filed": "2026-08-01", "accn": "a"},
        {"end": "2026-10-20", "val": 1000, "filed": "2026-11-01", "accn": "b"},
        {"end": "2026-10-20", "val": 200, "filed": "2026-11-01", "accn": "b"}]}}
    assert companyinfo.latest_shares_outstanding(concept) == 1200
    assert companyinfo.latest_shares_outstanding({}) is None


# ---- funds and ETFs
def test_funds_are_never_bought(monkeypatch):
    _facts(monkeypatch)
    why, _ = judge.company_checks(NEWS, "SPY", {"name": "SPDR S&P 500 ETF Trust", "price": 600}, Conditions())
    assert "fund or ETF" in why
    _facts(monkeypatch, is_fund=True)
    why, _ = judge.company_checks(NEWS, "XYZ", CTX, Conditions())
    assert "registered with the SEC as a fund" in why
    assert not companyinfo.looks_like_fund("Northern Trust Corp")


# ---- sources: two families (regulator filings, news wires); every Alpaca provider is a news wire
SEC = {"source": "edgar", "source_name": "SEC 8-K"}
FISCAL = {"source": "alpaca_news", "source_name": "fiscal.ai"}
BENZ = {"source": "alpaca_news", "source_name": "benzinga"}


def test_sources_rule(monkeypatch):
    _facts(monkeypatch)
    new, _, _ = apply_diff(Conditions(), {"allowed_sources": ["SEC filings"]}, DOM)
    assert new.allowed_sources == ["SEC 8-K"]
    why, _ = judge.company_checks(BENZ, "ACME", CTX, new)
    assert "not on the list of sources" in why
    assert judge.company_checks(SEC, "ACME", CTX, new)[0] is None
    _, _, declined = apply_diff(Conditions(), {"allowed_sources": ["twitter"]}, DOM)
    assert "allowed_sources" in declined


def test_every_news_provider_is_allowed_by_default(monkeypatch):
    _facts(monkeypatch)
    for item in (FISCAL, BENZ, SEC):
        assert judge.company_checks(item, "ACME", CTX, Conditions())[0] is None


def test_rules_saved_with_old_source_names_still_work(monkeypatch):
    _facts(monkeypatch)
    old = Conditions(allowed_sources=["SEC 8-K", "benzinga"])   # as saved before the families existed
    assert judge.company_checks(FISCAL, "ACME", CTX, old)[0] is None


def test_new_rules_count_as_safer_for_unsigned_emails():
    safe, rest = split_safer(Conditions(), {"min_market_cap_usd": 1e10, "allowed_sources": ["SEC 8-K"]}, DOM)
    assert set(safe) == {"min_market_cap_usd", "allowed_sources"} and not rest


# ---- second check on a different AI
class _Resp:
    def __init__(self, code, body):
        self.status_code, self._b, self.text = code, body, str(body)

    def json(self):
        return self._b


def _second_opinion_env(monkeypatch, mistral, openai):
    from anchorline import db
    from anchorline.settings import reload
    monkeypatch.setenv("MISTRAL_API_KEY", "m")
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4.1-mini")
    reload()
    db.use_engine("sqlite:///:memory:")
    import httpx

    def post(url, **kw):
        sent.append((url, kw.get("json") or {}))
        return mistral if "mistral" in url else openai
    sent = []
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: ("GEMINI", 0.01))
    return sent


def _ok(text, tin=10, tout=0):
    return _Resp(200, {"choices": [{"message": {"content": text}}],
                       "usage": {"prompt_tokens": tin, "completion_tokens": tout}})


VERDICT = '{"case_for": "a", "case_against": "b", "verdict": "proceed"}'


def test_second_check_uses_mistral_first(monkeypatch):
    from anchorline.prompts import AdvocateOut
    _second_opinion_env(monkeypatch, _ok(VERDICT), _ok(VERDICT))
    out, cost, model, independent = llm.call_json_second_opinion("advocate", "sys", "user", AdvocateOut)
    assert independent and model.startswith("mistral/") and out.verdict == "proceed" and cost == 0


def test_second_check_falls_back_to_openai_then_gemini(monkeypatch):
    from anchorline.prompts import AdvocateOut
    _second_opinion_env(monkeypatch, _Resp(429, {"error": "rate"}), _ok(VERDICT))
    out, cost, model, independent = llm.call_json_second_opinion("advocate", "s", "u", AdvocateOut)
    assert model == "openai/gpt-4.1-mini" and independent and out.verdict == "proceed"
    _second_opinion_env(monkeypatch, _Resp(500, {}), _ok("not json"))
    out, cost, model, independent = llm.call_json_second_opinion("advocate", "s", "u", AdvocateOut)
    assert out == "GEMINI" and not independent and model.startswith("gemini/")



def test_openai_is_costed_and_sent_without_temperature(monkeypatch):
    """OpenAI is billed: its tokens are costed (Mistral's free tier is not) and newer models reject temperature."""
    from anchorline.prompts import AdvocateOut
    sent = _second_opinion_env(monkeypatch, _Resp(403, {}), _ok(VERDICT, tin=1_000_000, tout=1_000_000))
    out, cost, model, _ = llm.call_json_second_opinion("advocate", "s", "u", AdvocateOut)
    assert model.startswith("openai/") and cost == pytest.approx(0.40 + 1.60)
    body = [b for u, b in sent if "openai.com" in u][0]
    assert "temperature" not in body and body["model"] == "gpt-4.1-mini"
    assert "temperature" in [b for u, b in sent if "mistral" in u][0]


def test_openai_respects_the_daily_budget(monkeypatch):
    from anchorline.prompts import AdvocateOut
    _second_opinion_env(monkeypatch, _Resp(403, {}), _ok(VERDICT))
    monkeypatch.setattr(llm, "spend_today", lambda: 999.0)
    with pytest.raises(llm.BudgetExceeded):
        llm.call_json_second_opinion("advocate", "s", "u", AdvocateOut)


# ---- cost per trade
def test_unit_costs():
    costs = [{"total_usd": 1.0}, {"total_usd": 2.0}]
    trades = [{"status": "closed", "llm_cost_usd": 0.02}, {"status": "closed", "llm_cost_usd": 0.04},
              {"status": "rejected", "llm_cost_usd": 0.01}, {"status": "rejected", "llm_cost_usd": 0}]
    u = unit_costs(costs, trades)
    assert u["per_completed_usd"] == 1.5 and u["analysed"] == 3 and u["per_analysed_usd"] == 1.0
    assert u["ai_per_trade_usd"] == 0.03
    assert unit_costs([], [])["per_completed_usd"] is None
