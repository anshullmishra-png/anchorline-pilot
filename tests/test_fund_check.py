"""Foreign operating companies are not funds; ETFs, fund trusts and commodity trusts are."""
from anchorline.companyinfo import is_fund_registrant


def sub(entity_type, sic, forms=(), name="X"):
    return {"entityType": entity_type, "sic": sic, "name": name, "filings": {"recent": {"form": list(forms)}}}


def test_foreign_operating_companies_are_not_funds():
    # what data.sec.gov returned on 16 Dec 2026: every foreign filer is entityType "other"
    for name, sic in (("TotalEnergies SE", "1311"), ("EQUINOR ASA", "2911"), ("STMicroelectronics N.V.", "3674"),
                      ("GDS Holdings Ltd", "7370"), ("ASML HOLDING NV", "3559"), ("Shell plc", "1311")):
        assert not is_fund_registrant(sub("other", sic, ["20-F", "6-K"], name)), name
    # Alibaba also files 13F and N-PX as an institutional investor: still a company
    assert not is_fund_registrant(sub("other", "7389", ["6-K", "13F-HR", "N-PX", "20-F"], "Alibaba Group Holding Ltd"))


def test_us_operating_company_is_not_a_fund():
    assert not is_fund_registrant(sub("operating", "3571", ["10-K", "8-K"], "Apple Inc."))


def test_etfs_and_trusts_are_funds():
    assert is_fund_registrant(sub("other", "", ["N-CEN", "NPORT-P", "485BPOS"], "SPDR S&P 500 ETF TRUST"))  # SPY
    assert is_fund_registrant(sub("operating", "6221", ["10-K"], "SPDR GOLD TRUST"))  # GLD: commodity trust
    assert is_fund_registrant(sub("investment", "", [], "Some Fund"))
    assert is_fund_registrant(sub("other", "3674", ["NPORT-P"], "Semiconductor Index Fund"))  # fund forms win
    assert is_fund_registrant(sub("other", "", ["6-K"], "Unknown filer"))  # no industry code: not a company
