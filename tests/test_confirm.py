"""The rule-change reply says what changed, what it does to the portfolio now, and what was declined."""
from datetime import date, datetime, timezone

from anchorline import confirm
from anchorline import conditions as cmod

TODAY = date(2026, 12, 15)
BOOK = {"cash_pct": 70.0,
        "positions": [{"ticker": "UAL", "weight_pct": 7.1, "entry_date": date(2026, 12, 14), "sector": "Airlines"},
                      {"ticker": "MRVL", "weight_pct": 4.0, "entry_date": date(2026, 12, 15), "sector": "Semiconductors"}],
        "waiting": [{"ticker": "ORCL", "score": 70}, {"ticker": "NET", "score": 82}]}


def reply_for(diff: dict) -> str:
    old = cmod.Conditions()
    new, applied, declined = cmod.apply_diff(old, diff, "pg27.mesaschool.co")
    effects = confirm.impact(old, new, applied, BOOK, TODAY, date(2026, 12, 14), date(2026, 12, 18))
    return confirm.confirmation(received_at="2026-12-15T15:00:00Z", effective_at=datetime(2026, 12, 15, 15, 1, tzinfo=timezone.utc),
                                version=2, interpretation="Keep more cash.", ambiguous=False, old=old, new=new,
                                applied=applied, declined=declined, effects=effects)


def test_cash_floor_raise_says_nothing_needs_selling():
    text = reply_for({"min_cash_pct": 30})
    assert text.startswith("Done. cash always kept aside: 10% -> 30%. In force now as rules version 2.")
    assert "Cash is 70% of the portfolio, already above the new 30% floor. Nothing needs to be sold." in text
    assert "Received Tue 15 Dec 20:30 IST (10:00 ET). In force from 20:31 IST." in text


def test_lower_cap_names_the_position_that_will_be_sold():
    text = reply_for({"max_position_pct": 5})
    assert "Most in any one stock: 10% -> 5%" in text
    assert "Over the new cap, so sold at the next check: UAL (7.1%)." in text and "MRVL" not in text.split("right now")[1]


def test_higher_score_bar_lists_waiting_ideas_that_drop_out():
    text = reply_for({"min_score": 75})
    assert "Waiting to be bought but now below the bar, so they will not be: ORCL (70)." in text
    assert "NET" not in text.split("right now")[1]


def test_request_beyond_the_hard_limit_is_declined_and_explained():
    text = reply_for({"max_position_pct": 25})
    assert text.startswith("Nothing was changed. Rules version 2 stays in force.")
    assert "Not applied" in text and "Most in any one stock:" in text.split("Not applied")[1]


def test_shorter_holding_period_gives_new_sell_by_dates():
    text = reply_for({"max_hold_sessions": 1})
    assert "Now past their sell-by date, so sold at the next check: UAL." in text
    assert "Sold today at 15:30 ET (02:00 IST): MRVL." in text  # the engine sells on the last day at the sweep time
