"""Observation archive (0.5.0, roadmap C10): what the tools saw, when.

The cache answers "do I need to fetch again?"; the archive answers "what changed
since last week?". Every *fresh* fetch (never a cache hit) of related queries,
trend labels, trending searches or mined questions becomes one **snapshot**
(header row, unique id, even when the response was empty) plus zero or more
normalised **observations** in a SQLite file inside the cache directory.

Design rules:

- stdlib ``sqlite3`` only, opened lazily on first use (cold start unaffected),
  WAL mode, one connection guarded by a lock (tools run on worker threads).
- **Never raises.** Every public method swallows ``sqlite3`` / ``OSError`` /
  malformed stored data, logs it, remembers it in ``last_error`` and lets the
  tool finish; the error is surfaced as ``_meta.archive_error`` and in
  ``trendzeist_status``.
- Snapshots are identified by a uuid, never by timestamp, so two fetches in the
  same second (or two processes sharing the cache dir) can never merge.
- Related-query snapshots hold the *complete* clean lists Google returned,
  independent of the caller's display ``limit``; readers compare like with like.
- Opt-out with ``TRENDZEIST_ARCHIVE=0``; rows older than
  ``TRENDZEIST_ARCHIVE_DAYS`` (default 365) are pruned once per process.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .formatters import normalise_query

logger = logging.getLogger(__name__)

ARCHIVE_FILENAME = "archive.sqlite3"
TRENDING_SEED = "__trending__"
# Snapshot groups (what was fetched) and observation kinds inside them.
GROUP_RELATED = "related"      # kinds: top_query (status None) / rising_query (breakout|rising)
GROUP_TREND = "trend"          # kinds: direction / direction_now / lifecycle (status) / growth_3m (value)
GROUP_TRENDING = "trending"    # kind: trending (value = traffic estimate)
GROUP_QUESTIONS = "questions"  # kind: question (status = angle)
TREND_KINDS: tuple[str, ...] = ("direction", "direction_now", "growth_3m", "lifecycle")
RELATED_KINDS: tuple[str, ...] = ("rising_query", "top_query")
_TS = "%Y-%m-%dT%H:%M:%SZ"
_OBS_COLS = ("snapshot_id", "observed_at", "seed", "timeframe", "kind", "item", "value", "rank", "status")
_OBS_SELECT = ", ".join(_OBS_COLS)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY,
    observed_at TEXT NOT NULL,
    grp         TEXT NOT NULL,
    seed        TEXT NOT NULL,
    geo         TEXT NOT NULL,
    timeframe   TEXT NOT NULL,
    item_count  INTEGER NOT NULL,
    source_item_count INTEGER
);
CREATE INDEX IF NOT EXISTS ix_snap_seed ON snapshots (seed, geo, grp, timeframe, observed_at);
CREATE TABLE IF NOT EXISTS observations (
    snapshot_id TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    geo         TEXT NOT NULL,
    seed        TEXT NOT NULL,
    timeframe   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    item        TEXT NOT NULL,
    value       REAL,
    rank        INTEGER,
    status      TEXT
);
CREATE INDEX IF NOT EXISTS ix_obs_snapshot ON observations (snapshot_id);
CREATE INDEX IF NOT EXISTS ix_obs_seed ON observations (seed, geo, kind, observed_at);
CREATE INDEX IF NOT EXISTS ix_obs_item ON observations (item, geo, observed_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime(_TS)


def parse_ts(text: str | None) -> datetime | None:
    """Stored timestamp -> aware datetime, ``None`` when malformed (never raises)."""
    if not text:
        return None
    try:
        return datetime.strptime(text, _TS).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _norm(text: str | None) -> str:
    """Same canonical form as the question de-duper, so lookups match everywhere."""
    return normalise_query(text or "")


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_traffic(traffic: Any) -> float | None:
    """'20K+' -> 20000; '1M+' -> 1_000_000; numbers pass through."""
    if traffic is None:
        return None
    if isinstance(traffic, (int, float)):
        return float(traffic)
    text = str(traffic).strip().upper().rstrip("+").replace(",", "")
    mult = 1.0
    if text.endswith("K"):
        mult, text = 1_000.0, text[:-1]
    elif text.endswith("M"):
        mult, text = 1_000_000.0, text[:-1]
    try:
        return float(text) * mult
    except ValueError:
        return None


class Archive:
    """Append-only observation store; see module docstring for guarantees."""

    def __init__(self, path: Path | None, *, enabled: bool = True, retention_days: int = 365):
        self.enabled = enabled and path is not None
        self.path = path if self.enabled else None
        self.retention_days = retention_days
        self.last_error: str | None = None
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._pruned = False
        self._local = threading.local()

    # ---- plumbing -------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection | None:
        """Open (once) and migrate; ``None`` when disabled."""
        if not self.enabled or self.path is None:
            return None
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(snapshots)")}
        if "source_item_count" not in columns:
            conn.execute("ALTER TABLE snapshots ADD COLUMN source_item_count INTEGER")
        conn.execute("UPDATE snapshots SET source_item_count=item_count WHERE source_item_count IS NULL")
        conn.commit()
        self._conn = conn
        return conn

    def _fail(self, op: str, exc: BaseException) -> None:
        self.last_error = f"{op}: {exc.__class__.__name__}: {exc}"[:200]
        self._local.error = self.last_error
        logger.warning("archive %s failed: %s", op, exc)

    def begin_call(self) -> None:
        """Forget the previous tool call's error (per thread)."""
        self._local.error = None

    def call_error(self) -> str | None:
        return getattr(self._local, "error", None)

    def _prune_locked(self, conn: sqlite3.Connection) -> None:
        if self._pruned:
            return
        self._pruned = True
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.retention_days)).strftime(_TS)
        conn.execute("DELETE FROM observations WHERE observed_at < ?", (cutoff,))
        conn.execute("DELETE FROM snapshots WHERE observed_at < ?", (cutoff,))
        conn.commit()

    def _write(
        self, group: str, seed: str, geo: str, timeframe: str, rows: Iterable[tuple],
        source_item_count: int | None = None,
    ) -> str | None:
        """Insert one snapshot (header + rows); returns ``snapshot_id`` or ``None``.

        ``rows`` are ``(kind, item, value, rank, status)``. An empty ``rows`` still
        writes the header: "Google returned nothing" is an observation too.
        """
        if not self.enabled:
            return None
        observed_at = _now()
        snapshot_id = uuid.uuid4().hex
        try:
            seed_n = _norm(seed)
            payload = [
                (snapshot_id, observed_at, geo, seed_n, timeframe, kind, _norm(item), value, rank, status)
                for kind, item, value, rank, status in rows
            ]
            source_count = len(payload) if source_item_count is None else source_item_count
            with self._lock:
                conn = self._connect()
                if conn is None:
                    return None
                self._prune_locked(conn)
                try:
                    conn.execute(
                        "INSERT INTO snapshots (snapshot_id, observed_at, grp, seed, geo, timeframe, "
                        "item_count, source_item_count) VALUES (?,?,?,?,?,?,?,?)",
                        (snapshot_id, observed_at, group, seed_n, geo, timeframe, len(payload), source_count),
                    )
                    if payload:
                        conn.executemany(
                            "INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)", payload
                        )
                    conn.commit()
                except (sqlite3.Error, OSError):
                    conn.rollback()
                    raise
        except (sqlite3.Error, OSError, AttributeError, TypeError, ValueError) as exc:
            self._fail("write", exc)
            return None
        return snapshot_id

    def _query(self, sql: str, params: tuple) -> list[tuple]:
        if not self.enabled:
            return []
        try:
            with self._lock:
                conn = self._connect()
                if conn is None:
                    return []
                return conn.execute(sql, params).fetchall()
        except (sqlite3.Error, OSError) as exc:
            self._fail("read", exc)
            return []

    # ---- writers ---------------------------------------------------------------

    def record_related(
        self,
        seed: str,
        geo: str,
        timeframe: str,
        top: list[dict[str, Any]],
        rising_clean: list[dict[str, Any]],
    ) -> str | None:
        """Store the complete top + rising lists (not a display-limited slice, so
        snapshots stay comparable); suspect and off-topic items are skipped."""
        rows: list[tuple] = []
        for rank, it in enumerate(top, 1):
            if it.get("name") and not it.get("off_topic"):
                rows.append(("top_query", it["name"], _num(it.get("value")), rank, None))
        for rank, it in enumerate(rising_clean, 1):
            if it.get("suspect") or it.get("off_topic") or not it.get("name"):
                continue
            status = "breakout" if it.get("is_breakout") else "rising"
            rows.append(("rising_query", it["name"], _num(it.get("value")), rank, status))
        return self._write(
            GROUP_RELATED, seed, geo, timeframe, rows, source_item_count=len(top) + len(rising_clean)
        )

    def record_trend(
        self, keyword: str, geo: str, timeframe: str, summary: dict[str, Any]
    ) -> str | None:
        """direction / direction_now / growth_3m (and the lifecycle stage, 0.7.0) for one
        keyword from an IOT summary."""
        if not summary or not summary.get("available"):
            return None
        rows = [
            ("direction", "", None, None, summary.get("direction")),
            ("direction_now", "", None, None, summary.get("direction_now")),
            ("growth_3m", "", _num(summary.get("growth_3m")), None, None),
        ]
        lifecycle = summary.get("lifecycle")
        stage = lifecycle.get("stage") if isinstance(lifecycle, dict) else None
        if isinstance(stage, str) and stage:
            rows.append(("lifecycle", "", None, None, stage))
        return self._write(GROUP_TREND, keyword, geo, timeframe, rows)

    def record_trending(self, geo: str, trends: list[dict[str, Any]]) -> str | None:
        rows = [
            ("trending", t["title"], _parse_traffic(t.get("traffic")), rank, None)
            for rank, t in enumerate(trends, 1)
            if t.get("title")
        ]
        return self._write(GROUP_TRENDING, TRENDING_SEED, geo, "now", rows)

    def record_questions(self, seed: str, geo: str, questions: list[dict[str, Any]]) -> str | None:
        rows = [
            ("question", q["question"], None, rank, q.get("angle"))
            for rank, q in enumerate(questions, 1)
            if q.get("question")
        ]
        return self._write(GROUP_QUESTIONS, seed, geo, "autocomplete", rows)

    # ---- readers ---------------------------------------------------------------

    def _clean_rows(self, rows: list[tuple], text_cols: tuple[int, ...]) -> list[tuple]:
        """Drop rows whose text columns are not ``str`` (SQLite TEXT columns are not
        strict; a BLOB there would crash string comparisons downstream). Reported,
        never raised."""
        kept = [r for r in rows if all(isinstance(r[i], str) for i in text_cols)]
        if len(kept) != len(rows):
            self._fail("read", ValueError(f"{len(rows) - len(kept)} row(s) with malformed stored text skipped"))
        return kept

    def snapshots(
        self,
        seed: str,
        geo: str,
        group: str,
        timeframe: str,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        """Snapshot headers for a seed, newest first, including clean and source counts.

        ``since`` / ``until`` bound ``observed_at`` (inclusive). Ties on the
        second are ordered by insertion, so reversing the list is chronological.
        """
        sql = (
            "SELECT snapshot_id, observed_at, item_count, source_item_count FROM snapshots "
            "WHERE seed=? AND geo=? AND grp=? AND timeframe=?"
        )
        params: list[Any] = [_norm(seed), geo, group, timeframe]
        if since is not None:
            sql += " AND observed_at>=?"
            params.append(since)
        if until is not None:
            sql += " AND observed_at<=?"
            params.append(until)
        rows = self._clean_rows(
            self._query(sql + " ORDER BY observed_at DESC, rowid DESC", tuple(params)), (0, 1)
        )
        return [
            {"id": i, "observed_at": o, "item_count": n, "source_item_count": source_n}
            for i, o, n, source_n in rows
        ]

    def observations(self, snapshot_id: str) -> list[dict[str, Any]]:
        rows = self._clean_rows(
            self._query(
                "SELECT kind, item, value, rank, status FROM observations WHERE snapshot_id=? "
                "ORDER BY kind, rank",
                (snapshot_id,),
            ),
            (0, 1),
        )
        valid_rows = [r for r in rows if r[4] is None or isinstance(r[4], str)]
        if len(valid_rows) != len(rows):
            self._fail("read", ValueError(f"{len(rows) - len(valid_rows)} row(s) with invalid non-null status skipped"))
        numeric_rows = [
            r for r in valid_rows
            if (r[2] is None or isinstance(r[2], (int, float)))
            and (r[3] is None or isinstance(r[3], (int, float)))
            and (r[0] not in RELATED_KINDS or isinstance(r[3], (int, float)))
        ]
        if len(numeric_rows) != len(valid_rows):
            self._fail(
                "read",
                ValueError(f"{len(valid_rows) - len(numeric_rows)} row(s) with malformed numeric value/rank skipped"),
            )
        return [
            {"kind": k, "item": i, "value": val, "rank": r, "status": s}
            for k, i, val, r, s in numeric_rows
        ]

    def latest_and_baseline(
        self, seed: str, geo: str, group: str, timeframe: str, since_days: int
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Newest non-future snapshot header and the newest one at least ``since_days`` older.

        Snapshots with an unparsable timestamp are skipped (and reported).
        """
        snaps = [
            s
            for s in self.snapshots(seed, geo, group, timeframe, until=_now())
            if parse_ts(s["observed_at"])
        ]
        if not snaps:
            return None, None
        latest = snaps[0]
        cutoff = parse_ts(latest["observed_at"]) - timedelta(days=since_days)  # type: ignore[operator]
        baseline = next((s for s in snaps[1:] if parse_ts(s["observed_at"]) <= cutoff), None)  # type: ignore[operator]
        return latest, baseline

    def first_seen(self, item: str, geo: str) -> str | None:
        key = _norm(item)
        rows = self._query(
            "SELECT MIN(observed_at) FROM observations WHERE (item=? OR seed=?) AND geo=?",
            (key, key, geo),
        )
        value = rows[0][0] if rows else None
        if value is not None and not isinstance(value, str):
            self._fail("read", ValueError("malformed first_seen timestamp skipped"))
            return None
        return value

    @staticmethod
    def window(days: int, now: datetime | None = None) -> tuple[str, str]:
        """``(cutoff, now)`` timestamps for a ``days``-long window ending now.

        Readers take an upper bound too: rows stamped in the future (clock
        corrections, imported data) are not history and must not count.
        """
        end = now or datetime.now(timezone.utc)
        return (end - timedelta(days=days)).strftime(_TS), end.strftime(_TS)

    def _rows(self, sql: str, params: tuple) -> list[dict[str, Any]]:
        rows = self._clean_rows(self._query(sql, params), (0, 1, 2, 3, 4, 5))
        valid = [
            r
            for r in rows
            if (r[8] is None or isinstance(r[8], str))
            and (r[6] is None or isinstance(r[6], (int, float)))
            and (r[7] is None or isinstance(r[7], (int, float)))
            and (r[4] not in RELATED_KINDS or isinstance(r[7], (int, float)))
        ]
        if len(valid) != len(rows):
            self._fail(
                "read",
                ValueError(f"{len(rows) - len(valid)} row(s) with malformed numeric/status data skipped"),
            )
        return [dict(zip(_OBS_COLS, row)) for row in valid]

    def history(self, keyword: str, geo: str, days: int, until: str | None = None) -> list[dict[str, Any]]:
        """Every observation where the keyword is the seed *or* the item, oldest first."""
        cutoff, now = self.window(days)
        key = _norm(keyword)
        return self._rows(
            f"SELECT {_OBS_SELECT} FROM observations WHERE geo=? AND observed_at>=? AND observed_at<=? "
            "AND (seed=? OR item=?) ORDER BY observed_at, snapshot_id",
            (geo, cutoff, until or now, key, key),
        )

    def oldest(self, geo: str) -> str | None:
        """Oldest observation timestamp for a geo (how far back the archive reaches)."""
        rows = self._query("SELECT MIN(observed_at) FROM observations WHERE geo=?", (geo,))
        value = rows[0][0] if rows else None
        return value if isinstance(value, str) else None

    def rising_items(
        self, geo: str, days: int, seeds: list[str] | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        """Every ``rising_query`` observation in the window (optionally under ``seeds``), oldest first."""
        cutoff, now = self.window(days)
        sql = (
            f"SELECT {_OBS_SELECT} FROM observations WHERE geo=? AND observed_at>=? AND observed_at<=? "
            "AND kind='rising_query'"
        )
        params: list[Any] = [geo, cutoff, until or now]
        if seeds:
            keys = sorted({_norm(s) for s in seeds})
            sql += f" AND seed IN ({','.join('?' * len(keys))})"
            params += keys
        return self._rows(sql + " ORDER BY observed_at, snapshot_id", tuple(params))

    def status(self) -> dict[str, Any]:
        """For ``trendzeist_status``; never raises."""
        out: dict[str, Any] = {
            "enabled": self.enabled,
            "path": str(self.path) if self.path is not None else None,
            "retention_days": self.retention_days,
            "snapshots": None,
            "rows": None,
            "oldest": None,
            "newest": None,
            "last_error": self.last_error,
        }
        if not self.enabled:
            out["reason"] = "disabled (TRENDZEIST_ARCHIVE=0 or cache dir off)"
            return out
        if self._conn is None and self.path is not None and not self.path.exists():
            out["snapshots"] = out["rows"] = 0  # nothing written yet; do not create the file to count
            return out
        rows = self._query(
            "SELECT (SELECT COUNT(*) FROM snapshots), COUNT(*), MIN(observed_at), MAX(observed_at) "
            "FROM observations",
            (),
        )
        if rows:
            out["snapshots"], out["rows"], out["oldest"], out["newest"] = rows[0]
        out["last_error"] = self.last_error
        return out
