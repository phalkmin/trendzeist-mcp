"""Tool implementations, independent of the MCP transport.

Each function validates its inputs, calls the sources on a :class:`Hub` and
returns a JSON-serialisable dict. ``server.py`` registers these with MCP.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, TypeVar
from urllib.parse import quote

import pandas as pd

from . import __version__
from . import formatters as fmt
from . import validation as v
from .archive import GROUP_RELATED, GROUP_TREND, TREND_KINDS, parse_ts
from .client import TrendsError, hl_for_geo
from .sources import Hub

# Bump when a field is removed or changes meaning; adding fields is compatible.
# v2: wiki_attention.has_article now requires an exact-title match.
# v3: aeo_opportunities.score / score_breakdown use the unified explainable score
#     (components demand / momentum / freshness / gap / aeo with points, max, reason).
SCHEMA_VERSION = 3

# Window the archive compares across weeks (what_changed) and composites use for
# trend context. Related queries are archived on whatever timeframe was asked;
# what_changed reads the related_queries / discover_topics default.
TREND_TIMEFRAME = "today 12-m"
RELATED_TIMEFRAME = "today 3-m"

T = TypeVar("T")

# mine_questions (roadmap A1): interrogative prefixes expanded through Google
# Autocomplete. Capped so a full run is at most len(_QUESTION_PREFIXES) + 1
# throttled requests; no a-z suffix expansion (too many requests for the gain).
_QUESTION_PREFIXES: tuple[str, ...] = (
    "how to", "how do", "how much", "how long", "why", "what is", "what are", "when",
    "where", "which", "can", "should", "is", "does", "vs",
)
# Realness score for mined questions: a verb or comparison word, specificity and a
# second prefix beat Autocomplete padding ("how long llms.txt last"). Small verb list on purpose.
_QUESTION_HIT_POINTS = 3
_QUESTION_VERBS = frozenset(
    "is are was were be been do does did can could should would will has have had need "
    "needs work works working worked use used using add adding added install installing "
    "installed create creating created make making made mean means meant matter matters "
    "help helps helped cost costs take takes took taken support supports supported run "
    "runs running exist exists existed generate generated write written check checked "
    "test tested validate validated read get got set configure configured enable enabled "
    "disable disabled build built fix fixed improve improved affect affects allow allowed "
    "require requires required replace replaces replaced compare compared "
    # short verbs and participles ("where llms.txt stored", "where llms.txt go")
    "go goes going gone went store stored stores put placed place located locate live "
    "lives find found look looks looking come comes came done host hosted serve served "
    "apply applies applied appear appears show shows shown update updated change changed "
    "load loaded point points see start started stop stopped end ends open opened save "
    "saved keep kept call called send sent handle handles parse parsed index indexed crawl "
    "crawled crawls fetch fetched cache cached ignore ignored block blocked follow follows "
    "followed respect respected".split()
)
_COMPARISON_WORDS = frozenset({"vs", "versus", "or", "better", "difference", "alternative", "alternatives"})

# Question prefixes per UI language as ``(prefix, angle)``; the angle stands in for the
# English-only ``classify_angle``. "vs" closes every list. Other languages use English.
_LOCAL_PREFIXES: dict[str, tuple[tuple[str, str], ...]] = {
    "pt": (
        ("como", "how-to"), ("como fazer", "how-to"), ("por que", "how-to"),
        ("o que é", "definition"), ("quais são", "definition"), ("quando", "how-to"),
        ("onde", "how-to"), ("qual", "comparison"), ("quais", "comparison"),
        ("quanto", "how-to"), ("quanta", "how-to"), ("quanto custa", "how-to"),
        ("vale a pena", "verdict"),
        ("vs", "comparison"),
    ),
    "es": (
        ("cómo", "how-to"), ("por qué", "how-to"), ("qué es", "definition"),
        ("cuándo", "how-to"), ("dónde", "how-to"), ("cuál", "comparison"),
        ("cuánto cuesta", "how-to"), ("vale la pena", "verdict"), ("se puede", "how-to"),
        ("vs", "comparison"),
    ),
    "fr": (
        ("comment", "how-to"), ("pourquoi", "how-to"), ("qu'est-ce que", "definition"),
        ("c'est quoi", "definition"), ("quand", "how-to"), ("où", "how-to"),
        ("quel", "comparison"), ("combien coûte", "how-to"), ("est-ce que", "verdict"),
        ("vs", "comparison"),
    ),
    "de": (
        ("wie", "how-to"), ("warum", "how-to"), ("was ist", "definition"),
        ("wann", "how-to"), ("wo", "how-to"), ("welche", "comparison"),
        ("wie viel kostet", "how-to"), ("kann man", "how-to"), ("lohnt sich", "verdict"),
        ("vs", "comparison"),
    ),
    "it": (
        ("come", "how-to"), ("perché", "how-to"), ("cos'è", "definition"),
        ("quando", "how-to"), ("dove", "how-to"), ("quale", "comparison"),
        ("quanto costa", "how-to"), ("si può", "how-to"), ("conviene", "verdict"),
        ("vs", "comparison"),
    ),
    "pl": (
        ("jak", "how-to"), ("dlaczego", "how-to"), ("co to jest", "definition"),
        ("kiedy", "how-to"), ("do kiedy", "how-to"), ("gdzie", "how-to"),
        ("ile", "how-to"), ("ile kosztuje", "how-to"), ("czy", "verdict"),
        ("który", "comparison"), ("vs", "comparison"),
    ),
    "nl": (
        ("hoe", "how-to"), ("waarom", "how-to"), ("wat is", "definition"),
        ("wanneer", "how-to"), ("waar", "how-to"), ("welke", "comparison"),
        ("hoeveel kost", "how-to"), ("kan je", "how-to"), ("vs", "comparison"),
    ),
}


def question_prefixes(hl: str) -> tuple[str, tuple[str, ...]]:
    """``(language, prefixes)`` for a UI language: the localised table when there is one,
    otherwise ``("en", _QUESTION_PREFIXES)``."""
    lang = (hl or "en").split("-")[0].lower()
    table = _LOCAL_PREFIXES.get(lang)
    if table is None:
        return "en", _QUESTION_PREFIXES
    return lang, tuple(prefix for prefix, _ in table)


def unsupported_language_note(hl: str) -> str | None:
    """Explain the English fallback for locales without a question-prefix table."""
    lang = (hl or "en").split("-")[0].lower()
    if lang == "en" or lang in _LOCAL_PREFIXES:
        return None
    return (
        f"No localised question prefixes for hl={hl}; the English set was used, so "
        "expansions are English-biased even though Autocomplete ran in that language. "
        "Pass a seed already phrased in the market's language. Localised sets exist for: "
        + ", ".join(sorted(_LOCAL_PREFIXES))
        + "."
    )


def composite_prefixes(hl: str, english: tuple[str, ...]) -> tuple[str, ...]:
    """A capped prefix set for composites, in the request language.

    ``english`` is the composite's own English subset (its request budget); for a
    language with a localised table the same number of prefixes is taken from the
    head of that table, keeping "vs" last, so the budget is unchanged.
    """
    lang, table = question_prefixes(hl)
    if lang == "en":
        return english
    body = [p for p in table if p != "vs"][: max(0, len(english) - 1)]
    return (*body, "vs")


def _local_angles(lang: str) -> dict[str, str]:
    """Folded (normalised, unaccented) prefix -> angle for a localised language (empty
    for English/custom). Folded because Autocomplete returns "como" for "cómo"."""
    return {_fold(p): a for p, a in _LOCAL_PREFIXES.get(lang, ())}


def _fold(text: str) -> str:
    """Comparison form for completions: normalised and accent-stripped."""
    return fmt.strip_accents(fmt.normalise_query(text))


def _setting(hub: Hub, name: str, default: Any) -> Any:
    return getattr(getattr(hub, "settings", None), name, default)


def _hl_for(hub: Hub, geo: str) -> str:
    settings = getattr(hub, "settings", None)
    hl_for = getattr(settings, "hl_for", None)
    return hl_for(geo) if callable(hl_for) else "en-US"


def source_cooling_after(source: Any, exc: TrendsError) -> bool:
    """Whether an error left the real source in an active post-429 cooldown."""
    if not exc.rate_limited:
        return False
    retry_after = getattr(source, "retry_after", None)
    return retry_after() is not None if callable(retry_after) else True


def stop_reason_after(source: Any, exc: TrendsError) -> str | None:
    """Why composite Google work should stop, or ``None`` when it may continue."""
    if not exc.retryable:
        return None
    if not exc.rate_limited:
        return "transport"
    return "rate_limited" if source_cooling_after(source, exc) else None


def _query_meta(
    hub: Hub, keywords: list[str], timeframe: str, geo: str, category: int, gprop: str
) -> dict:
    return {
        "keywords": keywords,
        "timeframe": timeframe,
        "geo": geo or "worldwide",
        "hl": _hl_for(hub, geo),
        "category": category,
        "gprop": gprop or "web",
    }


def finalize(hub: Hub, out: dict[str, Any]) -> dict[str, Any]:
    """Attach ``schema_version`` and ``_meta`` (roadmap C11, N15)."""
    out["schema_version"] = SCHEMA_VERSION
    meta = getattr(hub, "call_meta", None)
    if callable(meta):
        out["_meta"] = meta()
        # Stale fallback: label old data where the model looks, not only in _meta.
        if out["_meta"].get("stale_hits"):
            age_days = round(float(out["_meta"].get("stale_age_s", 0)) / 86400, 1)
            out["stale"] = {
                "age_days": age_days,
                "note": (
                    f"Part of this result is stale: the source hit its rate limit (HTTP 429) "
                    f"and an expired cache entry up to {age_days} days old was served "
                    "instead. Fine for ideation; re-run after _meta.rate_limited[].retry_after_s "
                    "for current numbers."
                ),
            }
    return out


def fetch_recording(hub: Hub, fetch: Callable[[], T], record: Callable[[T], Any]) -> T:
    """Run ``fetch`` and call ``record(result)`` only when it hit the network.

    The archive stores observations, not cache reads: a second call within the
    TTL must not create a second snapshot. A hub without ``stats`` (tests) or
    without an archive records always / never respectively. ``record`` is best
    effort: the archive swallows its own errors.
    """
    archive = getattr(hub, "archive", None)
    stats = getattr(hub, "stats", None)
    # ``fresh`` excludes misses served from a stale entry (not an observation); older
    # stats objects only have ``misses``.
    probe = getattr(stats, "fresh", None) or getattr(stats, "misses", None)
    before = probe() if callable(probe) else None
    result = fetch()
    if archive is None:
        return result
    after = probe() if before is not None else None
    if before is None or (after is not None and after > before):
        record(result)
    return result


def _record_trend_summaries(
    hub: Hub,
    summary: dict[str, Any],
    geo: str,
    timeframe: str,
    category: int,
    gprop: str,
    warnings: list[dict[str, Any]] | None = None,
) -> None:
    """Archive readable trend labels from plain web / all-category series."""
    if category or gprop:
        return
    flattened = {
        kw
        for warning in warnings or []
        if warning.get("type") == "flattened"
        for kw in warning.get("shared_by", [])
    }
    for kw, s in summary.items():
        if kw not in flattened:
            hub.archive.record_trend(kw, geo, timeframe, s)


def trend_block(trend: dict[str, Any]) -> dict[str, Any]:
    """Compact trend summary for composites: labels, growth, insight and the lifecycle
    stage (+ note/caveat when present); explains a null growth_3m and keeps level-shift
    warnings."""
    if not trend.get("available"):
        return {"available": False}
    life = trend.get("lifecycle") or {}
    block: dict[str, Any] = {
        "direction": trend.get("direction"),
        "direction_now": trend.get("direction_now"),
        "growth_3m": trend.get("growth_3m"),
        "insight": trend.get("insight"),
        "lifecycle": life.get("stage"),
    }
    if life.get("note"):
        block["lifecycle_note"] = life["note"]
    if life.get("caveat"):
        block["lifecycle_caveat"] = life["caveat"]
    if block["growth_3m"] is None and trend.get("growth_note"):
        block["growth_note"] = trend["growth_note"]
    if trend.get("level_shifts"):
        block["level_shifts"] = trend["level_shifts"]
        block["level_shift"] = trend["level_shift"]
    return block


def _common(timeframe: str, geo: str, category: int, gprop: str) -> tuple[str, str, int, str]:
    return (
        v.validate_timeframe(timeframe),
        v.validate_geo(geo),
        v.validate_category(category),
        v.validate_gprop(gprop),
    )


def interest_over_time(
    hub: Hub,
    keywords: list[str],
    timeframe: str = "today 12-m",
    geo: str = "",
    category: int = 0,
    gprop: str = "",
) -> dict[str, Any]:
    kws = v.validate_keywords(keywords)
    tf, g, cat, gp = _common(timeframe, geo, category, gprop)
    out = fetch_trend(hub, kws, tf, g, cat, gp)
    out["query"] = _query_meta(hub, kws, tf, g, cat, gp)
    return out


def fetch_trend(
    hub: Hub,
    kws: list[str],
    tf: str,
    g: str,
    cat: int = 0,
    gp: str = "",
    *,
    max_points: int | None = None,
) -> dict[str, Any]:
    """Fetch + format an IOT frame, archiving each keyword's labels on a cache miss.

    Shared by ``interest_over_time`` and the composites so every trend lookup
    feeds ``what_changed`` / ``trend_history``. ``max_points`` overrides the
    downsampling cap (``seasonality`` needs every weekly point).
    """
    if max_points is None:
        max_points = _setting(hub, "max_series_points", fmt.MAX_SERIES_POINTS)
    return fetch_recording(
        hub,
        lambda: fmt.interest_over_time(
            hub.trends.interest_over_time(kws, tf, g, cat, gp), kws, max_points=max_points
        ),
        lambda out: _record_trend_summaries(
            hub, out["summary"], g, tf, cat, gp, out.get("warnings", [])
        ),
    )


def fetch_related(
    hub: Hub,
    kw: str,
    tf: str,
    g: str,
    cat: int,
    gp: str,
    limit: int,
    *,
    context: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Related queries as ``(top, rising)`` in Google's order; archives on a miss.

    Items may carry ``suspect`` / ``off_topic`` flags (+ ``_reason``); split with
    ``fmt.split_suspects`` / ``fmt.split_off_topic``. ``context`` = the call's other
    seeds, which count as on topic. Flagging and the archive see the complete lists;
    ``limit`` only trims the return value, so a display limit cannot fake drops.
    """

    def fetch() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        res = hub.trends.related_queries(kw, tf, g, cat, gp)
        top = fmt.related_list(res.get("top"), None, label="query")
        rising = fmt.mark_breakouts(fmt.related_list(res.get("rising"), None, label="query"))
        fmt.flag_off_topic(rising, top, kw, context)
        fmt.flag_suspects(rising, top, kw)
        return top, rising

    def record(pair: tuple[list[dict[str, Any]], list[dict[str, Any]]]) -> None:
        if cat or gp:
            return
        top, rising = pair
        hub.archive.record_related(kw, g, tf, top, rising)  # drops suspect / off-topic itself

    top, rising = fetch_recording(hub, fetch, record)
    return top[:limit], rising[:limit]


def compare_keywords(
    hub: Hub,
    keywords: list[str],
    timeframe: str = "today 12-m",
    geo: str = "",
    category: int = 0,
    gprop: str = "",
) -> dict[str, Any]:
    kws = v.validate_keywords(keywords, minimum=2)
    data = interest_over_time(hub, kws, timeframe, geo, category, gprop)
    summary = data["summary"]
    means = {kw: s.get("mean", 0) or 0 for kw, s in summary.items() if s.get("available")}
    total = sum(means.values()) or 1.0
    ranking = sorted(means.items(), key=lambda kv: kv[1], reverse=True)
    out: dict[str, Any] = {
        "query": data["query"],
        "ranking": [
            {
                "keyword": kw,
                "mean_interest": mean,
                "share_pct": round(100 * mean / total, 1),
                "direction": summary[kw].get("direction"),
                "direction_now": summary[kw].get("direction_now"),
                "latest": summary[kw].get("latest"),
                "growth_3m": summary[kw].get("growth_3m"),
                "lifecycle": (summary[kw].get("lifecycle") or {}).get("stage"),
            }
            for kw, mean in ranking
        ],
        "leader": ranking[0][0] if ranking else None,
        "unavailable": [kw for kw, s in summary.items() if not s.get("available")],
        "points": data["points"],
        "scale": data.get("scale"),
        "warnings": data.get("warnings", []),
    }
    for row in out["ranking"]:
        if summary[row["keyword"]].get("level_shifts"):
            row["level_shifts"] = summary[row["keyword"]]["level_shifts"]
            row["level_shift"] = summary[row["keyword"]]["level_shift"]
    out.update(fmt.compare_interpretation(out["ranking"], unavailable=len(out["unavailable"])))
    if not out["ranking"]:
        out["winner_reason"] = (
            "no keyword returned data for this timeframe/geo (see unavailable); nothing to "
            "compare — try a longer timeframe, a wider geo or check the spelling"
        )
    growth_note = next(
        (summary[kw]["growth_note"] for kw, _ in ranking if summary[kw].get("growth_note")), None
    )
    if growth_note and any(r["growth_3m"] is None for r in out["ranking"]):
        out["growth_note"] = growth_note
    if "note" in data:
        out["note"] = data["note"]
    return out


def related_queries(
    hub: Hub,
    keyword: str,
    timeframe: str = "today 3-m",
    geo: str = "",
    category: int = 0,
    gprop: str = "",
    limit: int = 25,
) -> dict[str, Any]:
    kw = v.validate_keyword(keyword)
    tf, g, cat, gp = _common(timeframe, geo, category, gprop)
    lim = v.validate_limit(limit, default=25, maximum=50)
    lang, _ = question_prefixes(_hl_for(hub, g))
    local_angles = _local_angles(lang)
    top, rising = fetch_related(hub, kw, tf, g, cat, gp, lim)
    fmt.tag_angles(top, local_angles=local_angles)
    fmt.tag_angles(rising, local_angles=local_angles)
    clean_top, off_top = fmt.split_off_topic(top)
    clean_rising, suspects = fmt.split_suspects(rising)
    clean_rising, off_rising = fmt.split_off_topic(clean_rising)
    off_topic = off_top + off_rising
    out: dict[str, Any] = {
        "query": _query_meta(hub, [kw], tf, g, cat, gp),
        "top": top,
        "rising": rising,
        "questions": fmt.extract_questions(
            ("rising", clean_rising), ("top", clean_top), limit=lim, local_angles=local_angles
        ),
        "available": bool(top or rising),
        "notes": {
            "top": "value = relative popularity 0-100 among related searches",
            "rising": "value = % growth vs. previous period; is_breakout = >5000% (new/exploding)",
            "angle": "title angle: how-to | comparison | listicle | definition | verdict | news | null",
            "questions": "question-shaped related searches (rising first), deduplicated",
        },
    }
    if suspects:
        out["suspect_count"] = len(suspects)
        out["notes"]["suspect"] = (
            "rising items with suspect=true look like injected spam (one name attached to "
            "unrelated queries, or a domain); they are excluded from questions. Treat "
            "their is_breakout as unreliable."
        )
    if off_topic:
        out["off_topic_count"] = len(off_topic)
        out["notes"]["off_topic"] = (
            "items with off_topic=true share no word with the seed or its on-topic top "
            "queries: rising breakouts from a tiny base, and top queries Google lists at a "
            "value below 10 (the same junk often appears in both lists). They are excluded "
            "from questions. Pass category= to narrow Google's related queries."
        )
    note = v.limit_note(limit, lim)
    if note:
        out["note"] = note
    return out


def related_topics(
    hub: Hub,
    keyword: str,
    timeframe: str = "today 3-m",
    geo: str = "",
    category: int = 0,
    gprop: str = "",
    limit: int = 25,
) -> dict[str, Any]:
    kw = v.validate_keyword(keyword)
    tf, g, cat, gp = _common(timeframe, geo, category, gprop)
    lim = v.validate_limit(limit, default=25, maximum=50)
    res = hub.trends.related_topics(kw, tf, g, cat, gp)
    top = fmt.related_list(res.get("top"), lim, label="topic_title")
    rising = fmt.mark_breakouts(fmt.related_list(res.get("rising"), lim, label="topic_title"))
    out: dict[str, Any] = {
        "query": _query_meta(hub, [kw], tf, g, cat, gp),
        "top": top,
        "rising": rising,
        "available": bool(top or rising),
    }
    if not out["available"]:
        out["reason"] = (
            "Google returned no related topics for this query. This endpoint is "
            "unreliable; use related_queries instead."
        )
    note = v.limit_note(limit, lim)
    if note:
        out["note"] = note
    return out


def interest_by_region(
    hub: Hub,
    keywords: list[str],
    timeframe: str = "today 12-m",
    geo: str = "",
    resolution: str = "COUNTRY",
    category: int = 0,
    gprop: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    kws = v.validate_keywords(keywords)
    tf, g, cat, gp = _common(timeframe, geo, category, gprop)
    res = v.validate_resolution(resolution, g)
    lim = v.validate_limit(limit, default=20, maximum=100)
    df = hub.trends.interest_by_region(kws, tf, g, cat, gp, res)
    regions = fmt.region_list(df, kws, lim)
    out: dict[str, Any] = {
        "query": {**_query_meta(hub, kws, tf, g, cat, gp), "resolution": res},
        "regions": regions,
        "available": bool(regions),
        "scale": "0-100 relative to the region with the highest share of searches",
    }
    if not regions:
        if df is None or df.empty or not any(kw in df.columns for kw in kws):
            out["reason"] = "Google returned no regional data for this query."
        else:
            out["reason"] = (
                "Every region reported zero interest (rows with no searches are dropped). "
                "Search volume is too low at this resolution; try a broader keyword, a "
                "wider geo or a longer timeframe."
            )
    note = v.limit_note(limit, lim)
    if note:
        out["note"] = note
    return out


def suggest_keywords(hub: Hub, keyword: str, geo: str = "") -> dict[str, Any]:
    kw = v.validate_keyword(keyword)
    g = v.validate_geo(geo)
    items = hub.trends.suggestions(kw, g)
    return {
        "keyword": kw,
        "geo": g or "worldwide",
        "hl": _hl_for(hub, g),
        "suggestions": [
            {"title": s.get("title"), "type": s.get("type"), "mid": s.get("mid")} for s in items
        ],
        "note": "Pass a 'mid' (e.g. '/m/05z1_') as a keyword to query the disambiguated topic.",
    }


# 0.6.0 (E1): flag seeds that name several Google entities. Detection only: the seed is
# still queried as typed (a mid would change the data from search term to topic).
_AMBIGUITY_MAX = 5
_ENTITY_ID = re.compile(r"^/[mg]/\w+$")


def entity_ambiguity(hub: Hub, seed: str, geo: str = "") -> list[dict[str, Any]] | None:
    """Entities whose title equals ``seed`` when there are >= 2 of different types.

    ``None`` when the seed already is an entity id (no request), ``[]`` when not
    ambiguous. The lookup runs in the language of ``geo``, so titles match a seed
    written in that market's language. Raises ``TrendsError`` like any source call.
    """
    if _ENTITY_ID.match(seed):
        return None
    key = fmt.normalise_query(seed)
    raw = hub.trends.suggestions(seed, geo)
    if not isinstance(raw, list):
        raise TrendsError(f"Unexpected response from Google Trends suggestions: {type(raw).__name__}")
    exact: list[dict[str, Any]] = []
    for s in raw:
        if not isinstance(s, dict):
            raise TrendsError("Unexpected response from Google Trends suggestions: entry is not an object")
        entry = {k: s.get(k) for k in ("title", "type", "mid")}
        if any(val is not None and not isinstance(val, str) for val in entry.values()):
            raise TrendsError("Unexpected response from Google Trends suggestions: non-string field")
        if entry["title"] and fmt.normalise_query(entry["title"]) == key:
            exact.append(entry)
    if len(exact) < 2 or len({e["type"] for e in exact if e["type"]}) < 2:
        return []
    return exact[:_AMBIGUITY_MAX]


AMBIGUITY_SKIPPED_NOTE = "Entity ambiguity check skipped: rate limited earlier in this call."


def note_ambiguity_skipped(report: dict[str, Any], reason: str = "rate_limited") -> None:
    """Explain why a composite skipped the entity-ambiguity enrichment."""
    report["ambiguity_note"] = (
        AMBIGUITY_SKIPPED_NOTE
        if reason == "rate_limited"
        else "Entity ambiguity check skipped: an upstream request failed earlier in this call."
    )


def flag_ambiguity(
    hub: Hub,
    seed: str,
    report: dict[str, Any],
    errors: list[dict[str, str]],
    *,
    geo: str = "",
    mid_rerun: bool = True,
) -> bool:
    """Composite enrichment: annotate ``report`` when ``seed`` is ambiguous.

    A failure is recorded as ``entities:<seed>`` and never stops the seed.
    ``mid_rerun=False`` for composites that also query News / Wikipedia /
    Autocomplete: those sources take search text, not a Google entity id, so the
    hint asks for a more specific phrase instead.

    The lookup runs in the language of ``geo`` (0.7.0), so a Portuguese seed is matched
    against Portuguese entity titles.
    """
    try:
        found = entity_ambiguity(hub, seed, geo)
    except TrendsError as exc:
        errors.append({"step": f"entities:{seed}", "error": str(exc)})
        return False
    if not found:
        return False
    mid = next((e["mid"] for e in found if e["mid"]), None)
    # Google may leave ``type`` null on some entities (the rule only needs two
    # non-empty types somewhere in the list), so take the first *named* type.
    kind = next((e["type"] for e in found if e["type"]), None)
    report["ambiguous"] = found
    head = f"'{seed}' matches several entities. Confirm which one the user means"
    if mid_rerun:
        tail = ", or re-run with that entity's mid as the seed" + (f" (e.g. '{mid}')." if mid else ".")
    else:
        example = f" (e.g. '{seed} {kind.lower()}')" if kind else ""
        tail = f", then re-run with a more specific phrase{example}."
        if mid:
            tail += (
                f" A mid like '{mid}' only works for Google Trends; this tool also searches "
                "News, Wikipedia and Autocomplete with the seed text."
            )
    report["clarify"] = head + tail
    return True


def trending_now(
    hub: Hub, geo: str = "US", max_articles: int = 3, topic_filter: str = ""
) -> dict[str, Any]:
    g = v.validate_geo(geo) or "US"
    arts = v.validate_limit(max_articles, default=3, maximum=10) if max_articles else 0
    flt = v.validate_topic_filter(topic_filter)
    fetch_articles = 10 if flt else arts
    items = fetch_recording(
        hub,
        lambda: hub.trends.trending_rss(g, fetch_articles),
        lambda items: hub.archive.record_trending(
            g, [{"title": it.get("title"), "traffic": it.get("traffic")} for it in items]
        ),
    )
    total = len(items)
    if flt:
        tokens = fmt.normalise_query(flt).split()

        def matches(it: dict[str, Any]) -> bool:
            text = fmt.normalise_query(
                " ".join([it.get("title") or "", *(a.get("title") or "" for a in it.get("articles") or [])])
            )
            words = set(text.split())
            return all(t in words for t in tokens)

        items = [it for it in items if matches(it)]
    trends: list[dict[str, Any]] = []
    for it in items:
        entry: dict[str, Any] = {
            "title": it.get("title"),
            "traffic": it.get("traffic"),
            "published": it.get("pub_date"),
            "angle": fmt.classify_angle(it.get("title")) or "news",
        }
        if arts:
            entry["articles"] = [
                {"title": a.get("title"), "source": a.get("source"), "url": a.get("url")}
                for a in (it.get("articles") or [])[:arts]
            ]
        trends.append(entry)
    out: dict[str, Any] = {"geo": g, "count": len(trends), "trends": trends}
    if flt:
        out["topic_filter"] = flt
        out["unfiltered_count"] = total
    if not trends:
        out["reason"] = (
            f"None of the {total} trending searches match topic_filter '{flt}' (all words must "
            "appear in the trend title or its headlines). Drop the filter or use a broader word."
            if flt and total
            else "The trending feed returned no items for this geo right now."
        )
    note = v.limit_note(max_articles if max_articles else None, arts, name="max_articles")
    if note:
        out["note"] = note
    return out


def list_categories(hub: Hub, search: str = "", limit: int = 50) -> dict[str, Any]:
    lim = v.validate_limit(limit, default=50, maximum=500)
    needle = (search or "").strip().lower()
    rows = fmt.flatten_categories(hub.trends.categories())
    if needle:
        rows = [r for r in rows if needle in r["path"].lower()]
    out: dict[str, Any] = {"search": search, "total_matches": len(rows), "categories": rows[:lim]}
    note = v.limit_note(limit, lim)
    if note:
        out["note"] = note
    return out


def mine_questions(
    hub: Hub,
    seed: str,
    geo: str = "",
    limit: int = 30,
    *,
    prefixes: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Expand a seed through Google Autocomplete into question-shaped long-tail queries.

    Each prefix ("how to", "why", ...) is one throttled request; the seed alone
    is queried first so the model gets *something* even when a 429 interrupts
    the expansion. Partial results are returned with the failure in ``errors``.
    Prefixes follow the request language (``question_prefixes``) unless the caller
    passes its own.
    """
    kw = v.validate_keyword(seed)
    g = v.validate_geo(geo)
    lim = v.validate_limit(limit, default=30, maximum=100)
    hl = _hl_for(hub, g)
    if prefixes is None:
        lang, prefixes = question_prefixes(hl)
    else:
        lang = "custom"
    localised = lang not in ("en", "custom")
    local_angles = _local_angles(lang)
    # Question forms may appear after a bare seed ("wakacje ... do kiedy").
    # Ambiguous one-word forms only count at the completion's start.
    midquery_prefixes = [
        p for p in local_angles if " " in p or p not in {"como", "come", "wie"}
    ]
    local_q_re = (
        re.compile(r"\b(" + "|".join(re.escape(p) for p in sorted(midquery_prefixes, key=len, reverse=True)) + r")\b")
        if midquery_prefixes
        else None
    )

    seen: dict[str, dict[str, Any]] = {}
    hit_prefixes: dict[str, set[str]] = {}
    questions: list[dict[str, Any]] = []
    filtered_out: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    prefixes_done: list[str] = []
    # Spread the budget across prefixes so a small limit still yields a mix of
    # angles instead of ten "how to ..." variants from the first request.
    per_prefix = max(3, math.ceil(lim / max(1, len(prefixes))))
    # The seed must survive as whole words: Autocomplete completes an unfinished
    # last token ("wordpress ai" -> "wordpress airplay"), which is off-topic.
    seed_re = re.compile(rf"\b{re.escape(_fold(kw))}s?\b")
    seed_tokens = set(_fold(kw).split())

    fresh_questions: set[str] = set()

    def absorb(prefix: str, suggestions: list[str], fresh: bool) -> None:
        taken = 0
        for position, text in enumerate(suggestions, 1):
            if taken >= per_prefix:
                break
            text = " ".join(text.split())
            # Folded: "cómo hacer" and "como hacer" are one question, in any language.
            norm = _fold(text)
            if not norm:
                continue
            if norm in seen:
                if fresh:
                    fresh_questions.add(norm)
                # A second prefix is evidence people type it; a duplicate in one answer is not.
                if prefix not in hit_prefixes[norm]:
                    hit_prefixes[norm].add(prefix)
                    seen[norm]["prefix_hits"] += 1
                    seen[norm]["score"] += _QUESTION_HIT_POINTS
                continue
            norm_prefix = _fold(prefix)
            local_hit = local_q_re.search(norm) if local_q_re is not None else None
            # Whole-word prefix match: "is espresso bad" yes, "israel espresso" no.
            starts_with_prefix = bool(norm_prefix) and (
                norm == norm_prefix or norm.startswith(norm_prefix + " ")
            )
            is_q = prefix == "vs" or fmt.is_question(text) or starts_with_prefix or local_hit is not None
            if not is_q:
                continue
            if not seed_re.search(norm):
                continue
            tokens = norm.split()
            prefix_tokens = set(norm_prefix.split())
            extra = [t for t in tokens if t not in seed_tokens and t not in prefix_tokens]
            comparison = prefix == "vs" or any(t in _COMPARISON_WORDS for t in tokens)
            if localised:
                # The verb list is English: abroad only the bare prefix + seed echo is padding.
                has_verb = False
                padding = not comparison and not extra
                reason = "nothing beyond prefix + seed (Autocomplete padding)"
            else:
                has_verb = any(t in _QUESTION_VERBS for t in tokens)
                padding = not has_verb and not comparison and len(extra) <= 1
                reason = "no verb and at most one word beyond prefix + seed (Autocomplete padding)"
            if padding:
                filtered_out.append({"question": text, "prefix": prefix or None, "reason": reason})
                continue
            score = _QUESTION_HIT_POINTS
            if has_verb:
                score += 2
            if comparison:
                score += 3
            if position <= 3:
                score += 1
            if len(extra) >= 2:
                score += 1
            if prefix == "vs":
                angle = "comparison"
            elif localised:
                angle = (
                    local_angles.get(norm_prefix)
                    or (local_angles.get(local_hit.group(1)) if local_hit else None)
                    or fmt.classify_angle(text)
                    or "how-to"
                )
            else:
                angle = fmt.classify_angle(text) or "how-to"
            entry = {
                "question": text,
                "angle": angle,
                "prefix": prefix or None,
                "prefix_hits": 1,
                "score": score,
            }
            seen[norm] = entry
            hit_prefixes[norm] = {prefix}
            taken += 1
            questions.append(entry)
            if fresh:
                fresh_questions.add(norm)

    stopped_reason: str | None = None

    for prefix in ("", *prefixes):
        if len(questions) >= lim:
            break
        # Trailing space: ask Google for the *next* word instead of completing the
        # seed's last token.
        query = f"{prefix} {kw} ".lstrip() if prefix != "vs" else f"{kw} vs "
        request_fresh = False

        def mark_fresh(_: Any) -> None:
            nonlocal request_fresh
            request_fresh = True

        try:
            absorb(
                prefix,
                fetch_recording(hub, lambda: hub.autocomplete.suggest(query, g), mark_fresh),
                request_fresh,
            )
            prefixes_done.append(prefix or "(seed)")
        except TrendsError as exc:
            errors.append({"prefix": prefix or "(seed)", "error": str(exc)})
            stopped_reason = stop_reason_after(hub.autocomplete, exc)
            if stopped_reason:
                break

    # Most real-looking first; ties keep Autocomplete's order (stable sort).
    questions.sort(key=lambda q: -q["score"])
    questions = questions[:lim]
    fresh = [q for q in questions if _fold(q["question"]) in fresh_questions]
    if fresh and getattr(hub, "archive", None) is not None:
        hub.archive.record_questions(kw, g, fresh)
    by_angle: dict[str, int] = {}
    for q in questions:
        by_angle[q["angle"]] = by_angle.get(q["angle"], 0) + 1

    out: dict[str, Any] = {
        "query": {"seed": kw, "geo": g or "worldwide", "hl": hl},
        "questions": questions,
        "count": len(questions),
        "by_angle": by_angle,
        "filtered_out": filtered_out,
        "filtered_count": len(filtered_out),
        "prefix_language": lang,
        "prefixes_queried": prefixes_done,
        "errors": errors,
        "guidance": (
            "Each question is a candidate H2/FAQ entry or post title, ranked by score: a "
            "realness heuristic (seen under several prefixes = prefix_hits, has a verb or a "
            "comparison word, high Autocomplete position, specific). Low scores are "
            "Autocomplete artifacts more often than real questions. filtered_out lists "
            "completions that only padded a prefix with the seed. Validate the strongest "
            "with related_queries / interest_over_time; pair angle with evidence type "
            "(how-to: steps + numbers; comparison: table + quotes; definition: cite a "
            "primary source; news: dated publisher quotes)."
        ),
    }
    if stopped_reason:
        out["partial_reason"] = stopped_reason
        cause = (
            "Google is rate limiting"
            if stopped_reason == "rate_limited"
            else "a Google request failed"
        )
        out["partial"] = (
            f"Expansion stopped early because {cause}; results above "
            "are complete for the prefixes listed in prefixes_queried."
        )
    language_note = unsupported_language_note(hl) if lang == "en" else None
    if language_note:
        out["language_note"] = language_note
    if not questions and not errors:
        out["reason"] = (
            "Autocomplete produced no question-shaped suggestions for this seed. Try a "
            "shorter or more common phrasing, or a different geo."
        )
    note = v.limit_note(limit, lim)
    if note:
        out["note"] = note
    return out



def news_coverage(hub: Hub, topic: str, geo: str = "US", limit: int = 10) -> dict[str, Any]:
    """Who covers a topic in Google News, how often and how recently (roadmap A5)."""
    kw = v.validate_keyword(topic)
    g = (v.validate_geo(geo) or "US").split("-")[0]
    lim = v.validate_limit(limit, default=10, maximum=50)
    articles = hub.news.articles(kw, g)
    recency = fmt.recency_histogram(articles)
    out: dict[str, Any] = {
        "query": {"topic": kw, "geo": g, "hl": hl_for_geo(g)},
        "articles_total": len(articles),
        "headlines": [
            {
                "title": a["title"],
                "publisher": a["publisher"],
                "published": a["published"],
                "url": a["url"],
            }
            for a in articles[:lim]
        ],
        "publishers": fmt.publisher_table(articles, limit=15),
        "recency": recency,
        "coverage": fmt.coverage_level(recency),
        "available": bool(articles),
        "guidance": (
            "publishers = mention / pitch targets ranked by article count (share_pct of all "
            "fetched articles, up to ~100). recency buckets are cumulative by article age. "
            "coverage is a heuristic on the last 30 days: none (0), low (<5), moderate (5-19), "
            "high (20+); high = crowded, low + rising search interest = open field. Quote a "
            "dated headline for a news-angle answer."
        ),
    }
    if not articles:
        out["reason"] = (
            "Google News returned no articles for this topic in this edition. Try a broader "
            "term, the market's language, or geo='US'."
        )
    note = v.limit_note(limit, lim)
    if note:
        out["note"] = note
    return out


def news_summary(hub: Hub, topic: str, news_geo: str) -> dict[str, Any]:
    """Compact Google News block for composites: counts, coverage level, top publishers.
    One request; raises ``TrendsError`` like any source call."""
    articles = hub.news.articles(topic, news_geo)
    recency = fmt.recency_histogram(articles)
    return {
        "articles_30d": recency["last_30d"],
        "articles_7d": recency["last_7d"],
        "coverage": fmt.coverage_level(recency),
        "top_publishers": [p["publisher"] for p in fmt.publisher_table(articles, 3)],
    }


def wiki_summary(hub: Hub, topic: str, lang: str, *, recent: bool = False) -> dict[str, Any]:
    """Compact Wikipedia block for composites: exact-title article with its 30-day
    pageview direction, or ``has_article: False`` (+ ``related_article`` when search
    found a different title). ``recent=True`` adds the recent-slope ``direction_now``
    (validate_topic); aeo_opportunities keeps its original four fields.
    One or two requests; raises ``TrendsError``."""
    page = hub.wikipedia.search(topic, lang)
    if page.get("found") and fmt.normalise_query(page["title"]) == fmt.normalise_query(topic):
        summary = fmt.pageview_summary(hub.wikipedia.pageviews(page["title"], lang, 30), page["title"])
        block: dict[str, Any] = {
            "has_article": True,
            "title": page["title"],
            "direction": summary["direction"],
            "daily_mean": summary["daily_mean"],
        }
        if recent and summary.get("direction_now"):
            block["direction_now"] = summary["direction_now"]
        return block
    block = {"has_article": False, "title": None}
    if page.get("found"):
        block["related_article"] = page["title"]
    return block


def wiki_attention(hub: Hub, topic: str, lang: str = "en", days: int = 30) -> dict[str, Any]:
    """Does Wikipedia cover a topic, and is attention to it growing? (roadmap A6)"""
    kw = v.validate_keyword(topic)
    lg = v.validate_lang(lang)
    d = v.validate_limit(days, default=30, maximum=90)
    if d < 7:
        raise v.ValidationError("days must be between 7 and 90")
    page = hub.wikipedia.search(kw, lg)
    exact_match = bool(page.get("found")) and (
        fmt.normalise_query(page["title"]) == fmt.normalise_query(kw)
    )
    out: dict[str, Any] = {
        "query": {"topic": kw, "lang": lg, "days": d},
        "has_article": exact_match,
    }
    if not exact_match:
        if page.get("found"):
            out["related_article"] = page["title"]
        out["suggestion"] = page.get("suggestion") or (
            page["title"] if page.get("found") else None
        )
        out["reason"] = (
            f"No exact-title {lg}.wikipedia.org article was found for '{kw}'. "
            "Search results alone cannot establish that no article exists."
        )
        out["guidance"] = (
            "Check a suggested spelling or related_article for relevance before citing it. "
            "If no relevant article exists, a well-cited definition page may fill a gap."
        )
    else:
        title = page["title"]
        points = hub.wikipedia.pageviews(title, lg, d)
        summary = fmt.pageview_summary(points, title)
        out["article"] = {
            "title": title,
            "url": f"https://{lg}.wikipedia.org/wiki/{quote(title.replace(' ', '_'), safe='')}",
            "pageid": page.get("pageid"),
            "wordcount": page.get("wordcount"),
            "exact_match": True,
        }
        out["pageviews"] = summary
        out["points"] = points
        out["guidance"] = (
            "pageviews = daily human views of the best-matching article (Wikimedia, all "
            "platforms). direction / growth_pct compare the first and last third of the window; "
            "rising attention with low news coverage = an audience looking for explanations. "
            "Cite the article as the definition anchor and go deeper than it. "
            "Only exact-title matches are treated as confirmed topic articles."
        )
        if not points:
            out["reason"] = "Wikimedia has no pageview data for this article in the window."
    note = v.limit_note(days, d, name="days")
    if note:
        out["note"] = note
    return out


# ---------------------------------------------------------------------------
# 0.5.0: seasonality (N1)
# ---------------------------------------------------------------------------


def seasonality(hub: Hub, keyword: str, geo: str = "") -> dict[str, Any]:
    """When does demand for a keyword peak each year, and when to publish for it."""
    kw = v.validate_keyword(keyword)
    g = v.validate_geo(geo)
    # Keep every weekly point: 5 years = 261 of them, and monthly means need them all.
    data = fetch_trend(hub, [kw], "today 5-y", g, max_points=10_000)
    summary = data["summary"].get(kw, {"available": False})
    out: dict[str, Any] = {
        "query": {"keyword": kw, "geo": g or "worldwide", "timeframe": "today 5-y", "hl": _hl_for(hub, g)},
        "available": bool(summary.get("available")),
    }
    if not summary.get("available"):
        out.update(seasonal=None, reason="Google returned no data for this keyword (too little search volume?).")
        return out
    series = _series_from_points(data["points"], kw)
    profile = fmt.seasonality_profile(series)
    out.update(profile)
    out["trend"] = {
        "direction": summary.get("direction"),
        "direction_now": summary.get("direction_now"),
        "growth_12m": summary.get("growth_12m"),
    }
    out["guidance"] = (
        "monthly_index = mean interest per calendar month over the full years in the window, "
        "0-100 relative to the strongest month. peak_months recur in a year's top 2 in at least "
        "3 years; seasonal_strength = peak-month mean / other-month mean (seasonal when >= 1.5). "
        "publish_by = 6 weeks before next_peak so a page can rank before demand arrives. "
        "Combine with direction_now: a seasonal topic that is also falling year over year is "
        "a refresh, not a new post."
    )
    return out


def _series_from_points(
    points: list[dict[str, Any]], kw: str, *, include_partial: bool = False
) -> pd.Series:
    """Rebuild a dated series from formatted points (downsampled when very long).

    By default drops incomplete ``is_partial`` rows (matching ``formatters.interest_over_time``'s
    summary stats) when at least three complete points exist.
    """
    if not include_partial:
        complete = [p for p in points if not p.get("is_partial")]
        if len(complete) >= 3:
            points = complete
    idx: list[pd.Timestamp] = []
    vals: list[float] = []
    for p in points:
        val = (p.get("values") or {}).get(kw)
        if val is None:
            continue
        idx.append(pd.Timestamp(p["date"]))
        vals.append(float(val))
    return pd.Series(vals, index=pd.DatetimeIndex(idx))


# ---------------------------------------------------------------------------
# 0.5.0: compare_channels
# ---------------------------------------------------------------------------


def compare_channels(
    hub: Hub, keyword: str, geo: str = "", timeframe: str = TREND_TIMEFRAME
) -> dict[str, Any]:
    """Where a topic grows: web, YouTube, News, Images or Shopping, with a format hint."""
    kw = v.validate_keyword(keyword)
    g = v.validate_geo(geo)
    tf = v.validate_timeframe(timeframe)
    channels: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    errors: list[dict[str, str]] = []
    stop_reason: str | None = None
    for gprop, name in fmt.CHANNELS:
        if stop_reason:
            skipped.append(name)
            continue
        try:
            summary = fetch_trend(hub, [kw], tf, g, 0, gprop)["summary"].get(kw, {"available": False})
        except TrendsError as exc:
            errors.append({"step": f"interest_over_time:{name}", "error": str(exc)})
            stop_reason = stop_reason_after(hub.trends, exc)
            if stop_reason:
                skipped.append(name)
            continue
        block: dict[str, Any] = {"available": bool(summary.get("available"))}
        if block["available"]:
            block.update(
                direction=summary.get("direction"),
                direction_now=summary.get("direction_now"),
                growth_3m=summary.get("growth_3m"),
                mean=summary.get("mean"),
                latest=summary.get("latest"),
                format_hint=fmt.FORMAT_HINTS[name],
            )
            if summary.get("growth_3m") is None and summary.get("growth_note"):
                block["growth_note"] = summary["growth_note"]
            if summary.get("level_shifts"):
                block["level_shifts"] = summary["level_shifts"]
                block["level_shift"] = summary["level_shift"]
        channels[name] = block

    eligible = {
        n: c
        for n, c in channels.items()
        if c.get("available") and (c.get("mean") or 0) >= fmt.CHANNEL_NOISE_FLOOR and c.get("growth_3m") is not None
    }
    fastest = max(eligible, key=lambda n: eligible[n]["growth_3m"]) if eligible else None
    fastest_growth = eligible[fastest]["growth_3m"] if fastest else None
    if fastest_growth is None:
        momentum = "unknown"
    elif fastest_growth <= -5:
        momentum = "all_declining"
    elif fastest_growth < 5:
        momentum = "flat"
    else:
        momentum = "growing"
    out: dict[str, Any] = {
        "query": {"keyword": kw, "geo": g or "worldwide", "timeframe": tf, "hl": _hl_for(hub, g)},
        "channels": channels,
        "fastest_channel": fastest,
        "momentum": momentum,
        "format_hint": fmt.FORMAT_HINTS.get(fastest) if fastest else None,
        "insight": fmt.channel_insight(channels, fastest),
        "skipped": skipped,
        "errors": errors,
        "note": (
            "Each channel is a separate Google request on its own 0-100 scale, so only "
            "direction / direction_now / growth_3m are comparable across channels, never mean "
            "or latest. fastest_channel considers channels with mean >= 5 and a growth_3m value; "
            "momentum says whether that 'fastest' is actually growing (growing / flat / "
            "all_declining / unknown). Treat format_hint as advice only when momentum is growing."
        ),
    }
    if skipped:
        if stop_reason == "rate_limited":
            retry_after = getattr(hub.trends, "retry_after", None)
            seconds = retry_after() if callable(retry_after) else 60
            wait = f"~{max(1, round(seconds))} s" if seconds is not None else "later"
            out["partial"] = (
                "Google started rate limiting during this call; channels listed in skipped were not "
                f"fetched. Retry in {wait} for the missing ones."
            )
        else:
            out["partial"] = (
                "A Google request failed during this call; channels listed in skipped were not fetched."
            )
    if not channels:
        out["reason"] = "No channel returned data; see errors."
    return out



# ---------------------------------------------------------------------------
# 0.5.0: archive readers (N4 what_changed, trend_history)
# ---------------------------------------------------------------------------
_ARCHIVE_OFF_REASON = (
    "The observation archive is disabled (TRENDZEIST_ARCHIVE=0 or cache dir off), so there "
    "is no history to compare. Enable it and use the tools for a week to build a baseline."
)
# Editorial actions for what_changed. Disappearance from Google's *relative, bounded*
# related list is not evidence of falling demand, so nothing here says "retire":
# that needs an interest_over_time check on the item itself (see SKILL.md).
ACTION_INVESTIGATE = "investigate now"
ACTION_CONSIDER = "consider"
ACTION_PROMOTED = "investigate now (promoted)"
ACTION_COOLED = "review: no longer rising (check interest_over_time before retiring)"
ACTION_DROPPED = "review: left Google's list (check interest_over_time before retiring)"
ACTION_REFRESH = "refresh existing post"


def _archive(hub: Hub) -> Any | None:
    archive = getattr(hub, "archive", None)
    return archive if archive is not None and getattr(archive, "enabled", False) else None


def _fmt_day(ts: str | None) -> str | None:
    return ts[:10] if ts else None


def _clean_snapshot_rows(
    rows: list[dict[str, Any]], seed: str, context: Iterable[str] = ()
) -> tuple[list[dict[str, Any]], int]:
    """``(clean_rows, removed)`` after re-applying today's suspect / off-topic rules:
    older snapshots hold junk that would come back as "dropped" or "promoted"."""
    top = [{"name": r["item"], "value": r["value"], "_row": r} for r in rows if r["kind"] == "top_query"]
    rising = [
        {"name": r["item"], "value": r["value"], "is_breakout": r["status"] == "breakout", "_row": r}
        for r in rows
        if r["kind"] == "rising_query"
    ]
    fmt.flag_off_topic(rising, top, seed, context)
    fmt.flag_suspects(rising, top, seed)
    junk = {id(it["_row"]) for it in top + rising if it.get("suspect") or it.get("off_topic")}
    kept = [r for r in rows if id(r) not in junk]
    return kept, len(rows) - len(kept)


def _clean_archived_item_rows(
    archive: Any,
    rows: list[dict[str, Any]],
    *,
    context: Iterable[str] = (),
    memo: dict[str, set[tuple[str, str]]] | None = None,
) -> list[dict[str, Any]]:
    """Filter item history using each complete snapshot's current cleanup rules."""
    clean_by_snapshot = memo if memo is not None else {}
    targets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        targets.setdefault(row["snapshot_id"], []).append(row)
    for snapshot_id, item_rows in targets.items():
        if snapshot_id not in clean_by_snapshot:
            full = archive.observations(snapshot_id)
            cleaned, _ = _clean_snapshot_rows(full, item_rows[0]["seed"], context)
            clean_by_snapshot[snapshot_id] = {(r["kind"], r["item"]) for r in cleaned}
    return [
        row
        for row in rows
        if (row["kind"], row["item"]) in clean_by_snapshot[row["snapshot_id"]]
    ]


def _seed_changes(
    hub: Hub, archive: Any, seed: str, g: str, since_days: int, context: Iterable[str] = ()
) -> dict[str, Any]:
    """Compare the newest related-queries snapshot with one >= since_days older."""
    report: dict[str, Any] = {"seed": seed}
    latest, baseline = archive.latest_and_baseline(
        seed, g, GROUP_RELATED, RELATED_TIMEFRAME, since_days
    )
    report["current_at"] = latest["observed_at"] if latest else None
    report["baseline_at"] = baseline["observed_at"] if baseline else None
    if latest is None:
        report["reason"] = "No snapshot recorded yet for this seed; rerun after the next fetch."
        return report
    if baseline is None:
        snaps = [s for s in archive.snapshots(seed, g, GROUP_RELATED, RELATED_TIMEFRAME) if parse_ts(s["observed_at"])]
        oldest = snaps[-1]
        oldest_dt = parse_ts(oldest["observed_at"])
        rerun = (oldest_dt + timedelta(days=since_days)).date().isoformat() if oldest_dt else "?"
        report["reason"] = (
            f"baseline recorded {_fmt_day(oldest['observed_at'])}; rerun after {rerun} (or lower since_days)."
        )
        if oldest["id"] == latest["id"]:
            # First run: no comparison yet, but the current state is still actionable.
            report["first_run"] = True
            rows, filtered = _clean_snapshot_rows(
                archive.observations(latest["id"]), seed, context
            )
            if filtered:
                report["first_run_filtered"] = filtered
            report["first_seen"] = [
                {
                    "topic": r["item"],
                    "status": r["status"],
                    "value": r["value"],
                    "action": (ACTION_INVESTIGATE if r["status"] == "breakout" else ACTION_CONSIDER)
                    + " (no history yet)",
                }
                for r in rows
                if r["kind"] == "rising_query"
            ]
            return report
        # A younger snapshot exists: compare with the oldest one and say how old it is.
        latest_dt = parse_ts(latest["observed_at"])
        age = round((latest_dt - oldest_dt).total_seconds() / 86400, 1) if latest_dt and oldest_dt else None
        baseline = oldest
        report["baseline_at"] = oldest["observed_at"]
        report["baseline_age_days"] = age
        report["baseline_note"] = (
            f"no snapshot is {since_days} days old yet; compared with one from "
            f"{age:g} days ago ({since_days} requested)."
        )

    now_rows = archive.observations(latest["id"])
    base_rows = archive.observations(baseline["id"])
    report["current_items"] = latest["item_count"]
    report["baseline_items"] = baseline["item_count"]
    if len(now_rows) != latest["item_count"] or len(base_rows) != baseline["item_count"]:
        report["reason"] = (
            "A snapshot contained malformed rows and is incomplete; no comparison is possible. "
            "See _meta.archive_error."
        )
        return report
    now_rows, current_filtered = _clean_snapshot_rows(now_rows, seed, context)
    base_rows, base_filtered = _clean_snapshot_rows(base_rows, seed, context)
    if current_filtered:
        report["current_filtered"] = current_filtered
    if base_filtered:
        report["baseline_filtered"] = base_filtered
    if not now_rows or not base_rows:
        # Comparing an empty usable side would call everything new or dropped.
        side = "current" if not now_rows else "baseline"
        snap = latest if side == "current" else baseline
        source_count = snap.get("source_item_count", snap["item_count"])
        detail = (
            "no related queries left after spam / off-topic filtering"
            if source_count
            else "no related queries (Google returned nothing)"
        )
        report["reason"] = f"The {side} snapshot has {detail}; no comparison is possible."
        if not source_count:
            report["reason"] += (
                " If this persists, search volume for the seed has fallen below Google's threshold."
            )
        return report

    now_rising = {r["item"]: r for r in now_rows if r["kind"] == "rising_query"}
    base_rising = {r["item"]: r for r in base_rows if r["kind"] == "rising_query"}
    now_top = {r["item"]: r for r in now_rows if r["kind"] == "top_query"}
    base_top = {r["item"]: r for r in base_rows if r["kind"] == "top_query"}
    base_items = set(base_rising) | set(base_top)
    now_items = set(now_rising) | set(now_top)

    def entry(item: str, row: dict[str, Any], action: str, **extra: Any) -> dict[str, Any]:
        return {
            "topic": item,
            "status": row.get("status"),
            "value": row.get("value"),
            "first_seen": _fmt_day(archive.first_seen(item, g)),
            "action": action,
            **extra,
        }

    new_breakouts = [
        entry(i, r, ACTION_INVESTIGATE)
        for i, r in now_rising.items()
        if r["status"] == "breakout" and i not in base_items
    ]
    # Promoted: known item (top, or rising-but-not-breakout) that is a breakout now.
    promoted = [
        entry(i, r, ACTION_PROMOTED, was="rising" if i in base_rising else "top")
        for i, r in now_rising.items()
        if r["status"] == "breakout"
        and i in base_items
        and (base_rising.get(i) or {}).get("status") != "breakout"
    ]
    new_rising = [
        entry(i, r, ACTION_CONSIDER)
        for i, r in now_rising.items()
        if r["status"] == "rising" and i not in base_items
    ]
    cooled = [
        entry(i, now_top[i], ACTION_REFRESH if i in base_top else ACTION_COOLED, was="rising")
        for i in base_rising
        if i not in now_rising and i in now_top
    ]
    dropped = []
    for i in sorted(base_items - now_items):
        row = base_rising.get(i) or base_top[i]
        was = "rising" if i in base_rising else "top"
        dropped.append(entry(i, row, ACTION_DROPPED, was=was))
    rank_moves = []
    for i in set(now_top) & set(base_top):
        delta = base_top[i]["rank"] - now_top[i]["rank"]
        if abs(delta) >= 3:
            rank_moves.append(
                {"topic": i, "from_rank": base_top[i]["rank"], "to_rank": now_top[i]["rank"], "delta": delta}
            )
    rank_moves.sort(key=lambda m: -abs(m["delta"]))

    # direction flip on direction_now (and lifecycle stage change) over the composites' window
    flip = None
    stage_change = None
    t_latest, t_base = archive.latest_and_baseline(
        seed, g, GROUP_TREND, TREND_TIMEFRAME, since_days
    )
    if t_latest and t_base:

        def label(snap: dict[str, Any], kind: str) -> str | None:
            return next(
                (r["status"] for r in archive.observations(snap["id"]) if r["kind"] == kind),
                None,
            )

        now_dir, base_dir = label(t_latest, "direction_now"), label(t_base, "direction_now")
        if now_dir and base_dir and now_dir != base_dir:
            flip = {"from": base_dir, "to": now_dir, "field": "direction_now"}
        # Snapshots written before 0.7.0 have no lifecycle row: no change, never an invented one.
        now_stage, base_stage = label(t_latest, "lifecycle"), label(t_base, "lifecycle")
        if now_stage and base_stage and now_stage != base_stage:
            stage_change = {"from": base_stage, "to": now_stage}

    report.update(
        new_breakouts=new_breakouts,
        promoted=promoted,
        new_rising=new_rising,
        cooled=cooled,
        dropped=dropped,
        rank_moves=rank_moves[:10],
        direction_flip=flip,
        lifecycle_change=stage_change,
        counts={
            "new_breakouts": len(new_breakouts),
            "promoted": len(promoted),
            "new_rising": len(new_rising),
            "cooled": len(cooled),
            "dropped": len(dropped),
            "rank_moves": len(rank_moves),
        },
    )
    return report


def what_changed(
    hub: Hub, seeds: list[str], geo: str = "", since_days: int = 7
) -> dict[str, Any]:
    """What is new, promoted, cooling or gone in a seed's related queries since a baseline."""
    kws = v.validate_keywords(seeds)
    g = v.validate_geo(geo)
    days = v.validate_since_days(since_days)
    archive = _archive(hub)
    out: dict[str, Any] = {
        "query": {"seeds": kws, "geo": g or "worldwide", "since_days": days,
                  "related_timeframe": RELATED_TIMEFRAME, "trend_timeframe": TREND_TIMEFRAME},
        "seeds": [],
        "errors": [],
        "guidance": (
            "Actions: 'investigate now' = a breakout absent from the baseline, or a known "
            "query promoted to breakout (time-sensitive); 'consider' = newly rising; "
            "'refresh existing post' = a long-standing top query that briefly rose and settled "
            "back; 'review: ...' = a query that stopped rising or left Google's list. Leaving "
            "a relative, bounded list is NOT proof that demand fell: run "
            "interest_over_time([<topic>], 'today 12-m') and retire only if direction_now is "
            "falling. first_seen (on an item) is the earliest archive date for it under any "
            "seed. direction_flip compares direction_now on the 12-month window. A seed with "
            "first_run = true has no earlier snapshot: its first_seen list is the current "
            "breakouts and rising queries ('... (no history yet)'), and the week-over-week "
            "comparison starts on the rerun date in reason. baseline_note means no snapshot "
            "was since_days old yet, so the comparison used a younger one (its real age is "
            "in baseline_age_days). baseline_filtered counts rows of the older snapshot that "
            "today's spam / off-topic rules removed before comparing."
        ),
    }
    if archive is None:
        out["available"] = False
        out["reason"] = _ARCHIVE_OFF_REASON
        return out

    # Refresh current data through the normal (recording) paths first.
    stop_reason: str | None = None
    try:
        fetch_trend(hub, kws, TREND_TIMEFRAME, g)
    except TrendsError as exc:
        out["errors"].append({"step": "interest_over_time", "error": str(exc)})
    for seed in kws:
        if not stop_reason:
            try:
                fetch_related(
                    hub,
                    seed,
                    RELATED_TIMEFRAME,
                    g,
                    0,
                    "",
                    25,
                    context=[s for s in kws if s != seed],
                )
            except TrendsError as exc:
                out["errors"].append({"step": f"related_queries:{seed}", "error": str(exc)})
                stop_reason = stop_reason_after(hub.trends, exc)
        out["seeds"].append(
            _seed_changes(hub, archive, seed, g, days, context=[s for s in kws if s != seed])
        )
    out["available"] = any("counts" in s for s in out["seeds"])
    if stop_reason:
        cause = "Google rate limited" if stop_reason == "rate_limited" else "A Google request failed"
        out["partial"] = f"{cause} this call; comparisons use the newest stored snapshot."
    note = v.limit_note(since_days, days, name="since_days")
    if note:
        out["note"] = note
    return out


EPISODE_MERGE_DAYS = 7


def _pair_episode_runs(
    rows: list[dict[str, Any]], all_snapshots: list[dict[str, Any]]
) -> list[tuple[str, str]]:
    """``(start, last_seen)`` of each breakout run for an item under one (seed, timeframe).

    ``rows`` are this item's rising rows under the pair; ``all_snapshots`` are every
    related snapshot of that pair in the window, **chronological**. A non-empty
    snapshot where the item is not a breakout ends the run; an empty response is
    inconclusive. Polling the same breakout three times is one run.
    """
    breakout_ids = {r["snapshot_id"] for r in rows if r["status"] == "breakout"}
    runs: list[tuple[str, str]] = []
    inside = False
    for snap in all_snapshots:
        if snap.get("source_item_count", snap.get("item_count", 1)) == 0:
            continue
        is_breakout = snap["id"] in breakout_ids
        if is_breakout:
            if inside:
                runs[-1] = (runs[-1][0], snap["observed_at"])
            else:
                runs.append((snap["observed_at"], snap["observed_at"]))
        inside = is_breakout
    return runs


def _snapshot_memo(
    archive: Any, geo: str, since: str, until: str
) -> Callable[[str, str], list[dict[str, Any]]]:
    """``(seed, timeframe) -> related snapshot headers`` in ``[since, until]``,
    chronological, fetched once per call (the archive returns newest first with
    same-second ties in reverse insertion order, so reversing restores time order)."""
    memo: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def get(seed: str, tf: str) -> list[dict[str, Any]]:
        if (seed, tf) not in memo:
            snaps = archive.snapshots(seed, geo, GROUP_RELATED, tf, since, until)
            memo[(seed, tf)] = list(reversed(snaps))
        return memo[(seed, tf)]

    return get


def _episode_starts(
    rows: list[dict[str, Any]],
    snapshots_for: Callable[[str, str], list[dict[str, Any]]],
) -> list[str]:
    """Breakout episode starts for one item across every seed it appeared under.

    Related lists are archived on whatever timeframe was requested, so a run is
    tracked per (seed, timeframe): a 12-m breakout must not be ended (or hidden) by
    the 3-m snapshots of the same seed. Runs are then merged into episodes: a run
    that starts while another is still being observed, or within
    ``EPISODE_MERGE_DAYS`` of the previous episode's last breakout, is the same
    episode seen from another seed (adding a seed to a live breakout must not create
    a new episode). Unparsable timestamps are kept (never merged away). Items with
    no breakout row at all never touch the snapshot headers.
    """
    rising = [r for r in rows if r["kind"] == "rising_query"]
    if not any(r["status"] == "breakout" for r in rising):
        return []
    runs: list[tuple[str, str]] = []
    for seed, tf in sorted({(r["seed"], r["timeframe"]) for r in rising if r["status"] == "breakout"}):
        under = [r for r in rising if r["seed"] == seed and r["timeframe"] == tf]
        runs += _pair_episode_runs(under, snapshots_for(seed, tf))
    kept: list[str] = []
    episode_end: datetime | None = None
    for start, last in sorted(runs):
        t = parse_ts(start)
        if t is not None and episode_end is not None and t - episode_end <= timedelta(days=EPISODE_MERGE_DAYS):
            end = parse_ts(last)
            if end is not None and end > episode_end:
                episode_end = end
            continue
        kept.append(start)
        episode_end = parse_ts(last) if t is not None else episode_end
    return kept


def trend_history(hub: Hub, keyword: str, geo: str = "", days: int = 90) -> dict[str, Any]:
    """Everything the archive has seen about a keyword; makes no upstream request."""
    kw = v.validate_keyword(keyword)
    g = v.validate_geo(geo)
    d = v.validate_days(days, default=90)
    archive = _archive(hub)
    out: dict[str, Any] = {
        "query": {"keyword": kw, "geo": g or "worldwide", "days": d},
        "available": False,
    }
    if archive is None:
        out["reason"] = _ARCHIVE_OFF_REASON
        return out
    since, until = archive.window(d)
    rows = archive.history(kw, g, d, until)
    note = v.limit_note(days, d, name="days")
    if not rows:
        out["reason"] = (
            "No observations for this keyword yet. History accrues as discover_topics, "
            "related_queries, interest_over_time, mine_questions and trending_now fetch fresh "
            "data; run what_changed to start a baseline."
        )
        if note:
            out["note"] = note
        return out
    key = fmt.normalise_query(kw)
    as_seed = [r for r in rows if r["seed"] == key]
    as_item = [r for r in rows if r["item"] == key and r["seed"] != key]
    as_item = _clean_archived_item_rows(
        archive, as_item, context=sorted({r["seed"] for r in as_item})
    )

    # One timeline per timeframe: a 5-y label and a 12-m label on the same day are
    # different facts, not the same fact twice.
    timelines: dict[str, dict[str, dict[str, Any]]] = {}
    for r in as_seed:
        if r["kind"] in TREND_KINDS:
            day = timelines.setdefault(r["timeframe"], {}).setdefault(r["observed_at"][:10], {})
            day[r["kind"]] = r["value"] if r["kind"] == "growth_3m" else r["status"]
    direction_timeline = {
        tf: [{"date": day, **vals} for day, vals in sorted(days_.items())]
        for tf, days_ in timelines.items()
    }

    lifecycle_now = next(
        (
            {"stage": entry["lifecycle"], "date": entry["date"]}
            for entry in reversed(direction_timeline.get(TREND_TIMEFRAME, []))
            if entry.get("lifecycle")
        ),
        None,
    )

    seeds_seen = sorted({r["seed"] for r in as_item})
    episodes = len(_episode_starts(as_item, _snapshot_memo(archive, g, since, until)))
    breakout_obs = {
        r["snapshot_id"] for r in as_item if r["kind"] == "rising_query" and r["status"] == "breakout"
    }
    rising_obs = {r["snapshot_id"] for r in as_item if r["kind"] == "rising_query"}
    out.update(
        available=True,
        first_seen=_fmt_day(rows[0]["observed_at"]),
        last_seen=_fmt_day(rows[-1]["observed_at"]),
        observations=len(rows),
        breakout_episodes=episodes,
        breakout_observations=len(breakout_obs),
        rising_observations=len(rising_obs),
        seen_under_seeds=seeds_seen,
        direction_timeline=direction_timeline,
        lifecycle_now=lifecycle_now,
        latest_rank=next((r["rank"] for r in reversed(as_item) if r["kind"] == "top_query"), None),
        questions_recorded=len({r["item"] for r in as_seed if r["kind"] == "question"}),
        guidance=(
            "breakout_episodes counts separate runs of 'breakout' status under other seeds "
            "(a run ends when a later snapshot of that seed no longer lists it as breakout, so "
            "sparse polling undercounts); "
            ">= 3 episodes in 90 days = a recurring topic worth a durable page. "
            "breakout_observations is only how many snapshots saw it (polling frequency, not "
            "recurrence). direction_timeline is keyed by timeframe; trust the most recent "
            "direction_now of the 'today 12-m' series. lifecycle_now is the latest stage "
            "recorded for that series (null until a 0.7+ fetch recorded one). "
            "Archive-only: nothing was fetched."
        ),
    )
    if note:
        out["note"] = note
    return out


RECURRING_ACTION = (
    "durable page: it keeps breaking out; build one evergreen page and refresh it at each "
    "new spike instead of writing a new post"
)


def recurring_topics(
    hub: Hub,
    geo: str = "",
    days: int = 90,
    min_episodes: int = 3,
    seeds: list[str] | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Topics with repeated breakout episodes in the archive; makes no upstream request."""
    g = v.validate_geo(geo)
    d = v.validate_days(days, default=90)
    me = v.validate_min_episodes(min_episodes)
    seed_list = v.validate_keywords(seeds) if seeds else None
    lim = v.validate_limit(limit, default=20, maximum=50)
    out: dict[str, Any] = {
        "query": {"geo": g or "worldwide", "days": d, "min_episodes": me, "seeds": seed_list},
        "topics": [],
    }
    notes = [
        v.limit_note(days, d, name="days"),
        v.limit_note(min_episodes, me, name="min_episodes"),
        v.limit_note(limit, lim),
    ]
    archive = _archive(hub)
    rows: list[dict[str, Any]] = []
    if archive is not None:
        since, until = archive.window(d)
        # Same population as trend_history: a seed listed as its own rising query is
        # not "a topic that keeps coming back under other seeds".
        rows = [r for r in archive.rising_items(g, d, seed_list, until) if r["item"] != r["seed"]]
    if archive is None:
        out["reason"] = _ARCHIVE_OFF_REASON
    elif not rows:
        out["reason"] = (
            "No rising queries in the archive for this window yet. History accrues as "
            "discover_topics, related_queries, aeo_opportunities and what_changed fetch fresh "
            "data; run what_changed weekly to build it."
        )
    else:
        # How far back the archive reaches for this geo, clamped to [0, d] (a
        # future-stamped row is not coverage).
        oldest = parse_ts(archive.oldest(g))
        coverage = max(0, min(d, (datetime.now(timezone.utc) - oldest).days)) if oldest else None
        out["coverage_days"] = coverage
        if coverage is not None and coverage < d:
            notes.append(
                f"The archive only covers {coverage} of the requested {d} days; "
                "episode counts are a lower bound."
            )
        snapshots_for = _snapshot_memo(archive, g, since, until)
        by_item: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_item.setdefault(r["item"], []).append(r)
        topics = []
        cleanup_memo: dict[str, set[tuple[str, str]]] = {}
        context = sorted({r["seed"] for r in rows})
        for item, item_rows in by_item.items():
            # Cheap pre-filter: fewer breakout observations than episodes wanted can
            # never qualify, and never needs the snapshot headers.
            if sum(1 for r in item_rows if r["status"] == "breakout") < me:
                continue
            item_rows = _clean_archived_item_rows(
                archive, item_rows, context=context, memo=cleanup_memo
            )
            starts = _episode_starts(item_rows, snapshots_for)
            if len(starts) < me:
                continue
            breakouts = [r["observed_at"] for r in item_rows if r["status"] == "breakout"]
            topics.append(
                {
                    "topic": item,
                    "episodes": len(starts),
                    "first_breakout": _fmt_day(breakouts[0]),
                    "last_breakout": _fmt_day(breakouts[-1]),
                    "seeds": sorted({r["seed"] for r in item_rows}),
                    "action": RECURRING_ACTION,
                }
            )
        topics.sort(key=lambda t: (t["episodes"], t["last_breakout"] or ""), reverse=True)
        out["topics"] = topics[:lim]
        if not topics:
            lower = f"min_episodes={me - 1}, " if me > 2 else ""
            out["reason"] = (
                f"No topic broke out {me}+ times in the window; try {lower}a longer window, "
                "or more frequent polling (weekly what_changed runs are what separates episodes)."
            )
        out["guidance"] = (
            "An episode is a separate run of 'breakout' status (a run ends when a later "
            "snapshot of that seed no longer lists it as breakout); runs that overlap or "
            f"start within {EPISODE_MERGE_DAYS} days of the previous episode's last breakout "
            "(under any seed) are one episode. Episodes count what this archive observed, not "
            "proven independent spikes: a durable page is worth it when they fall in clearly "
            "separate periods. Two breakouts are only separable when a poll between them saw "
            "the topic *not* breaking out, so sparse polling undercounts (weekly what_changed "
            "runs are what makes this tool work). Recurring is not the same as big: check volume with "
            "compare_keywords before building the page. Suspect (spam-like) queries never "
            "enter the archive. Archive-only: nothing was fetched."
        )
    notes = [n for n in notes if n]
    if notes:
        out["note"] = " ".join(notes)
    return out


def trendzeist_status(hub: Hub) -> dict[str, Any]:
    """Which sources are live / erroring / idle in this process, plus cache and settings (A9).

    Never probes an upstream: it only reports what earlier calls observed.
    """
    s = hub.settings
    archive = getattr(hub, "archive", None)
    return {
        "version": __version__,
        "sources": hub.statuses(),
        "cache": hub.cache.stats(),
        "archive": archive.status() if archive is not None else {"enabled": False},
        "settings": {
            "hl": "auto (follows geo)" if s.auto_hl else s.hl,
            "tz": s.tz,
            "min_interval_s": s.min_interval,
            "wiki_min_interval_s": s.wiki_min_interval,
            "jitter": s.jitter,
            "retries": s.retries,
            "cooldown_s": s.cooldown,
            "stale_fallback": s.stale_fallback,
            "ttl_s": {"explore": s.explore_ttl, "rss": s.rss_ttl, "static": s.static_ttl},
            "max_memory_entries": s.max_memory_entries,
            "max_series_points": s.max_series_points,
            "proxies_configured": len(s.proxies),
            "hacker_news": getattr(s, "hn_enabled", True),
        },
        # Weeks in which Google's sampling changed: a step there is flagged likely_artifact.
        "known_source_shifts": [dict(shift) for shift in fmt.KNOWN_SOURCE_SHIFTS],
        "guidance": (
            "state: live = the source's last network call succeeded; error = it failed (see "
            "last_error; a later success flips it back); idle = no network call yet in this "
            "process (cache hits do not count). Nothing is probed by this tool, so it is free "
            "to call. If google_* sources show error with a 429 message, wait a minute and "
            "prefer cached queries; wikipedia has its own rate lane and keeps working. "
            "archive = the local observation history behind what_changed / trend_history "
            "(rows accrue as other tools fetch fresh data; last_error never fails a tool)."
        ),
    }

