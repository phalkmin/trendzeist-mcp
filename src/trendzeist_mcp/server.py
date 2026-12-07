"""MCP server entrypoint: registers Google Trends tools and prompts."""

from __future__ import annotations

import logging
import os
import threading
from functools import wraps
from typing import Annotated, Any, Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, tools
from . import formatters as fmt
from .aeo import aeo_opportunities as _aeo_opportunities
from .client import TrendsError
from .discovery import discover_topics as _discover_topics
from .sources import Hub
from .validation import ValidationError
from .verdict import validate_topic as _validate_topic

logging.basicConfig(
    level=os.environ.get("TRENDZEIST_LOG_LEVEL", "WARNING"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

server = MCPServer(
    name="trendzeist",
    version=__version__,
    instructions=(
        "Free, keyless content-ideation and answer-engine (AEO) data from Google Trends, "
        "Google Autocomplete, Google News, Wikipedia and Hacker News. Workflow: discover_topics for "
        "ranked ideas (with question-shaped searches and a title angle each) -> "
        "mine_questions to expand questions -> aeo_opportunities to cluster questions by "
        "seed and angle with trend, news coverage, Wikipedia presence and citability hints "
        "-> shortlist finalists with compare_keywords (one request for up to five terms; use "
        "the summary's insight, growth_3m/growth_12m and lifecycle stage) -> validate_topic "
        "on the one or two topics you will write: a go / no-go (write_now, schedule, "
        "update_existing, watch, skip) from the lifecycle stage, five-year seasonality, "
        "YouTube, news, Wikipedia and site coverage -> news_coverage for who to quote or pitch and "
        "wiki_attention for the definition anchor (or the gap to fill). Timing and format: "
        "what_changed (since the last snapshot: new breakouts, cooled or dropped queries, "
        "with an action each), seasonality (peak months and a publish_by date), "
        "compare_channels (web / YouTube / News / Images / Shopping growth with a "
        "format_hint), trend_history and recurring_topics (local archive, free). Pass site_queries (what the "
        "site already ranks for) to discover_topics / aeo_opportunities to mark gaps. "
        "gprop='news' or 'youtube' shows what outlets and video audiences care about. Timeframes: "
        "'now 7-d', 'today 1-m', 'today 3-m', 'today 12-m', 'today 5-y', 'all' or "
        "'YYYY-MM-DD YYYY-MM-DD'. Geo: '' (worldwide), ISO country ('US', 'BR') or region "
        "('US-CA'); results come back in the market's language unless TRENDZEIST_HL is set. "
        "Every result carries schema_version and _meta (requests_made, cache_hit). Google "
        "rate-limits aggressively: prefer few, well-targeted calls, slow down when "
        "_meta.requests_made is high, and check trendzeist_status (free) when a source "
        "misbehaves."
    ),
)

# Every tool only reads from the outside world: the disk cache and the observation archive
# are the server's own bookkeeping. Clients may run read-only tools in parallel; the
# hub is thread-safe and each lane still serialises its upstream requests.
_NETWORK = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
_LOCAL = ToolAnnotations(readOnlyHint=True, openWorldHint=False)  # archive / status only: no request

_hub: Hub | None = None
_hub_lock = threading.Lock()


def get_hub() -> Hub:
    """Return the process-wide hub; MCP runs sync tools on worker threads."""
    global _hub
    if _hub is None:
        with _hub_lock:
            if _hub is None:
                _hub = Hub()
    return _hub


def _tool(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Inject the shared hub and convert domain errors into tool errors.

    mcp 2.x only forwards ``ToolError`` messages to the model; any other
    exception is reported as an opaque crash, so we translate explicitly.
    """

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            hub = get_hub()
            begin = getattr(hub, "begin_call", None)
            if callable(begin):
                begin()
            return tools.finalize(hub, fn(hub, *args, **kwargs))
        except ValidationError as exc:
            raise ToolError(f"Invalid argument: {exc}") from exc
        except TrendsError as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


@server.tool(title="Interest over time", annotations=_NETWORK)
def interest_over_time(
    keywords: list[str],
    timeframe: str = "today 12-m",
    geo: str = "",
    category: int = 0,
    gprop: str = "",
) -> dict[str, Any]:
    """Search-interest time series (0-100) for 1-5 keywords, with per-keyword
    summary (mean, latest, peak, direction over the whole window, direction_now =
    recent slope, growth_3m/growth_12m %, a plain-English insight and lifecycle =
    {stage, action}: emerging / accelerating / peaking / declining / evergreen /
    dormant, or unknown outside 6-18 months of data: use 'today 12-m'). The stage
    follows the typical week, so a short spike moves direction_now but not the stage
    (lifecycle.note says so). Use direction_now and lifecycle to decide whether to
    write about a topic *now*; direction can be 'rising' or 'new' for a topic that
    peaked months ago. Twelve months cannot tell a new topic from a seasonal one:
    validate_topic checks five years. A sustained step in a series
    is reported as summary.<kw>.level_shift and in warnings (shared by several
    keywords, or on a known_source_shift date = likely a Google sampling change,
    likely_artifact: true): growth figures spanning that week
    overstate the change. Long series are downsampled to ~60 points. gprop: '' (web),
    'news', 'youtube' (authority channels answer engines cite), 'images', 'froogle'."""
    return _tool(tools.interest_over_time)(keywords, timeframe, geo, category, gprop)


@server.tool(title="Compare keywords", annotations=_NETWORK)
def compare_keywords(
    keywords: list[str],
    timeframe: str = "today 12-m",
    geo: str = "",
    category: int = 0,
    gprop: str = "",
) -> dict[str, Any]:
    """Compare 2-5 keywords head-to-head: relative share, leader and trend
    direction for each. Use to pick the strongest angle among alternatives. Each
    ranking row has a role (leader / rising challenger / declining / niche / steady),
    a content_implication and its lifecycle stage; winner is the term to target (a rising challenger
    beats a falling or dead leader; null + winner_reason when nothing has data or
    interest) and seo_interpretation sums it up in one sentence."""
    return _tool(tools.compare_keywords)(keywords, timeframe, geo, category, gprop)


@server.tool(title="Related queries", annotations=_NETWORK)
def related_queries(
    keyword: Annotated[str, Field(description="Search phrase or Google Trends entity mid.")],
    timeframe: Annotated[
        str,
        Field(
            description=(
                "Trends window; default 'today 3-m'. Use a longer window for durable topics. "
                "Also accepts 'now 1-H', 'now 4-H', 'now 1-d', 'now 7-d', 'today 1-m', "
                "'today 12-m', 'today 5-y', 'all', or 'YYYY-MM-DD YYYY-MM-DD'."
            )
        ),
    ] = "today 3-m",
    geo: Annotated[
        str,
        Field(description="'' = worldwide; otherwise an ISO country ('US', 'BR') or region ('US-CA')."),
    ] = "",
    category: Annotated[
        int,
        Field(description="0 = all categories; use list_categories to find an ID that narrows results."),
    ] = 0,
    gprop: Annotated[
        str,
        Field(description="Search property: '' = web, or 'news', 'youtube', 'images', 'froogle' (Shopping)."),
    ] = "",
    limit: Annotated[
        int,
        Field(description="Items returned per top/rising list and the questions cap: 1-50; default 25."),
    ] = 25,
) -> dict[str, Any]:
    """Find fresh search-query angles for one keyword. Returns top and rising
    searches with growth, breakout flags, title angles and question-shaped queries;
    suspect or off-topic items are marked. Use related_topics for Knowledge-Graph
    themes, suggest_keywords to disambiguate a term, mine_questions for broader
    Autocomplete FAQ mining, and discover_topics for ranked multi-seed ideation.
    Values are relative, not absolute search volume; validate finalists with
    interest_over_time."""
    return _tool(tools.related_queries)(keyword, timeframe, geo, category, gprop, limit)


@server.tool(title="Related topics", annotations=_NETWORK)
def related_topics(
    keyword: str,
    timeframe: str = "today 3-m",
    geo: str = "",
    category: int = 0,
    gprop: str = "",
    limit: int = 25,
) -> dict[str, Any]:
    """Top and rising Knowledge-Graph topics related to a keyword. Google often
    returns nothing here; if available=false fall back to related_queries."""
    return _tool(tools.related_topics)(keyword, timeframe, geo, category, gprop, limit)


@server.tool(title="Interest by region", annotations=_NETWORK)
def interest_by_region(
    keywords: list[str],
    timeframe: str = "today 12-m",
    geo: str = "",
    resolution: str = "COUNTRY",
    category: int = 0,
    gprop: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """Where a keyword is searched most. resolution: COUNTRY (geo='' only), REGION
    (states/provinces within geo), CITY and DMA (US metro areas; geo='US' or worldwide only).
    Non-US countries support REGION only."""
    return _tool(tools.interest_by_region)(
        keywords, timeframe, geo, resolution, category, gprop, limit
    )


@server.tool(title="Suggest entities", annotations=_NETWORK)
def suggest_keywords(keyword: str, geo: str = "") -> dict[str, Any]:
    """Google's entity suggestions for a keyword (title, type, mid). Use to
    disambiguate ambiguous terms or find the canonical topic id. geo ('' = worldwide,
    'BR', 'DE' ...) sets the language of the lookup and of the titles and types."""
    return _tool(tools.suggest_keywords)(keyword, geo)


@server.tool(title="Trending now", annotations=_NETWORK)
def trending_now(geo: str = "US", max_articles: int = 3, topic_filter: str = "") -> dict[str, Any]:
    """Real-time trending searches (last ~24h) for a country or US state, with
    approximate traffic and linked news headlines. Good for newsjacking. topic_filter
    keeps only trends whose title or headlines contain every word given (e.g.
    'coffee'); the full feed is still fetched and cached once."""
    return _tool(tools.trending_now)(geo, max_articles, topic_filter)


@server.tool(title="List categories", annotations=_NETWORK)
def list_categories(search: str = "", limit: int = 50) -> dict[str, Any]:
    """Browse/search Google Trends category ids (e.g. 'coffee' -> Food & Drink >
    Coffee & Tea). Pass the id as `category` to other tools to narrow results."""
    return _tool(tools.list_categories)(search, limit)


@server.tool(title="Discover topics", annotations=_NETWORK)
def discover_topics(
    seed_keywords: list[str],
    geo: str = "",
    timeframe: str = "today 3-m",
    category: int = 0,
    gprop: str = "",
    max_per_seed: int = 15,
    site_queries: list[str] | None = None,
    exclude_covered: bool = False,
) -> dict[str, Any]:
    """One-shot topic discovery for blog ideation. For 1-5 seed keywords, pulls
    12-month trend context (direction, direction_now, growth_3m) plus rising/top
    related queries, de-duplicates and ranks candidates as breakout > rising >
    evergreen, each tagged with a title `angle` and an explainable `score`.
    `questions` collects question-shaped searches across seeds; `suspect` lists
    spam-like rising queries kept out of the ranking. site_queries = queries the
    site already ranks for (fill from a Search Console MCP or page titles): each topic
    then gets coverage covered / partial / gap, and exclude_covered drops the covered
    ones. Partial failures are reported per seed in `errors` instead of failing the
    call. A seed report with 'ambiguous' names several Google entities (e.g. Apple
    the company vs the fruit): ask the user before writing, or re-run with the right
    mid. Rising topics have no popularity figure (Google reports growth, not size):
    check the one you pick with validate_topic. First call of a session: start with
    1-2 seeds to avoid a 429."""
    return _tool(_discover_topics)(
        seed_keywords, geo, timeframe, category, gprop, max_per_seed, site_queries, exclude_covered
    )


@server.tool(title="Mine questions", annotations=_NETWORK)
def mine_questions(seed: str, geo: str = "", limit: int = 30) -> dict[str, Any]:
    """Long-tail questions people type about a seed, from Google Autocomplete
    ('how to', 'why', 'what is', 'vs' ... expansions; localised prefixes for
    pt/es/fr/de/it/pl/nl follow geo's language, see prefix_language), de-duplicated
    and tagged with a title angle. Feeds FAQ sections and answer-engine (AEO)
    content. Up to ~16 throttled requests per call; results cached 24 h. limit: 1-100."""
    return _tool(tools.mine_questions)(seed, geo, limit)


@server.tool(title="AEO opportunities", annotations=_NETWORK)
def aeo_opportunities(
    seeds: list[str],
    geo: str = "",
    timeframe: str = "today 3-m",
    limit: int = 10,
    site_queries: list[str] | None = None,
    exclude_covered: bool = False,
) -> dict[str, Any]:
    """AEO opportunity finder. For 1-5 seeds: question-shaped searches (Trends + a
    capped Autocomplete pass) clustered by seed and title angle, each scored with
    the seed's recent trend (direction_now over 12 months, growth_3m), Google News
    coverage (who to quote / pitch), Wikipedia presence, the site's own coverage and
    the evidence type that makes the answer citable (score_breakdown explains every
    point). site_queries = queries the site already ranks for (fill from a Search
    Console MCP or page titles); clusters then carry coverage covered / partial / gap
    and exclude_covered drops covered ones. Spam-like rising queries are ignored.
    Up to 1 + 11 requests per seed; partial failures per source in `errors`. A seed
    report with 'ambiguous' names several Google entities (e.g. Apple the company vs
    the fruit): ask the user before writing, then re-run with a more specific phrase
    (a mid only works for Google Trends, not for News / Wikipedia / Autocomplete).
    limit: clusters (1-25)."""
    return _tool(_aeo_opportunities)(seeds, geo, timeframe, limit, site_queries, exclude_covered)


@server.tool(title="Validate a topic", annotations=_NETWORK)
def validate_topic(
    topic: Annotated[
        str,
        Field(description="Search phrase to validate (plain text, not a Google entity mid)."),
    ],
    geo: Annotated[
        str,
        Field(description="'' = worldwide; otherwise an ISO country ('US', 'BR') or region ('US-CA')."),
    ] = "",
    site_queries: Annotated[
        list[str] | None,
        Field(
            description=(
                "Optional queries the site already ranks for (e.g. from Search Console or page titles). "
                "When covered, verdict becomes update_existing instead of write_now / schedule."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Go / no-go for writing about ONE topic now, with the evidence behind it.
    verdict: write_now, schedule (seasonal: publish_by date), update_existing (the site
    already ranks for it), watch or skip, plus confidence, a one-sentence headline,
    reasons and next_step. Evidence: the 12-month lifecycle stage, five years of
    seasonality (a seasonal topic follows the calendar, whatever the 12-month curve
    says), YouTube search, Google News, Wikipedia attention, Hacker News discussion and,
    with site_queries (what the site already ranks for), the site's coverage.
    verdict is null with a verdict_reason when Google refuses a trend request (retry)
    or the phrase is too small to measure (no data or scattered weeks; not a no:
    validate the broader head term). evidence.web.thin_data = a noisy, low-volume
    series: never a skip, confidence low.
    5 Google requests per uncached call: use it on the one or two topics you intend to
    write and shortlist with compare_keywords. Search text only, not an entity mid."""
    return _tool(_validate_topic)(topic, geo, site_queries)


@server.tool(title="News coverage", annotations=_NETWORK)
def news_coverage(topic: str, geo: str = "US", limit: int = 10) -> dict[str, Any]:
    """Who is covering a topic in Google News: recent headlines, a publisher
    frequency table (mention / pitch targets) and a recency histogram with a
    coverage label. One request, cached 15 min. limit = headlines returned (1-50)."""
    return _tool(tools.news_coverage)(topic, geo, limit)


@server.tool(title="Wikipedia attention", annotations=_NETWORK)
def wiki_attention(topic: str, lang: str = "en", days: int = 30) -> dict[str, Any]:
    """Does Wikipedia have an exact-title article for a topic, and is attention growing?
    Exact article (title, encoded URL, wordcount), daily pageviews for `days` (7-90)
    with direction / growth / insight, or has_article=false with a related_article
    suggestion (when search finds a different title); verify gaps before citing.
    lang = Wikipedia edition ('en', 'pt', 'de'). Own rate lane; cached 24 h."""
    return _tool(tools.wiki_attention)(topic, lang, days)


@server.tool(title="What changed", annotations=_NETWORK)
def what_changed(seeds: list[str], geo: str = "", since_days: int = 7) -> dict[str, Any]:
    """What changed for 1-5 seeds since the last snapshot at least since_days (1-90)
    old: new_breakouts and promoted (action: investigate now), new_rising (consider),
    cooled / dropped queries (review: verify with interest_over_time before retiring,
    or refresh existing post), rank_moves, a direction_flip on direction_now and a
    lifecycle_change (stage then vs now; null when either snapshot has none).
    Leaving Google's relative list is not proof of falling demand. Refreshes current
    data first (1 + N requests, cached), then compares complete snapshots from the
    local observation archive, which fills up as any tool fetches fresh data. No
    snapshot old enough -> compares with the oldest available (baseline_note gives its
    real age); first run -> first_seen lists the current breakouts and rising queries
    ('no history yet') plus the date to rerun."""
    return _tool(tools.what_changed)(seeds, geo, since_days)


@server.tool(title="Trend history", annotations=_LOCAL)
def trend_history(keyword: str, geo: str = "", days: int = 90) -> dict[str, Any]:
    """Local archive of what the tools have seen about a keyword (as a seed or as a
    related query under other seeds) in the last `days` (1-365): first_seen /
    last_seen, breakout_episodes (separate breakout runs; >= 3 = recurring, durable
    page) vs breakout_observations (polling count), direction_timeline per timeframe,
    lifecycle_now (the latest recorded stage) and seen_under_seeds. Free: makes no
    network requests."""
    return _tool(tools.trend_history)(keyword, geo, days)


@server.tool(title="Recurring topics", annotations=_LOCAL)
def recurring_topics(
    geo: str = "",
    days: int = 90,
    min_episodes: int = 3,
    seeds: list[str] | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Topics that broke out again and again (local archive, last `days` 1-365):
    each with episodes (separate breakout runs under other seeds; runs that overlap
    or restart within 7 days, under any seed, count once), first/last breakout, the
    seeds it appeared under and an action (one durable page, refreshed at each
    spike). min_episodes 2-10 (default 3); seeds
    (optional, up to 5) limits the scan. coverage_days + note when the archive is
    younger than the window. Free: makes no network requests."""
    return _tool(tools.recurring_topics)(geo, days, min_episodes, seeds, limit)


@server.tool(title="Seasonality", annotations=_NETWORK)
def seasonality(keyword: str, geo: str = "") -> dict[str, Any]:
    """When demand for a keyword peaks each year (5-year weekly data): monthly_index,
    peak_months, seasonal_strength, next_peak and publish_by (6 weeks before the
    peak), with a plain-English insight. One request; seasonal=null with a reason
    when fewer than 3 full years exist."""
    return _tool(tools.seasonality)(keyword, geo)


@server.tool(title="Compare channels", annotations=_NETWORK)
def compare_channels(keyword: str, geo: str = "", timeframe: str = "today 12-m") -> dict[str, Any]:
    """Which Google property a topic grows on: web, youtube, news, images, shopping,
    each with direction / direction_now / growth_3m, plus fastest_channel and a
    format_hint (video tutorial, buying guide, newsjacking piece ...). 5 requests
    (web first; the rest are `skipped` on a 429). Channels are separate 0-100 scales:
    compare growth, never means."""
    return _tool(tools.compare_channels)(keyword, geo, timeframe)


@server.tool(title="Server status", annotations=_LOCAL)
def trendzeist_status() -> dict[str, Any]:
    """Health of every data source (google_trends, google_autocomplete, google_news,
    wikipedia, hacker_news: live / error / idle with the last error), cache usage,
    observation archive (rows, dates, last_error), effective settings and
    known_source_shifts (weeks of known Google sampling changes). Free: makes no
    network requests."""
    return _tool(tools.trendzeist_status)()


@server.prompt()
def blog_ideas_from_trends(topic: str, audience: str = "general readers", geo: str = "") -> str:
    """Guided workflow: turn Google Trends data into a prioritised list of blog post ideas."""
    where = geo or "worldwide"
    return (
        f"You are a content strategist. Goal: propose 8-12 blog post ideas about "
        f"'{topic}' for {audience} (market: {where}).\n\n"
        "Steps:\n"
        f"1. Call discover_topics with seed_keywords derived from '{topic}' (1-5 seeds, "
        f"geo='{geo}', timeframe='today 3-m'). Note each topic's angle and the "
        "`questions` list.\n"
        "2. Pick the most promising breakout/rising topics plus 2-3 evergreen ones; "
        "aim for a mix of angles (how-to, comparison, listicle, definition, verdict, news).\n"
        f"3. Call mine_questions on the 1-2 strongest seeds (geo='{geo}') to collect "
        "FAQ / answer-engine questions for each idea.\n"
        "4. Shortlist 3-5 finalists with compare_keywords (timeframe 'today 12-m', one "
        "request); use each row's lifecycle stage and the insight and growth figures rather "
        "than computing numbers yourself. Then call validate_topic on the one or two ideas "
        f"you would write first (geo='{geo}', 5 Google requests each): follow its verdict, "
        "quote its headline and take the publish timing from it.\n"
        "5. Optionally call trending_now for newsjacking, or rerun related_queries "
        "with gprop='news' / 'youtube' to see what outlets and video audiences cover.\n\n"
        "Output: for each idea give a working title, its angle, the search keyword it "
        "targets, 2-3 questions the post should answer, the trend signal "
        "(breakout/rising/evergreen with numbers), suggested publish timing, and a "
        "one-line rationale. Rank by opportunity. Be explicit when data was "
        "unavailable rather than guessing."
    )


@server.prompt()
def answer_brief(question: str, geo: str = "") -> str:
    """Citable-answer brief for one question: direct answer, statistic, quote, sources, FAQ, schema (GEO structure)."""
    angle = fmt.classify_angle(question) or "how-to"
    hints = fmt.citability_hints(angle)
    where = geo or "worldwide"
    news_geo = geo or "US"
    return (
        f"You are writing the answer that answer engines will cite for: '{question}' "
        f"(market: {where}; angle: {angle}).\n\n"
        "Research (few calls, reuse results):\n"
        f"1. mine_questions(seed=<the 2-3 word topic inside the question>, geo='{geo}', limit=15) "
        "to confirm the phrasing people use and collect 3 FAQ follow-ups.\n"
        f"2. news_coverage(topic=<same>, geo='{news_geo}') to take one dated headline and "
        "publisher to quote, and to see who covers the topic.\n"
        "3. wiki_attention(topic=<same>) - if has_article, cite the exact-title article "
        "as a definition anchor; otherwise verify the related hit or possible gap.\n"
        "4. Optional: interest_over_time([<topic>], 'today 12-m') for a growth statistic; use "
        "the summary's insight sentence verbatim.\n\n"
        "Write, in this order:\n"
        "- Direct answer: 40-60 words; the first sentence answers the question outright.\n"
        f"- Evidence for a {angle} answer: {', '.join(hints['evidence'])}. "
        f"Structure: {hints['structure']}.\n"
        "- One statistic with its source and date.\n"
        "- One quotation (expert, publisher or primary source) with attribution.\n"
        f"- Sources to cite (3-5): {hints['cite']}.\n"
        "- FAQ: 3 follow-up questions from mine_questions, each answered in 1-2 sentences.\n"
        "- Schema: the FAQPage (and HowTo, if there are steps) JSON-LD fields to add.\n\n"
        "Rules: never invent statistics or quotes - if research returned none, say exactly what "
        "to look up. Plain, fluent language; no keyword stuffing (it does not help answer engines)."
    )


@server.prompt()
def content_brief(topic: str, audience: str = "general readers", geo: str = "") -> str:
    """Full content brief for a topic: titles, H2 outline, FAQ, regions, evidence checklist, publishers to pitch."""
    where = geo or "worldwide"
    news_geo = geo or "US"
    resolution = "COUNTRY" if not geo else "REGION"
    return (
        f"You are a content strategist preparing a brief on '{topic}' for {audience} "
        f"(market: {where}).\n\n"
        "Research:\n"
        f"1. discover_topics(seed_keywords=[1-3 seeds from '{topic}'], geo='{geo}', "
        "timeframe='today 3-m'): the ranked topics become H2 candidates; note angle and signal.\n"
        f"2. mine_questions(seed=<strongest seed>, geo='{geo}', limit=20): FAQ candidates.\n"
        f"3. interest_by_region([<strongest seed>], geo='{geo}', resolution='{resolution}'): "
        "where demand lives.\n"
        f"4. news_coverage(topic=<strongest seed>, geo='{news_geo}'): publishers to quote or "
        "pitch, and a dated headline if the angle is news.\n"
        "5. wiki_attention(topic=<strongest seed>): cite a confirmed article, or verify "
        "a related hit or possible gap.\n"
        "6. Validate the 2-3 headline angles with compare_keywords (timeframe 'today 12-m'); "
        "quote the insight sentences rather than computing numbers. Then "
        f"validate_topic(topic=<the headline term>, geo='{geo}') for the go / no-go and the "
        "publish timing (a seasonal topic gets a publish_by date); if the verdict is null, "
        "say why instead of guessing.\n\n"
        "Output:\n"
        "- 3 title options, each with its angle and the keyword it targets.\n"
        "- H2 outline (6-10 sections) built from the discovered topics, ordered breakout > "
        "rising > evergreen, one line on what each section must answer.\n"
        "- FAQ block: 5-8 questions from mine_questions with one-sentence answers to draft.\n"
        "- Evidence checklist per angle (steps + numbers for how-to, table + quotes for "
        "comparison, cited definition for definition, dated publisher quotes for news).\n"
        "- Target regions and the language to write in.\n"
        "- Publishers / outlets to quote or pitch, from news_coverage.\n"
        "- Publish timing from the trend signals, and what data was unavailable."
    )


@server.prompt()
def weekly_review(seeds: str, geo: str = "", site_queries: str = "") -> str:
    """Weekly content meeting: what changed, what is seasonal, which format, what to publish / refresh / retire."""
    seed_list = [s.strip() for s in seeds.split(",") if s.strip()]
    seeds_repr = ", ".join(f"'{s}'" for s in seed_list) or "'<seed>'"
    where = geo or "worldwide"
    site_line = (
        f"site_queries=[{site_queries}]"
        if site_queries.strip()
        else "site_queries=[] (ask for the Search Console query list, or page titles, if available)"
    )
    return (
        f"You are running the weekly content review for seeds [{seeds_repr}] (market: {where}).\n\n"
        "Research, in this order (stop and report if a tool returns a 429):\n"
        f"1. what_changed(seeds=[{seeds_repr}], geo='{geo}', since_days=7). For each seed read "
        "new_breakouts and promoted (action: investigate now), new_rising (consider), "
        "cooled / dropped (action starts with 'review:' or is 'refresh existing post'), "
        "rank_moves, direction_flip and lifecycle_change. First run (seed has first_run: true): treat its "
        "first_seen items as the current state to investigate, say the week-over-week review "
        "starts on the rerun date in reason, and do not call anything new or dropped. If a seed "
        "has baseline_note, quote the real snapshot age instead of 'last week'. If a seed's "
        "reason says Google returned nothing, report that, do not infer drops.\n"
        "2. For every 'review:' item you intend to retire: interest_over_time([<item>], "
        "'today 12-m'). Retire only if direction_now is falling; otherwise it is a refresh. "
        "If the result has a level_shift warning, the step is a data artifact until proven "
        "otherwise: judge the curve after the step, not growth_3m.\n"
        "3. For each new breakout or rising item that looks evergreen (a how-to, a product "
        "or a recurring event rather than a one-off headline): seasonality(keyword=<item>, "
        f"geo='{geo}'). Note peak_months, publish_by, in_peak_now and the insight.\n"
        f"4. For the top 3 items by opportunity: compare_channels(keyword=<item>, geo='{geo}'). "
        "Use format_hint only when momentum is 'growing'; 'all_declining' is a refresh signal.\n"
        f"5. aeo_opportunities(seeds=[{seeds_repr}], geo='{geo}', {site_line}). Prefer clusters "
        "with coverage 'gap'; 'partial' clusters still contain unanswered questions (see "
        "coverage_counts); only fully 'covered' clusters are refresh candidates. Quote "
        "score_breakdown reasons, not the raw number. If a seed report has 'ambiguous', "
        "stop and ask which entity is meant before planning anything for that seed.\n"
        f"6. recurring_topics(geo='{geo}', days=90) (free, archive only): every topic listed "
        "deserves one durable page refreshed at each spike, not another post; episode "
        "counts are a lower bound (see coverage_days / note). Optional: "
        "trend_history(keyword=<item>) for a single item that looks familiar "
        "(breakout_observations is just how often it was polled).\n\n"
        "Output a prioritised list with four sections: PUBLISH NOW (new breakouts, rising items "
        "inside their publish window), PLAN FOR <date> (seasonal items: publish_by date, peak "
        "month), REFRESH (covered clusters, cooled queries, rank drops on topics the site "
        "already ranks for), RETIRE (only items confirmed falling in step 2). For every item give: working "
        "title, target keyword, format (from format_hint or the angle), evidence type "
        "(how-to: steps + numbers; comparison: table + quotes; definition: cited definition; "
        "news: dated publisher quotes), the signal that put it there (quote the tool's "
        "insight or action verbatim), and the date. Say explicitly what the archive could "
        "not answer yet (no baseline) instead of guessing. Decide on direction_now, never on "
        "direction alone, and ignore anything listed under suspect."
    )


def main() -> None:
    """Run the server over stdio."""
    server.run(transport="stdio")


if __name__ == "__main__":
    main()

