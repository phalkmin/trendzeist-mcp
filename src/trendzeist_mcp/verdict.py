"""validate_topic (0.7.0, roadmap N7): a go / no-go for writing about one topic.

One topic in, one verdict out, with the evidence behind it: the 12-month lifecycle
stage, five years of seasonality, YouTube search, Google News, Wikipedia attention,
optional Hacker News discussion and the site's own coverage.

Budget per uncached call: 5 Google requests (web trend, five-year trend, news,
YouTube trend, entity lookup), 1-2 Wikipedia and, when enabled, 1 Hacker News. The
two trend requests are required: without both there is no verdict, only the evidence
that could be gathered. Google requests stop at the first transport failure or 429
cooldown, like the other composites; Wikipedia and Hacker News run on their own lanes.
"""

from __future__ import annotations

import math
from typing import Any

from . import formatters as fmt
from . import tools
from . import validation as v
from .client import TrendsError
from .sources import Hub

TREND_TIMEFRAME = tools.TREND_TIMEFRAME
SEASON_TIMEFRAME = "today 5-y"
BUDGET_NOTE = (
    "Uncached cost: 5 Google requests (12-month web and YouTube trends, five-year trend, "
    "news, entity lookup), 1-2 Wikipedia and 1 Hacker News when enabled. Google results are "
    "cached 15 min / 24 h. Use it on the one or two topics you intend to write; shortlist "
    "with compare_keywords (1 request for 5 terms)."
)
GUIDANCE = (
    "verdict: write_now = go, nothing to wait for; schedule = seasonal, publish by the date "
    "given; update_existing = the site already ranks for it (see evidence.site.matched), "
    "refresh instead of writing a new page; watch = cannot be called yet, re-check later; "
    "skip = no reason to write now. null = no verdict: Google refused a required trend "
    "request, or the phrase is too small for Google Trends to measure (verdict_reason says "
    "which; unmeasurable is not a no). A seasonal topic follows the calendar whatever its "
    "12-month lifecycle stage says. confidence reflects how many independent signals agree "
    "and whether a caveat applies (ambiguous topic, likely sampling artifact, missing "
    "evidence, or evidence.web.thin_data: a noisy low-volume series, which never gets a "
    "skip). lifecycle here is evidence (stage only); headline and next_step are the "
    "instruction. Everything rests on relative Google data: this is a go / no-go for "
    "writing, not a traffic forecast. reasons lists what each signal said."
)
_UNMEASURABLE = (
    "No verdict: Google Trends reports too little search volume to measure this exact "
    "phrase (no data, or only scattered weeks above its reporting threshold, where a "
    "stage or a season would be noise). That is normal for long-tail questions and is not "
    "evidence against the topic. Validate the broader head term instead (the two or three "
    "words at its core), and judge the long phrase by whether mine_questions finds it."
)


def _season_block(profile: dict[str, Any]) -> dict[str, Any]:
    """The part of a seasonality profile a verdict needs (no monthly index)."""
    block: dict[str, Any] = {"seasonal": profile.get("seasonal")}
    for key in ("peak_months", "next_peak", "publish_by", "in_peak_now", "insight", "reason"):
        if profile.get(key) not in (None, [], ""):
            block[key] = profile[key]
    return block


def _retry_hint(hub: Hub) -> str:
    waits: list[float] = []
    for source in (getattr(hub, "trends", None), getattr(hub, "news", None)):
        retry_after = getattr(source, "retry_after", None)
        seconds = retry_after() if callable(retry_after) else None
        if seconds is not None and seconds > 0:
            waits.append(float(seconds))
    return f"Retry in ~{max(1, math.ceil(max(waits)))} s" if waits else "Retry in about a minute"


def _stale_hits(hub: Hub) -> int:
    stats = getattr(hub, "stats", None)
    meta = getattr(stats, "meta", None)
    return int(meta().get("stale_hits", 0)) if callable(meta) else 0


def validate_topic(
    hub: Hub,
    topic: str,
    geo: str = "",
    site_queries: list[str] | None = None,
) -> dict[str, Any]:
    """Go / no-go for writing about ``topic`` now, with the evidence behind it."""
    kw = v.validate_keyword(topic)
    if tools._ENTITY_ID.match(kw):
        raise v.ValidationError(
            "validate_topic needs search text, not a Google entity id: News and Wikipedia "
            f"cannot look up '{kw}'. Pass the topic's name instead."
        )
    g = v.validate_geo(geo)
    site, site_dropped = v.validate_site_queries(site_queries)
    hl = tools._hl_for(hub, g)
    lang = hl.split("-")[0].lower()
    news_geo = g.split("-")[0] if g else "US"

    errors: list[dict[str, str]] = []
    skipped: list[str] = []
    stop_reason: str | None = None  # set once a Google request fails in a way that stops the rest
    refused: str | None = None  # which required trend request failed
    refused_retryable = True
    incomplete = False  # a Google evidence step (news, YouTube, entities) is missing
    stale_before = _stale_hits(hub)

    # 1. Web trend, 12 months (required).
    web: dict[str, Any] | None = None
    quality = "unmeasurable"
    try:
        # Every weekly point (no downsampling): the sparsity check counts zero weeks.
        data = tools.fetch_trend(hub, [kw], TREND_TIMEFRAME, g, max_points=10_000)
        web = data["summary"].get(kw, {"available": False})
        if web.get("available"):
            quality = fmt.data_quality(tools._series_from_points(data["points"], kw).tolist())
    except TrendsError as exc:
        errors.append({"step": "interest_over_time:web", "error": str(exc)})
        stop_reason = tools.stop_reason_after(hub.trends, exc)
        refused = "12-month web trend"
        refused_retryable = bool(exc.retryable)
    # No data, a frame of zeros, or a few scattered weeks above Google's reporting
    # threshold: too small to measure, which is not a "no".
    measurable = bool(web and web.get("available") and (web.get("mean") or 0) > 0) and quality != "unmeasurable"
    thin = measurable and quality == "thin"

    # 2. Seasonality, 5 years (required): twelve months cannot tell a new topic from a
    # seasonal one, in either direction.
    profile: dict[str, Any] | None = None
    growth_12m: float | None = None
    if not measurable:
        why = "the web trend request failed" if web is None else "no measurable 12-month search interest"
        season: dict[str, Any] = {"checked": False, "reason": f"Not run: {why}."}
        if web is None and stop_reason is not None:
            skipped.append("seasonality")
    else:
        try:
            data = tools.fetch_trend(hub, [kw], SEASON_TIMEFRAME, g, max_points=10_000)
            five = data["summary"].get(kw, {"available": False})
            if five.get("available"):
                profile = fmt.seasonality_profile(tools._series_from_points(data["points"], kw))
                growth_12m = five.get("growth_12m")
            else:
                profile = {"seasonal": None, "reason": "Google returned no five-year data for this topic."}
            season = _season_block(profile)
        except TrendsError as exc:
            errors.append({"step": "interest_over_time:5y", "error": str(exc)})
            stop_reason = tools.stop_reason_after(hub.trends, exc)
            refused = "five-year trend"
            refused_retryable = bool(exc.retryable)
            season = {"checked": False, "reason": "The five-year request failed; see errors."}
    trends_stale = _stale_hits(hub) > stale_before

    # 3. News (evidence).
    news: dict[str, Any] | None = None
    if stop_reason is None:
        try:
            news = tools.news_summary(hub, kw, news_geo)
        except TrendsError as exc:
            errors.append({"step": "news", "error": str(exc)})
            stop_reason = tools.stop_reason_after(hub.news, exc)
            incomplete = True
    else:
        skipped.append("news")
        incomplete = True

    # 4. YouTube trend, 12 months (evidence; pointless without a measurable web trend).
    youtube: dict[str, Any] | None = None
    if measurable and stop_reason is None:
        try:
            yt = tools.fetch_trend(hub, [kw], TREND_TIMEFRAME, g, 0, "youtube")["summary"].get(
                kw, {"available": False}
            )
            youtube = {"available": bool(yt.get("available"))}
            if youtube["available"]:
                youtube.update(direction_now=yt.get("direction_now"), growth_3m=yt.get("growth_3m"))
        except TrendsError as exc:
            errors.append({"step": "interest_over_time:youtube", "error": str(exc)})
            stop_reason = tools.stop_reason_after(hub.trends, exc)
            incomplete = True
    elif stop_reason is not None and (measurable or web is None):
        skipped.append("youtube")
        incomplete = True

    # 5. Entity ambiguity (enrichment; News / Wikipedia take text, so no mid re-run hint).
    report: dict[str, Any] = {}
    ambiguous = False
    if measurable and stop_reason is None:
        before = len(errors)
        ambiguous = tools.flag_ambiguity(hub, kw, report, errors, geo=g, mid_rerun=False)
        incomplete = incomplete or len(errors) > before
    elif stop_reason is not None and (measurable or web is None):
        skipped.append("entities")
        incomplete = True
        if measurable:
            tools.note_ambiguity_skipped(report, stop_reason)

    # 6. Wikipedia (own lane: never skipped because Google is cooling down).
    wiki: dict[str, Any] | None = None
    try:
        wiki = tools.wiki_summary(hub, kw, lang, recent=True)
    except TrendsError as exc:
        errors.append({"step": "wikipedia", "error": str(exc)})

    web_block = tools.trend_block(web) if web is not None else None
    if web_block is not None and thin:
        web_block["thin_data"] = True
    evidence: dict[str, Any] = {
        "web": web_block,
        "seasonality": season,
        "youtube": youtube,
        "news": news,
        "wikipedia": wiki,
    }

    # 7. Hacker News (own lane, optional, supporting only).
    hn_source = getattr(hub, "hackernews", None)
    if hn_source is not None and tools._setting(hub, "hn_enabled", True):
        try:
            found = hn_source.stories(kw)
            evidence["hacker_news"] = {
                "stories": found["total"],
                "window_days": found["window_days"],
                "top": found["stories"][:3],
            }
        except TrendsError as exc:
            errors.append({"step": "hacker_news", "error": str(exc)})
            evidence["hacker_news"] = None

    if site:
        coverage, matched = fmt.site_coverage(kw, site)
        evidence["site"] = {"coverage": coverage, **({"matched": matched} if matched else {})}

    out: dict[str, Any] = {
        "query": {
            "topic": kw,
            "geo": g or "worldwide",
            "hl": hl,
            "trend_timeframe": TREND_TIMEFRAME,
            "news_geo": news_geo,
            "wikipedia_lang": lang,
        },
    }
    if measurable and profile is not None and web is not None:
        lifecycle = web.get("lifecycle") or {"stage": "unknown", "action": fmt.LIFECYCLE_ACTIONS["unknown"]}
        result = fmt.topic_verdict(
            kw,
            lifecycle,
            evidence,
            growth_12m=growth_12m,
            ambiguous=ambiguous,
            evidence_incomplete=incomplete,
            thin_data=thin,
            stale_data=trends_stale,
        )
        out.update(
            verdict=result["verdict"],
            confidence=result["confidence"],
            headline=result["headline"],
            reasons=result["reasons"],
            next_step=result["next_step"],
            # The stage is evidence here, not an instruction: its generic action can
            # contradict the verdict (a seasonal topic that reads "accelerating"), so only
            # the verdict's headline and next_step tell the reader what to do.
            lifecycle={k: lifecycle[k] for k in ("stage", "note", "caveat") if lifecycle.get(k)},
            evidence=evidence,
            corroboration=result["corroboration"],
        )
    else:
        if refused:
            tail = (
                f"{_retry_hint(hub)}; the other evidence below is still valid."
                if refused_retryable
                else "Check errors before retrying; the other evidence below is still valid."
            )
            reason = (
                f"No verdict: Google Trends did not answer the {refused} request (see errors), "
                "and a verdict needs both the 12-month and the five-year trend: without them a "
                f"seasonal dip reads as decline and a season that just ended reads as growth. {tail}"
            )
        else:
            reason = _UNMEASURABLE
        out.update(
            verdict=None,
            confidence=None,
            verdict_reason=reason,
            reasons=[],
            evidence=evidence,
            corroboration=fmt.corroboration(evidence),
        )
    out.update(report)  # ambiguous / clarify / ambiguity_note, as in a composite seed report
    out["errors"] = errors
    out["skipped"] = skipped
    if skipped:
        cause = "Google started rate limiting" if stop_reason == "rate_limited" else "A Google request failed"
        out["partial"] = (
            f"{cause} during this call; the steps listed in skipped were not fetched. "
            f"{_retry_hint(hub)} for the missing ones."
        )
    if site_dropped:
        out["note"] = f"site_queries truncated to {v.MAX_SITE_QUERIES}; {site_dropped} dropped."
    out["guidance"] = GUIDANCE
    out["budget_note"] = BUDGET_NOTE
    return out
