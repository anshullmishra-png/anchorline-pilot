"""Code check that a story names the company behind its ticker (the feed can tag the wrong company)."""
import pytest

from anchorline.companyinfo import name_keys, story_mentions_company

CAVOTEC = ("Cavotec signs EUR 3-5 million shore power order for a major European container port. Cavotec SA, the "
           "Swedish engineering group, said it had signed an order to supply shore power solutions to a port.")


@pytest.mark.parametrize("name,ticker,text", [
    ("Apple Inc. Common Stock", "AAPL", "Apple raised its dividend and announced a $110 billion buyback."),
    ("Alphabet Inc. Class A Common Stock", "GOOGL", "Google parent Alphabet beat estimates."),
    ("Alphabet Inc. Class A Common Stock", "GOOGL", "Google (NASDAQ:GOOGL) signed a cloud deal."),
    ("The Walt Disney Company Common Stock", "DIS", "Disney raised its full-year outlook for the parks unit."),
    ("AT&T Inc.", "T", "AT&T added 400,000 fiber subscribers in the quarter."),
    ("3M Company Common Stock", "MMM", "3M raised its earnings guidance for 2026."),
    ("The Coca-Cola Company", "KO", "Coca-Cola lifted its organic revenue forecast."),
    ("International Business Machines Corporation", "IBM", "IBM won a $2 billion government contract."),
    ("Acme Industrial Corp", "ACME", "Shares of $ACME rose after the update."),
    ("Meta Platforms, Inc. Class A Common Stock", "META", "Meta Platforms announced a new buyback."),
    ("ON Semiconductor Corporation Common Stock", "ON", "onsemi (NASDAQ:ON) raised its outlook."),
])
def test_story_about_the_company_passes(name, ticker, text):
    assert story_mentions_company(name, ticker, text)


@pytest.mark.parametrize("name,ticker,text", [
    ("CCC Intelligent Solutions Holdings Inc.", "CCC", CAVOTEC),  # the live 16 Dec mix-up
    ("Acme Industrial Corp", "ACME", "Bolt Logistics raised its full-year guidance to $2.1 billion."),
    ("ON Semiconductor Corporation", "ON", "Analysts turned bullish on chip stocks after the report."),
])
def test_story_about_another_company_fails(name, ticker, text):
    assert not story_mentions_company(name, ticker, text)


def test_name_keys_skip_legal_and_industry_words():
    assert name_keys("CCC Intelligent Solutions Holdings Inc.") == ["ccc"]
    assert name_keys("The Walt Disney Company") == ["walt", "disney"]
    assert name_keys("Inc.") == []
