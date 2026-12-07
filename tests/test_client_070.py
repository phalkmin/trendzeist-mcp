"""0.7.0 client: the entity-suggestions lookup follows the request's market language."""

from unittest.mock import patch

from pytrends_modern import TrendReq

from test_client import _client, _cookie_response


def _languages(client, calls):
    """Run ``calls`` against a patched TrendReq and return the language of each real request."""
    seen = []

    def fake(keyword):
        seen.append((client._trend_req.hl, client._trend_req.headers["accept-language"]))
        return []

    with patch("requests.get", return_value=_cookie_response()), patch.object(
        TrendReq, "suggestions", side_effect=fake
    ):
        for keyword, geo in calls:
            client.suggestions(keyword, geo) if geo is not None else client.suggestions(keyword)
    return seen


def test_suggestions_use_and_cache_by_the_geo_language():
    c = _client()
    seen = _languages(c, [("café", "BR"), ("café", "BR"), ("café", None), ("café", "")])
    # The second BR call and the explicit worldwide call are cache hits.
    assert seen == [("pt-BR", "pt-BR"), ("en-US", "en-US")]


def test_pinned_language_wins_over_geo():
    c = _client(hl="de-DE", auto_hl=False)
    assert _languages(c, [("café", "BR")]) == [("de-DE", "de-DE")]


def test_corrupt_cached_suggestions_is_a_trends_error():
    from trendzeist_mcp.client import TrendsError
    import pytest

    c = _client()
    for bad in ("not a list", [None], [{"title": 123, "type": "x", "mid": "/m/1"}]):
        with patch.object(c._cache, "get", return_value=bad):
            with pytest.raises(TrendsError, match="Unexpected response from Google Trends"):
                c.suggestions("apple", "US")
