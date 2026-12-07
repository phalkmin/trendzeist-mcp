"""Observation archive (0.5.0): recording, retention, opt-out and never-fail policy."""

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from trendzeist_mcp import tools
from trendzeist_mcp.archive import GROUP_RELATED, GROUP_TREND, Archive, _parse_traffic
from trendzeist_mcp.client import CallStats, Settings, TrendsError
from trendzeist_mcp.sources import Hub


def _ts(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rows(archive: Archive) -> list[tuple]:
    conn = sqlite3.connect(str(archive.path))
    try:
        return conn.execute(
            "SELECT seed, geo, timeframe, kind, item, value, rank, status FROM observations ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()


def test_archive_records_related_clean_only_and_trend(tmp_path):
    a = Archive(tmp_path / "archive.sqlite3")
    assert a.status()["rows"] == 0 and not a.path.exists()  # lazy: no file yet
    when = a.record_related(
        "Espresso", "US", "today 3-m",
        top=[{"name": "espresso machine", "value": 100}, {"name": "", "value": 1}],
        rising_clean=[
            {"name": "espresso viral", "value": 9000, "is_breakout": True},
            {"name": "spam .com", "value": 5000, "is_breakout": True, "suspect": True},
            {"name": "espresso beans", "value": 150, "is_breakout": False},
        ],
    )
    assert when and a.path.exists()
    rows = _rows(a)
    assert ("espresso", "US", "today 3-m", "top_query", "espresso machine", 100.0, 1, None) in rows
    assert ("espresso", "US", "today 3-m", "rising_query", "espresso viral", 9000.0, 1, "breakout") in rows
    assert ("espresso", "US", "today 3-m", "rising_query", "espresso beans", 150.0, 3, "rising") in rows
    assert not any(r[4] == "spam .com" for r in rows)

    a.record_trend("espresso", "US", "today 12-m", {
        "available": True, "direction": "new", "direction_now": "falling", "growth_3m": -73.7,
    })
    kinds = {r[3]: r for r in _rows(a) if r[2] == "today 12-m"}
    assert kinds["direction"][7] == "new" and kinds["direction_now"][7] == "falling"
    assert kinds["growth_3m"][5] == -73.7
    assert a.record_trend("x", "", "today 12-m", {"available": False}) is None

    st = a.status()
    assert st["enabled"] and st["rows"] == 6 and st["oldest"] and st["newest"] and st["last_error"] is None


def test_archive_trending_and_questions(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    a.record_trending("US", [{"title": "Espresso", "traffic": "20K+"}, {"title": None}])
    a.record_questions("espresso", "", [{"question": "how to make espresso", "angle": "how-to"}])
    rows = _rows(a)
    assert ("__trending__", "US", "now", "trending", "espresso", 20000.0, 1, None) in rows
    assert ("espresso", "", "autocomplete", "question", "how to make espresso", None, 1, "how-to") in rows
    assert _parse_traffic("1M+") == 1_000_000 and _parse_traffic("abc") is None and _parse_traffic(5) == 5.0


def related_at(a: Archive, when: str, seed: str, geo: str, top, rising, timeframe="today 3-m"):
    """Write a related snapshot as if observed at ``when`` (ISO), via the public API."""
    with patch("trendzeist_mcp.archive._now", return_value=when):
        return a.record_related(
            seed, geo, timeframe,
            [{"name": t, "value": 50 + i} for i, t in enumerate(top)],
            [{"name": it, "value": 9000 if st == "breakout" else 150, "is_breakout": st == "breakout"}
             for it, st in rising],
        )


def test_archive_readers_history_first_seen_and_baseline(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    old, mid, new = _ts(10), _ts(5), _ts(0)
    s_old = related_at(a, old, "coffee", "", ["coffee maker"], [("cold brew", "rising")])
    s_mid = related_at(a, mid, "coffee", "", [], [("cold brew", "breakout")])
    s_new = related_at(a, new, "coffee", "", ["a", "b", "c", "coffee maker"], [("cold brew", "breakout")])
    with patch("trendzeist_mcp.archive._now", return_value=new):
        a.record_trend("cold brew", "", "today 12-m", {"available": True, "direction": "new", "direction_now": "rising", "growth_3m": 1})

    snaps = a.snapshots("coffee", "", GROUP_RELATED, "today 3-m")
    assert [s["id"] for s in snaps] == [s_new, s_mid, s_old]
    assert [s["item_count"] for s in snaps] == [5, 1, 2]
    lb = a.latest_and_baseline("coffee", "", GROUP_RELATED, "today 3-m", 7)
    assert (lb[0]["id"], lb[1]["id"]) == (s_new, s_old)
    assert a.latest_and_baseline("coffee", "", GROUP_RELATED, "today 3-m", 3)[1]["id"] == s_mid
    assert a.latest_and_baseline("coffee", "", GROUP_RELATED, "today 3-m", 30)[1] is None
    assert a.latest_and_baseline("tea", "", GROUP_RELATED, "today 3-m", 7) == (None, None)
    obs = a.observations(s_new)
    assert {(r["kind"], r["item"], r["rank"]) for r in obs} >= {
        ("rising_query", "cold brew", 1), ("top_query", "coffee maker", 4),
    }
    assert a.first_seen("Cold Brew", "") == old
    hist = a.history("cold brew", "", 90)
    assert len(hist) == 6 and hist[0]["observed_at"] == old
    assert {h["kind"] for h in hist if h["observed_at"] == new} == {"rising_query", "direction", "direction_now", "growth_3m"}
    assert len(a.history("cold brew", "", 2)) == 4
    assert len(a.snapshots("cold brew", "", GROUP_TREND, "today 12-m")) == 1


def test_archive_same_second_snapshots_do_not_merge(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    t = _ts(0)
    s1 = related_at(a, t, "coffee", "", ["first"], [])
    s2 = related_at(a, t, "coffee", "", ["second"], [])
    assert s1 != s2
    assert [r["item"] for r in a.observations(s1)] == ["first"]
    assert [r["item"] for r in a.observations(s2)] == ["second"]
    assert len(a.snapshots("coffee", "", GROUP_RELATED, "today 3-m")) == 2


def test_archive_empty_fetch_is_a_snapshot(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    related_at(a, _ts(9), "coffee", "", ["x"], [])
    sid = related_at(a, _ts(0), "coffee", "", [], [])
    assert sid is not None
    latest, baseline = a.latest_and_baseline("coffee", "", GROUP_RELATED, "today 3-m", 7)
    assert latest["id"] == sid and latest["item_count"] == 0 and baseline["item_count"] == 1
    assert a.status()["snapshots"] == 2 and a.status()["rows"] == 1


def test_archive_normalises_like_the_question_deduper(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    with patch("trendzeist_mcp.archive._now", return_value=_ts(0)):
        a.record_trend("Wi-Fi", "", "today 12-m", {"available": True, "direction": "stable", "direction_now": "rising", "growth_3m": 1})
    rows = a.history("wi fi", "", 30)
    assert rows and all(r["seed"] == "wi fi" for r in rows)
    assert a.snapshots("WI-FI", "", GROUP_TREND, "today 12-m")


def test_archive_malformed_timestamp_is_skipped_not_raised(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    related_at(a, _ts(8), "coffee", "", ["x"], [])
    good = related_at(a, _ts(0), "coffee", "", ["y"], [])
    conn = a._connect()
    conn.execute("UPDATE snapshots SET observed_at='not-a-date' WHERE snapshot_id!=?", (good,))
    conn.commit()
    latest, baseline = a.latest_and_baseline("coffee", "", GROUP_RELATED, "today 3-m", 7)
    assert latest["id"] == good and baseline is None


def test_archive_prunes_old_rows_once(tmp_path):
    a = Archive(tmp_path / "a.sqlite3", retention_days=30)
    related_at(a, _ts(60), "x", "", ["ancient"], [])
    a._pruned = False  # the write above happened before "process start" for this test
    a.record_related("x", "", "today 3-m", top=[{"name": "fresh", "value": 1}], rising_clean=[])
    assert [r[4] for r in _rows(a)] == ["fresh"]
    assert len(a.snapshots("x", "", GROUP_RELATED, "today 3-m")) == 1


def test_archive_disabled_is_a_noop(tmp_path):
    a = Archive(tmp_path / "a.sqlite3", enabled=False)
    assert a.record_related("x", "", "today 3-m", [{"name": "a", "value": 1}], []) is None
    assert a.history("x", "", 90) == [] and a.snapshots("x", "", GROUP_RELATED, "today 3-m") == []
    assert not (tmp_path / "a.sqlite3").exists()
    st = a.status()
    assert st["enabled"] is False and "disabled" in st["reason"]
    assert Archive(None).enabled is False


def test_archive_errors_never_raise(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    a.begin_call()
    conn = a._connect()
    conn.execute("DROP TABLE observations")  # sabotage after open: writes/reads now fail
    conn.commit()
    assert a.record_related("x", "", "today 3-m", [{"name": "a", "value": 1}], []) is None
    assert a.last_error and "write" in a.last_error and a.call_error() == a.last_error
    assert a.history("x", "", 90) == []
    assert "read" in a.last_error
    a.begin_call()
    assert a.call_error() is None and a.last_error  # per-call error cleared, global kept
    assert a.status()["last_error"]


def test_archive_failed_observation_write_rolls_back_snapshot(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    conn = a._connect()
    conn.execute(
        "CREATE TRIGGER fail_observation BEFORE INSERT ON observations "
        "WHEN NEW.item='explode' BEGIN SELECT RAISE(ABORT, 'forced observation failure'); END"
    )
    conn.commit()

    a.begin_call()
    failed = a.record_related(
        "coffee", "", "today 3-m",
        [{"name": "before failure", "value": 1}, {"name": "explode", "value": 2}], [],
    )
    assert failed is None and "write" in a.call_error()

    conn.execute("DROP TRIGGER fail_observation")
    good = a.record_related("coffee", "", "today 3-m", [{"name": "good", "value": 1}], [])
    assert good is not None
    assert [s["id"] for s in a.snapshots("coffee", "", GROUP_RELATED, "today 3-m")] == [good]
    assert [(r[3], r[4]) for r in _rows(a)] == [("top_query", "good")]


@pytest.mark.parametrize(
    ("kind", "item", "status", "message"),
    [
        (b"top_query", "valid", None, "malformed stored text"),
        ("top_query", b"valid", None, "malformed stored text"),
        ("top_query", "valid", b"invalid", "invalid non-null status"),
    ],
)
def test_archive_observations_skip_malformed_text_and_status(tmp_path, kind, item, status, message):
    a = Archive(tmp_path / "a.sqlite3")
    sid = a.record_related("coffee", "", "today 3-m", [], [])
    conn = a._connect()
    conn.execute(
        "INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)",
        (sid, _ts(0), "", "coffee", "today 3-m", kind, item, None, 1, status),
    )
    conn.commit()

    a.begin_call()
    assert a.observations(sid) == []
    assert message in a.last_error
    assert a.call_error() == a.last_error


def test_archive_observations_skip_malformed_numeric_fields(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    sid = a.record_trend("coffee", "", "today 12-m", {
        "available": True, "direction": "new", "direction_now": "rising", "growth_3m": 1,
    })
    conn = a._connect()
    conn.executemany(
        "INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (sid, _ts(0), "", "coffee", "today 12-m", kind, "bad", value, rank, None)
            for kind, value, rank in [
                ("top_query", "bad value", 1),
                ("top_query", None, "bad rank"),
                ("top_query", None, None),
                ("rising_query", None, None),
            ]
        ],
    )
    conn.commit()

    a.begin_call()
    rows = a.observations(sid)
    assert {r["kind"] for r in rows} == {"direction", "direction_now", "growth_3m"}
    assert all(r["rank"] is None for r in rows)
    assert "malformed numeric value/rank" in a.last_error
    assert a.call_error() == a.last_error


def test_archive_migrates_source_item_count_from_item_count(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE snapshots ("
        "snapshot_id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, grp TEXT NOT NULL, "
        "seed TEXT NOT NULL, geo TEXT NOT NULL, timeframe TEXT NOT NULL, item_count INTEGER NOT NULL)"
    )
    observed_at = _ts(1)
    conn.execute(
        "INSERT INTO snapshots VALUES (?,?,?,?,?,?,?)",
        ("legacy", observed_at, GROUP_RELATED, "coffee", "", "today 3-m", 3),
    )
    conn.commit()
    conn.close()

    a = Archive(path)
    assert a.snapshots("coffee", "", GROUP_RELATED, "today 3-m") == [{
        "id": "legacy", "observed_at": observed_at, "item_count": 3, "source_item_count": 3,
    }]


def test_archive_related_source_count_distinguishes_filtered_from_empty(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    a.record_related(
        "filtered", "", "today 3-m",
        [{"name": ""}, {"name": "off topic", "off_topic": True}],
        [{"name": "suspect", "suspect": True}, {"name": "off topic", "off_topic": True}],
    )
    a.record_related("empty", "", "today 3-m", [], [])

    filtered = a.snapshots("filtered", "", GROUP_RELATED, "today 3-m")[0]
    empty = a.snapshots("empty", "", GROUP_RELATED, "today 3-m")[0]
    assert (filtered["item_count"], filtered["source_item_count"]) == (0, 4)
    assert (empty["item_count"], empty["source_item_count"]) == (0, 0)


def test_archive_latest_and_baseline_exclude_future_snapshots(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    current = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    future = (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    s_old = related_at(a, old, "coffee", "", ["old"], [])
    s_current = related_at(a, current, "coffee", "", ["current"], [])
    related_at(a, future, "coffee", "", ["future"], [])

    with patch("trendzeist_mcp.archive._now", return_value=current):
        latest, baseline = a.latest_and_baseline("coffee", "", GROUP_RELATED, "today 3-m", 7)
    assert latest["id"] == s_current
    assert baseline["id"] == s_old


# ---- integration with the Hub / tools ---------------------------------------


class _FakeTrends:
    """Minimal source: counts cache misses on the shared CallStats like a real Source."""

    def __init__(self, stats: CallStats):
        self.stats = stats
        self.cache: dict = {}

    def _cached(self, key, fetch):
        if key in self.cache:
            self.stats.count("cache_hits")
            return self.cache[key]
        self.stats.count("cache_misses")
        self.stats.count("requests")
        self.cache[key] = fetch()
        self.stats.count("fresh")  # a fetch that succeeded (0.6.1: what the archive records)
        return self.cache[key]

    def retry_after(self):
        return None

    def related_queries(self, kw, tf, geo, cat, gprop):
        return self._cached(("rq", kw, tf, geo), lambda: {
            "top": pd.DataFrame({"query": [f"{kw} maker"], "value": [90]}),
            "rising": pd.DataFrame({"query": [f"{kw} viral"], "value": [9000]}),
        })

    def interest_over_time(self, keywords, tf, geo, cat, gprop):
        def build():
            idx = pd.date_range("2025-01-05", periods=52, freq="W")
            return pd.DataFrame({kw: list(range(52)) for kw in keywords}, index=idx)
        return self._cached(("iot", tuple(keywords), tf, geo, gprop), build)

    def status(self):
        return {"name": "google_trends", "state": "live"}

    def trending_rss(self, geo, arts):
        return self._cached(
            ("rss", geo),
            lambda: [{"title": "espresso", "traffic": "20K+", "pub_date": "x", "articles": []}],
        )


def _hub(tmp_path, **env) -> Hub:
    settings = Settings(min_interval=0, **env)
    hub = Hub(settings=settings, cache_dir=tmp_path)
    hub.trends = _FakeTrends(hub.stats)
    return hub


def test_tools_record_only_on_cache_miss(tmp_path):
    hub = _hub(tmp_path)
    hub.begin_call()
    tools.related_queries(hub, "espresso", "today 3-m")
    tools.related_queries(hub, "espresso", "today 3-m")  # cache hit: no second snapshot
    assert len(hub.archive.snapshots("espresso", "", GROUP_RELATED, "today 3-m")) == 1
    rows_after_hit = hub.archive.status()["rows"]
    tools.interest_over_time(hub, ["espresso", "latte"], "today 12-m")
    tools.interest_over_time(hub, ["espresso"], "today 12-m", gprop="youtube")  # not archived
    assert hub.archive.snapshots("latte", "", GROUP_TREND, "today 12-m")
    assert len(hub.archive.snapshots("espresso", "", GROUP_TREND, "today 12-m")) == 1
    # two trend snapshots, 4 rows each (0.7.0 adds the lifecycle stage to the three labels)
    assert hub.archive.status()["rows"] == rows_after_hit + 8
    tools.trending_now(hub, "US")
    assert hub.archive.history("espresso", "US", 1)[0]["kind"] == "trending"
    assert hub.archive.status()["rows"] >= 8
    assert "archive_error" not in hub.call_meta()


def test_archive_env_opt_out_and_status(tmp_path, monkeypatch):
    hub = _hub(tmp_path, archive_enabled=False)
    tools.related_queries(hub, "espresso")
    assert not (tmp_path / "archive.sqlite3").exists()
    assert tools.trendzeist_status(hub)["archive"]["enabled"] is False
    out = tools.trend_history(hub, "espresso")
    assert out["available"] is False and "disabled" in out["reason"]
    out = tools.what_changed(hub, ["espresso"])
    assert out["available"] is False and "disabled" in out["reason"]

    monkeypatch.setenv("TRENDZEIST_ARCHIVE", "0")
    monkeypatch.setenv("TRENDZEIST_ARCHIVE_DAYS", "30")
    s = Settings.from_env()
    assert s.archive_enabled is False and s.archive_days == 30
    monkeypatch.setenv("TRENDZEIST_ARCHIVE_DAYS", "0")
    with pytest.raises(TrendsError, match="ARCHIVE_DAYS"):
        Settings.from_env()


def test_archive_failure_surfaces_in_meta_not_as_error(tmp_path):
    hub = _hub(tmp_path)
    hub.begin_call()
    hub.archive._connect().execute("DROP TABLE observations")
    out = tools.related_queries(hub, "espresso")
    assert out["available"] is True  # the tool still answered
    assert "write" in hub.call_meta()["archive_error"]
    assert tools.trendzeist_status(hub)["archive"]["last_error"]


def test_rising_items_filters_kind_window_and_seeds(tmp_path):
    a = Archive(tmp_path / "a.sqlite3")

    def rec(seed, days_ago, rising):
        ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with patch("trendzeist_mcp.archive._now", return_value=ts):
            a.record_related(seed, "", "today 3-m", [{"name": "top one", "value": 50}],
                             [{"name": r, "value": 9000, "is_breakout": True} for r in rising])

    rec("coffee", 100, ["too old"])
    rec("coffee", 5, ["cold brew"])
    rec("tea", 4, ["matcha"])
    rows = a.rising_items("", 90)
    assert [r["item"] for r in rows] == ["cold brew", "matcha"]
    assert {r["kind"] for r in rows} == {"rising_query"}
    assert [r["item"] for r in a.rising_items("", 90, ["Coffee "])] == ["cold brew"]
    assert a.rising_items("US", 90) == []


def test_archive_malformed_writer_values_never_raise(tmp_path):
    archive = Archive(tmp_path / "archive.sqlite3")

    assert archive.record_related("seed", "", "today 3-m", [{"name": 123}], []) is None
    assert "write" in archive.last_error
    assert archive.record_trending("US", [{"title": 123}]) is None
    assert archive.record_questions("seed", "", [{"question": 123}]) is None


def test_archive_history_skips_malformed_numeric_and_timestamp_values(tmp_path):
    archive = Archive(tmp_path / "archive.sqlite3")
    archive.record_related("seed", "", "today 3-m", [{"name": "topic", "value": 100}], [])
    conn = archive._connect()
    conn.execute("UPDATE observations SET rank='bad'")
    conn.commit()

    assert archive.history("topic", "", 30) == []
    assert archive.call_error() is not None

    conn.execute("UPDATE observations SET observed_at=X'80'")
    conn.commit()
    assert archive.first_seen("topic", "") is None
    assert "first_seen" in archive.last_error
