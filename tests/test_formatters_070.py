"""0.7.0 pure rules: known source shifts, lifecycle stages, topic verdicts."""

import json

import numpy as np
import pandas as pd
import pytest

from trendzeist_mcp import formatters as fmt
from trendzeist_mcp import tools

from test_tools import FakeClient


def _ramp(a, b, n):
    return [round(a + (b - a) * i / (n - 1), 2) for i in range(n)]


IDX = pd.date_range("2025-11-02", periods=53, freq="W-SUN")  # index 36 = 2026-07-12
# Grew in February, stepped back down to an earlier level on 2026-07-12.
WP = [30] * 14 + _ramp(55, 73, 22) + [44] * 5 + _ramp(44, 46, 12)


def _iot(vals, name="kw", idx=IDX):
    return fmt.interest_over_time(pd.DataFrame({name: vals}, index=idx), [name])


# ---- Known source shifts (spec §6) ---------------------------------------------------


def test_known_shift_flags_a_single_series_step():
    out = _iot(WP, "wordpress mcp")
    jul = [w for w in out["warnings"] if w["date"] == "2026-07-12"]
    assert len(jul) == 1 and jul[0]["likely_artifact"] is True
    assert jul[0]["known_source_shift"] == "2026-07-12" and jul[0]["shared_by"] == ["wordpress mcp"]
    step = next(s for s in out["summary"]["wordpress mcp"]["level_shifts"] if s["date"] == "2026-07-12")
    assert step["known_source_shift"] == "2026-07-12" and "known" in step["warning"].lower()


def test_known_shift_needs_a_step_in_the_same_direction():
    assert _iot([50, 52, 48, 51] * 13 + [50])["warnings"] == []  # no step at all
    up = _iot([30] * 36 + [60] * 17)  # step UP on 2026-07-12
    assert up["warnings"], "the upward step itself is still reported"
    assert all("known_source_shift" not in w and not w["likely_artifact"] for w in up["warnings"])


def test_known_shift_survives_other_index_types():
    monthly = pd.date_range("2025-01-01", periods=30, freq="MS")
    out = _iot([60] * 19 + [36] * 11, idx=monthly)
    json.dumps(out)  # JSON-native, no exception
    plain = fmt.interest_over_time(pd.DataFrame({"kw": [60] * 30 + [36] * 23}), ["kw"])
    json.dumps(plain)
    assert plain["summary"]["kw"]["available"]
    assert all("known_source_shift" not in w for w in plain["warnings"])


def test_status_lists_known_source_shifts():
    shifts = tools.trendzeist_status(FakeClient())["known_source_shifts"]
    assert shifts[0]["date"] == "2026-07-12" and shifts[0]["direction"] == "down" and shifts[0]["note"]


# ---- Lifecycle stage (spec §3) -------------------------------------------------------


def L(a, b, k):
    return [float(x) for x in np.linspace(a, b, k).round(1)]


CASES = [
    ("emerging", [0.0] * 30 + L(2, 60, 22)),  # born late, still rising
    ("accelerating", [40.0] * 13 + [10.0] * 13 + [0.0] * 13 + L(5, 50, 13)),  # back from a zero quarter
    ("accelerating", L(20, 30, 26) + L(31, 70, 26)),  # established, growing fast
    ("accelerating", L(30, 35, 13) + L(35, 41, 13) + L(41, 47, 13) + L(47, 54, 13)),  # slower, still >= 10 %
    ("peaking", L(10, 60, 26) + [60.0, 61, 59, 60, 62, 60, 59, 61] * 3 + [60.0, 60]),  # rose, flat at the high
    ("evergreen", L(10, 90, 13) + L(90, 40, 13) + [40.0, 41, 39, 40] * 6 + [40.0, 40]),  # peaked mid-window
    ("evergreen", [50.0, 52, 48, 51, 49] * 10 + [50.0, 51]),  # flat all year
    ("evergreen", L(80, 40, 13) + [40.0, 41, 39, 40] * 9 + [40.0, 40, 41]),  # fell early, flat since
    ("declining", [13.0] * 17 + L(15, 90, 5) + L(88, 27, 30)),  # rose to a spring peak, sliding since
    ("declining", L(90, 20, 52)),  # long decline
    ("dormant", L(60, 5, 20) + [0.0] * 32),  # nothing in the last two quarters
]


@pytest.mark.parametrize("stage,vals", CASES)
def test_lifecycle_stage(stage, vals):
    out = fmt.lifecycle(vals, fmt._direction(vals), fmt._direction_now(vals), 364)
    assert out == {"stage": stage, "action": fmt.LIFECYCLE_ACTIONS[stage]}
    assert stage in fmt.LIFECYCLE_STAGES


def test_lifecycle_unknown_for_short_or_unlabelled_series():
    vals = L(10, 60, 13)
    assert fmt.lifecycle(vals, "rising", "rising", 91)["stage"] == "unknown"  # under 180 days
    assert fmt.lifecycle(vals, "rising", None, 364)["stage"] == "unknown"
    assert fmt.lifecycle(vals, "rising", "insufficient_data", 364)["stage"] == "unknown"
    assert fmt.lifecycle(vals, "rising", "rising", None)["stage"] == "unknown"  # no time index


def test_summary_carries_lifecycle_and_flattened_series_is_unknown():
    out = _iot(L(20, 30, 27) + L(31, 70, 26))
    assert out["summary"]["kw"]["lifecycle"]["stage"] == "accelerating"
    df = pd.DataFrame({"big": [60.0] * 53, "tiny": [0.0] * 40 + [1.0] * 13}, index=IDX)
    tiny = fmt.interest_over_time(df, ["big", "tiny"])["summary"]["tiny"]["lifecycle"]
    assert tiny["stage"] == "unknown" and "on its own" in tiny["action"]
    short = pd.date_range("2026-08-02", periods=13, freq="W-SUN")
    assert _iot(L(10, 60, 13), idx=short)["summary"]["kw"]["lifecycle"]["stage"] == "unknown"


def test_lifecycle_caveat_only_for_likely_artifacts():
    claude = [30] * 9 + _ramp(62, 67, 27) + _ramp(45, 38, 17)  # known step on 2026-07-12, in the recent window
    life = _iot(claude)["summary"]["kw"]["lifecycle"]
    assert "2026-07-12" in life["caveat"] and "sampling" in life["caveat"]
    old = pd.date_range("2024-01-07", periods=52, freq="W-SUN")  # own take-off, no known date in range
    took_off = _iot([10.0] * 30 + [40.0] * 22, idx=old)["summary"]["kw"]
    assert took_off["level_shifts"] and "caveat" not in took_off["lifecycle"]


# ---- Topic verdict (spec §4.3, §4.4) -------------------------------------------------


def _ev(**over):
    ev = {
        "web": {"direction": "rising", "direction_now": "rising", "growth_3m": 38.0, "insight": "i"},
        "seasonality": {"seasonal": False, "insight": "s"},
        "youtube": {"available": True, "direction_now": "stable", "growth_3m": 0.0},
        "news": {"articles_7d": 0, "articles_30d": 0, "coverage": "none", "top_publishers": []},
        "wikipedia": {"has_article": False, "title": None},
    }
    ev.update(over)
    return ev


def _v(stage, caveat=None, **kw):
    life = {"stage": stage, "action": fmt.LIFECYCLE_ACTIONS[stage]}
    caveat = kw.pop("caveat", caveat)
    if caveat:
        life["caveat"] = caveat
    flags = {k: kw.pop(k) for k in ("growth_12m", "ambiguous", "evidence_incomplete", "thin_data") if k in kw}
    return fmt.topic_verdict("x", life, _ev(**kw), **flags)


SEASON_LATER = {
    "seasonal": True, "peak_months": ["September"], "next_peak": "2027-09-01",
    "publish_by": "2027-07-21", "insight": "s",
}
SEASON_NOW = {**SEASON_LATER, "publish_by": "now"}
SEASON_IN_PEAK = {**SEASON_LATER, "in_peak_now": True}
FRESH_NEWS = {"articles_7d": 3, "articles_30d": 12, "coverage": "moderate", "top_publishers": ["A"]}
COVERED = {"coverage": "covered", "matched": "x guide"}
YT_UP = {"available": True, "direction_now": "rising", "growth_3m": 22.0}
YT_DOWN = {"available": True, "direction_now": "falling", "growth_3m": -40.0}


@pytest.mark.parametrize(
    "stage,over,verdict",
    [
        ("declining", {"seasonality": SEASON_NOW}, "write_now"),  # rule 1: inside the lead window
        ("dormant", {"seasonality": SEASON_IN_PEAK}, "write_now"),  # rule 1: the peak is now
        ("declining", {"seasonality": SEASON_NOW, "site": COVERED}, "update_existing"),
        ("declining", {"seasonality": SEASON_LATER}, "schedule"),  # rule 2: off-season dip
        ("accelerating", {"seasonality": SEASON_LATER}, "schedule"),  # just after the peak
        ("emerging", {"seasonality": SEASON_LATER}, "schedule"),  # no off-season interest
        ("evergreen", {"seasonality": SEASON_LATER, "site": COVERED}, "update_existing"),
        ("unknown", {}, "watch"),  # rule 3
        ("dormant", {}, "skip"),  # rule 4
        ("dormant", {"news": FRESH_NEWS}, "watch"),
        ("accelerating", {"site": COVERED}, "update_existing"),  # rule 5
        ("declining", {}, "skip"),  # rule 6
        ("emerging", {}, "watch"),  # rule 7: nothing corroborates
        ("emerging", {"news": FRESH_NEWS}, "write_now"),
        ("accelerating", {}, "write_now"),  # rule 8
        ("peaking", {}, "write_now"),
        ("evergreen", {}, "write_now"),
    ],
)
def test_verdict_rules(stage, over, verdict):
    out = _v(stage, **over)
    assert out["verdict"] == verdict and out["verdict"] in fmt.VERDICTS
    assert out["headline"] and out["reasons"] and out["next_step"]
    assert set(out["corroboration"]) == {"supporting", "contradicting", "not_available"}


def test_declining_with_artifact_caveat_is_watch():
    out = _v("declining", caveat="The step in the week of 2026-07-12 is likely a Google sampling change")
    assert out["verdict"] == "watch" and any("2026-07-12" in r for r in out["reasons"])


def test_schedule_names_the_publish_by_date():
    out = _v("declining", seasonality=SEASON_LATER)
    assert "2027-07-21" in out["headline"] and "2027-07-21" in out["next_step"]


def test_partial_coverage_keeps_the_verdict_and_names_the_page():
    out = _v("accelerating", site={"coverage": "partial", "matched": "x guide"})
    assert out["verdict"] == "write_now" and any("x guide" in r for r in out["reasons"])


def test_unknown_seasonality_is_said_in_the_reasons():
    out = _v("accelerating", seasonality={"seasonal": None, "reason": "Only 1 full year(s) of data"})
    assert out["verdict"] == "write_now" and any("season" in r.lower() for r in out["reasons"])


@pytest.mark.parametrize(
    "stage,over,confidence",
    [
        ("accelerating", {"youtube": YT_UP, "news": FRESH_NEWS}, "high"),
        ("accelerating", {"news": FRESH_NEWS}, "medium"),
        ("accelerating", {"youtube": YT_DOWN}, "low"),  # contradicts a go verdict
        ("accelerating", {"youtube": YT_UP, "news": FRESH_NEWS, "ambiguous": True}, "low"),  # caveat beats agreement
        ("accelerating", {"evidence_incomplete": True}, "low"),
        ("declining", {}, "high"),  # skip, nothing supports the topic
        ("declining", {"news": FRESH_NEWS}, "medium"),  # skip, but something still covers it
        ("unknown", {}, "medium"),  # watch
        ("declining", {"seasonality": SEASON_LATER, "youtube": YT_DOWN}, "medium"),  # off-season fall: no contradiction
        ("declining", {"seasonality": SEASON_LATER, "growth_12m": -30.0}, "low"),  # year-over-year drop: one level down
        ("declining", {"seasonality": SEASON_LATER, "growth_12m": -10.0}, "medium"),
    ],
)
def test_verdict_confidence(stage, over, confidence):
    assert _v(stage, **over)["confidence"] == confidence


def test_year_over_year_drop_is_named():
    out = _v("declining", seasonality=SEASON_LATER, growth_12m=-30.0)
    assert out["verdict"] == "schedule" and any("year" in r.lower() and "30" in r for r in out["reasons"])


def test_corroboration_lists_each_signal_once():
    hn = {"stories": 7, "window_days": 90, "top": []}
    c = fmt.corroboration(_ev(youtube=None, news=FRESH_NEWS, hacker_news=hn))
    assert c == {"supporting": ["news", "hacker_news"], "contradicting": [], "not_available": ["youtube"]}
    wiki_up = {"has_article": True, "title": "X", "direction": "rising", "daily_mean": 10.0}
    assert "wikipedia" in fmt.corroboration(_ev(wikipedia=wiki_up))["supporting"]
    quiet = fmt.corroboration(_ev(hacker_news={"stories": 2, "window_days": 90, "top": []}))
    assert "hacker_news" not in quiet["supporting"] + quiet["contradicting"] + quiet["not_available"]
    assert "hacker_news" not in str(fmt.corroboration(_ev()))  # only listed when the source is enabled
    assert fmt.corroboration(_ev(youtube=YT_DOWN))["contradicting"] == ["youtube"]
    assert fmt.corroboration(_ev(youtube=YT_DOWN, seasonality=SEASON_LATER))["contradicting"] == []
    assert fmt.corroboration(_ev(youtube={"available": False}))["not_available"] == ["youtube"]


# ---- Sparse series (final review C1): scattered zeros are reporting noise ------------


def _spikes(indexes, n=52):
    vals = [0.0] * n
    for i in indexes:
        vals[i] = 100.0
    return vals


FLICKER = [v if i % 5 else 0.0 for i, v in enumerate(L(90, 20, 52))]  # a decline with every fifth week at zero


@pytest.mark.parametrize(
    "vals,quality",
    [
        ([50.0] * 52, "ok"),
        (L(60, 5, 20) + [0.0] * 32, "ok"),  # a dense history, then dead: one quiet spell, not noise
        ([40.0] * 10 + [0.0] * 30 + [40.0] * 12, "ok"),  # an off-season: one quiet spell
        ([0.0] * 30 + L(2, 60, 22), "ok"),  # born late
        ([0.0] * 48 + [5.0, 20.0, 60.0, 100.0], "ok"),  # four weeks old and still there: fresh, not noise
        ([50.0, 52, 0.0, 51, 49] + [50.0] * 47, "ok"),  # a single stray zero
        (FLICKER, "thin"),
        ([float(v) for v in [60, 70, 50, 80, 60, 70, 90, 60, 50, 70, 60, 80, 70] * 4], "thin"),  # ten-point steps: few searches
        ([float(90 + i % 7) for i in range(52)], "ok"),  # a narrow band on a fine scale is high volume
        (_spikes([20]), "unmeasurable"),  # one week above the threshold
        (_spikes([8, 15, 23, 34, 37, 38]), "unmeasurable"),
        (_spikes([2, 16, 24, 26, 32, 48]), "unmeasurable"),
        ([30.0, 0.0] * 26, "unmeasurable"),  # every other week at zero
        ([0.0] * 52, "unmeasurable"),
    ],
)
def test_data_quality(vals, quality):
    assert fmt.data_quality(vals) == quality


def test_sparsity_ignores_the_single_longest_quiet_spell():
    flat = fmt.sparsity([50.0] * 52)
    assert flat == {"nonzero": 52, "scattered_zero_share": 0.0, "recent_run": 52, "coarse": False}
    off_season = fmt.sparsity([40.0] * 10 + [0.0] * 30 + [40.0] * 12)
    assert off_season == {"nonzero": 22, "scattered_zero_share": 0.0, "recent_run": 12, "coarse": False}
    six = fmt.sparsity(_spikes([8, 15, 23, 34, 37, 38]))
    assert six["nonzero"] == 6 and six["scattered_zero_share"] > 0.4 and six["recent_run"] == 0
    assert fmt.sparsity([0.0] * 52) == {"nonzero": 0, "scattered_zero_share": 0.0, "recent_run": 0, "coarse": False}


def test_coarse_values_mean_few_searches():
    # Google scales the busiest week to 100; when every value is a multiple of ten, the
    # busiest week had about ten searches and week-to-week moves are mostly chance.
    tens = [float(v) for v in [60, 70, 50, 80, 60, 70, 90, 60, 50, 70, 60, 80, 70] * 4]
    assert fmt.sparsity(tens)["coarse"] is True
    assert fmt.sparsity([float(90 + i % 7) for i in range(52)])["coarse"] is False
    assert fmt.sparsity([0.0] * 48 + [5.0, 20.0, 60.0, 100.0])["coarse"] is False  # too few points to tell
    assert fmt.sparsity([30.0] * 50 + [100.0, 100.0])["coarse"] is False  # two levels are not a scale


def test_thin_data_never_skips_and_caps_confidence():
    out = _v("declining", thin_data=True)
    assert out["verdict"] == "watch" and out["confidence"] == "low"
    assert "thin" in out["headline"] and any("thin" in r for r in out["reasons"])
    assert _v("dormant", thin_data=True)["verdict"] == "watch"
    go = _v("accelerating", youtube=YT_UP, news=FRESH_NEWS, thin_data=True)
    assert go["verdict"] == "write_now" and go["confidence"] == "low"
    assert _v("declining")["verdict"] == "skip"  # unchanged without the flag


# ---- A short spike is not a trend (final review, Important 1) -------------------------


def _flat_with_spike(ended_weeks_ago, n=52, base=30.0, top=100.0, width=2):
    vals = [base] * n
    end = n - ended_weeks_ago
    for i in range(end - width, end):
        vals[i] = top
    return vals


def _life(vals, days=364):
    return fmt.lifecycle(vals, fmt._direction(vals), fmt._direction_now(vals), days)


@pytest.mark.parametrize("weeks_ago", [3, 8, 12, 14, 18, 22, 25, 30, 40])
def test_a_two_week_spike_on_a_flat_series_stays_evergreen(weeks_ago):
    assert _life(_flat_with_spike(weeks_ago))["stage"] == "evergreen"


def test_spike_note_says_why_the_stage_differs_from_direction_now():
    vals = _flat_with_spike(8)
    assert fmt._direction_now(vals) == "rising"  # the quarter average is pulled up by the spike
    out = _life(vals)
    assert out["stage"] == "evergreen" and "spike" in out["note"]
    older = _flat_with_spike(20)
    assert fmt._direction_now(older) == "falling" and "spike" in _life(older)["note"]
    assert "note" not in _life([50.0, 52, 48, 51, 49] * 10 + [50.0, 51])  # nothing to explain


def test_born_five_months_ago_and_flat_since_is_peaking_not_emerging():
    vals = [0.0] * 30 + [50.0] * 22
    assert fmt._direction_now(vals) == "rising"  # by averages: the previous quarter still has zeros
    assert _life(vals)["stage"] == "peaking"


def test_rose_then_fell_below_an_earlier_high_is_evergreen_not_peaking():
    vals = L(10, 40, 13) + [90.0] * 13 + [60.0] * 26  # still "rising" end to end, flat now, below its high
    assert fmt._direction(vals) == "rising" and fmt._direction_now(vals) == "stable"
    assert _life(vals)["stage"] == "evergreen"


def test_lifecycle_is_unknown_on_windows_too_long_to_say_now():
    five_years = L(10, 80, 200) + L(80, 30, 61)
    out = _life(five_years, days=1827)
    assert out["stage"] == "unknown" and "today 12-m" in out["action"]
    assert _life(L(20, 30, 26) + L(31, 70, 26), days=371)["stage"] == "accelerating"  # a 53-week window is fine
    idx = pd.date_range("2021-11-07", periods=261, freq="W-SUN")
    summary = fmt.interest_over_time(pd.DataFrame({"kw": five_years}, index=idx), ["kw"], max_points=10_000)
    assert summary["summary"]["kw"]["lifecycle"]["stage"] == "unknown"


# ---- Final review: smaller wrong instructions -----------------------------------------


def test_next_step_does_not_contradict_a_peak_that_is_now():
    in_peak = {**SEASON_LATER, "in_peak_now": True, "publish_by": "2027-09-20"}
    out = _v("declining", seasonality=in_peak, site=COVERED)
    assert out["verdict"] == "update_existing" and "Update now" in out["headline"]
    assert "2027-09-20" not in out["next_step"]
    later = _v("declining", seasonality=SEASON_LATER, site=COVERED)
    assert "2027-07-21" in later["next_step"]


def test_spike_note_reaches_the_verdict_reasons():
    life = {"stage": "evergreen", "action": fmt.LIFECYCLE_ACTIONS["evergreen"], "note": fmt.LIFECYCLE_SPIKE_NOTE}
    out = fmt.topic_verdict("x", life, _ev())
    assert out["verdict"] == "write_now" and any("spike" in r for r in out["reasons"])


# ---- Final review, Important 2: a known date must not relabel real demand changes -----


def _known(out, name="kw"):
    steps = out["summary"][name].get("level_shifts", [])
    return [s["date"] for s in steps if s.get("known_source_shift")], [w for w in out["warnings"] if w.get("known_source_shift")]


def test_a_dip_that_recovered_is_not_the_known_shift():
    dip = [60.0] * 37 + [34.0] * 6 + [60.0] * 10  # down from 2026-07-19, back six weeks later
    out = _iot(dip)
    assert _known(out) == ([], [])
    assert not any("stayed there" in w["message"] and w["date"] >= "2026-07-12" for w in out["warnings"])
    assert "caveat" not in out["summary"]["kw"]["lifecycle"]


def test_a_drop_the_week_before_the_known_date_is_real_demand():
    early = [60.0] * 35 + [34.0] * 18  # steps down on 2026-07-05, before the sampling change
    out = _iot(early)
    assert out["summary"]["kw"]["level_shifts"][0]["date"] == "2026-07-05"
    assert _known(out) == ([], []) and "caveat" not in out["summary"]["kw"]["lifecycle"]
    assert not any(w["likely_artifact"] for w in out["warnings"])
    late = _iot([60.0] * 37 + [34.0] * 16)  # the week after is still the known change (reporting lag)
    assert _known(late)[0] == ["2026-07-19"]


def test_monthly_series_only_match_the_month_of_the_known_date_or_the_next():
    monthly = pd.date_range("2025-01-01", periods=30, freq="MS")  # index 17 = 2026-06-01, 18 = 2026-07-01
    june = _iot([60.0] * 17 + [36.0] * 13, idx=monthly)
    assert june["summary"]["kw"]["level_shifts"] and _known(june) == ([], [])  # June cannot be a July change
    august = _iot([60.0] * 19 + [36.0] * 11, idx=monthly)
    assert _known(august)[0] == ["2026-08-01"]
    july = _iot([60.0] * 18 + [36.0] * 12, idx=monthly)
    assert _known(july)[0] == ["2026-07-01"]


def test_known_date_outside_the_series_changes_nothing():
    before = pd.date_range("2024-01-07", periods=53, freq="W-SUN")
    assert _known(_iot([60.0] * 36 + [36.0] * 17, idx=before)) == ([], [])


# ---- Final review, Important 3: rules the first test pass did not pin -----------------


def test_caveat_needs_a_likely_artifact_inside_the_recent_window():
    # The same known step, but 2026-07-12 is in the first half of this window: flagged, no caveat.
    early_idx = pd.date_range("2026-03-01", periods=53, freq="W-SUN")  # index 19 = 2026-07-12
    out = _iot([60.0] * 19 + [36.0] * 34, idx=early_idx)
    assert any(w.get("known_source_shift") for w in out["warnings"])
    assert "caveat" not in out["summary"]["kw"]["lifecycle"]
    # A step two keywords share (no known date in range) is an artifact too: both get the caveat.
    old = pd.date_range("2024-01-07", periods=52, freq="W-SUN")
    df = pd.DataFrame({"a": [60.0] * 36 + [36.0] * 16, "b": [40.0] * 36 + [22.0] * 16}, index=old)
    shared = fmt.interest_over_time(df, ["a", "b"])["summary"]
    assert "caveat" in shared["a"]["lifecycle"] and "caveat" in shared["b"]["lifecycle"]


WIKI = {"has_article": True, "title": "X", "daily_mean": 10.0}
STALE_NEWS = {"articles_7d": 0, "articles_30d": 12, "coverage": "moderate", "top_publishers": ["A"]}


@pytest.mark.parametrize(
    "stage,over,verdict,confidence",
    [
        ("accelerating", {"youtube": YT_UP, "news": FRESH_NEWS, "caveat": "likely sampling change"}, "write_now", "low"),
        ("declining", {"youtube": YT_DOWN}, "skip", "high"),  # a falling YouTube curve agrees with a skip
        ("accelerating", {"growth_12m": -30.0}, "write_now", "medium"),  # year-over-year only matters for seasons
        ("emerging", {"news": STALE_NEWS}, "watch", "medium"),  # news must be from this week to count
        ("dormant", {"news": STALE_NEWS}, "skip", "high"),
        ("dormant", {"site": COVERED}, "skip", "high"),  # nothing to update on a dead topic
        ("emerging", {"wikipedia": {**WIKI, "direction": "rising"}}, "write_now", "medium"),
        ("emerging", {"wikipedia": {**WIKI, "direction": "stable"}}, "watch", "medium"),
        ("emerging", {"wikipedia": {**WIKI, "direction": "rising", "direction_now": "stable"}}, "watch", "medium"),
        ("emerging", {"wikipedia": {**WIKI, "direction": "stable", "direction_now": "rising"}}, "write_now", "medium"),
    ],
)
def test_verdict_rules_the_first_pass_left_unpinned(stage, over, verdict, confidence):
    out = _v(stage, **over)
    assert (out["verdict"], out["confidence"]) == (verdict, confidence)


# ---- Review fixes: spike-from-zero lifecycle, coarse median gap, daily known shift,
#      singular HN grammar, stale confidence -------------------------------------------


def test_short_spike_from_zero_is_not_emerging_or_accelerating():
    # Dormant topic with a 2-week blip mid-Q4, then 5 weeks of zero: not accelerating.
    dormant_blip = [50.0] * 26 + [0.0] * 19 + [100.0, 100.0] + [0.0] * 5
    life = _life(dormant_blip)
    assert life["stage"] == "dormant" and "spike" in life["note"]
    # Brand-new 2-week blip that already died 11 weeks ago: not emerging.
    dead_blip = [0.0] * 39 + [100.0, 100.0] + [0.0] * 11
    assert _life(dead_blip)["stage"] == "dormant"
    # Brand-new topic active for the last 4 consecutive weeks stays emerging.
    fresh = [0.0] * 48 + [20.0, 50.0, 80.0, 100.0]
    assert _life(fresh)["stage"] == "emerging"


def test_coarse_detection_tolerates_single_point_rounding_jitter():
    # Multiples of ~14 (7 searches in peak week) with one jittered 28 next to 29.
    noisy_7 = [float(v) for v in [14, 29, 43, 57, 71, 86, 100] * 7 + [28, 43, 57]]
    assert fmt.sparsity(noisy_7)["coarse"] is True
    assert fmt.data_quality(noisy_7) == "thin"


def test_daily_series_matches_known_source_shift_within_its_week():
    daily = pd.date_range("2026-05-01", periods=100, freq="D")
    # 2026-07-15 is index 75 (3 days after 2026-07-12, inside the same week).
    out = _iot([60.0] * 75 + [34.0] * 25, idx=daily)
    assert _known(out)[0] == ["2026-07-15"]
    # 2026-07-11 is index 71 (the day before): real demand, never matched.
    before = _iot([60.0] * 71 + [34.0] * 29, idx=daily)
    assert _known(before) == ([], [])


def test_clustered_warning_prefers_known_shift_date_on_tie():
    df = pd.DataFrame(
        {"real_early": [60.0] * 35 + [34.0] * 18, "known_jul": [60.0] * 36 + [34.0] * 17},
        index=IDX,
    )
    out = fmt.interest_over_time(df, ["real_early", "known_jul"])
    assert len(out["warnings"]) == 1
    assert out["warnings"][0]["date"] == "2026-07-12"
    assert out["warnings"][0]["known_source_shift"] == "2026-07-12"


def test_hacker_news_reason_uses_singular_for_one_story():
    out = _v("accelerating", hacker_news={"stories": 1, "window_days": 90, "top": []})
    assert "Hacker News: 1 story in 90 days" in out["reasons"]
    out2 = _v("accelerating", hacker_news={"stories": 0, "window_days": 90, "top": []})
    assert "Hacker News: 0 stories in 90 days" in out2["reasons"]


def test_stale_data_caps_verdict_confidence_and_adds_reason():
    out = fmt.topic_verdict(
        "x",
        {"stage": "accelerating", "action": fmt.LIFECYCLE_ACTIONS["accelerating"]},
        _ev(youtube=YT_UP, news=FRESH_NEWS),
        stale_data=True,
    )
    assert out["verdict"] == "write_now" and out["confidence"] == "low"
    assert any("expired cache" in r for r in out["reasons"])
