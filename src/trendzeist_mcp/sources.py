"""Upstream sources composed behind one ``Hub``.

Google hosts (Trends, Autocomplete, News) share one :class:`Lane` because they
share the caller's IP budget with Google; Wikimedia and Hacker News each get their
own lane so a Google cool-down never blocks them and vice versa. Everything shares
the cache, the per-call counters and the settings.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import __version__
from .archive import ARCHIVE_FILENAME, Archive
from .formatters import normalise_query
from .client import (
    CallStats,
    Lane,
    Settings,
    Source,
    TrendsClient,
    _cache_key,
    _TTLCache,
    default_cache_dir,
    hl_for_geo,
)

_AUTOCOMPLETE_URL = "https://suggestqueries.google.com/complete/search"
_NEWS_URL = "https://news.google.com/rss/search"
_WIKI_API = "https://{lang}.wikipedia.org/w/api.php"
_PAGEVIEWS_URL = (
    "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
    "{lang}.wikipedia/all-access/user/{title}/daily/{start}/{end}"
)
_HN_API = "https://hn.algolia.com/api/v1/search"
HN_MIN_INTERVAL = 1.0  # Algolia allows 10,000 requests/hour per IP; one a second is polite
HN_MIN_POINTS = 5  # below this a story is mostly an unvoted submission, not a discussion
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
# Wikimedia's API policy asks for a descriptive UA with a contact URL; reused for Algolia HN.
APP_UA = (
    f"trendzeist-mcp/{__version__} (https://github.com/phalkmin/trendzeist-mcp) python-requests"
)
WIKIMEDIA_UA = APP_UA


class AutocompleteSource(Source):
    """Google Autocomplete suggestions (``suggestqueries.google.com``)."""

    name = "google_autocomplete"
    label = "Google Autocomplete"

    def suggest(self, query: str, geo: str = "") -> list[str]:
        """Suggestions for ``query`` in the market's language; stable for days -> 24 h tier."""
        hl = self.settings.hl_for(geo)
        gl = (geo or "").split("-")[0].lower()
        key = _cache_key("ac", q=query.lower(), hl=hl, gl=gl)
        return self._cached(key, self.settings.static_ttl, lambda: self._fetch(query, hl, gl))

    def _fetch(self, query: str, hl: str, gl: str) -> list[str]:
        response = self._get(
            _AUTOCOMPLETE_URL,
            params={"client": "firefox", "q": query, "hl": hl, "gl": gl or "us"},
            headers={"User-Agent": BROWSER_UA},
        )
        payload = response.json()
        # Firefox client format: ["query", ["suggestion", ...], ...]
        if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[1], list):
            raise ValueError("unexpected autocomplete payload shape")
        return [str(s) for s in payload[1] if isinstance(s, str)]


def parse_news_rss(xml_text: str) -> list[dict[str, Any]]:
    """Google News search RSS -> [{title, publisher, url, published}], newest first.

    Titles arrive as "Headline - Publisher"; the suffix is stripped when it
    matches the ``<source>`` element. ``published`` is ISO-8601 UTC or ``None``.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"news feed is not valid XML: {exc}") from exc
    out: list[dict[str, Any]] = []
    for item in root.iterfind("./channel/item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        source = item.find("source")
        publisher = (source.text or "").strip() if source is not None else ""
        if publisher and title.endswith(f" - {publisher}"):
            title = title[: -(len(publisher) + 3)].rstrip()
        published: str | None = None
        raw = item.findtext("pubDate")
        if raw:
            try:
                published = (
                    parsedate_to_datetime(raw).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                )
            except (TypeError, ValueError):
                published = None
        out.append(
            {
                "title": title,
                "publisher": publisher or None,
                "url": (item.findtext("link") or "").strip() or None,
                "published": published,
            }
        )
    out.sort(key=lambda a: a["published"] or "", reverse=True)
    return out


class GoogleNewsSource(Source):
    """Google News search RSS: who covers a topic and how recently (roadmap A5)."""

    name = "google_news"
    label = "Google News"

    def articles(self, query: str, geo: str) -> list[dict[str, Any]]:
        """Up to ~100 recent articles for ``query`` in the ``geo`` edition (15 min tier)."""
        gl = (geo or "US").split("-")[0].upper()
        # News ceid is an edition, not a UI preference. A pinned Trends language
        # must not produce incompatible pairs such as gl=BR, ceid=BR:en.
        hl = hl_for_geo(gl)
        ceid = f"{gl}:{hl.split('-')[0]}"
        key = _cache_key("news", q=query.lower(), hl=hl, gl=gl)
        return self._cached(key, self.settings.explore_ttl, lambda: self._fetch(query, hl, gl, ceid))

    def _fetch(self, query: str, hl: str, gl: str, ceid: str) -> list[dict[str, Any]]:
        response = self._get(
            _NEWS_URL,
            params={"q": query, "hl": hl, "gl": gl, "ceid": ceid},
            headers={"User-Agent": BROWSER_UA},
        )
        return parse_news_rss(response.text)


class WikipediaSource(Source):
    """Wikipedia search + Wikimedia pageviews (roadmap A6). Own lane, 24 h cache."""

    name = "wikipedia"
    label = "Wikipedia"

    _headers = {"User-Agent": WIKIMEDIA_UA, "Accept": "application/json"}

    def search(self, topic: str, lang: str) -> dict[str, Any]:
        """Prefer an exact title among the first five hits, otherwise the top hit."""
        # v2 avoids reusing first-hit-only results cached by earlier 0.4.0 builds.
        key = _cache_key("wiki_search_v2", q=topic.lower(), lang=lang)
        return self._cached(
            key,
            self.settings.static_ttl,
            lambda: self._fetch_search(topic, lang),
            validate=self._validate_search_result,
        )

    @staticmethod
    def _validate_search_result(result: Any) -> dict[str, Any]:
        if not isinstance(result, dict):
            raise TypeError("cached Wikipedia search result must be an object")
        found = result.get("found")
        if not isinstance(found, bool):
            raise TypeError("Wikipedia search found flag must be a boolean")
        if not found:
            suggestion = result.get("suggestion")
            if suggestion is not None and not isinstance(suggestion, str):
                raise TypeError("Wikipedia search suggestion must be a string")
            return result
        if not isinstance(result.get("title"), str):
            raise TypeError("Wikipedia search result title must be a string")
        for field in ("pageid", "wordcount"):
            value = result.get(field)
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(f"Wikipedia search {field} must be an integer")
        return result

    def pageviews(
        self, title: str, lang: str, days: int, *, end: date | None = None
    ) -> list[dict[str, Any]]:
        """Daily user pageviews for the ``days`` days ending ``end`` (default: yesterday,
        the latest day Wikimedia has published)."""
        last = end or (date.today() - timedelta(days=1))
        first = last - timedelta(days=days - 1)
        key = _cache_key(
            "wiki_views", title=title, lang=lang, start=first.isoformat(), end=last.isoformat()
        )
        return self._cached(
            key,
            self.settings.static_ttl,
            lambda: self._fetch_pageviews(title, lang, first, last),
            validate=self._validate_pageviews_result,
        )

    @staticmethod
    def _validate_pageviews_result(items: Any) -> list[dict[str, Any]]:
        if not isinstance(items, list):
            raise TypeError("cached Wikipedia pageviews result must be a list")
        for item in items:
            if not isinstance(item, dict):
                raise TypeError("Wikipedia pageviews item must be an object")
            day = item.get("date")
            if not isinstance(day, str):
                raise TypeError("Wikipedia pageviews date must be a string")
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError("Wikipedia pageviews date must be YYYY-MM-DD")
            views = item.get("views")
            if not isinstance(views, int) or isinstance(views, bool):
                raise TypeError("Wikipedia pageviews views must be an integer")
        return items

    def _fetch_search(self, topic: str, lang: str) -> dict[str, Any]:
        response = self._get(
            _WIKI_API.format(lang=lang),
            params={
                "action": "query",
                "list": "search",
                "srsearch": topic,
                "srlimit": 5,
                "format": "json",
            },
            headers=self._headers,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Wikipedia search response must be an object")
        query = payload.get("query")
        if query is None:
            query = {}
        if not isinstance(query, dict):
            raise TypeError("Wikipedia search query must be an object")
        hits = query.get("search")
        if hits is None:
            hits = []
        if not isinstance(hits, list):
            raise TypeError("Wikipedia search results must be a list")
        if not hits:
            info = query.get("searchinfo")
            if info is None:
                info = {}
            if not isinstance(info, dict):
                raise TypeError("Wikipedia search info must be an object")
            suggestion = info.get("suggestion")
            if suggestion is not None and not isinstance(suggestion, str):
                raise TypeError("Wikipedia search suggestion must be a string")
            return {"found": False, "suggestion": suggestion}
        shaped = []
        for hit in hits:
            if not isinstance(hit, dict):
                raise TypeError("Wikipedia search result must be an object")
            title = hit.get("title")
            if not isinstance(title, str):
                raise TypeError("Wikipedia search result title must be a string")
            shaped.append(
                {
                    "found": True,
                    "title": title,
                    "pageid": int(hit["pageid"]),
                    "wordcount": int(hit.get("wordcount") or 0),
                }
            )
        return next(
            (hit for hit in shaped if normalise_query(hit["title"]) == normalise_query(topic)),
            shaped[0],
        )

    def _fetch_pageviews(
        self, title: str, lang: str, first: date, last: date
    ) -> list[dict[str, Any]]:
        url = _PAGEVIEWS_URL.format(
            lang=lang,
            title=quote(title.replace(" ", "_"), safe=""),
            start=first.strftime("%Y%m%d"),
            end=last.strftime("%Y%m%d"),
        )
        response = self._get(url, headers=self._headers, allow=(404,))
        if response.status_code == 404:
            return []  # the article exists but Wikimedia has no view data for the range
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Wikipedia pageviews response must be an object")
        items = payload.get("items")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise TypeError("Wikipedia pageviews items must be a list")
        out = []
        for item in items:
            if not isinstance(item, dict):
                raise TypeError("Wikipedia pageviews item must be an object")
            timestamp = item.get("timestamp")
            if not isinstance(timestamp, str):
                raise TypeError("Wikipedia pageviews timestamp must be a string")
            if len(timestamp) != 10 or not timestamp.isdigit():
                raise ValueError("Wikipedia pageviews timestamp must be YYYYMMDDHH")
            try:
                date(int(timestamp[:4]), int(timestamp[4:6]), int(timestamp[6:8]))
                if int(timestamp[8:]) > 23:
                    raise ValueError("hour must be in 00..23")
            except ValueError as exc:
                raise ValueError(
                    "Wikipedia pageviews timestamp must be a real YYYYMMDDHH date/hour"
                ) from exc
            out.append(
                {
                    "date": f"{timestamp[:4]}-{timestamp[4:6]}-{timestamp[6:8]}",
                    "views": int(item["views"]),
                }
            )
        return out


class HackerNewsSource(Source):
    """Hacker News stories through the keyless Algolia search API (roadmap A11).

    A supporting signal only: discussion there backs a tech topic up, silence says
    nothing (most niches are never discussed on Hacker News). Own lane, 24 h cache.
    """

    name = "hacker_news"
    label = "Hacker News"

    _headers = {"User-Agent": APP_UA, "Accept": "application/json"}

    def stories(self, query: str, days: int = 90) -> dict[str, Any]:
        """Stories with >= HN_MIN_POINTS points that mention ``query`` as a phrase in the
        last ``days`` days: ``{total, window_days, stories: [{title, points, comments,
        url, date}]}`` (up to five stories, Algolia's relevance order)."""
        # Midnight UTC keeps the cutoff, and so the cache key, stable for the day.
        since = datetime.combine(
            datetime.now(timezone.utc).date() - timedelta(days=days), time.min, tzinfo=timezone.utc
        )
        key = _cache_key("hn_stories", q=query.lower(), days=days, since=since.date().isoformat())
        return self._cached(
            key,
            self.settings.static_ttl,
            lambda: self._fetch(query, days, int(since.timestamp())),
            validate=self._validate_result,
        )

    @staticmethod
    def _validate_result(result: Any) -> dict[str, Any]:
        if not isinstance(result, dict):
            raise TypeError("cached Hacker News result must be an object")
        total = result.get("total")
        if not isinstance(total, int) or isinstance(total, bool):
            raise TypeError("Hacker News total must be an integer")
        window = result.get("window_days")
        if not isinstance(window, int) or isinstance(window, bool):
            raise TypeError("Hacker News window_days must be an integer")
        stories = result.get("stories")
        if not isinstance(stories, list):
            raise TypeError("Hacker News stories must be a list")
        for story in stories:
            if not isinstance(story, dict):
                raise TypeError("Hacker News story must be an object")
            if not isinstance(story.get("title"), str) or not isinstance(story.get("date"), str):
                raise TypeError("Hacker News story title and date must be strings")
            for field in ("points", "comments"):
                value = story.get(field)
                if not isinstance(value, int) or isinstance(value, bool):
                    raise TypeError(f"Hacker News story {field} must be an integer")
            if story.get("url") is not None and not isinstance(story["url"], str):
                raise TypeError("Hacker News story url must be a string or null")
        return result

    def _fetch(self, query: str, days: int, cutoff: int) -> dict[str, Any]:
        # Strip embedded quotes before wrapping as a phrase so Algolia receives one
        # exact phrase instead of unbalanced/broken quote groups.
        phrase = query.replace('"', " ").strip()
        response = self._get(
            _HN_API,
            params={
                # Quoted: the words must appear together and exactly. Unquoted, Algolia
                # matches prefixes and scattered words (checked 2026-11-23: "n8n" in 90
                # days = 212 loose hits vs 5 exact), which would fake a discussion.
                "query": f'"{phrase}"',
                "tags": "story",
                "numericFilters": f"created_at_i>{cutoff},points>={HN_MIN_POINTS}",
                "hitsPerPage": 5,
            },
            headers=self._headers,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Hacker News response must be an object")
        total = payload.get("nbHits")
        if not isinstance(total, int) or isinstance(total, bool):
            raise TypeError("Hacker News nbHits must be an integer")
        hits = payload.get("hits")
        if not isinstance(hits, list):
            raise TypeError("Hacker News hits must be a list")
        stories: list[dict[str, Any]] = []
        for hit in hits:
            if not isinstance(hit, dict):
                raise TypeError("Hacker News hit must be an object")
            title, created = hit.get("title"), hit.get("created_at")
            if not isinstance(title, str):
                raise TypeError("Hacker News story title must be a string")
            if not isinstance(created, str) or len(created) < 10:
                raise TypeError("Hacker News story created_at must be an ISO timestamp")
            points = hit.get("points")
            if points is not None and (not isinstance(points, int) or isinstance(points, bool)):
                raise TypeError("Hacker News story points must be an integer or null")
            comments = hit.get("num_comments")
            if comments is not None and (not isinstance(comments, int) or isinstance(comments, bool)):
                raise TypeError("Hacker News story num_comments must be an integer or null")
            url = hit.get("url")
            if url is not None and not isinstance(url, str):
                raise TypeError("Hacker News story url must be a string or null")
            stories.append(
                {
                    "title": title,
                    "points": points or 0,
                    "comments": comments or 0,
                    "url": url,
                    "date": created[:10],
                }
            )
        return {"total": total, "window_days": days, "stories": stories}


class Hub:
    """Every upstream source behind one object; what tools receive."""

    def __init__(
        self, settings: Settings | None = None, cache_dir: Path | None | str = "auto"
    ) -> None:
        self.settings = settings or Settings.from_env()
        resolved = default_cache_dir() if cache_dir == "auto" else cache_dir
        self.cache = _TTLCache(
            Path(resolved) if resolved else None, max_entries=self.settings.max_memory_entries
        )
        self.stats = CallStats()
        self._google = Lane(self.settings.min_interval, self.settings.jitter)
        self._wikimedia = Lane(self.settings.wiki_min_interval, self.settings.jitter)
        self.trends = TrendsClient(self.settings, self.cache, self._google, self.stats)
        self.autocomplete = AutocompleteSource(self.settings, self.cache, self._google, self.stats)
        self.news = GoogleNewsSource(self.settings, self.cache, self._google, self.stats)
        self.wikipedia = WikipediaSource(self.settings, self.cache, self._wikimedia, self.stats)
        self._hackernews = Lane(HN_MIN_INTERVAL, self.settings.jitter)
        self.hackernews = HackerNewsSource(self.settings, self.cache, self._hackernews, self.stats)
        # Observation archive lives next to the disk cache; no cache dir = no archive.
        self.archive = Archive(
            Path(resolved) / ARCHIVE_FILENAME if resolved else None,
            enabled=self.settings.archive_enabled,
            retention_days=self.settings.archive_days,
        )

    @property
    def sources(self) -> tuple[Source, ...]:
        return (self.trends, self.autocomplete, self.news, self.wikipedia, self.hackernews)

    def begin_call(self) -> None:
        """Reset request/cache counters for the tool call starting on this thread."""
        self.stats.begin()
        self.archive.begin_call()

    def call_meta(self) -> dict[str, Any]:
        meta = self.stats.meta()
        err = self.archive.call_error()
        if err:
            meta["archive_error"] = err
        # Which sources are refusing uncached work right now, and for how long (0.6.1):
        # lets an agent decide between waiting and falling back without another call.
        cooling = [
            {"source": s.name, "retry_after_s": math.ceil(left)}
            for s in self.sources
            if (left := s.retry_after()) is not None
        ]
        if cooling:
            meta["rate_limited"] = cooling
        return meta

    def statuses(self) -> list[dict[str, Any]]:
        return [s.status() for s in self.sources]
