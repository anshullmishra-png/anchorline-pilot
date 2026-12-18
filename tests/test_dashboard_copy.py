"""Dashboard copy must follow the live conditions, not the pilot's original 10% cap and 8% entry size."""
from datetime import date

from anchorline import conditions as cmod
from anchorline import confirm, views

TODAY = date(2026, 12, 18)
V2 = cmod.Conditions(max_position_pct=5.0, max_entry_pct=4.5)


def test_unsized_idea_shows_the_live_cap():
    steps = views.trail({"status": "proposed"}, cond=V2)
    assert steps[6]["detail"] == "Cash floor, 5% cap and daily limits checked by code."


def test_lower_cap_on_an_empty_book_does_not_claim_positions_are_inside_it():
    old = cmod.Conditions()
    new, applied, _ = cmod.apply_diff(old, {"max_position_pct": 5}, "pg27.mesaschool.co")
    book = {"cash_pct": 100.0, "positions": [], "waiting": []}
    assert confirm.impact(old, new, applied, book, TODAY, date(2026, 12, 14), date(2026, 12, 18)) == [
        "No positions are held, so nothing is over the new cap."]


def test_capacity_card_uses_the_live_entry_cap():
    tpl = views.__file__.rsplit("/", 1)[0] + "/templates/t_risk.html"
    text = open(tpl, encoding="utf-8").read()
    assert "entry:{{ c.max_entry_pct }}" in text
    assert "Math.floor((100-ca)/live.entry)" in text
    assert "8% positions" not in text
