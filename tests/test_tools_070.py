"""0.7.0 tools against the fake hub: lifecycle surfaces, per-geo entity lookup,
validate_topic, tool annotations, rising-topic popularity wording, Hacker News."""

import asyncio
import datetime as dt
import json
from unittest.mock import patch

import pandas as pd
import pytest

from trendzeist_mcp import formatters as fmt
from trendzeist_mcp import server, tools
from trendzeist_mcp.aeo import aeo_opportunities
from trendzeist_mcp.client import Settings, TrendsError
from trendzeist_mcp.discovery import discover_topics
from trendzeist_mcp.validation import ValidationError
from trendzeist_mcp.verdict import validate_topic

from test_tools import AeoClient, FakeClient
from test_tools_050 import ArchiveClient, _seed_archive, _ts
from test_tools_060 import AmbiguousAeoClient, AmbiguousClient


# ---- Lifecycle in rows, blocks and the archive (spec §3.3) ----------------------------


def _trend(archive, seed, days_ago, stage=None, direction_now="stable"):
    summary = {"available": True, "direction": "stable", "direction_now": direction_now, "growth_3m": 1.0}
    if stage:
        summary["lifecycle"] = {"stage": stage, "action": "x"}
    with patch("trendzeist_mcp.archive._now", return_value=_ts(days_ago)):
        archive.record_trend(seed, "", "today 12-m", summary)


def test_compare_rows_and_aeo_trend_block_carry_the_stage():
    rows = tools.compare_keywords(FakeClient(), ["a", "b"])["ranking"]
    assert rows and all(r["lifecycle"] in fmt.LIFECYCLE_STAGES for r in rows)
    opp = aeo_opportunities(AeoClient(), ["espresso"])["opportunities"][0]
    assert opp["trend"]["lifecycle"] in fmt.LIFECYCLE_STAGES
    assert tools.trend_block({"available": False}) == {"available": False}


def test_trend_history_reports_lifecycle_now(tmp_path):
    c = ArchiveClient(tmp_path)
    _trend(c.archive, "espresso", 20, "accelerating")
    _trend(c.archive, "espresso", 2, "peaking")
    out = tools.trend_history(c, "espresso")
    assert out["lifecycle_now"]["stage"] == "peaking" and out["lifecycle_now"]["date"]
    assert [d["lifecycle"] for d in out["direction_timeline"]["today 12-m"]] == ["accelerating", "peaking"]


def test_trend_history_without_a_stage_reports_none(tmp_path):
    c = ArchiveClient(tmp_path)
    _trend(c.archive, "espresso", 5)  # written before 0.7.0: no lifecycle row
    out = tools.trend_history(c, "espresso")
    assert out["available"] is True and out["lifecycle_now"] is None


def test_what_changed_reports_a_stage_change_but_never_invents_one(tmp_path):
    c = ArchiveClient(tmp_path)
    _seed_archive(c.archive, "espresso", "", 10, top=[], rising=[("espresso machine", "rising")])
    _trend(c.archive, "espresso", 10, "accelerating")
    seed = tools.what_changed(c, ["espresso"], since_days=7)["seeds"][0]
    # The fake's 12-point series is too short for a stage, so today's label is "unknown".
    assert seed["lifecycle_change"] == {"from": "accelerating", "to": "unknown"}
    c2 = ArchiveClient(tmp_path / "b")
    _seed_archive(c2.archive, "espresso", "", 10, top=[], rising=[("espresso machine", "rising")])
    _trend(c2.archive, "espresso", 10)  # pre-0.7 baseline: no lifecycle row
    seed2 = tools.what_changed(c2, ["espresso"], since_days=7)["seeds"][0]
    assert "direction_flip" in seed2 and seed2["lifecycle_change"] is None


# ---- Entity lookup in the market's language (spec §7) --------------------------------


def test_ambiguity_lookup_passes_geo_and_has_no_language_note():
    c = AmbiguousClient()
    out = discover_topics(c, ["café"], geo="BR")
    assert ("sugg_geo", "café", "BR") in c.calls and "ambiguity_note" not in out["seeds"][0]
    c = AmbiguousAeoClient()
    out = aeo_opportunities(c, ["café"], geo="BR")
    assert ("sugg_geo", "café", "BR") in c.calls and "ambiguity_note" not in out["seeds"][0]
    assert not hasattr(tools, "AMBIGUITY_HL_NOTE")


def test_suggest_keywords_reports_geo_and_language(monkeypatch):
    out = tools.suggest_keywords(FakeClient(), "café", "BR")
    assert out["geo"] == "BR" and out["hl"] == "pt-BR" and out["suggestions"]
    assert tools.suggest_keywords(FakeClient(), "café")["geo"] == "worldwide"
    monkeypatch.setattr(server, "_hub", FakeClient())
    res = asyncio.run(server.server.call_tool("suggest_keywords", {"keyword": "café", "geo": "BR"}))
    assert res.is_error is False and json.loads(res.content[0].text)["hl"] == "pt-BR"


# ---- validate_topic (spec §4) --------------------------------------------------------

TODAY = dt.date.today()
END = pd.Timestamp(TODAY) - pd.Timedelta(days=(TODAY.weekday() + 1) % 7)  # the last Sunday


def weekly(vals):
    return pd.Series(vals, index=pd.date_range(end=END, periods=len(vals), freq="W-SUN"), dtype=float)


GROWING = weekly([20 + i * 0.4 for i in range(26)] + [31 + i * 1.5 for i in range(26)])  # accelerating
FLAT_5Y = weekly([40, 42, 38, 41] * 65 + [40])  # no season


def seasonal_5y(months_ahead):
    """Five years with a one-month yearly peak ``months_ahead`` months after this month."""
    peak = (TODAY.month - 1 + months_ahead) % 12 + 1
    s = weekly([20.0] * 261)
    s[s.index.month == peak] = 100.0
    return s


class VerdictClient(FakeClient):
    """``series[(timeframe, gprop)]`` = Series | None (Google has no data) | Exception (raised)."""

    def __init__(self, series=None, **kw):
        super().__init__(**kw)
        self.series = {
            ("today 12-m", ""): GROWING,
            ("today 5-y", ""): FLAT_5Y,
            ("today 12-m", "youtube"): GROWING,
        }
        self.series.update(series or {})

    def interest_over_time(self, keywords, tf, geo, cat, gprop):
        self.calls.append(("iot", tf, gprop))
        s = self.series.get((tf, gprop))
        if isinstance(s, Exception):
            raise s
        return None if s is None else pd.DataFrame({keywords[0]: s})

    def suggestions(self, kw, geo=""):
        self.calls.append(("sugg", kw, geo))
        return []


RATE = TrendsError("429", retryable=True, rate_limited=True)


def test_validate_topic_happy_path_and_budget():
    c = VerdictClient()
    out = validate_topic(c, "espresso machine")
    assert out["verdict"] == "write_now" and out["confidence"] in ("high", "medium")
    assert out["lifecycle"]["stage"] == "accelerating"
    assert out["headline"] and out["reasons"] and out["next_step"] and out["guidance"]
    assert set(out["evidence"]) == {"web", "seasonality", "youtube", "news", "wikipedia"}
    assert out["evidence"]["web"]["lifecycle"] == "accelerating"
    assert out["evidence"]["seasonality"]["seasonal"] is False
    assert "monthly_index" not in out["evidence"]["seasonality"]
    assert out["errors"] == [] and out["skipped"] == [] and "5 Google" in out["budget_note"]
    assert out["query"] == {
        "topic": "espresso machine", "geo": "worldwide", "hl": "en-US",
        "trend_timeframe": "today 12-m", "news_geo": "US", "wikipedia_lang": "en",
    }
    iot = [x for x in c.calls if x[0] == "iot"]
    assert iot == [("iot", "today 12-m", ""), ("iot", "today 5-y", ""), ("iot", "today 12-m", "youtube")]
    google = [x for x in c.calls if x[0] in ("iot", "news", "sugg")]
    assert len(google) == 5  # the whole Google budget of one uncached call
    json.dumps(out)


def test_seasonal_topic_is_scheduled_whatever_the_stage():
    out = validate_topic(VerdictClient({("today 5-y", ""): seasonal_5y(6)}), "espresso machine")
    season = out["evidence"]["seasonality"]
    assert out["lifecycle"]["stage"] == "accelerating"  # the 12-month label alone would say "write now"
    assert out["verdict"] == "schedule" and season["seasonal"] is True
    assert season["publish_by"] not in (None, "now") and season["publish_by"] in out["headline"]


def test_covered_topic_is_an_update():
    out = validate_topic(VerdictClient(), "espresso machine", site_queries=["espresso machine"])
    assert out["verdict"] == "update_existing"
    assert out["evidence"]["site"] == {"coverage": "covered", "matched": "espresso machine"}


@pytest.mark.parametrize("web", [None, weekly([0.0] * 52)], ids=["no data", "all zeros"])
def test_unmeasurable_topic_has_no_verdict(web):
    c = VerdictClient({("today 12-m", ""): web})
    out = validate_topic(c, "how to descale a moka pot gasket")
    assert out["verdict"] is None and out["confidence"] is None and "lifecycle" not in out
    assert "broader" in out["verdict_reason"] and out["reasons"] == []
    assert [x for x in c.calls if x[0] in ("iot", "sugg")] == [("iot", "today 12-m", "")]
    assert out["evidence"]["news"] and out["evidence"]["wikipedia"]
    assert out["evidence"]["seasonality"]["checked"] is False


@pytest.mark.parametrize("key", [("today 12-m", ""), ("today 5-y", "")], ids=["web trend", "five-year trend"])
def test_no_verdict_when_a_trend_request_is_refused(key):
    out = validate_topic(VerdictClient({key: RATE}), "espresso machine")
    assert out["verdict"] is None and "retry" in out["verdict_reason"].lower()
    assert out["evidence"]["wikipedia"] and "youtube" in out["skipped"]
    assert any(e["step"].startswith("interest_over_time:") for e in out["errors"])


def test_five_year_answer_without_data_means_seasonality_unknown():
    out = validate_topic(VerdictClient({("today 5-y", ""): None}), "espresso machine")
    assert out["verdict"] == "write_now" and out["evidence"]["seasonality"]["seasonal"] is None
    assert any("season" in r.lower() and "could not" in r for r in out["reasons"])


def test_rate_limit_on_news_keeps_the_verdict_at_low_confidence():
    class NewsDown(VerdictClient):
        def articles(self, query, geo):
            raise RATE

    out = validate_topic(NewsDown(), "espresso machine")
    assert out["verdict"] == "write_now" and out["confidence"] == "low"
    assert {"youtube", "entities"} <= set(out["skipped"]) and out["evidence"]["wikipedia"]
    assert out["evidence"]["news"] is None and "news" in out["corroboration"]["not_available"]


def test_ambiguous_topic_is_flagged_and_low_confidence():
    class Amb(VerdictClient):
        def suggestions(self, kw, geo=""):
            return [
                {"title": "Jaguar", "type": "Animal", "mid": "/m/1"},
                {"title": "Jaguar", "type": "Car brand", "mid": "/m/2"},
            ]

    out = validate_topic(Amb(), "jaguar")
    assert out["ambiguous"] and out["clarify"] and out["confidence"] == "low"
    assert "Confirm which" in out["headline"]


def test_entity_id_topic_is_rejected():
    with pytest.raises(ValidationError, match="search text"):
        validate_topic(VerdictClient(), "/m/0k8z")


def test_regional_geo_and_long_site_list():
    out = validate_topic(
        VerdictClient(), "espresso machine", geo="US-CA", site_queries=[f"q{i}" for i in range(600)]
    )
    assert out["query"]["geo"] == "US-CA" and out["query"]["news_geo"] == "US"
    assert "truncated" in out["note"] and out["evidence"]["site"]["coverage"] == "gap"


def test_validate_topic_through_the_server_wrapper(monkeypatch):
    monkeypatch.setattr(server, "_hub", VerdictClient())
    res = asyncio.run(server.server.call_tool("validate_topic", {"topic": "espresso machine"}))
    payload = json.loads(res.content[0].text)
    assert res.is_error is False and payload["verdict"] == "write_now" and payload["schema_version"] == 3
    with pytest.raises(Exception, match="search text"):
        asyncio.run(server.server.call_tool("validate_topic", {"topic": "/m/0k8z"}))


# ---- Tool annotations and titles (spec §8) -------------------------------------------

LOCAL_TOOLS = {"trend_history", "recurring_topics", "trendzeist_status"}


def test_every_tool_is_titled_and_read_only():
    listed = asyncio.run(server.server.list_tools())
    tools_listed = getattr(listed, "tools", listed)
    assert len(tools_listed) == 20
    for t in tools_listed:
        d = t.model_dump(by_alias=True, exclude_none=True)
        assert d.get("title"), d["name"]
        assert d["annotations"]["readOnlyHint"] is True, d["name"]
        assert d["annotations"]["openWorldHint"] is (d["name"] not in LOCAL_TOOLS), d["name"]
        assert "destructiveHint" not in d["annotations"], d["name"]


# ---- Why rising topics have no popularity figure (spec §9) ---------------------------


def test_rising_topics_explain_the_missing_popularity_once():
    out = discover_topics(FakeClient(), ["espresso"])
    assert "note" not in out  # said once in guidance, not as a per-call note
    assert "validate_topic" in out["guidance"] and "not its size" in out["guidance"]
    rising = next(t for t in out["topics"] if t["popularity"] is None)
    demand = rising["score_breakdown"]["demand"]
    assert "not its size" in demand["reason"] and demand["points"] == 5


# ---- Hacker News in validate_topic (spec §5) -----------------------------------------


class HnClient(VerdictClient):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.hackernews = self

    def stories(self, query, days=90):
        self.calls.append(("hn", query))
        story = {"title": "t", "points": 9, "comments": 1, "url": None, "date": "2026-11-01"}
        return {"total": 7, "window_days": 90, "stories": [story] * 5}


def test_hacker_news_supports_and_can_be_switched_off():
    out = validate_topic(HnClient(), "espresso machine")
    hn = out["evidence"]["hacker_news"]
    assert hn["stories"] == 7 and hn["window_days"] == 90 and len(hn["top"]) == 3
    assert "hacker_news" in out["corroboration"]["supporting"]
    assert any(r.startswith("Hacker News") for r in out["reasons"])
    off = HnClient()
    off.settings = Settings(min_interval=0, hn_enabled=False)
    out = validate_topic(off, "espresso machine")
    assert "hacker_news" not in out["evidence"] and ("hn", "espresso machine") not in off.calls


def test_hacker_news_failure_only_adds_an_error():
    class Down(HnClient):
        def stories(self, query, days=90):
            raise TrendsError("boom", retryable=True)

    out = validate_topic(Down(), "espresso machine")
    assert out["verdict"] == "write_now" and out["evidence"]["hacker_news"] is None
    assert any(e["step"] == "hacker_news" for e in out["errors"]) and out["skipped"] == []
    assert "hacker_news" in out["corroboration"]["not_available"]


# ---- Prompts, instructions and version (spec §12) ------------------------------------


def test_prompts_and_instructions_point_at_validate_topic():
    assert "validate_topic" in server.server.instructions
    assert "validate_topic" in server.blog_ideas_from_trends("coffee")
    assert "validate_topic" in server.content_brief("coffee")
    assert "lifecycle" in server.interest_over_time.__doc__
    assert "lifecycle" in server.compare_keywords.__doc__
    assert "lifecycle_now" in server.trend_history.__doc__
    assert "lifecycle_change" in server.what_changed.__doc__


def test_version_is_070():
    from trendzeist_mcp import __version__

    assert __version__ == "0.7.0" and tools.trendzeist_status(FakeClient())["version"] == "0.7.0"


# ---- Sparse series (final review C1) -------------------------------------------------


def _spike_series(indexes, n=52):
    vals = [0.0] * n
    for i in indexes:
        vals[i] = 100.0
    return weekly(vals)


@pytest.mark.parametrize(
    "indexes", [[20], [8, 15, 23, 34, 37, 38], [2, 16, 24, 26, 32, 48]], ids=["one spike", "six spikes", "six spread out"]
)
def test_scattered_spikes_are_unmeasurable_not_a_verdict(indexes):
    c = VerdictClient({("today 12-m", ""): _spike_series(indexes)})
    out = validate_topic(c, "a rare long-tail phrase")
    assert out["verdict"] is None and out["confidence"] is None
    assert "broader" in out["verdict_reason"] and "scattered" in out["verdict_reason"]
    assert [x for x in c.calls if x[0] == "iot"] == [("iot", "today 12-m", "")]  # no five-year or YouTube request


def test_thin_series_gets_a_cautious_verdict_never_a_skip():
    falling = [90 - i * 1.35 for i in range(52)]
    flicker = weekly([v if i % 5 else 0.0 for i, v in enumerate(falling)])
    out = validate_topic(VerdictClient({("today 12-m", ""): flicker}), "a thin topic")
    assert out["verdict"] == "watch" and out["confidence"] == "low"
    assert out["evidence"]["web"]["thin_data"] is True
    dense = validate_topic(VerdictClient({("today 12-m", ""): weekly(falling)}), "a real decline")
    assert dense["verdict"] == "skip" and "thin_data" not in dense["evidence"]["web"]


def test_dense_history_then_dead_is_still_a_skip():
    dead = weekly([60 - i * 2.8 for i in range(20)] + [0.0] * 32)
    out = validate_topic(VerdictClient({("today 12-m", ""): dead}), "last year's hype")
    assert out["lifecycle"]["stage"] == "dormant" and out["verdict"] == "skip"


# ---- Final review: one instruction per payload -----------------------------------------


def test_verdict_payload_carries_the_stage_without_a_second_instruction():
    out = validate_topic(VerdictClient({("today 5-y", ""): seasonal_5y(6)}), "espresso machine")
    # The 12-month stage alone would say "write now"; the verdict says schedule. Only one
    # of them may read as an instruction.
    assert out["verdict"] == "schedule" and out["lifecycle"] == {"stage": "accelerating"}


def test_a_spike_on_a_flat_topic_is_not_called_growth():
    spiky = [30.0] * 52
    spiky[42] = spiky[43] = 100.0  # a two-week spike that ended eight weeks ago
    out = validate_topic(VerdictClient({("today 12-m", ""): weekly(spiky)}), "espresso machine")
    assert out["lifecycle"]["stage"] == "evergreen" and "spike" in out["lifecycle"]["note"]
    assert "growing" not in out["headline"] and any("spike" in r for r in out["reasons"])


# ---- Final review, Important 3: behaviour the first test pass did not pin --------------


def test_a_failed_youtube_or_entity_lookup_alone_lowers_confidence():
    baseline = validate_topic(VerdictClient(), "espresso machine")
    assert baseline["confidence"] in ("medium", "high")
    plain = TrendsError("rejected", retryable=False)  # does not stop the remaining Google steps
    yt = validate_topic(VerdictClient({("today 12-m", "youtube"): plain}), "espresso machine")
    assert yt["verdict"] == "write_now" and yt["confidence"] == "low" and yt["skipped"] == []
    assert yt["evidence"]["youtube"] is None and yt["evidence"]["news"]

    class EntitiesDown(VerdictClient):
        def suggestions(self, kw, geo=""):
            raise plain

    ent = validate_topic(EntitiesDown(), "espresso machine")
    assert ent["verdict"] == "write_now" and ent["confidence"] == "low"
    assert any(e["step"] == "entities:espresso machine" for e in ent["errors"])


def test_skipped_steps_are_named_and_the_ambiguity_check_says_it_was_skipped():
    web_down = validate_topic(VerdictClient({("today 12-m", ""): RATE}), "espresso machine")
    assert web_down["skipped"] == ["seasonality", "news", "youtube", "entities"] and web_down["partial"]
    season_down = validate_topic(VerdictClient({("today 5-y", ""): RATE}), "espresso machine")
    assert season_down["skipped"] == ["news", "youtube", "entities"]
    assert "skipped" in season_down["ambiguity_note"]


def test_wikipedia_evidence_uses_the_recent_slope():
    out = validate_topic(VerdictClient(), "espresso machine")
    assert "direction_now" in out["evidence"]["wikipedia"]


def test_hacker_news_trouble_does_not_touch_confidence():
    class Down(HnClient):
        def stories(self, query, days=90):
            raise TrendsError("boom", retryable=True)

    assert validate_topic(Down(), "espresso machine")["confidence"] == validate_topic(VerdictClient(), "espresso machine")["confidence"]


def test_lifecycle_now_reads_the_twelve_month_series_only(tmp_path):
    c = ArchiveClient(tmp_path)
    _trend(c.archive, "espresso", 9, "accelerating")
    with patch("trendzeist_mcp.archive._now", return_value=_ts(1)):  # a newer five-year label must not win
        c.archive.record_trend("espresso", "", "today 5-y", {
            "available": True, "direction": "stable", "direction_now": "stable", "growth_3m": 1.0,
            "lifecycle": {"stage": "unknown", "action": "x"},
        })
    assert tools.trend_history(c, "espresso")["lifecycle_now"]["stage"] == "accelerating"


def test_ambiguity_is_found_in_the_market_language():
    class Brazil(FakeClient):
        """Entity titles come back in the language of the geo, as Google does."""

        def suggestions(self, kw, geo=""):
            if geo == "BR":
                return [
                    {"title": "Maçã", "type": "Fruta", "mid": "/m/1"},
                    {"title": "Maçã", "type": "Empresa de tecnologia", "mid": "/m/2"},
                ]
            return [{"title": "Apple", "type": "Technology company", "mid": "/m/2"}]

    assert discover_topics(Brazil(), ["maçã"], geo="BR")["ambiguous_seeds"] == ["maçã"]
    assert "ambiguous_seeds" not in discover_topics(Brazil(), ["maçã"], geo="US")


def test_a_coarse_low_count_series_never_gets_a_confident_skip():
    # Every value a multiple of ten: about ten searches in the busiest week. The last quarter
    # happens to be lower; that is as likely chance as decline.
    high = [60, 70, 50, 80, 60, 70, 90, 60, 50, 70, 60, 80, 70] * 3
    low = [40, 50, 40, 40, 50, 40, 30, 40, 50, 40, 40, 50, 40]
    out = validate_topic(VerdictClient({("today 12-m", ""): weekly(high + low)}), "a small topic")
    assert out["lifecycle"]["stage"] == "declining"
    assert out["verdict"] == "watch" and out["confidence"] == "low" and out["evidence"]["web"]["thin_data"] is True


def test_partial_current_week_does_not_mark_a_fresh_topic_unmeasurable():
    # 3 complete non-zero weeks + an incomplete current week (isPartial=True) at 0.
    class PartialFresh(VerdictClient):
        def interest_over_time(self, keywords, tf, geo, cat, gprop):
            self.calls.append(("iot", tf, gprop))
            if (tf, gprop) == ("today 12-m", ""):
                idx = pd.date_range(end=END, periods=53, freq="W-SUN")
                return pd.DataFrame(
                    {
                        keywords[0]: [0.0] * 49 + [20.0, 50.0, 100.0, 0.0],
                        "isPartial": [False] * 52 + [True],
                    },
                    index=idx,
                )
            return super().interest_over_time(keywords, tf, geo, cat, gprop)

    out = validate_topic(PartialFresh(), "brand new tool")
    assert out["verdict"] is not None and out["lifecycle"]["stage"] == "emerging"


def test_non_retryable_web_error_does_not_mark_unrelated_steps_skipped():
    plain = TrendsError("rejected", retryable=False)
    out = validate_topic(VerdictClient({("today 12-m", ""): plain}), "espresso machine")
    assert out["verdict"] is None and out["skipped"] == [] and "partial" not in out
    assert "Check errors" in out["verdict_reason"] and out["evidence"]["news"] is not None


def test_retry_hint_uses_news_cooldown_when_news_rate_limits():
    from trendzeist_mcp.sources import Hub
    from trendzeist_mcp.verdict import _retry_hint

    hub = Hub(Settings(min_interval=0, wiki_min_interval=0), cache_dir=None)
    hub.news._enter_cooldown(240)
    assert "240 s" in _retry_hint(hub)


def test_stale_trend_cache_lowers_validate_topic_confidence():
    from trendzeist_mcp.sources import Hub

    hub = Hub(
        Settings(min_interval=0, wiki_min_interval=0, cooldown=60, stale_fallback=True, hn_enabled=False),
        cache_dir=None,
    )
    hub.trends._enter_cooldown(60)
    for tf, s in (("today 12-m", GROWING), ("today 5-y", FLAT_5Y)):
        k = hub.trends._explore_key("iot", kw=["espresso machine"], tf=tf, geo="", cat=0, gprop="")
        hub.cache.set(k, pd.DataFrame({"espresso machine": s}), ttl=-1)
    k_yt = hub.trends._explore_key("iot", kw=["espresso machine"], tf="today 12-m", geo="", cat=0, gprop="youtube")
    hub.cache.set(k_yt, pd.DataFrame({"espresso machine": GROWING}), ttl=60)
    k_sugg = f'sugg:{{"hl": "en-US", "kw": "espresso machine"}}'
    hub.cache.set(k_sugg, [], ttl=60)
    with patch.object(hub.news, "articles", return_value=[]), patch.object(
        hub.wikipedia, "search", return_value={"found": False}
    ):
        hub.begin_call()
        out = validate_topic(hub, "espresso machine")
    assert out["verdict"] == "write_now" and out["confidence"] == "low"
    assert any("expired cache" in r for r in out["reasons"])


def test_trend_block_keeps_lifecycle_note_and_caveat():
    block = tools.trend_block(
        {
            "available": True,
            "direction": "falling",
            "direction_now": "falling",
            "growth_3m": -40.0,
            "insight": "fell",
            "lifecycle": {"stage": "declining", "action": "x", "caveat": "sampling change", "note": "spike"},
        }
    )
    assert block["lifecycle"] == "declining"
    assert block["lifecycle_caveat"] == "sampling change"
    assert block["lifecycle_note"] == "spike"
