"""0.7.0: the Hacker News source (HTTP mocked at the requests level)."""

from datetime import datetime, time, timedelta, timezone
from unittest.mock import Mock, patch

import pytest

from trendzeist_mcp import tools
from trendzeist_mcp.client import Settings, TrendsError
from trendzeist_mcp.sources import Hub

PAYLOAD = {
    "nbHits": 7,
    "hits": [
        {"title": "Show HN: X", "points": 212, "num_comments": 88, "url": "https://x.dev",
         "created_at": "2026-10-30T12:00:00Z", "objectID": "1"},
        {"title": "Ask HN: Y?", "points": 9, "num_comments": None, "url": None,
         "created_at": "2026-11-02T08:30:00Z", "objectID": "2"},
    ],
}


def _hub(**kw) -> Hub:
    return Hub(Settings(min_interval=0, wiki_min_interval=0, **kw), cache_dir=None)


def _resp(payload) -> Mock:
    resp = Mock(status_code=200)
    resp.json.return_value = payload
    return resp


def test_stories_are_shaped_and_cached():
    hub = _hub()
    with patch("requests.get", return_value=_resp(PAYLOAD)) as get:
        out = hub.hackernews.stories("claude code")
        again = hub.hackernews.stories("claude code")
    assert out == again == {
        "total": 7,
        "window_days": 90,
        "stories": [
            {"title": "Show HN: X", "points": 212, "comments": 88, "url": "https://x.dev", "date": "2026-10-30"},
            {"title": "Ask HN: Y?", "points": 9, "comments": 0, "url": None, "date": "2026-11-02"},
        ],
    }
    assert get.call_count == 1  # the second call is a cache hit
    assert get.call_args.args[0].startswith("https://hn.algolia.com/api/v1/search")
    params = get.call_args.kwargs["params"]
    assert params["tags"] == "story" and params["query"] == '"claude code"'  # an exact phrase
    midnight = datetime.combine(datetime.now(timezone.utc).date() - timedelta(days=90), time.min, tzinfo=timezone.utc)
    assert params["numericFilters"] == f"created_at_i>{int(midnight.timestamp())},points>=5"
    assert "trendzeist-mcp" in get.call_args.kwargs["headers"]["User-Agent"]


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"nbHits": "7", "hits": []},
        {"nbHits": 1, "hits": [None]},
        {"nbHits": 1},
        {"nbHits": 1, "hits": [{"title": 5, "points": 1, "created_at": "2026-11-02T08:30:00Z"}]},
        {"nbHits": 1, "hits": [{"title": "x", "points": True, "num_comments": 1, "created_at": "2026-11-02T08:30:00Z"}]},
        {"nbHits": 1, "hits": [{"title": "x", "points": 10, "num_comments": [], "created_at": "2026-11-02T08:30:00Z"}]},
        {"nbHits": 1, "hits": [{"title": "x", "points": 10, "num_comments": 1, "url": 123, "created_at": "2026-11-02T08:30:00Z"}]},
    ],
)
def test_malformed_payload_is_a_trends_error(bad):
    with patch("requests.get", return_value=_resp(bad)):
        with pytest.raises(TrendsError, match="Unexpected response from Hacker News"):
            _hub().hackernews.stories("claude code")


def test_embedded_quotes_are_stripped_before_phrase_quoting():
    hub = _hub()
    with patch("requests.get", return_value=_resp(PAYLOAD)) as get:
        hub.hackernews.stories('what is "mcp"')
    assert get.call_args.kwargs["params"]["query"] == '"what is  mcp"'


def test_source_is_listed_and_can_be_switched_off(monkeypatch):
    hub = _hub()
    assert "hacker_news" in [s["name"] for s in hub.statuses()]
    assert tools.trendzeist_status(hub)["settings"]["hacker_news"] is True
    assert tools.trendzeist_status(_hub(hn_enabled=False))["settings"]["hacker_news"] is False
    monkeypatch.setenv("TRENDZEIST_HN", "0")
    assert Settings.from_env().hn_enabled is False
    monkeypatch.delenv("TRENDZEIST_HN")
    assert Settings.from_env().hn_enabled is True


@pytest.mark.parametrize(
    "bad",
    [
        {"total": 1, "stories": []},  # no window_days
        {"total": 1, "window_days": "90", "stories": []},
        {"total": 1, "window_days": 90, "stories": [{"title": "t"}]},
        {"total": 1, "window_days": 90, "stories": [{"title": "t", "points": "9", "comments": 1, "url": None, "date": "2026-11-01"}]},
    ],
)
def test_corrupt_cached_entry_is_a_trends_error(bad):
    """A damaged disk-cache entry must surface as a tool error, not a KeyError in validate_topic."""
    hub = _hub()
    with patch.object(hub.cache, "get", return_value=bad):
        with pytest.raises(TrendsError, match="Unexpected response from Hacker News"):
            hub.hackernews.stories("claude code")
