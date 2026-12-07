"""Shared upstream plumbing plus the Google Trends source.

:class:`Source` owns everything every upstream needs: a per-host :class:`Lane`
(lock + minimum interval between HTTP requests), the shared TTL cache (JSON on
disk, bounded in memory), proxy handling, error mapping to :class:`TrendsError`
with model-friendly messages, and health tracking. :class:`TrendsClient` is the
Google Trends implementation built on pytrends-modern; the other sources live
in :mod:`trendzeist_mcp.sources`.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import random
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

import pandas as pd
import platformdirs
import requests
from pytrends_modern import TrendReq, TrendsRSS
from pytrends_modern.exceptions import (
    DownloadError,
    InvalidParameterError,
    ResponseError,
    TooManyRequestsError,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

EXPLORE_TTL = 15 * 60
RSS_TTL = 5 * 60
STATIC_TTL = 24 * 60 * 60

MAX_MEMORY_ENTRIES = 256
MAX_SERIES_POINTS = 60
DISK_SWEEP_INTERVAL = 5 * 60
HTTP_TIMEOUT = 10  # seconds, for plain ``requests`` calls made by sources
# After a 429 a source refuses uncached work for ``Settings.cooldown`` (or ``Retry-After``,
# capped); expired cache entries stay readable for STALE_GRACE as a flagged fallback.
COOLDOWN_MAX = 10 * 60.0
STALE_GRACE = 7 * 24 * 60 * 60
_DF_TAG = "__dataframe__"
_COOKIE_URL = "https://trends.google.com/?geo={geo}"

# geo -> hl when TRENDZEIST_HL is unset (roadmap N9): related queries and
# autocomplete come back in the market's language. Unlisted geos keep en-US.
GEO_TO_HL: dict[str, str] = {
    "AR": "es-AR", "AT": "de-AT", "AU": "en-AU", "BE": "nl-BE", "BR": "pt-BR",
    "CA": "en-CA", "CH": "de-CH", "CL": "es-CL", "CN": "zh-CN", "CO": "es-CO",
    "CZ": "cs-CZ", "DE": "de-DE", "DK": "da-DK", "EG": "ar-EG", "ES": "es-ES",
    "FI": "fi-FI", "FR": "fr-FR", "GB": "en-GB", "GR": "el-GR", "HK": "zh-HK",
    "HU": "hu-HU", "ID": "id-ID", "IE": "en-IE", "IL": "he-IL", "IN": "en-IN",
    "IT": "it-IT", "JP": "ja-JP", "KR": "ko-KR", "MX": "es-MX", "MY": "ms-MY",
    "NG": "en-NG", "NL": "nl-NL", "NO": "no-NO", "NZ": "en-NZ", "PE": "es-PE",
    "PH": "en-PH", "PL": "pl-PL", "PT": "pt-PT", "RO": "ro-RO", "RU": "ru-RU",
    "SA": "ar-SA", "SE": "sv-SE", "SG": "en-SG", "TH": "th-TH", "TR": "tr-TR",
    "TW": "zh-TW", "UA": "uk-UA", "US": "en-US", "VN": "vi-VN", "ZA": "en-ZA",
}


def hl_for_geo(geo: str, default: str = "en-US") -> str:
    """Language for a geo ('BR' or 'BR-SP' -> 'pt-BR'); ``default`` when unknown."""
    country = (geo or "").split("-")[0].upper()
    return GEO_TO_HL.get(country, default)


class TrendsError(RuntimeError):
    """Raised for any upstream failure; message is safe to show the model."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        rate_limited: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        # True for an HTTP 429 (or a refusal during the cooldown it started).
        self.rate_limited = rate_limited
        # Seconds until the source accepts uncached requests again; None when no
        # cooldown is in force (cooldown disabled, or not a rate limit).
        self.retry_after = retry_after


ERROR_TEXT_LIMIT = 200
_QUERY_STRING_RE = re.compile(r"\?[^\s'\")\]>]*")
_STATUS_RE = re.compile(r"\b(?:status(?: code)?|HTTP|too many)\s*:?\s*(\d{3})\b", re.I)
_HOST_RE = re.compile(r"https?://([^/\s'\"]+)")


def describe_exception(exc: BaseException) -> str:
    """Short, token-free summary of an upstream exception for the model.

    requests/urllib3 messages embed the full URL (with Google's ``token=`` and the
    whole ``req=`` payload) and run to 1,500+ characters. Keep the status code and
    host when present, strip every query string, collapse whitespace and truncate.
    The raw exception stays available at debug level (see ``_guarded``).
    """
    raw = str(exc) or exc.__class__.__name__
    status = _STATUS_RE.search(raw)
    host = _HOST_RE.search(raw)
    retries = re.search(r"Max retries exceeded", raw, re.I)
    if status and host:
        text = f"HTTP {status.group(1)} from {host.group(1)}"
        if retries:
            text += " after retries"
        return text
    text = _QUERY_STRING_RE.sub("?…", raw)
    text = " ".join(text.split())
    if len(text) > ERROR_TEXT_LIMIT:
        text = text[: ERROR_TEXT_LIMIT - 1].rstrip() + "…"
    return text


def _retry_after_header(response: Any) -> float | None:
    """Seconds from a ``Retry-After`` header (delay form only); ``None`` when absent."""
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        raw = headers.get("Retry-After")
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None  # HTTP-date form: rare from Google; fall back to the configured cooldown


@dataclass
class Settings:
    """Runtime settings, sourced from environment variables."""

    hl: str = "en-US"
    tz: int = 360
    min_interval: float = 2.0
    retries: int = 3
    backoff_factor: float = 1.5
    proxies: list[str] = field(default_factory=list)
    # When True (TRENDZEIST_HL unset) the language follows the request's geo.
    auto_hl: bool = True
    # Wikimedia has its own request lane (and a far gentler rate policy than Google).
    wiki_min_interval: float = 0.5
    explore_ttl: int = EXPLORE_TTL
    rss_ttl: int = RSS_TTL
    static_ttl: int = STATIC_TTL
    max_memory_entries: int = MAX_MEMORY_ENTRIES
    max_series_points: int = MAX_SERIES_POINTS
    # Observation archive (0.5.0): TRENDZEIST_ARCHIVE=0 disables recording.
    archive_enabled: bool = True
    archive_days: int = 365
    # Rate limiting: cooldown after a 429 (Retry-After wins), jitter on the lane interval,
    # and whether a refused call may serve an expired cache entry as ``stale``.
    cooldown: float = 60.0
    jitter: float = 0.5
    stale_fallback: bool = True
    # Hacker News discussion as a supporting signal in validate_topic (0.7.0);
    # TRENDZEIST_HN=0 stops the topic being sent to hn.algolia.com.
    hn_enabled: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        proxies_raw = os.environ.get("TRENDZEIST_PROXIES", "").strip()
        proxies = [p.strip() for p in proxies_raw.split(",") if p.strip()]
        hl_env = os.environ.get("TRENDZEIST_HL", "").strip()
        env = os.environ.get

        def positive_int(name: str, default: int) -> int:
            raw = env(name, str(default))
            try:
                value = int(raw)
            except ValueError as exc:
                raise TrendsError(f"{name} must be a positive integer (got {raw!r}).") from exc
            if value < 1:
                raise TrendsError(f"{name} must be a positive integer (got {raw!r}).")
            return value

        def integer(name: str, default: int, *, minimum: int | None = None) -> int:
            raw = env(name, str(default))
            try:
                value = int(raw)
            except ValueError as exc:
                raise TrendsError(f"{name} must be an integer (got {raw!r}).") from exc
            if minimum is not None and value < minimum:
                raise TrendsError(f"{name} must be an integer >= {minimum} (got {raw!r}).")
            return value

        def number(name: str, default: float) -> float:
            raw = env(name, str(default))
            try:
                value = float(raw)
            except ValueError as exc:
                raise TrendsError(f"{name} must be a number >= 0 (got {raw!r}).") from exc
            if not math.isfinite(value) or value < 0:
                raise TrendsError(f"{name} must be a number >= 0 (got {raw!r}).")
            return value

        return cls(
            hl=hl_env or "en-US",
            tz=integer("TRENDZEIST_TZ", 360),
            min_interval=number("TRENDZEIST_MIN_INTERVAL", 2.0),
            retries=integer("TRENDZEIST_RETRIES", 3, minimum=0),
            backoff_factor=number("TRENDZEIST_BACKOFF", 1.5),
            proxies=proxies,
            auto_hl=not hl_env,
            wiki_min_interval=number("TRENDZEIST_WIKI_MIN_INTERVAL", 0.5),
            explore_ttl=positive_int("TRENDZEIST_EXPLORE_TTL", EXPLORE_TTL),
            rss_ttl=positive_int("TRENDZEIST_RSS_TTL", RSS_TTL),
            static_ttl=positive_int("TRENDZEIST_STATIC_TTL", STATIC_TTL),
            max_memory_entries=positive_int("TRENDZEIST_MAX_MEMORY_ENTRIES", MAX_MEMORY_ENTRIES),
            max_series_points=positive_int("TRENDZEIST_MAX_SERIES_POINTS", MAX_SERIES_POINTS),
            archive_enabled=env("TRENDZEIST_ARCHIVE", "1").strip().lower()
            not in {"0", "false", "no", "off"},
            archive_days=positive_int("TRENDZEIST_ARCHIVE_DAYS", 365),
            cooldown=number("TRENDZEIST_COOLDOWN", 60),
            jitter=number("TRENDZEIST_JITTER", 0.5),
            stale_fallback=env("TRENDZEIST_STALE_FALLBACK", "1").strip().lower()
            not in {"0", "false", "no", "off"},
            hn_enabled=env("TRENDZEIST_HN", "1").strip().lower() not in {"0", "false", "no", "off"},
        )

    def hl_for(self, geo: str) -> str:
        """Effective UI language for a request targeting ``geo``."""
        return hl_for_geo(geo, self.hl) if self.auto_hl else self.hl


def _encode(value: Any) -> Any:
    """Recursively convert cached values (incl. DataFrames) to JSON-safe data."""
    if isinstance(value, pd.DataFrame):
        return {_DF_TAG: json.loads(value.to_json(orient="table", date_format="iso"))}
    if isinstance(value, dict):
        return {str(k): _encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {_DF_TAG}:
            return pd.read_json(io.StringIO(json.dumps(value[_DF_TAG])), orient="table")
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


class _TTLCache:
    """Thread-safe TTL cache with an optional on-disk layer.

    MCP clients (e.g. Claude Desktop) restart the server process frequently, so
    an in-memory cache alone would rarely hit. Entries are stored as JSON in
    ``cache_dir`` (disabled when ``cache_dir`` is ``None``) so a tampered cache
    file can never execute code. Memory is bounded to ``max_entries``
    (oldest-inserted evicted first) and expired disk files are swept
    periodically. Disk errors never propagate: the cache degrades to memory-only.
    """

    def __init__(self, cache_dir: Path | None = None, max_entries: int | None = None) -> None:
        # key -> (expires, stored, value). Expired entries linger for STALE_GRACE so a
        # rate-limited call can serve them (``get_stale``); ``get`` never returns them.
        self._data: dict[str, tuple[float, float, Any]] = {}
        self._lock = threading.Lock()
        self._dir = cache_dir
        self._max_entries = max_entries if max_entries is not None else MAX_MEMORY_ENTRIES
        self._last_sweep = 0.0
        if self._dir is not None:
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
                os.chmod(self._dir, 0o700)
            except OSError as exc:
                logger.warning("cache dir %s unavailable (%s); memory-only", self._dir, exc)
                self._dir = None

    def _path(self, key: str) -> Path | None:
        if self._dir is None:
            return None
        return self._dir / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def _evict_locked(self, now: float) -> None:
        dead = [k for k, (exp, _, _) in self._data.items() if exp + STALE_GRACE < now]
        for k in dead:
            del self._data[k]
        while len(self._data) > self._max_entries:
            del self._data[next(iter(self._data))]

    def stats(self) -> dict[str, Any]:
        """Cache health for ``trendzeist_status``; never raises."""
        with self._lock:
            entries = len(self._data)
        disk_files: int | None = None
        if self._dir is not None:
            try:
                disk_files = sum(1 for _ in self._dir.glob("*.json"))
            except OSError:
                disk_files = None
        return {
            "dir": str(self._dir) if self._dir is not None else None,
            "disk_enabled": self._dir is not None,
            "memory_entries": entries,
            "max_memory_entries": self._max_entries,
            "disk_files": disk_files,
        }

    def _sweep_disk(self, now: float) -> None:
        if self._dir is None or now - self._last_sweep < DISK_SWEEP_INTERVAL:
            return
        self._last_sweep = now
        try:
            for p in self._dir.glob("*.json"):
                try:
                    with p.open("r", encoding="utf-8") as fh:
                        if float(json.load(fh)["expires"]) + STALE_GRACE < now:
                            p.unlink(missing_ok=True)
                except (OSError, ValueError, KeyError, TypeError):
                    p.unlink(missing_ok=True)
            # Pre-0.2 releases cached with pickle; those files are never read
            # again, so remove the litter (one-time migration).
            for p in self._dir.glob("*.pkl"):
                p.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("disk cache sweep failed: %s", exc)

    def _lookup(self, key: str, now: float) -> tuple[float, float, Any] | None:
        """Memory, then disk: ``(expires, stored, value)`` for any entry still kept
        (fresh or within STALE_GRACE of expiry); ``None`` when absent or too old."""
        with self._lock:
            hit = self._data.get(key)
            if hit is not None and hit[0] + STALE_GRACE < now:
                del self._data[key]  # past the stale grace: gone, whoever asks
                hit = None
        if hit is not None and hit[0] >= now:
            return hit
        # Another process may have written a fresher disk copy: check before settling for stale.
        path = self._path(key)
        if path is None or not path.exists():
            return hit
        try:
            with path.open("r", encoding="utf-8") as fh:
                envelope = json.load(fh)
            expires = float(envelope["expires"])
            if expires + STALE_GRACE < now:
                path.unlink(missing_ok=True)
                return hit
            if hit is not None and hit[0] >= expires:
                return hit  # the disk copy is no newer than what memory already holds
            # Pre-0.6.1 files carry no ``stored``; expiry is the closest known moment.
            stored = float(envelope.get("stored", expires))
            value = _decode(envelope["value"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("disk cache read failed for %s: %s", path, exc)
            return hit
        with self._lock:
            self._data[key] = (expires, stored, value)
            self._evict_locked(now)
        return expires, stored, value

    def get(self, key: str) -> Any | None:
        now = time.time()
        hit = self._lookup(key, now)
        if hit is None or hit[0] < now:
            return None
        return hit[2]

    def get_stale(self, key: str) -> tuple[Any, float] | None:
        """``(value, age_seconds)`` for an entry whether or not it has expired.

        For the rate-limit fallback: the last good answer beats no answer, as long as
        the caller says how old it is. ``None`` when nothing is stored (or it is older
        than STALE_GRACE).
        """
        now = time.time()
        hit = self._lookup(key, now)
        if hit is None:
            return None
        return hit[2], max(0.0, now - hit[1])

    def set(self, key: str, value: Any, ttl: float) -> None:
        now = time.time()
        expires = now + ttl
        with self._lock:
            self._data[key] = (expires, now, value)
            self._evict_locked(now)
        path = self._path(key)
        if path is None:
            return
        # Unique temp file per write: with a shared ``.tmp`` name two processes hold the
        # same inode and corrupt the published file after the first ``os.replace``.
        tmp_name: str | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=path.stem + ".", suffix=".tmp", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"expires": expires, "stored": now, "value": _encode(value)}, fh)
            os.replace(tmp_name, path)
            tmp_name = None
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("disk cache write failed for %s: %s", path, exc)
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        self._sweep_disk(now)


def default_cache_dir() -> Path | None:
    """Resolve the cache directory from env; ``TRENDZEIST_CACHE_DIR=off`` disables it."""
    raw = os.environ.get("TRENDZEIST_CACHE_DIR", "").strip()
    if raw.lower() in {"off", "none", "0", "false"}:
        return None
    if raw:
        return Path(raw).expanduser()
    return Path(platformdirs.user_cache_dir("trendzeist-mcp"))


def _cache_key(name: str, **params: Any) -> str:
    return name + ":" + json.dumps(params, sort_keys=True, default=str)


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Lane:
    """One upstream host family (Google, Wikimedia): a lock that serialises its
    network requests plus the minimum spacing between them."""

    def __init__(self, min_interval: float, jitter: float = 0.0) -> None:
        self.min_interval = min_interval
        # Random extra spacing as a fraction of ``min_interval``; never shortens the gap.
        self.jitter = max(0.0, jitter)
        self.lock = threading.Lock()
        self._last_request = float("-inf")

    def _spacing(self) -> float:
        if not self.jitter:
            return self.min_interval
        return self.min_interval * (1.0 + random.random() * self.jitter)

    def wait(self) -> None:
        """Sleep until the (jittered) ``min_interval`` has passed since the previous request.

        ``perf_counter``, not ``monotonic``: on Windows before Python 3.13 the
        latter ticks every ~15.6 ms, which lets the spacing fall short."""
        wait = self._spacing() - (time.perf_counter() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.perf_counter()


class CallStats:
    """Per-thread request / cache counters for the tool call in flight (roadmap N15).

    MCP runs each sync tool on its own worker thread, so thread-local storage
    scopes the counters to one call even though sources are shared.
    """

    def __init__(self) -> None:
        self._local = threading.local()

    def begin(self) -> None:
        self._local.requests = 0
        self._local.cache_hits = 0
        self._local.cache_misses = 0
        self._local.stale_hits = 0
        self._local.stale_age_s = 0.0
        self._local.fresh = 0

    def count(self, attr: str) -> None:
        setattr(self._local, attr, getattr(self._local, attr, 0) + 1)

    def fresh(self) -> int:
        """Successful network fetches so far in this call: what the archive may record."""
        return getattr(self._local, "fresh", 0)

    def stale(self, age_s: float) -> None:
        """Record an expired cache entry served because the upstream refused (0.6.1)."""
        self.count("stale_hits")
        self._local.stale_age_s = max(getattr(self._local, "stale_age_s", 0.0), age_s)

    def misses(self) -> int:
        """Cache misses so far in this call; lets tools record only fresh data."""
        return getattr(self._local, "cache_misses", 0)

    def meta(self) -> dict[str, Any]:
        hits = getattr(self._local, "cache_hits", 0)
        misses = getattr(self._local, "cache_misses", 0)
        meta: dict[str, Any] = {
            "requests_made": getattr(self._local, "requests", 0),
            "cache_hit": hits > 0 and misses == 0,
            "cache_hits": hits,
            "cache_misses": misses,
        }
        stale = getattr(self._local, "stale_hits", 0)
        if stale:
            meta["stale_hits"] = stale
            meta["stale_age_s"] = round(getattr(self._local, "stale_age_s", 0.0), 3)
        return meta


class Source:
    """Base for every upstream: throttling, caching, error mapping and health.

    Subclasses implement fetchers that call :meth:`_get` (or :meth:`_throttle`
    before any other HTTP call) and wrap public operations in :meth:`_cached`.
    ``name`` is the id reported by ``trendzeist_status``; ``label`` is used in
    error text shown to the model.
    """

    name = "source"
    label = "Source"

    def __init__(self, settings: Settings, cache: _TTLCache, lane: Lane, stats: CallStats) -> None:
        self.settings = settings
        self._cache = cache
        self._lane = lane
        self._stats = stats
        self._health_lock = threading.Lock()
        self._last_success: float | None = None
        self._last_error: str | None = None
        self._last_error_at: float | None = None
        self._last_ok: bool | None = None  # outcome order, not wall-clock order
        # Wall-clock moment until which uncached requests are refused (after a 429).
        self._cooldown_until: float = 0.0

    # ------------------------------------------------------------------ transport
    def _proxies(self) -> dict[str, str] | None:
        """Proxy mapping for plain ``requests`` calls (always the first proxy)."""
        if not self.settings.proxies:
            return None
        return {"https": self.settings.proxies[0], "http": self.settings.proxies[0]}

    def _throttle(self) -> None:
        """Count the request and enforce the lane's minimum interval."""
        self._stats.count("requests")
        self._lane.wait()

    def _reset(self) -> None:
        """Hook: drop upstream session state after a transport failure."""

    def _get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        allow: tuple[int, ...] = (),
    ) -> requests.Response:
        """Throttled, proxied GET. 429 -> rate-limit error; other 4xx/5xx raise
        unless the status is listed in ``allow`` (e.g. a meaningful 404)."""
        self._throttle()
        response = requests.get(
            url, params=params, headers=headers, timeout=HTTP_TIMEOUT, proxies=self._proxies()
        )
        if response.status_code == 429:
            raise TooManyRequestsError.from_response(response)
        if response.status_code not in allow:
            response.raise_for_status()
        return response

    # ------------------------------------------------------------------ health
    def _record(self, error: str | None) -> None:
        with self._health_lock:
            self._last_ok = error is None
            if error is None:
                self._last_success = time.time()
            else:
                self._last_error, self._last_error_at = error, time.time()

    def retry_after(self) -> float | None:
        """Seconds left in the post-429 cooldown, or ``None`` when not cooling down."""
        with self._health_lock:
            left = self._cooldown_until - time.time()
        return left if left > 0 else None

    def status(self) -> dict[str, Any]:
        """live = last network call succeeded; error = it failed; idle = none yet."""
        with self._health_lock:
            ok_at, err, err_at = self._last_success, self._last_error, self._last_error_at
            last_ok = self._last_ok
            until = self._cooldown_until
        # Timestamps can tie (coarse Windows clocks), so the state comes from
        # the last recorded outcome rather than comparing them.
        state = "idle" if last_ok is None else "live" if last_ok else "error"
        left = self.retry_after()
        return {
            "name": self.name,
            "label": self.label,
            "state": state,
            "last_success": _iso(ok_at),
            "last_error": err,
            "last_error_at": _iso(err_at),
            "cooling_down": left is not None,
            "retry_after_s": math.ceil(left) if left is not None else None,
            "cooldown_until": _iso(until) if left is not None else None,
        }

    # ------------------------------------------------------------------ guard + cache
    def _enter_cooldown(self, retry_after: float | None) -> tuple[float, str | None]:
        """Start (or extend) the cooldown; returns ``(seconds, until_iso)``.

        ``TRENDZEIST_COOLDOWN=0`` disables it (``(0, None)``) unless Google itself sent
        a ``Retry-After``; a positive value is clamped to ``[1, COOLDOWN_MAX]``.
        """
        seconds = float(self.settings.cooldown) if retry_after is None else float(retry_after)
        seconds = min(max(seconds, 1.0), COOLDOWN_MAX) if seconds > 0 else 0.0
        now = time.time()
        requested_until = now + seconds if seconds > 0 else None
        with self._health_lock:
            if requested_until is None and self._cooldown_until <= now:
                return 0.0, None
            if requested_until is not None:
                self._cooldown_until = max(self._cooldown_until, requested_until)
            until = self._cooldown_until
        effective = seconds if until == requested_until else until - now
        return max(0.0, effective), _iso(until)

    def _rate_limited(self, exc: BaseException, retry_after: float | None, detail: str = "") -> TrendsError:
        seconds, until = self._enter_cooldown(retry_after)
        what = detail or "HTTP 429"
        if until is None:
            advice = "Wait a minute before retrying; cached results remain available."
        else:
            advice = (
                f"Cooling down for {math.ceil(seconds)} s (until {until}); uncached "
                f"{self.label} requests fail fast until then, cached results remain available."
            )
        return TrendsError(
            f"{self.label} rate limit reached ({what}). {advice}",
            retryable=True,
            rate_limited=True,
            retry_after=seconds if until is not None else None,
        )

    def _map_error(self, exc: BaseException) -> TrendsError | None:
        """Translate an upstream exception; ``None`` means re-raise unchanged."""
        if isinstance(exc, TooManyRequestsError):
            self._reset()
            return self._rate_limited(exc, _retry_after_header(getattr(exc, "response", None)))
        if isinstance(exc, InvalidParameterError):
            return TrendsError(
                f"{self.label} rejected the request parameters: {describe_exception(exc)}"
            )
        if isinstance(exc, (ResponseError, DownloadError, requests.RequestException)):
            self._reset()
            detail = describe_exception(exc)
            # urllib3 retried a 429 for us and gave up ("Max retries exceeded ... too many
            # 429 error responses"): the quota is just as exhausted as on a direct 429.
            if (status := _STATUS_RE.search(detail)) and status.group(1) == "429":
                return self._rate_limited(exc, None, detail)
            return TrendsError(f"{self.label} request failed: {detail}", retryable=True)
        if isinstance(exc, (ValueError, KeyError, IndexError, TypeError)):
            return TrendsError(f"Unexpected response from {self.label}: {describe_exception(exc)}")
        return None

    def _guarded(self, fn: Callable[[], T]) -> T:
        """Run ``fn`` under the lane lock with error mapping and health tracking.

        Throttling happens per HTTP request inside the fetchers, not per operation.
        While the source is cooling down after a 429, ``fn`` is not called at all:
        the caller gets a retryable error carrying ``retry_after`` instead.
        """
        with self._lane.lock:
            left = self.retry_after()
            if left is not None:
                with self._health_lock:
                    until = _iso(self._cooldown_until)
                raise TrendsError(
                    f"{self.label} is cooling down after an HTTP 429 (retry in "
                    f"{math.ceil(left)} s, at {until}); cached results remain available.",
                    retryable=True,
                    rate_limited=True,
                    retry_after=left,
                )
            try:
                result = fn()
            except Exception as exc:  # noqa: BLE001 - mapped or re-raised below
                mapped = self._map_error(exc)
                if mapped is None:
                    raise
                logger.debug("%s upstream failure: %r", self.label, exc)
                self._record(str(mapped))
                raise mapped from exc
            self._record(None)
            return result

    def _validate_cached(self, value: T, validate: Callable[[T], T]) -> T:
        try:
            return validate(value)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            mapped = self._map_error(exc)
            if mapped is None:
                raise
            logger.debug("%s cached payload failure: %r", self.label, exc)
            self._record(str(mapped))
            raise mapped from exc

    def _cached(
        self,
        key: str,
        ttl: float,
        fn: Callable[[], T],
        validate: Callable[[T], T] | None = None,
    ) -> T:
        hit = self._cache.get(key)
        if hit is not None:
            logger.debug("cache hit %s", key)
            self._stats.count("cache_hits")
            return self._validate_cached(hit, validate) if validate else hit

        def fetch_and_store() -> T:
            # Re-check under the lane lock: a concurrent caller with the same
            # key may have fetched and stored while we were waiting for it.
            again = self._cache.get(key)
            if again is not None:
                logger.debug("cache hit after wait %s", key)
                self._stats.count("cache_hits")
                return validate(again) if validate else again
            self._stats.count("cache_misses")
            value = fn()
            if validate:
                value = validate(value)
            # Only a fetch that *succeeded* is a fresh observation (tools archive on
            # ``fresh``, not on misses: a miss answered stale must not be archived).
            self._stats.count("fresh")
            self._cache.set(key, value, ttl)
            return value

        try:
            return self._guarded(fetch_and_store)
        except TrendsError as exc:
            if not (exc.rate_limited and self.settings.stale_fallback):
                raise
            stale = self._cache.get_stale(key)
            if stale is None:
                raise
            value, age = stale
            logger.debug("serving stale cache entry %s (%.0f s old): %s", key, age, exc)
            self._stats.stale(age)
            return self._validate_cached(value, validate) if validate else value


class _QuietTrendReq(TrendReq):
    """TrendReq that never writes to stdout and throttles every HTTP request.

    pytrends-modern ``print()``s cookie warnings, which would corrupt the MCP
    stdio channel, and issues several HTTP calls per operation (cookie, token,
    data). ``before_request`` is invoked before each of them.
    """

    def __init__(self, before_request: Callable[[], None], **kwargs: Any) -> None:
        self._before_request = before_request
        super().__init__(**kwargs)

    def _get_google_cookie(self) -> dict[str, str]:
        self._before_request()
        kwargs: dict[str, Any] = dict(self.requests_args)
        kwargs.setdefault("timeout", self.timeout)
        headers = {"User-Agent": self._get_user_agent()}
        headers.update(kwargs.pop("headers", None) or {})
        if self.proxies:
            kwargs["proxies"] = {"https": self.proxies[self.proxy_index]}
        # Fail fast: continuing without a cookie yields confusing downstream
        # errors (empty widgets, 4xx on the data call). ``_guarded`` maps these
        # to a retryable TrendsError with an actionable message.
        try:
            response = requests.get(_COOKIE_URL.format(geo=self.hl[-2:]), headers=headers, **kwargs)
        except requests.RequestException as exc:
            raise DownloadError(f"could not reach Google Trends to fetch a session cookie: {exc}") from exc
        if response.status_code == 429:
            raise TooManyRequestsError.from_response(response)
        if response.status_code >= 400:
            raise ResponseError.from_response(response)
        return {k: v for k, v in response.cookies.items() if k == "NID"}

    def _get_data(self, url: str, method: str = TrendReq.GET_METHOD, **kwargs: Any) -> dict:
        # With proxies, upstream refreshes the cookie inside ``_get_data`` right before the
        # data request, unspaced. Fetch the cookie ourselves (throttled), throttle again,
        # run the parent with the proxy list hidden, then rotate the proxy as upstream would.
        if self.proxies:
            self.cookies = self._get_google_cookie()
            proxy = {"https": self.proxies[self.proxy_index]}
            self._before_request()
            proxies_backup, self.proxies = self.proxies, []
            try:
                return super()._get_data(url, method, proxies=proxy, **kwargs)
            finally:
                self.proxies = proxies_backup
                self._get_new_proxy()
        self._before_request()
        return super()._get_data(url, method, **kwargs)

    def build_payload(self, *args: Any, **kwargs: Any) -> None:
        # Upstream only overwrites these widgets when Google returns them; a response
        # without TIMESERIES / GEO_MAP would relabel the previous query's data.
        self.interest_over_time_widget = {}
        self.interest_by_region_widget = {}
        self.related_topics_widget_list = []
        self.related_queries_widget_list = []
        super().build_payload(*args, **kwargs)


class TrendsClient(Source):
    """Google Trends: explore (interest, related), suggestions, categories, trending RSS."""

    name = "google_trends"
    label = "Google Trends"

    def __init__(self, settings: Settings, cache: _TTLCache, lane: Lane, stats: CallStats) -> None:
        super().__init__(settings, cache, lane, stats)
        self._trend_req: TrendReq | None = None
        self._rss = TrendsRSS()

    # ------------------------------------------------------------------ internals
    def _req(self) -> TrendReq:
        if self._trend_req is None:
            self._trend_req = _QuietTrendReq(
                self._throttle,
                hl=self.settings.hl,
                tz=self.settings.tz,
                retries=self.settings.retries,
                backoff_factor=self.settings.backoff_factor,
                proxies=list(self.settings.proxies) or None,
            )
        self._trend_req.hl = self.settings.hl
        self._trend_req.headers["accept-language"] = self.settings.hl
        return self._trend_req

    def _reset(self) -> None:
        """Drop the session so fresh cookies are fetched on the next call."""
        self._trend_req = None

    def _explore_key(self, name: str, geo: str = "", **params: Any) -> str:
        # hl/tz change what Google returns (language of related queries,
        # bucket boundaries); two processes with different env sharing the disk
        # cache must not see each other's results.
        return _cache_key(
            name, hl=self.settings.hl_for(geo), tz=self.settings.tz, geo=geo, **params
        )

    def _explore(
        self, keywords: list[str], timeframe: str, geo: str, category: int, gprop: str
    ) -> TrendReq:
        req = self._req()
        # build_payload does ``self.geo = geo or self.geo``, so a worldwide ('')
        # request would silently inherit the previous call's country. Reset first.
        req.geo = ""
        # ``hl`` is read from the instance at payload-build time, so switching it
        # per request is safe; the cookie geo is derived from the constructor hl.
        req.hl = self.settings.hl_for(geo)
        req.headers["accept-language"] = req.hl
        req.build_payload(kw_list=keywords, cat=category, timeframe=timeframe, geo=geo, gprop=gprop)
        return req

    def _fetch_rss(self, geo: str, max_articles: int) -> list[dict[str, Any]]:
        """Fetch the trending RSS feed honouring proxies and throttling."""
        url = self._rss.RSS_URL_TEMPLATE.format(geo=self._rss._validate_geo(geo))
        response = self._get(url)
        return self._rss._parse_rss_feed(
            response.text,
            include_images=False,
            include_articles=max_articles > 0,
            max_articles_per_trend=max(max_articles, 1),
        )

    # ------------------------------------------------------------------ public API
    @staticmethod
    def _validate_frame(value: Any) -> pd.DataFrame | None:
        if value is not None and not isinstance(value, pd.DataFrame):
            raise TypeError("interest response must be a DataFrame or None")
        return value

    def interest_over_time(
        self, keywords: list[str], timeframe: str, geo: str, category: int, gprop: str
    ) -> pd.DataFrame | None:
        key = self._explore_key("iot", kw=keywords, tf=timeframe, geo=geo, cat=category, gprop=gprop)
        return self._cached(
            key,
            self.settings.explore_ttl,
            lambda: self._explore(keywords, timeframe, geo, category, gprop).interest_over_time(),
            validate=self._validate_frame,
        )

    def interest_by_region(
        self,
        keywords: list[str],
        timeframe: str,
        geo: str,
        category: int,
        gprop: str,
        resolution: str,
    ) -> pd.DataFrame | None:
        key = self._explore_key(
            "region", kw=keywords, tf=timeframe, geo=geo, cat=category, gprop=gprop, res=resolution
        )
        return self._cached(
            key,
            self.settings.explore_ttl,
            lambda: self._explore(keywords, timeframe, geo, category, gprop).interest_by_region(
                resolution=resolution, inc_low_vol=True, inc_geo_code=True
            ),
            validate=self._validate_frame,
        )

    def has_cached_related_queries(
        self, keyword: str, timeframe: str, geo: str, category: int, gprop: str
    ) -> bool:
        """True when :meth:`related_queries` would be served without hitting Google.

        An expired copy counts only while this source is cooling down: that is the
        only case where ``related_queries`` serves it without first attempting a fetch.
        """
        key = self._explore_key("rq", kw=keyword, tf=timeframe, geo=geo, cat=category, gprop=gprop)
        if self._cache.get(key) is not None:
            return True
        return bool(
            self.settings.stale_fallback
            and self.retry_after() is not None
            and self._cache.get_stale(key) is not None
        )

    @staticmethod
    def _validate_related_entry(
        queries: Any, *, label: str, source_name: str
    ) -> dict[str, pd.DataFrame | None]:
        if queries is None:
            return {"top": None, "rising": None}
        if not isinstance(queries, dict):
            raise TypeError(f"{source_name} entry must be an object")
        if not queries:
            return {"top": None, "rising": None}
        for kind in ("top", "rising"):
            frame = queries.get(kind)
            if frame is None:
                continue
            if not isinstance(frame, pd.DataFrame):
                raise TypeError(f"{source_name} {kind} must be a DataFrame or None")
            if label not in frame.columns:
                if frame.empty:
                    continue
                raise ValueError(f"{source_name} {kind} is missing the {label} column")
            values = frame[label]
            if not isinstance(values, pd.Series):
                raise TypeError(f"{source_name} {kind} {label} column must be unique")
            if not all(isinstance(value, str) for value in values):
                raise TypeError(f"{source_name} {kind} {label} values must be strings")
        return queries

    @staticmethod
    def _validate_related_query_entry(queries: Any) -> dict[str, pd.DataFrame | None]:
        return TrendsClient._validate_related_entry(
            queries, label="query", source_name="related queries"
        )

    @staticmethod
    def _validate_related_topic_entry(queries: Any) -> dict[str, pd.DataFrame | None]:
        return TrendsClient._validate_related_entry(
            queries, label="topic_title", source_name="related topics"
        )

    def related_queries(
        self, keyword: str, timeframe: str, geo: str, category: int, gprop: str
    ) -> dict[str, pd.DataFrame | None]:
        key = self._explore_key("rq", kw=keyword, tf=timeframe, geo=geo, cat=category, gprop=gprop)

        def fetch() -> Any:
            result = self._explore([keyword], timeframe, geo, category, gprop).related_queries()
            if not isinstance(result, dict):
                raise TypeError("related queries response must be an object")
            return result.get(keyword)

        return self._cached(
            key,
            self.settings.explore_ttl,
            fetch,
            validate=self._validate_related_query_entry,
        )

    def related_topics(
        self, keyword: str, timeframe: str, geo: str, category: int, gprop: str
    ) -> dict[str, pd.DataFrame | None]:
        key = self._explore_key("rt", kw=keyword, tf=timeframe, geo=geo, cat=category, gprop=gprop)

        def fetch() -> Any:
            result = self._explore([keyword], timeframe, geo, category, gprop).related_topics()
            if not isinstance(result, dict):
                raise TypeError("related topics response must be an object")
            return result.get(keyword)

        return self._cached(
            key,
            self.settings.explore_ttl,
            fetch,
            validate=self._validate_related_topic_entry,
        )

    @staticmethod
    def _validate_suggestions(raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            raise TypeError(f"suggestions is {type(raw).__name__}, expected list")
        out: list[dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise TypeError(f"suggestion entry is {type(entry).__name__}, expected object")
            item = {k: entry.get(k) for k in ("title", "type", "mid")}
            for k, val in item.items():
                if val is not None and not isinstance(val, str):
                    raise TypeError(f"suggestion {k} is {type(val).__name__}, expected string")
            out.append(item)
        return out

    def suggestions(self, keyword: str, geo: str = "") -> list[dict[str, Any]]:
        """Entity suggestions as ``[{title, type, mid}]`` with string (or None) fields.

        Asked and cached in the language of ``geo`` (``Settings.hl_for``; the pinned
        ``TRENDZEIST_HL`` when set): entity titles and types come back in that language,
        so a Portuguese seed can match a Portuguese title (0.7.0, backlog R6).

        pytrends-modern hands back Google's ``topics`` list unchecked; shape and validate
        it here (including on cache hits) so a malformed answer is an "Unexpected
        response" ``TrendsError`` instead of an ``AttributeError`` deep inside a tool.
        """
        hl = self.settings.hl_for(geo)
        key = _cache_key("sugg", kw=keyword, hl=hl)

        def fetch() -> list[dict[str, Any]]:
            # ``suggestions`` reads ``hl`` from the session at call time, like ``_explore``.
            req = self._req()
            req.hl = hl
            req.headers["accept-language"] = hl
            return self._validate_suggestions(req.suggestions(keyword))

        return self._cached(
            key, self.settings.static_ttl, fetch, validate=self._validate_suggestions
        )

    def categories(self) -> dict[str, Any]:
        key = _cache_key("cats", hl=self.settings.hl)
        return self._cached(key, self.settings.static_ttl, lambda: self._req().categories())

    def trending_rss(self, geo: str, max_articles: int) -> list[dict[str, Any]]:
        key = _cache_key("rss", geo=geo, art=max_articles)
        return self._cached(key, self.settings.rss_ttl, lambda: self._fetch_rss(geo, max_articles))
