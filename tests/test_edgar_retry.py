"""A slow sec.gov is retried once, then logged as a warning: never an error that fails the think run."""
import httpx
import pytest

from anchorline import db, news
from anchorline.settings import reload

FEED = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'


@pytest.fixture()
def calls(monkeypatch):
    reload()
    db.use_engine("sqlite:///:memory:")
    monkeypatch.setattr(news, "EDGAR_RETRY_PAUSE_S", 0)
    monkeypatch.setattr(news, "cik_ticker_map", lambda: {})
    seen = []

    def client_with(answers):
        def handler(request):
            seen.append(request.url)
            a = answers[min(len(seen), len(answers)) - 1]
            if isinstance(a, Exception):
                raise a
            return httpx.Response(a, content=FEED)
        monkeypatch.setattr(news, "_sec_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    return seen, client_with


def _events(kind):
    return [e for e in db.rows(db.events.select()) if e["kind"] == kind]


def test_one_timeout_is_retried_silently(calls):
    seen, client_with = calls
    client_with([httpx.ReadTimeout("The read operation timed out"), 200])
    assert news.ingest_edgar() == 0 and len(seen) == 2
    assert not _events("edgar_slow")


def test_two_failures_log_one_warning_and_do_not_raise(calls):
    seen, client_with = calls
    client_with([httpx.ReadTimeout("The read operation timed out"), 503])
    assert news.ingest_edgar() == 0 and len(seen) == 2
    (ev,) = _events("edgar_slow")
    assert ev["level"] == "warn" and "HTTP 503" in ev["message"]


def test_a_refusal_is_still_an_error(calls):
    seen, client_with = calls  # 403 means a bad User-Agent or a block: that needs fixing, so it stays loud
    client_with([403])
    with pytest.raises(httpx.HTTPStatusError):
        news.ingest_edgar()
    assert len(seen) == 1
