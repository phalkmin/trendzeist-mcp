"""Convert pandas structures into compact, JSON-serialisable dicts.

Tool responses are consumed by an LLM, so payloads are kept small: long
time series are downsampled, floats are rounded and lists are capped.
"""

from __future__ import annotations

import math
import statistics
import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

import pandas as pd

MAX_SERIES_POINTS = 60
BREAKOUT_THRESHOLD = 5000  # Google reports "Breakout" as +5000%
SCALE_NOTE = "0-100 relative to the peak across all keywords in this query"

# Title angles (roadmap N6). Order matters: the first matching rule wins, so the
# more specific intents (comparison, definition, release questions) are checked
# before the broad "how-to" catch-all; the generic news rule stays last.
ANGLES: tuple[str, ...] = ("how-to", "comparison", "listicle", "definition", "verdict", "news")
_ANGLE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        # "when X released / launched / comes out" is a date question, not a how-to.
        "news",
        re.compile(
            r"^when\b.*\b(release[sd]?|launch(ed|es)?|come[s]?\s+out|came\s+out|announce[sd]?"
            r"|available|drop(ped|s)?)\b",
            re.I,
        ),
    ),
    (
        "comparison",
        re.compile(
            r"\b(vs\.?|versus|compared?\s+to|comparison|difference\s+between|alternatives?\s+to"
            r"|better\s+than|or(?!\s+not\b))\b",
            re.I,
        ),
    ),
    (
        "definition",
        re.compile(
            r"^(what\s+(is|are|does|do)|who\s+(is|are|was))\b|\b(meaning|definition|explained)\b",
            re.I,
        ),
    ),
    (
        # Yes/no questions want a verdict, not steps; "can ..." asks about ability and stays how-to.
        "verdict",
        re.compile(r"^(is|are|was|were|does|do|did|should|will|would|could)\b", re.I),
    ),
    (
        "how-to",
        re.compile(
            r"^(how\s+(to|do|does|can|long|much|many|often)|why|when|where|can)\b"
            r"|\b(tutorial|guide|steps?|diy|recipe)\b",
            re.I,
        ),
    ),
    (
        "listicle",
        re.compile(r"\b(best|top(\s+\d+)?|ideas|examples|tips|types\s+of|list\s+of|cheap(est)?)\b", re.I),
    ),
    (
        "news",
        re.compile(
            r"\b(news|update[sd]?|release[sd]?|launch(ed|es)?|announce[sd]?|leak(ed|s)?|recall"
            r"|lawsuit|20\d\d)\b",
            re.I,
        ),
    ),
)

# Interrogative prefixes that make a search query a question (roadmap N2).
QUESTION_RE = re.compile(
    r"^(how|why|what|when|where|which|who|whom|whose|can|could|should|would|will|is|are|was"
    r"|were|does|do|did|has|have)\b",
    re.I,
)


def _local_angle(text: str, local_angles: dict[str, str] | None) -> str | None:
    """Angle for a local prefix; only unambiguous multiword prefixes match mid-query."""
    if not local_angles:
        return None
    folded = strip_accents(normalise_query(text))
    for prefix, angle in sorted(local_angles.items(), key=lambda item: len(item[0]), reverse=True):
        norm_prefix = strip_accents(normalise_query(prefix))
        if not norm_prefix:
            continue
        if " " in norm_prefix:
            if re.search(rf"\b{re.escape(norm_prefix)}\b", folded):
                return angle
        elif folded == norm_prefix or folded.startswith(norm_prefix + " "):
            return angle
    return None


def classify_angle(
    text: str | None, local_angles: dict[str, str] | None = None
) -> str | None:
    """Tag a query/title with a content angle, or ``None`` when no rule matches.

    Local prefix mappings take precedence over the English rules.
    """
    if not text:
        return None
    local = _local_angle(text, local_angles)
    if local is not None:
        return local
    for angle, rule in _ANGLE_RULES:
        if rule.search(text):
            return angle
    return None


def tag_angles(
    items: list[dict[str, Any]],
    key: str = "name",
    local_angles: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Add ``angle`` to every item in place (from ``item[key]``)."""
    for it in items:
        it["angle"] = classify_angle(it.get(key), local_angles)
    return items


def is_question(text: str | None, local_angles: dict[str, str] | None = None) -> bool:
    if not text:
        return False
    question_angles = {
        prefix: angle
        for prefix, angle in (local_angles or {}).items()
        if strip_accents(normalise_query(prefix)) != "vs"
    }
    return QUESTION_RE.match(text.strip()) is not None or _local_angle(text, question_angles) is not None


def normalise_query(text: str) -> str:
    """Canonical form for de-duplication: lowercase, no punctuation, single spaces."""
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def strip_accents(text: str) -> str:
    """Drop diacritics ("cómo" -> "como"): Google Autocomplete answers an accented
    prefix with unaccented completions as often as not, and users type both."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def extract_questions(
    *sources: tuple[str, list[dict[str, Any]]],
    limit: int,
    local_angles: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Collect question-shaped queries from related lists.

    ``sources`` are ``(label, items)`` pairs in priority order (e.g. rising
    before top). Duplicates are removed by normalised form (accent-folded for localised
    questions); the first source that mentions a question keeps it.
    """
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for source, items in sources:
        for it in items:
            name = (it.get("name") or "").strip()
            if not is_question(name, local_angles):
                continue
            norm = normalise_query(name)
            if local_angles:
                norm = strip_accents(norm)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            entry: dict[str, Any] = {
                "question": name,
                "angle": classify_angle(name, local_angles) or "how-to",
                "source": source,
                "value": it.get("value"),
            }
            if it.get("is_breakout"):
                entry["is_breakout"] = True
            out.append(entry)
            if len(out) >= limit:
                return out
    return out


def _fmt_timestamp(ts: pd.Timestamp) -> str:
    """Date-only for daily/weekly series, ISO minute precision for intraday."""
    if ts.hour or ts.minute or ts.second:
        return ts.strftime("%Y-%m-%dT%H:%M")
    return ts.strftime("%Y-%m-%d")


def _to_native(value: Any) -> Any:
    """Convert numpy / pandas scalars to plain Python types."""
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return _fmt_timestamp(value)
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, 2)
    return value


def records(df: pd.DataFrame | None, limit: int | None = None) -> list[dict[str, Any]]:
    """DataFrame -> list of dicts with native types, optionally truncated."""
    if df is None or df.empty:
        return []
    if limit is not None:
        df = df.head(limit)
    out: list[dict[str, Any]] = []
    for row in df.to_dict(orient="records"):
        out.append({str(k): _to_native(v) for k, v in row.items()})
    return out


def _downsample(df: pd.DataFrame, max_points: int) -> pd.DataFrame:
    """Reduce a time-indexed frame to at most ``max_points`` rows by mean-bucketing."""
    if len(df) <= max_points:
        return df
    bucket = math.ceil(len(df) / max_points)
    groups = [i // bucket for i in range(len(df))]
    numeric = df.select_dtypes(include="number")
    agg = numeric.groupby(groups).mean().round(1)
    labels = df.index.to_series().groupby(groups).last()
    agg.index = labels.values
    return agg


def _thirds(values: list[float]) -> tuple[float, float]:
    """Means of the first and last third of a series (len >= 3)."""
    third = max(1, len(values) // 3)
    return sum(values[:third]) / third, sum(values[-third:]) / third


def _recent_quarters(values: list[float]) -> tuple[float, float]:
    """Means of the second-to-last and last quarter of a series (len >= 4).

    On a 12-month series this is the same window as ``growth_3m``, so the
    recent label and the growth figure always agree in sign.
    """
    quarter = max(1, len(values) // 4)
    recent = values[-quarter:]
    previous = values[-2 * quarter : -quarter]
    return sum(previous) / len(previous), sum(recent) / len(recent)


def _label(before: float, after: float) -> str:
    """rising / falling / stable from two window means; 'new' when before is zero."""
    if before == 0 and after == 0:
        return "no_interest"
    if before == 0:
        return "new"  # born inside the window; growth from zero is undefined
    change = (after - before) / before
    if change >= 0.25:
        return "rising"
    if change <= -0.25:
        return "falling"
    return "stable"


def _direction(values: list[float]) -> str:
    """Whole-window label: first third vs. last third means.

    ``new`` means the topic had no interest in the first third; use
    :func:`_direction_now` to know whether it is still growing.
    """
    if len(values) < 3:
        return "insufficient_data"
    return _label(*_thirds(values))


def _direction_now(values: list[float]) -> str:
    """Recent-slope label: last quarter vs. the quarter before it.

    Answers "should I write about this *now*": a topic that peaked mid-window and
    has been falling since reads ``falling`` here even when ``_direction`` is
    ``rising`` (or ``new``) for the whole period.
    """
    if len(values) < 4:
        return "insufficient_data"
    return _label(*_recent_quarters(values))


# 0.7.0 (backlog E3): where a trend is in its life, as one label with one action.
LIFECYCLE_STAGES: tuple[str, ...] = (
    "emerging", "accelerating", "peaking", "declining", "evergreen", "dormant", "unknown",
)
LIFECYCLE_MIN_DAYS = 180  # two ~3-month quarters; a shorter window is not a lifecycle
LIFECYCLE_MAX_DAYS = 550  # ~18 months; on a 5-year window a "quarter" is 15 months, not "now"
LIFECYCLE_STILL_GROWING = 0.10  # quarter-over-quarter growth that still counts as growing
LIFECYCLE_ACTIONS: dict[str, str] = {
    "emerging": "Write now: new and still growing; an early explainer has little competition.",
    "accelerating": "Write now: an established topic that is growing.",
    "peaking": (
        "Move fast or update: growth has stalled near its high, the window for a new page is closing."
    ),
    "declining": "Don't start a new page; refresh an existing one only if it still earns traffic.",
    "evergreen": "Durable page: steady demand, no deadline.",
    "dormant": "Skip: no search interest in recent months.",
    "unknown": "Too little data for a stage: use timeframe 'today 12-m' (or a broader term).",
}
LIFECYCLE_FLATTENED_ACTION = "Query it on its own: joint normalisation flattened this series."
LIFECYCLE_LONG_WINDOW_ACTION = (
    "This window is too long to say what is happening now: use timeframe 'today 12-m' for a "
    "lifecycle stage."
)
LIFECYCLE_SPIKE_NOTE = (
    "direction_now compares quarter averages, which a short spike moves; the typical week "
    "did not move that way, so the stage follows the typical week."
)
LIFECYCLE_CAVEAT = (
    "The step in the week of {date} is likely a Google sampling change, so this stage may "
    "reflect the data source rather than demand; read the curve on each side of it."
)


def _covered_days(index: Any) -> float | None:
    """Days a time index spans (end - start + one step); ``None`` when it is not a
    time index or has a single point."""
    if not isinstance(index, pd.DatetimeIndex) or len(index) < 2:
        return None
    step = pd.Series(index).diff().dropna().median()
    return float((index.max() - index.min() + step) / pd.Timedelta(days=1))


def _median(xs: list[float]) -> float:
    return float(statistics.median(xs)) if xs else 0.0


def _confirmed(label: str | None, robust: str, *, recent_run: int = 0) -> str | None:
    """A rising / falling / new label from window *means* counts only when the window
    *medians* move the same way: a two-week spike shifts a quarter's mean by a third
    and its median not at all.

    Exception: a brand-new topic that ends in ``SPARSE_FRESH_RUN`` or more consecutive
    non-zero weeks has a zero quarter median only because it just started; keep ``new``.
    """
    if label == "rising" and robust not in ("rising", "new"):
        return "stable"
    if label == "falling" and robust not in ("falling", "no_interest"):
        return "stable"
    if label == "new" and robust not in ("rising", "new") and recent_run < SPARSE_FRESH_RUN:
        return "no_interest" if robust == "no_interest" else "stable"
    return label


def lifecycle(
    vals: list[float],
    direction: str | None,
    direction_now: str | None,
    covered_days: float | None,
) -> dict[str, str]:
    """``{"stage", "action"}`` (+ ``note``) for one series, judged on the queried window.

    First match wins: unknown (under 180 days, over ~18 months, or no recent label),
    dormant, declining, emerging (no interest in the first third, growing now),
    accelerating, then for a flat recent slope: still growing >= 10 % a quarter ->
    accelerating, flat at its high -> peaking, otherwise evergreen.

    ``direction`` / ``direction_now`` compare window means; here they only count when
    the window medians agree, so a short spike does not read as growth for a quarter
    and as decline for the next. When that overrides ``direction_now``, ``note`` says
    so. Twelve months cannot tell a new topic from a seasonal one; ``validate_topic``
    checks five years for that.
    """

    def stage(name: str, note: str | None = None) -> dict[str, str]:
        out = {"stage": name, "action": LIFECYCLE_ACTIONS[name]}
        if note:
            out["note"] = note
        return out

    if covered_days is not None and covered_days > LIFECYCLE_MAX_DAYS:
        return {"stage": "unknown", "action": LIFECYCLE_LONG_WINDOW_ACTION}
    if (
        covered_days is None
        or covered_days < LIFECYCLE_MIN_DAYS
        or direction_now in (None, "insufficient_data")
    ):
        return stage("unknown")

    q = max(1, len(vals) // 4)
    third = max(1, len(vals) // 3)
    last, prev = _median(vals[-q:]), _median(vals[-2 * q : -q])
    recent_run = 0
    for x in reversed(vals):
        if x <= 0:
            break
        recent_run += 1
    now = _confirmed(direction_now, _label(prev, last), recent_run=recent_run)
    whole = _confirmed(
        direction, _label(_median(vals[:third]), _median(vals[-third:])), recent_run=recent_run
    )
    note = LIFECYCLE_SPIKE_NOTE if now != direction_now else None

    if now == "no_interest":
        return stage("dormant", note)
    if now == "falling":
        return stage("declining", note)
    if now in ("rising", "new"):
        return stage("emerging" if whole == "new" else "accelerating", note)

    rest = vals[: -2 * q]
    half = len(rest) // 2
    early = max(_median(rest[:half]), _median(rest[half:]))
    if whole in ("rising", "new") and max(last, prev) >= early:
        still_growing = prev > 0 and (last - prev) / prev >= LIFECYCLE_STILL_GROWING
        return stage("accelerating" if still_growing else "peaking", note)
    return stage("evergreen", note)


_GROWTH_WINDOWS: dict[str, int] = {"growth_3m": 91, "growth_12m": 365}
GROWTH_NOTE = (
    "growth_3m needs at least 6 months of data (timeframe 'today 12-m'); "
    "growth_12m needs 'today 5-y'. Both compare the mean of the last window with the "
    "window before it."
)


def _pct_change(before: float, after: float) -> float | None:
    if not math.isfinite(before) or not math.isfinite(after) or before <= 0:
        return None  # growth from zero is undefined
    change = 100.0 * (after - before) / before
    return round(change, 1) if math.isfinite(change) else None


def _growth_windows(series: pd.Series) -> dict[str, float | None]:
    """% change of the mean over the last N days vs. the N days before that.

    ``None`` when the series does not span the two windows (roadmap C16) or
    when the index is not time-based.
    """
    out: dict[str, float | None] = {name: None for name in _GROWTH_WINDOWS}
    if len(series) < 4 or not isinstance(series.index, pd.DatetimeIndex):
        return out
    end = series.index.max()
    start = series.index.min()
    # Google buckets series (daily / weekly / monthly): each point covers one
    # ``step``, and the earliest bucket may start up to one step late, so the
    # covered span is (end - start + step) with one bucket of tolerance.
    step = pd.Series(series.index).diff().dropna().median()
    covered = end - start + step
    for name, days in _GROWTH_WINDOWS.items():
        window = pd.Timedelta(days=days)
        if covered < 2 * window - step:
            continue
        recent = series[series.index > end - window]
        previous = series[(series.index <= end - window) & (series.index > end - 2 * window)]
        if len(recent) < 2 or len(previous) < 2:
            continue
        out[name] = _pct_change(float(previous.mean()), float(recent.mean()))
    return out


def _growth_note(growth: dict[str, float | None]) -> str | None:
    """Explain null growth fields instead of leaving them silent."""
    return GROWTH_NOTE if any(val is None for val in growth.values()) else None


# Level shifts: a sustained step that growth windows spanning it would report as demand
# (2026-07-12: five unrelated series stepped down 30-50 % at once, a Google sampling change).
LEVEL_SHIFT_WINDOW = 4  # points on each side of the step
LEVEL_SHIFT_MIN_CHANGE = 0.30  # relative change between the two window means
LEVEL_SHIFT_HOLD = 0.15  # every later window must stay this far on the new side
LEVEL_SHIFT_LOOKBACK = 12  # a level held this recently is a season/spike ending, not a shift
LEVEL_SHIFT_MIN_MEAN = 2.0  # below this the series is flattened by joint normalisation
FLATTENED_BY_MEAN = 30.0  # ... when another series in the call is above this
# Weeks in which Google's own sampling changed. Observed, not announced: a step there is
# treated as an artifact even when only one keyword was queried (0.7.0, backlog L2).
KNOWN_SOURCE_SHIFTS: tuple[dict[str, str], ...] = (
    {
        "date": "2026-07-12",
        "direction": "down",
        "note": (
            "Unrelated keywords stepped down 30-50% in the same week and stayed there while "
            "Search Console showed no change for the same queries. Observed by the maintainer; "
            "not confirmed by Google."
        ),
    },
)


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _window_means(vals: list[float], w: int) -> list[float]:
    """``means[j]`` = mean of ``vals[j:j+w]``."""
    return [_mean(vals[j : j + w]) for j in range(len(vals) - w + 1)]


def _step_shape_ok(vals: list[float], windows: list[float], i: int, w: int) -> tuple[float, float, float] | None:
    """``(change, before, after)`` when the window means around ``i`` differ by >= 30 %,
    the before window is steadier than the step and the new level was not held within
    LEVEL_SHIFT_LOOKBACK points; else ``None``. Shared by both detectors."""
    before, after = windows[i - w], windows[i]
    if before <= 0:
        return None
    change = (after - before) / before
    if abs(change) < LEVEL_SHIFT_MIN_CHANGE:
        return None
    if max(vals[i - w : i]) - min(vals[i - w : i]) > abs(after - before):
        return None
    for j in range(max(0, i - w - LEVEL_SHIFT_LOOKBACK), i - w):
        if abs(windows[j] - after) / before < LEVEL_SHIFT_HOLD:
            return None
    return change, before, after


def _locate_step(vals: list[float], i: int, w: int, sign: float) -> int:
    """The week with the largest single change in the step's direction around ``i``."""
    lo, hi = max(1, i - w + 1), min(len(vals) - 1, i + w - 1)
    return max(range(lo, hi + 1), key=lambda k: sign * (vals[k] - vals[k - 1]))


def _shift_record(series: pd.Series, vals: list[float], k: int, w: int) -> dict[str, Any]:
    before = _mean(vals[max(0, k - w) : k])
    after = _mean(vals[k : k + w])
    post = vals[k:]
    date = series.index[k]
    return {
        "date": _to_native(date) if isinstance(date, pd.Timestamp) else str(date),
        "change_pct": round(100.0 * (after - before) / before, 1) if before > 0 else None,
        "before_mean": round(before, 1),
        "after_mean": round(after, 1),
        "post_shift_change_pct": _pct_change(_mean(post[:w]), _mean(post[-w:])) if len(post) >= 2 * w else None,
        "shared": False,
        "_index": k,
    }


def _collapse_steps(series: pd.Series, vals: list[float], located: dict[int, float], w: int) -> list[dict[str, Any]]:
    """``{week index: change}`` -> one record per step, steps closer than ``w`` merged
    into the larger one, oldest first."""
    kept: list[tuple[int, float]] = []
    for k, change in sorted(located.items(), key=lambda kv: -abs(kv[1])):
        if all(abs(k - other) >= w for other, _ in kept):
            kept.append((k, change))
    return [_shift_record(series, vals, k, w) for k, _ in sorted(kept)]


def detect_level_shifts(series: pd.Series) -> list[dict[str, Any]]:
    """Every sustained step in a series, oldest first.

    Beyond :func:`_step_shape_ok`: every later window stays >= 15 % on the new side
    and the level before was steady for 8 points (not a ramp). Steps are dated at
    the largest single change in their window, so neighbouring candidates collapse.
    """
    vals = [float(x) for x in series.tolist()]
    n, w = len(vals), LEVEL_SHIFT_WINDOW
    if n < 3 * w:
        return []
    windows = _window_means(vals, w)
    located: dict[int, float] = {}
    for i in range(2 * w, n - w + 1):
        shape = _step_shape_ok(vals, windows, i, w)
        if shape is None:
            continue
        change, before, _after = shape
        sign = 1.0 if change > 0 else -1.0
        if any(sign * (windows[j] - before) / before < LEVEL_SHIFT_HOLD for j in range(i + 1, n - w + 1)):
            continue  # reverted (or faded) later: not a sustained shift
        prior = windows[i - 2 * w]
        if prior > 0 and abs(before - prior) / prior >= LEVEL_SHIFT_MIN_CHANGE:
            continue  # the "before" level is itself a jump (ramp or spike)
        k = _locate_step(vals, i, w, sign)
        if abs(change) > abs(located.get(k, 0.0)):
            located[k] = change
    return _collapse_steps(series, vals, located, w)


def detect_level_shift(series: pd.Series) -> dict[str, Any] | None:
    """The largest sustained step of :func:`detect_level_shifts`, or ``None``."""
    steps = detect_level_shifts(series)
    if not steps:
        return None
    best = max(steps, key=lambda s: abs(s["change_pct"] or 0))
    return {k: v for k, v in best.items() if k != "_index"}


def _loose_step(vals: list[float], windows: list[float], k: int, w: int) -> str | None:
    """``"up"`` / ``"down"`` when index ``k`` (``2w <= k <= len(vals) - w``) is a step by
    the looser test used when there is outside evidence (another series, a known date):
    a >= 30 % week-over-week change, :func:`_step_shape_ok`, a steady prior level and
    the next four points on the new side. The rest of the series need not hold."""
    prev = vals[k - 1]
    if prev <= 0 or abs(vals[k] - prev) / prev < LEVEL_SHIFT_MIN_CHANGE:
        return None
    shape = _step_shape_ok(vals, windows, k, w)
    if shape is None:
        return None
    change, before, _after = shape
    prior = windows[k - 2 * w]
    if prior > 0 and abs(before - prior) / prior >= LEVEL_SHIFT_MIN_CHANGE:
        return None
    sign = 1.0 if change > 0 else -1.0
    if sign * (vals[k] - prev) < 0:
        return None
    if any(sign * (v - before) / before < LEVEL_SHIFT_HOLD for v in vals[k : k + w]):
        return None  # one of the next four points came back: a spike, not a step
    return "up" if sign > 0 else "down"


def shared_level_shifts(series_by_kw: dict[str, pd.Series]) -> list[dict[str, Any]]:
    """Weeks where two or more series step the same way: ``[{index, direction, keywords}]``.

    Looser than the per-series test on purpose (a shared step is evidence by itself):
    a >= 30 % week-over-week change, :func:`_step_shape_ok`, a steady prior level,
    and the next four points on the new side. The rest of the series need not hold.
    """
    w = LEVEL_SHIFT_WINDOW
    prepared: dict[str, tuple[list[float], list[float]]] = {}
    for kw, series in series_by_kw.items():
        vals = [float(x) for x in series.tolist()]
        if len(vals) >= 3 * w:
            prepared[kw] = (vals, _window_means(vals, w))
    if len(prepared) < 2:
        return []
    n = min(len(vals) for vals, _ in prepared.values())
    found: dict[tuple[int, str], list[str]] = {}
    for k in range(2 * w, n - w + 1):
        for kw, (vals, windows) in prepared.items():
            direction = _loose_step(vals, windows, k, w)
            if direction is not None:
                found.setdefault((k, direction), []).append(kw)
    return [
        {"index": k, "direction": direction, "keywords": kws}
        for (k, direction), kws in sorted(found.items())
        if len(kws) >= 2
    ]


def _mark_known_shifts(
    series_by_kw: dict[str, pd.Series], shifts: dict[str, list[dict[str, Any]]]
) -> None:
    """Label a detected step that falls on a known source shift (in place:
    ``known_source_shift`` = the date).

    Only a step the detector already found is labelled, and only when it is dated in
    the bucket that contains the known date or the one after it (the week of, or the
    week after; the month of, or the month after; for daily series, within 7 days on or
    after the date) and moves in the known direction. A step before the date is real
    demand; a dip that recovered is not a step at all.
    """
    for kw, series in series_by_kw.items():
        index = series.index
        steps = shifts.get(kw) or []
        if not steps or not isinstance(index, pd.DatetimeIndex) or len(index) < 2:
            continue
        step_days = _index_step_days(index)
        for known in KNOWN_SOURCE_SHIFTS:
            when = pd.Timestamp(known["date"])
            if index.tz is not None:
                when = when.tz_localize(index.tz)
            # The bucket holding the date: the last point at or before it.
            pos = int(index.searchsorted(when, side="right")) - 1
            if pos < 0 or when >= index[-1] + pd.Timedelta(days=max(step_days, 1.0)):
                continue  # the series does not span the date
            down = known["direction"] == "down"
            for step in steps:
                idx_pos = step["_index"]
                if step_days < 7.0:
                    step_ts = index[idx_pos]
                    in_window = when <= step_ts <= when + pd.Timedelta(days=7)
                else:
                    in_window = idx_pos in (pos, pos + 1)
                if (
                    in_window
                    and step.get("change_pct") is not None
                    and (step["change_pct"] < 0) == down
                ):
                    step["known_source_shift"] = known["date"]


def _shift_affects_growth(
    series: pd.Series, shift_date: Any, growth_3m: float | None
) -> bool:
    """True when growth_3m exists and its comparison windows span the step."""
    if growth_3m is None:
        return False
    if not isinstance(series.index, pd.DatetimeIndex):
        return True
    span = pd.Timedelta(days=2 * _GROWTH_WINDOWS["growth_3m"])
    return bool(pd.Timestamp(shift_date) > series.index.max() - span)


def _index_step_days(index: Any) -> float:
    """Median spacing of a time index in days (0 for a non-time index)."""
    if not isinstance(index, pd.DatetimeIndex) or len(index) < 2:
        return 0.0
    step = pd.Series(index).diff().dropna().median()
    return float(step / pd.Timedelta(days=1))


def level_shift_warnings(
    shifts: dict[str, list[dict[str, Any]]], tolerance_days: float = 0.0
) -> list[dict[str, Any]]:
    """One warning per step week and direction. Same-direction steps at most
    ``tolerance_days`` apart group into one warning dated at the most common week;
    two or more keywords in a group means ``likely_artifact``."""
    entries: list[tuple[Any, str, str, float, str | None]] = []  # (timestamp, date, kw, change, known shift)
    for kw, steps in shifts.items():
        for s in steps:
            if s.get("change_pct") is None:
                continue
            try:
                ts = pd.Timestamp(s["date"])
            except (TypeError, ValueError):
                ts = None
            entries.append((ts, s["date"], kw, float(s["change_pct"]), s.get("known_source_shift")))
    out: list[dict[str, Any]] = []
    for direction in ("down", "up"):
        mine = [e for e in entries if (e[3] < 0) == (direction == "down")]
        mine.sort(key=lambda e: (e[0] is None, e[0] or 0, e[1]))
        clusters: list[list[tuple[Any, str, str, float, str | None]]] = []
        for e in mine:
            last = clusters[-1][-1] if clusters else None
            close = (
                last is not None
                and e[0] is not None
                and last[0] is not None
                and (e[0] - last[0]) <= pd.Timedelta(days=tolerance_days)
            )
            if close or (last is not None and e[0] is None and last[1] == e[1]):
                clusters[-1].append(e)
            else:
                clusters.append([e])
        for cluster in clusters:
            dates = Counter(e[1] for e in cluster)
            known = next((e[4] for e in cluster if e[4]), None)
            # On a date tie, prefer the known source-shift date if present so a real
            # drop one bucket earlier does not misdate a known-shift warning.
            week = min(dates, key=lambda d: (-dates[d], d != known, d))
            kws = list(dict.fromkeys(e[2] for e in cluster))
            change = round(_mean([e[3] for e in cluster]), 1)
            shared = len(kws) >= 2
            if shared:
                head = (
                    f"{len(kws)} series stepped {direction} together in the week of {week} "
                    f"({', '.join(kws)}) and stayed there; a shared step is usually a change in "
                    "Google's sampling, not in demand (or a season they all share)."
                )
                if known:
                    head += f" It matches a known Google Trends sampling change ({known})."
            elif known:
                head = (
                    f"'{kws[0]}' stepped {direction} {abs(change):g}% in the week of {week} and "
                    f"stayed there, matching a known Google Trends sampling change ({known}): "
                    "likely not a change in demand."
                )
            else:
                head = f"'{kws[0]}' stepped {direction} {abs(change):g}% in the week of {week} and stayed there."
            warning: dict[str, Any] = {
                "type": "level_shift",
                "date": week,
                "direction": direction,
                "change_pct": change,
                "shared_by": kws,
                "likely_artifact": shared or bool(known),
                "message": head
                + " Direction and direction_now figures whose windows span that week may "
                "overstate the change; growth_3m is affected too when available. Read the "
                "curve on each side of it.",
            }
            if known:
                warning["known_source_shift"] = known
            out.append(warning)
    out.sort(key=lambda w_: (str(w_["date"]), w_["direction"]))
    return out


def _change_phrase(before: float, after: float) -> str:
    change = round(100.0 * (after - before) / before)
    verb = "rose" if change > 0 else "fell" if change < 0 else "held flat"
    return f"{verb} {abs(change)}%" if change else verb


def _insight(
    kw: str,
    vals: list[float],
    direction: str,
    peak: Any,
    peak_date: Any,
    direction_now: str | None = None,
) -> str:
    """One plain-English sentence per keyword so the model needs no arithmetic.

    When the whole-window and recent labels disagree the sentence says so, e.g.
    "rose 182% ... but fell 45% in the last third (falling)".
    """
    if direction == "insufficient_data":
        return f"Too few data points to judge the trend for '{kw}'."
    if direction == "no_interest":
        if any(vals):
            tail = f", peaking at {peak} on {peak_date}" if peak is not None and peak_date else ""
            return (
                f"Interest in '{kw}' rose from zero and returned to zero during the period"
                f"{tail} (no_interest)."
            )
        return f"'{kw}' shows no measurable search interest in this period."
    first, last = _thirds(vals)
    if first > 0:
        head = (
            f"Interest in '{kw}' {_change_phrase(first, last)} between the first and "
            "last third of the period"
        )
    else:
        head = f"Interest in '{kw}' appeared from zero during the period"
    tail = f", peaking at {peak} on {peak_date}" if peak is not None and peak_date else ""
    now = direction_now if direction_now is not None else _direction_now(vals)
    if now in (direction, "insufficient_data", "no_interest", "new"):
        return f"{head}{tail} ({direction})."
    previous, recent = _recent_quarters(vals)
    move = _change_phrase(previous, recent) if previous > 0 else "moved from zero"
    reversal = now == "falling" or (now == "rising" and direction == "falling")
    joiner = "but" if reversal else "and"
    return f"{head}{tail}, {joiner} {move} in the last quarter of the period ({now})."


def interest_over_time(
    df: pd.DataFrame | None, keywords: Iterable[str], max_points: int = MAX_SERIES_POINTS
) -> dict[str, Any]:
    """Shape an interest_over_time frame into points + per-keyword summary."""
    kws = list(keywords)
    if df is None or df.empty:
        return {
            "points": [],
            "summary": {kw: {"available": False} for kw in kws},
            "original_points": 0,
            "downsampled": False,
            "scale": SCALE_NOTE,
            "warnings": [],
            "note": "Google returned no data for this query (too little search volume?).",
        }

    complete = df
    partial_flags = None
    if "isPartial" in df.columns:
        partial_flags = df["isPartial"].astype(bool)
        complete = df.drop(columns=["isPartial"])

    summary: dict[str, Any] = {}
    shifts: dict[str, list[dict[str, Any]]] = {}
    shift_series: dict[str, pd.Series] = {}
    for kw in kws:
        if kw not in complete.columns:
            summary[kw] = {"available": False}
            continue
        series = complete[kw]
        if not isinstance(series, pd.Series):
            summary[kw] = {"available": False}
            continue
        stats_series = series
        if partial_flags is not None and int((~partial_flags).sum()) >= 3:
            stats_series = series[~partial_flags]
        clean: list[tuple[Any, float]] = []
        for idx, value in stats_series.items():
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(number):
                clean.append((idx, number))
        stats_series = pd.Series(
            [value for _, value in clean], index=[idx for idx, _ in clean], dtype=float
        )
        if stats_series.empty:
            summary[kw] = {"available": False}
            continue
        vals = stats_series.tolist()
        peak_idx = stats_series.idxmax()
        direction = _direction(vals)
        direction_now = _direction_now(vals)
        peak = _to_native(stats_series.max()) if len(stats_series) else None
        peak_date = _to_native(peak_idx) if peak_idx is not None else None
        growth = _growth_windows(stats_series)
        summary[kw] = {
            "available": True,
            "mean": round(sum(vals) / len(vals), 1) if vals else 0,
            "latest": _to_native(stats_series.iloc[-1]) if len(stats_series) else None,
            "peak": peak,
            "peak_date": peak_date,
            "direction": direction,
            "direction_now": direction_now,
            **growth,
            "insight": _insight(kw, vals, direction, peak, peak_date, direction_now),
            "lifecycle": lifecycle(vals, direction, direction_now, _covered_days(stats_series.index)),
        }
        growth_note = _growth_note(growth)
        if growth_note:
            summary[kw]["growth_note"] = growth_note
        if summary[kw]["mean"] >= LEVEL_SHIFT_MIN_MEAN:
            shift_series[kw] = stats_series
            shifts[kw] = detect_level_shifts(stats_series)

    # A shared step is reported for every series, whatever the per-series rules said.
    w = LEVEL_SHIFT_WINDOW
    for shared in shared_level_shifts(shift_series):
        for kw in shared["keywords"]:
            vals = [float(x) for x in shift_series[kw].tolist()]
            hit = next((s for s in shifts[kw] if abs(s["_index"] - shared["index"]) <= 1), None)
            if hit is None:
                hit = _shift_record(shift_series[kw], vals, shared["index"], w)
                shifts[kw].append(hit)
                shifts[kw].sort(key=lambda s: s["_index"])
            hit["shared"] = True
    _mark_known_shifts(shift_series, shifts)
    for kw, steps in shifts.items():
        if not steps:
            continue
        # Only a likely artifact (shared or known step) inside the direction_now window
        # qualifies the lifecycle: a topic's own take-off is also reported as a step.
        n_points = len(shift_series[kw])
        recent_from = n_points - 2 * max(1, n_points // 4)
        artifacts = [
            step
            for step in steps
            if (step.get("shared") or step.get("known_source_shift")) and step["_index"] >= recent_from
        ]
        if artifacts:
            summary[kw]["lifecycle"]["caveat"] = LIFECYCLE_CAVEAT.format(date=artifacts[-1]["date"])
        for step in steps:
            step.pop("_index", None)
            step["growth_affected"] = _shift_affects_growth(
                shift_series[kw], step["date"], summary[kw]["growth_3m"]
            )
            verb = "down" if (step["change_pct"] or 0) < 0 else "up"
            step["warning"] = (
                f"Interest stepped {verb} {abs(step['change_pct'] or 0):g}% in the week of "
                f"{step['date']} and stayed there"
                + ("; growth_3m spans that step and overstates the change." if step["growth_affected"] else ".")
                + (" Other series in this call stepped the same week: likely a Google sampling change." if step["shared"] else "")
                + (
                    f" It matches a known Google Trends sampling change ({step['known_source_shift']}): "
                    "likely not a change in demand."
                    if step.get("known_source_shift")
                    else ""
                )
            )
        summary[kw]["level_shifts"] = steps
        summary[kw]["level_shift"] = max(steps, key=lambda s: abs(s["change_pct"] or 0))

    warnings = level_shift_warnings(shifts, tolerance_days=_index_step_days(complete.index))
    means = {kw: s["mean"] for kw, s in summary.items() if s.get("available")}
    if means and max(means.values()) > FLATTENED_BY_MEAN:
        flattened = [kw for kw, m in means.items() if m < LEVEL_SHIFT_MIN_MEAN]
        for kw in flattened:
            summary[kw]["lifecycle"] = {"stage": "unknown", "action": LIFECYCLE_FLATTENED_ACTION}
        if flattened:
            big = max(means, key=means.get)  # type: ignore[arg-type]
            warnings.append(
                {
                    "type": "flattened",
                    "shared_by": flattened,
                    "message": (
                        f"Joint normalisation flattened {', '.join(flattened)} (mean below "
                        f"{LEVEL_SHIFT_MIN_MEAN:g} while '{big}' is above {FLATTENED_BY_MEAN:g}): "
                        "its curve, direction and any level shift cannot be read here. Fetch it "
                        "in a separate call, or compare keywords of similar size."
                    ),
                }
            )

    sampled = _downsample(complete, max_points)
    points: list[dict[str, Any]] = []
    for idx, row in sampled.iterrows():
        entry: dict[str, Any] = {
            "date": _to_native(idx) if isinstance(idx, pd.Timestamp) else str(idx),
            "values": {str(k): _to_native(v) for k, v in row.items()},
        }
        if partial_flags is not None and idx in partial_flags.index:
            flag = partial_flags.loc[idx]
            is_partial = bool(flag.iloc[-1]) if isinstance(flag, pd.Series) else bool(flag)
            if is_partial:
                entry["is_partial"] = True
        points.append(entry)

    return {
        "points": points,
        "summary": summary,
        "original_points": int(len(complete)),
        "downsampled": len(sampled) != len(complete),
        "scale": SCALE_NOTE,
        "warnings": warnings,
    }



def related_list(df: pd.DataFrame | None, limit: int, *, label: str) -> list[dict[str, Any]]:
    """Shape related_queries / related_topics frames.

    ``label`` is the column that carries the name ('query' or 'topic_title').
    """
    if df is None or df.empty:
        return []
    out: list[dict[str, Any]] = []
    for rec in records(df, limit):
        name = rec.get(label) or rec.get("query") or rec.get("topic_title")
        item: dict[str, Any] = {"name": name, "value": rec.get("value")}
        if "topic_type" in rec:
            item["type"] = rec["topic_type"]
        if "topic_mid" in rec:
            item["mid"] = rec["topic_mid"]
        out.append(item)
    return out


def mark_breakouts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flag 'Breakout' (>=5000% growth) entries in a rising list."""
    for it in items:
        v = it.get("value")
        it["growth_pct"] = v
        it["is_breakout"] = bool(isinstance(v, (int, float)) and v >= BREAKOUT_THRESHOLD)
    return items


# Suspect rising queries: manipulation campaigns attach one name to many unrelated
# queries so each is a "Breakout". Google's number is kept; composites exclude them.
_SUSPECT_MIN_ITEMS = 3
_SUSPECT_MAX_OVERLAP = 0.34  # residual token Jaccard above this = genuinely related items
_DOMAIN_RE = re.compile(r"(^|\s)([\w-]+)\s?\.\s?(com|net|org|io|co|app|ai|dev|xyz|info)(\s|$)")
_STOPWORDS = frozenset(
    "a an the and or of in on for to with vs versus is are how what why when where who "
    "can do does best top new free near me my your its it this that from by at as be".split()
)


def _shingles(tokens: list[str]) -> set[tuple[str, ...]]:
    """Bigrams and trigrams. Single tokens are deliberately not markers: one brand
    word across several product queries (``breville ...``) is normal, whereas the
    injection pattern seen in the wild is a full personal name."""
    out: set[tuple[str, ...]] = set()
    for n in (2, 3):
        out.update(tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1))
    return out


def flag_suspects(
    rising: list[dict[str, Any]], top: list[dict[str, Any]], seed: str
) -> list[dict[str, Any]]:
    """Mark rising items that look like injected spam with ``suspect`` / ``suspect_reason``.

    A marker (2-3-token shingle) is suspicious when it is not part of the seed,
    appears in at least three rising items, never appears in an on-topic top item,
    and the items carrying it have little else in common. Domain-like items
    (``brand .com``) are flagged on their own.
    """
    seed_tokens = set(normalise_query(seed).split())
    top_text = " ".join(normalise_query(t.get("name") or "") for t in top if not t.get("off_topic"))
    tokens_by_idx: list[list[str]] = []
    carriers: dict[tuple[str, ...], list[int]] = {}
    for i, it in enumerate(rising):
        toks = normalise_query(it.get("name") or "").split()
        tokens_by_idx.append(toks)
        for sh in _shingles(toks):
            # A marker needs at least one content word that is not the seed itself;
            # "best <seed>" or "<seed> machine" are ordinary query shapes.
            if not (set(sh) - seed_tokens - _STOPWORDS):
                continue
            carriers.setdefault(sh, []).append(i)

    reasons: dict[int, str] = {}
    for sh in sorted(carriers, key=lambda s: (-len(s), s)):
        idxs = carriers[sh]
        if len(idxs) < _SUSPECT_MIN_ITEMS:
            continue
        if all(i in reasons for i in idxs):
            continue  # already explained by a longer shingle
        phrase = " ".join(sh)
        if re.search(rf"\b{re.escape(phrase)}\b", top_text):
            continue  # also a top query: a real sub-topic, not an injection
        residuals = [
            set(tokens_by_idx[i]) - set(sh) - seed_tokens - _STOPWORDS for i in idxs
        ]
        pairs = [(a, b) for n, a in enumerate(residuals) for b in residuals[n + 1 :]]
        overlap = (
            sum(len(a & b) / len(a | b) for a, b in pairs if a | b) / len(pairs) if pairs else 0.0
        )
        if overlap > _SUSPECT_MAX_OVERLAP:
            continue
        for i in idxs:
            reasons.setdefault(
                i,
                f"repeated token '{phrase}' across {len(idxs)} unrelated rising queries, "
                "absent from top queries",
            )

    domains: list[tuple[int, str]] = []  # (index, domain label) of domain-like items
    for i, it in enumerate(rising):
        match = _DOMAIN_RE.search((it.get("name") or "").lower())
        if match:
            domains.append((i, match.group(2).replace("-", "")))
            if i not in reasons:
                reasons[i] = "domain-like rising query (looks like a site promoting itself)"
    # The campaign appends the domain label as words ("abrahamquirosvillalba .com" ->
    # "... abraham quiros villalba"); a 2+ token run is a name, a single token a brand word.
    for di, label in domains:
        for i, toks in enumerate(tokens_by_idx):
            if i == di or i in reasons:
                continue
            run = _token_run_for(toks, label)
            if run:
                reasons[i] = (
                    f"carries the name '{run}' of the domain-like rising query "
                    f"'{rising[di].get('name')}'"
                )

    for i, it in enumerate(rising):
        if i in reasons:
            it["suspect"] = True
            it["suspect_reason"] = reasons[i]
    return rising


def _token_run_for(tokens: list[str], label: str) -> str | None:
    """The 2+ token run of ``tokens`` whose concatenation equals ``label``, if any."""
    for n in range(2, len(tokens) + 1):
        for i in range(len(tokens) - n + 1):
            if "".join(tokens[i : i + n]) == label:
                return " ".join(tokens[i : i + n])
    return None


# Off-topic queries: unrelated searches listed as breakouts from a tiny base ("how to
# bake a cake" under an AI-tool seed) or at the bottom of the top list. Generic words
# carry no relevance ("make" must not vouch for "how to make sushi"); seed words always do.
_GENERIC_WORDS = frozenset(
    "make work works working best free near download github login app apps online web "
    "website page pdf video youtube reddit review reviews price cost cheap buy sale deal "
    "guide tutorial example examples list ideas tips meaning".split()
)
OFF_TOPIC_TOP_MIN_VALUE = 10  # top junk sits at 0-3, real top queries at 15+


def _content_tokens(text: str) -> set[str]:
    """Normalised, plural-folded words minus stopwords. Exact matches only: a shared
    prefix ("work" / "workflow", "code" / "codex") is not a shared word."""
    return {_fold_token(t) for t in normalise_query(text).split() if t not in _STOPWORDS}


def flag_off_topic(
    rising: list[dict[str, Any]],
    top: list[dict[str, Any]],
    seed: str,
    context: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Mark junk in both related lists as ``off_topic`` / ``off_topic_reason``.

    Relevant = shares a word with the seed, ``context`` (other seeds) or an on-topic
    top query (one that shares a seed word or has value >= OFF_TOPIC_TOP_MIN_VALUE).
    Flags low-value top queries in place and rising *breakouts* only: a measured
    riser has a real base. Suspects are left to :func:`flag_suspects`.
    """
    seed_vocab = _content_tokens(seed)
    for extra in context:
        seed_vocab |= _content_tokens(extra)
    vocabulary = set(seed_vocab)
    for it in top:
        tokens = _content_tokens(it.get("name") or "")
        value = float(it.get("value") or 0)
        if tokens & seed_vocab or value >= OFF_TOPIC_TOP_MIN_VALUE:
            vocabulary |= tokens - _GENERIC_WORDS
    for it in top:
        value = float(it.get("value") or 0)
        if value >= OFF_TOPIC_TOP_MIN_VALUE or _content_tokens(it.get("name") or "") & vocabulary:
            continue
        it["off_topic"] = True
        it["off_topic_reason"] = (
            f"no word in common with '{seed}' or its other top queries, and a top value of "
            f"{value:g} (below {OFF_TOPIC_TOP_MIN_VALUE}): an unrelated search Google lists at the bottom"
        )
    for it in rising:
        if it.get("suspect") or not it.get("is_breakout"):
            continue
        if _content_tokens(it.get("name") or "") & vocabulary:
            continue
        it["off_topic"] = True
        it["off_topic_reason"] = (
            f"no word in common with '{seed}' or its top related queries; a breakout from a "
            "tiny base is usually an unrelated search"
        )
    return rising


def split_off_topic(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(on_topic, off_topic) partition of a flagged related list (top or rising)."""
    return (
        [it for it in items if not it.get("off_topic")],
        [it for it in items if it.get("off_topic")],
    )


def split_suspects(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(clean, suspect) partition of a flagged rising list."""
    clean = [it for it in items if not it.get("suspect")]
    suspect = [it for it in items if it.get("suspect")]
    return clean, suspect


def region_list(df: pd.DataFrame | None, keywords: list[str], limit: int) -> list[dict[str, Any]]:
    """Shape interest_by_region into a list sorted by combined interest."""
    if df is None or df.empty:
        return []
    present = [kw for kw in keywords if kw in df.columns]
    if not present:
        return []
    frame = df.copy()
    frame["_total"] = frame[present].sum(axis=1)
    frame = frame[frame["_total"] > 0].sort_values("_total", ascending=False).head(limit)
    out: list[dict[str, Any]] = []
    for name, row in frame.iterrows():
        entry: dict[str, Any] = {"region": str(name)}
        if "geoCode" in frame.columns:
            entry["geo_code"] = _to_native(row["geoCode"])
        entry["values"] = {kw: _to_native(row[kw]) for kw in present}
        out.append(entry)
    return out


def flatten_categories(tree: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Flatten Google's nested category tree into {id, name, path} rows."""
    result: list[dict[str, Any]] = []
    if not tree:
        return result

    def walk(node: dict[str, Any], path: list[str]) -> None:
        name = node.get("name")
        cid = node.get("id")
        here = path + [name] if name and name != "All categories" else path
        if cid is not None and name:
            result.append({"id": int(cid), "name": name, "path": " > ".join(here) or name})
        for child in node.get("children", []) or []:
            walk(child, here)

    walk(tree, [])
    return result


# ---------------------------------------------------------------- Google News (A5)
def publisher_table(articles: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Publisher frequency (mention / pitch targets) with share of all fetched articles."""
    counts = Counter((a.get("publisher") or "unknown") for a in articles)
    total = sum(counts.values()) or 1
    return [
        {"publisher": name, "articles": n, "share_pct": round(100.0 * n / total, 1)}
        for name, n in counts.most_common(limit)
    ]


def recency_histogram(
    articles: list[dict[str, Any]], now: datetime | None = None
) -> dict[str, Any]:
    """Cumulative age buckets (an article <24 h old counts in all three) plus range."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {
        "last_24h": 0,
        "last_7d": 0,
        "last_30d": 0,
        "older": 0,
        "undated": 0,
        "newest": None,
        "oldest": None,
    }
    dated: list[str] = []
    for a in articles:
        raw = a.get("published")
        if not raw:
            out["undated"] += 1
            continue
        ts = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        dated.append(raw)
        age_days = (now - ts).total_seconds() / 86400.0
        if age_days <= 1:
            out["last_24h"] += 1
        if age_days <= 7:
            out["last_7d"] += 1
        if age_days <= 30:
            out["last_30d"] += 1
        else:
            out["older"] += 1
    if dated:
        out["newest"], out["oldest"] = max(dated), min(dated)
    return out


def coverage_level(recency: dict[str, Any]) -> str:
    """Heuristic label from the 30-day count: none | low (<5) | moderate (<20) | high."""
    n = int(recency.get("last_30d", 0) or 0)
    if n == 0:
        return "none"
    if n < 5:
        return "low"
    if n < 20:
        return "moderate"
    return "high"


# ---------------------------------------------------------------- Wikipedia (A6)
def pageview_summary(points: list[dict[str, Any]], title: str) -> dict[str, Any]:
    """Summarise daily Wikimedia pageviews: totals, peak, direction, growth, insight."""
    views = [int(p["views"]) for p in points]
    if not views:
        return {
            "days": 0,
            "total": 0,
            "daily_mean": None,
            "peak": None,
            "peak_date": None,
            "direction": "insufficient_data",
            "growth_pct": None,
            "insight": f"No pageview data for '{title}' in this window.",
        }
    peak_i = max(range(len(views)), key=views.__getitem__)
    fvals = [float(x) for x in views]
    direction = _direction(fvals)
    direction_now = _direction_now(fvals)
    growth: float | None = None
    if len(views) >= 3:
        growth = _pct_change(*_thirds(fvals))
    return {
        "days": len(views),
        "total": sum(views),
        "daily_mean": round(sum(views) / len(views), 1),
        "peak": views[peak_i],
        "peak_date": points[peak_i]["date"],
        "direction": direction,
        "direction_now": direction_now,
        "growth_pct": growth,
        "insight": _insight(
            title, fvals, direction, views[peak_i], points[peak_i]["date"], direction_now
        ),
    }


# ---------------------------------------------------------------- citability (A12)
# Roadmap A12: which evidence makes an answer citable, by title angle. From Aggarwal
# et al., "GEO: Generative Engine Optimization" (KDD 2024): citing sources, adding
# quotations and adding statistics each lifted visibility 30-40%, and the best evidence
# type depends on the question type. Keyword stuffing and authoritative tone did nothing.
CITABILITY_HINTS: dict[str, dict[str, Any]] = {
    "how-to": {
        "evidence": [
            "numbered steps",
            "a statistic per step (time, cost, yield)",
            "one expert or manufacturer quote",
        ],
        "structure": "direct 40-60-word answer first, then the steps",
        "cite": "primary sources: manuals, standards, peer-reviewed or manufacturer guidance",
    },
    "comparison": {
        "evidence": [
            "a side-by-side data table",
            "quotes from reviews or users on both sides",
            "a clear verdict with the deciding metric",
        ],
        "structure": "verdict first, then the table, then when each option wins",
        "cite": "spec sheets, independent tests, dated price sources",
    },
    "listicle": {
        "evidence": [
            "the selection criterion stated up front",
            "one statistic per item",
            "one source per item",
        ],
        "structure": "numbered list, best first, one line of why per item",
        "cite": "reviews, sales or usage data, expert round-ups",
    },
    "definition": {
        "evidence": [
            "a one-sentence definition",
            "an origin or first-use fact",
            "one authoritative quote",
        ],
        "structure": "definition first, then context, then examples",
        "cite": "Wikipedia, dictionaries, standards bodies, the primary source",
    },
    "news": {
        "evidence": [
            "dated publisher quotes",
            "the primary announcement or filing",
            "numbers from the announcement",
        ],
        "structure": "what changed, when, who said so, what it means for the reader",
        "cite": "the original announcement plus two independent outlets, with dates",
    },
    "verdict": {
        "evidence": [
            "a one-line verdict with the deciding metric",
            "the evidence that decides it: a test, a number or a dated first-hand report",
            "the caveats: when the answer flips",
        ],
        "structure": "verdict first, then the deciding evidence, then caveats and alternatives",
        "cite": "independent tests, official docs or specs, dated first-hand reports",
    },
}


def citability_hints(angle: str | None) -> dict[str, Any]:
    """Evidence recipe for an angle (falls back to how-to); returns a copy."""
    hints = CITABILITY_HINTS.get(angle or "how-to", CITABILITY_HINTS["how-to"])
    return {"evidence": list(hints["evidence"]), "structure": hints["structure"], "cite": hints["cite"]}



# ---------------------------------------------------------------------------
# 0.5.0: seasonality (N1)
# ---------------------------------------------------------------------------

MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
)
SEASONAL_MIN_YEARS = 3
SEASONAL_STRENGTH_THRESHOLD = 1.5
PUBLISH_LEAD_DAYS = 42
_FULL_YEAR_MIN_POINTS = 40  # weekly series: 52 points per full year, allow gaps
_PEAK_OVER_MEAN = 1.2  # a year's peak month must be >= 120% of that year's monthly mean


def seasonality_profile(series: pd.Series, today: date | None = None) -> dict[str, Any]:
    """Monthly demand profile from a multi-year (ideally 5-y weekly) series.

    - ``monthly_index``: mean per calendar month over all years, 0-100 relative to
      the strongest month.
    - ``peak_months``: months in a year's top 2 in >= 3 of the full years present.
    - ``seasonal_strength`` = mean(peak months) / mean(other months).
    - ``seasonal``: strength >= 1.5 and at least one peak month; ``None`` with a
      ``reason`` when fewer than 3 full years of non-zero data exist.
    - ``next_peak`` / ``next_peak_in_days`` / ``publish_by`` (peak - 42 days or
      ``"now"`` when already inside the lead window).
    """
    today = today or datetime.now(timezone.utc).date()
    out: dict[str, Any] = {
        "seasonal": None,
        "seasonal_strength": None,
        "peak_months": [],
        "trough_months": [],
        "monthly_index": {},
        "years_analysed": 0,
        "next_peak": None,
        "next_peak_in_days": None,
        "publish_by": None,
        "insight": None,
    }
    if series is None or len(series) == 0 or not isinstance(series.index, pd.DatetimeIndex):
        out["reason"] = "No time series available."
        return out
    s = series.astype(float)
    years = s.index.year
    counts = s.groupby(years).count()
    full_years: list[int] = []
    for y, n in counts.items():
        year_s = s[years == y]
        if (
            n >= _FULL_YEAR_MIN_POINTS
            and year_s.index.month.nunique() == 12
            and year_s.sum() > 0
        ):
            full_years.append(int(y))
    out["years_analysed"] = len(full_years)
    # Profile, strength and index all come from the same full-year subset: a partial
    # year's four January weeks must not be able to overturn three complete years.
    full = s[s.index.year.isin(full_years)] if full_years else s
    monthly_all = full.groupby(full.index.month).mean()
    if len(monthly_all):
        peak_val = float(monthly_all.max()) or 1.0
        out["monthly_index"] = {
            MONTH_NAMES[int(m) - 1]: round(100.0 * float(val) / peak_val, 1)
            for m, val in monthly_all.items()
        }
    if len(full_years) < SEASONAL_MIN_YEARS:
        out["reason"] = (
            f"Only {len(full_years)} full year(s) of data; seasonality needs at least "
            f"{SEASONAL_MIN_YEARS} (timeframe 'today 5-y')."
        )
        return out

    # A month is a peak candidate for a year when it is in that year's top 2 *and*
    # clearly above the year's mean; otherwise a flat year would nominate two
    # arbitrary months (ties resolve to January) and fake a second peak.
    top2_counts: Counter[int] = Counter()
    for y in full_years:
        year_s = s[years == y]
        year_months = year_s.groupby(year_s.index.month).mean()
        floor = float(year_months.mean()) * _PEAK_OVER_MEAN
        for m in year_months.sort_values(ascending=False).index[:2]:
            if float(year_months.loc[m]) >= floor:
                top2_counts[int(m)] += 1
    peaks = sorted(m for m, n in top2_counts.items() if n >= SEASONAL_MIN_YEARS)
    out["peak_months"] = [MONTH_NAMES[m - 1] for m in peaks]
    others = [int(m) for m in monthly_all.index if int(m) not in peaks]
    strength: float | None = None
    if peaks and others:
        peak_mean = float(monthly_all.loc[peaks].mean())
        other_mean = float(monthly_all.loc[others].mean())
        troughs = monthly_all.loc[others].nsmallest(2).index
        out["trough_months"] = [MONTH_NAMES[int(m) - 1] for m in sorted(int(x) for x in troughs)]
        if other_mean > 0:
            strength = round(peak_mean / other_mean, 2)
            out["seasonal_strength"] = strength
            out["seasonal"] = bool(strength >= SEASONAL_STRENGTH_THRESHOLD)
        else:
            # Zero interest outside the peak months: the strongest seasonality there
            # is, not an absence of it. The ratio is unbounded, so report it as such.
            out["seasonal_strength"] = None
            out["strength_note"] = "no measurable interest outside peak months (ratio unbounded)"
            out["seasonal"] = peak_mean > 0
    else:
        out["seasonal"] = False

    if out["seasonal"]:
        # A peak month that is *today's* month is active, not upcoming.
        if today.month in peaks:
            out["in_peak_now"] = True
            out["peak_month_now"] = MONTH_NAMES[today.month - 1]
        nxt = min(
            date(today.year if m > today.month else today.year + 1, m, 1) for m in peaks
        )
        out["next_peak"] = nxt.isoformat()
        out["next_peak_in_days"] = (nxt - today).days
        publish = nxt - timedelta(days=PUBLISH_LEAD_DAYS)
        out["publish_by"] = "now" if publish <= today else publish.isoformat()
        when = (
            f"every {out['peak_months'][0]}" if len(peaks) == 1 else "in " + " and ".join(out["peak_months"])
        )
        ratio = f"{strength}x the rest of the year" if strength is not None else "no off-season interest"
        if out.get("in_peak_now"):
            out["insight"] = (
                f"Peaks {when} ({ratio}); the peak is happening now ({out['peak_month_now']}), "
                f"so publish immediately or plan for {out['next_peak']} (publish by {out['publish_by']})."
            )
        else:
            by = "publish now" if out["publish_by"] == "now" else f"publish by {out['publish_by']}"
            out["insight"] = f"Peaks {when} ({ratio}); next peak {out['next_peak']}, {by}."
    else:
        out["insight"] = (
            "No reliable seasonal peak: demand is spread through the year. Publish on trend "
            "signals (direction_now) rather than the calendar."
        )
    return out



# ---------------------------------------------------------------------------
# 0.5.0: compare_channels
# ---------------------------------------------------------------------------

CHANNELS: tuple[tuple[str, str], ...] = (
    ("", "web"),
    ("youtube", "youtube"),
    ("news", "news"),
    ("images", "images"),
    ("froogle", "shopping"),
)
FORMAT_HINTS: dict[str, str] = {
    "web": "long-form article or guide",
    "youtube": "video or step-by-step visual tutorial",
    "shopping": "buying guide, comparison or 'best X' list",
    "news": "timely or newsjacking piece",
    "images": "visual / infographic-led content",
}
CHANNEL_NOISE_FLOOR = 5.0


def _channel_eligible(channel: dict[str, Any]) -> bool:
    return bool(
        channel.get("available", True)
        and (channel.get("mean", CHANNEL_NOISE_FLOOR) or 0) >= CHANNEL_NOISE_FLOOR
        and channel.get("growth_3m") is not None
    )


def channel_insight(channels: dict[str, dict[str, Any]], fastest: str | None) -> str:
    """One sentence comparing eligible channels with sufficient interest and growth data."""
    eligible = {name: channel for name, channel in channels.items() if _channel_eligible(channel)}
    if fastest not in eligible:
        fastest = max(eligible, key=lambda name: eligible[name]["growth_3m"]) if eligible else None
    if not fastest:
        has_interest = any(
            channel.get("available", True) and (channel.get("mean") or 0) >= CHANNEL_NOISE_FLOOR
            for channel in channels.values()
        )
        if has_interest:
            return (
                "No channel with enough interest has growth_3m data, so channel momentum "
                "cannot be compared; choose a format by audience fit and retry with a longer timeframe."
            )
        return (
            "No channel shows enough interest (mean >= 5) to compare growth; the topic is "
            "too small or too new for a format decision."
        )

    def pct(x: float | None) -> str:
        return "n/a" if x is None else f"{x:+.0f}%"

    label = "Web search" if fastest == "web" else fastest.capitalize()
    fg = channels[fastest]["growth_3m"]
    web = channels.get("web") or {}
    wg = web.get("growth_3m") if _channel_eligible(web) else None
    vs_web = "" if fastest == "web" or wg is None else f" vs {pct(wg)} on web search"
    hint = FORMAT_HINTS[fastest]
    # "Fastest" among declining channels is "declining least": say so, and do not
    # dress a shrinking topic up as a format opportunity.
    if fg <= -5:
        return (
            f"Every channel is declining over the last quarter among those with sufficient "
            f"interest and growth data; {label} is falling least ({pct(fg)}{vs_web}). This is a "
            f"refresh / consolidation signal, not a launch signal; if you do publish, the "
            f"least-bad format is a {hint}."
        )
    if fg < 5:
        return (
            f"No channel is growing meaningfully over the last quarter among those with "
            f"sufficient interest and growth data ({label} is flat at {pct(fg)}{vs_web}). "
            f"Choose the format by audience fit rather than momentum; default: {hint}."
        )
    if fastest == "web":
        return f"Web search grows fastest ({pct(fg)} over the last quarter); lead with a {hint}."
    return f"{label} interest grows {pct(fg)}{vs_web}; lead with a {hint}."


# ---------------------------------------------------------------------------
# 0.5.0: site coverage (N3)
# ---------------------------------------------------------------------------

SITE_PARTIAL_JACCARD = 0.6
# Common tech abbreviations seen in Search Console exports; both sides of a
# comparison are mapped, so either spelling matches the other.
SITE_SYNONYMS: dict[str, str] = {
    "mac": "macos", "osx": "macos", "wp": "wordpress", "wc": "woocommerce",
    "js": "javascript", "ts": "typescript", "py": "python", "k8s": "kubernetes",
    "gpt": "chatgpt", "ia": "ai",
}


def _fold_token(token: str) -> str:
    """Synonym + plural folding so 'mac' ~ 'macos' and 'skill' ~ 'skills'."""
    token = SITE_SYNONYMS.get(token, token)
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        token = token[:-1]
    return token


def _site_tokens(text: str) -> set[str]:
    return {_fold_token(t) for t in normalise_query(text).split()}


SITE_PREFIX_MIN = 6  # "automat"/"automation" match, "code"/"codex" do not; short variants use the synonym map


def _site_tokens_match(a: str, b: str) -> bool:
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= SITE_PREFIX_MIN and long_.startswith(short)


def _site_overlap(cand_tokens: set[str], site_tokens: set[str]) -> int:
    """Candidate tokens with a match (equal, or a 6+ letter prefix) in the site query."""
    return sum(1 for t in cand_tokens if any(_site_tokens_match(t, s) for s in site_tokens))


def site_coverage(candidate: str, site_queries: list[str]) -> tuple[str, str | None]:
    """``(covered | partial | gap, matched_site_query)`` for one candidate topic.

    Tokens are normalised, plural-folded and synonym-mapped. covered: exact text or
    token-equivalent variants; partial: a strict subset inside a longer site query,
    or Jaccard >= 0.6; gap: the rest.
    """
    cand = normalise_query(candidate)
    if not cand or not site_queries:
        return "gap", None
    cand_tokens = _site_tokens(cand)
    best: tuple[float, str | None] = (0.0, None)
    for sq in site_queries:
        norm = normalise_query(sq)
        if not norm:
            continue
        if norm == cand:
            return "covered", sq
        toks = _site_tokens(norm)
        overlap = _site_overlap(cand_tokens, toks)
        if overlap == len(cand_tokens):
            if len(cand_tokens) == len(toks):
                return "covered", sq
            jac = 1.0  # strict subset inside a longer query: partial at most
        else:
            # Two candidate tokens can match one site token: cap so Jaccard stays <= 1.
            inter = min(overlap, len(toks))
            union = len(cand_tokens) + len(toks) - inter
            jac = inter / union if union else 0.0
        if jac > best[0]:
            best = (jac, sq)
    if best[0] >= SITE_PARTIAL_JACCARD:
        return "partial", best[1]
    return "gap", None



# ---------------------------------------------------------------------------
# 0.5.0: unified explainable opportunity score (N8)
# ---------------------------------------------------------------------------

SCORE_MAX: dict[str, int] = {"demand": 25, "momentum": 25, "freshness": 15, "gap": 20, "aeo": 15}
SCORE_NOTE = (
    "score is a transparent 0-100 heuristic; score_breakdown gives points, max and the "
    "reason per component: demand 25 (questions found or top-query popularity), momentum 25 "
    "(seed direction_now: rising 15 / stable or new 8 / falling or no_interest 0 / unknown 5; +10 breakout, "
    "+5 rising query), freshness 15 (Google News: 10 if covered this week, +5 if 10+ articles "
    "in 30 days; 0 when news was not fetched), gap 20 (vs. site_queries: gap 20 / partial 10 / "
    "covered 0; neutral 10 without site_queries), aeo 15 (question-shaped 5; definition angle "
    "with no Wikipedia article +10, rising Wikipedia attention +5). Compare scores within one "
    "call only."
)


def _component(points: float, maximum: int, reason: str) -> dict[str, Any]:
    return {"points": int(max(0, min(maximum, round(points)))), "max": maximum, "reason": reason}


def opportunity_score(
    *,
    questions: int = 0,
    popularity: float | None = None,
    direction_now: str | None = None,
    has_breakout: bool = False,
    is_rising: bool = False,
    news: dict[str, Any] | None = None,
    coverage: str | None = None,
    angle: str | None = None,
    wiki: dict[str, Any] | None = None,
    question_shaped: bool = False,
) -> tuple[int, dict[str, dict[str, Any]]]:
    """0-100 heuristic shared by discover_topics and aeo_opportunities.

    Every component reports ``points``, ``max`` and a one-line ``reason`` so the
    model can explain (or disagree with) the ranking. Weights per SCORE_NOTE.
    """
    parts: dict[str, dict[str, Any]] = {}

    if questions:
        parts["demand"] = _component(
            5 * questions, 25, f"{questions} question(s) found (5 each, max 25)"
        )
    elif popularity is not None:
        parts["demand"] = _component(popularity / 4, 25, f"top-query popularity {popularity:.0f}/100")
    else:
        parts["demand"] = _component(
            5, 25, "rising query: Google reports its growth, not its size (popularity unknown)"
        )

    base = {"rising": 15, "stable": 8, "new": 8, "falling": 0, "no_interest": 0}
    if direction_now in base:
        pts, why = base[direction_now], f"seed direction_now {direction_now}"
    else:
        pts, why = 5, "seed trend unavailable"
    if has_breakout:
        pts, why = pts + 10, why + " + breakout"
    elif is_rising:
        pts, why = pts + 5, why + " + rising query"
    parts["momentum"] = _component(pts, 25, why)

    if news is None:
        parts["freshness"] = _component(0, 15, "news not fetched")
    else:
        a7 = int(news.get("articles_7d") or 0)
        a30 = int(news.get("articles_30d") or 0)
        parts["freshness"] = _component(
            (10 if a7 > 0 else 0) + (5 if a30 >= 10 else 0),
            15,
            f"{a7} article(s) in 7 d, {a30} in 30 d",
        )

    gap_pts = {"gap": 20, "partial": 10, "covered": 0}
    if coverage in gap_pts:
        parts["gap"] = _component(gap_pts[coverage], 20, f"site coverage: {coverage}")
    else:
        parts["gap"] = _component(10, 20, "no site_queries given (neutral)")

    pts = 5 if (question_shaped or questions) else 0
    why = "question-shaped" if pts else "not a question"
    rising_wiki = wiki is not None and wiki.get("has_article") and wiki.get("direction") == "rising"
    if angle == "definition":
        if wiki is None:
            pts, why = pts + 5, why + "; definition angle (Wikipedia not checked)"
        elif wiki.get("related_article"):
            why += "; Wikipedia has a related article (verify before claiming a gap)"
        elif wiki.get("has_article"):
            why += "; Wikipedia article exists"
            if rising_wiki:
                pts, why = pts + 5, why + " with rising attention"
        else:
            pts, why = pts + 10, why + "; no Wikipedia article: definition gap"
    elif rising_wiki:
        pts, why = pts + 5, why + "; Wikipedia attention rising"
    parts["aeo"] = _component(pts, 15, why)

    total = min(100, sum(p["points"] for p in parts.values()))
    return total, parts



# 0.6.0: compare_keywords editorial layer (E2)

CHALLENGER_MIN_SHARE = 10.0
NICHE_MAX_SHARE = 5.0
_RISING_NOW = ("rising", "new")
_IMPLICATIONS = {
    "leader": "Main term: use it in the title and H1.",
    "rising challenger": "Smaller but rising: worth its own post or a comparison post now.",
    "declining": "Falling: mention it for completeness, don't build a new page on it.",
    "niche": "Little search interest: use as a secondary phrase or in an FAQ, not as a target.",
    "steady": "Stable secondary term: cover it in a section or subheading.",
    "no interest": "No measurable search interest in this window: not a target.",
}
_LEADER_FALLING = " Interest is falling; check whether a rising term is replacing it."
_LEADER_DEAD = (
    " No interest in the most recent weeks: its mean comes from earlier in the window; "
    "check whether a rising term has replaced it."
)
_ROLE_PHRASES = (
    ("rising challenger", "rising (worth a comparison post)"),
    ("declining", "declining"),
    ("niche", "niche (secondary phrase only)"),
    ("steady", "steady (secondary term)"),
)


_UNKNOWN_NOW = (None, "insufficient_data")
_NO_INTEREST_REASON = (
    "no keyword shows measurable search interest in this window; nothing to target — try a "
    "broader phrase, a wider geo or a longer timeframe"
)
_UNKNOWN_SUFFIX = " Recent trend unknown (too few points); verify with a longer timeframe."
# ``direction_now`` labels that mean "not growing now". ``no_interest`` (both recent
# quarters at zero) is worse than ``falling``: a term that was big early in the
# window and is dead now must never read as "not falling".
_DOWN_NOW = ("falling", "no_interest")
# Below this mean (0-100 scale) a comparison is noise: roles still apply, but the
# winner is qualified rather than asserted. Same floor as compare_channels.
WINNER_NOISE_FLOOR = 5.0
_NOISE_SUFFIX = (
    "; every term is near the noise floor (mean < 5), so this ranking is weak evidence — "
    "validate with a broader phrase, wider geo or longer timeframe"
)


def _role(index: int, row: dict[str, Any]) -> str:
    now = row.get("direction_now")
    share = row.get("share_pct") or 0.0
    if index == 0:
        return "leader"
    if now in _RISING_NOW and share >= CHALLENGER_MIN_SHARE:
        return "rising challenger"
    if now in _DOWN_NOW:
        return "declining"
    if share < NICHE_MAX_SHARE:
        return "niche"
    return "steady"


def compare_interpretation(ranking: list[dict[str, Any]], *, unavailable: int = 0) -> dict[str, Any]:
    """Tag each ``compare_keywords`` ranking row with ``role`` / ``content_implication``
    (in place) and pick the term to target.

    ``ranking`` must be sorted by ``mean_interest`` descending (row 0 is the leader).
    Returns ``{"winner": {keyword, reason} | None, "seo_interpretation": str | None}``
    plus ``winner_reason`` when there is no winner. No positive interest anywhere →
    no winner (a tie at zero must not become "target the first keyword"); an
    unknown recent slope is said to be unknown, never "not falling" or "steady".
    ``unavailable`` is how many requested keywords returned no data: a one-row
    ranking is then a one-horse race and the sentence says so.
    """
    if not ranking:
        return {"winner": None, "seo_interpretation": None}
    if not any((r.get("mean_interest") or 0) > 0 for r in ranking):
        for row in ranking:
            row["role"] = "no interest"
            row["content_implication"] = _IMPLICATIONS["no interest"]
        return {"winner": None, "winner_reason": _NO_INTEREST_REASON, "seo_interpretation": None}
    for i, row in enumerate(ranking):
        role = _role(i, row)
        row["role"] = role
        text = _IMPLICATIONS[role]
        if role == "leader" and row.get("direction_now") == "falling":
            text += _LEADER_FALLING
        elif role == "leader" and row.get("direction_now") == "no_interest":
            text += _LEADER_DEAD
        if row.get("direction_now") in _UNKNOWN_NOW:
            text += _UNKNOWN_SUFFIX
        row["content_implication"] = text

    leader = ranking[0]
    lk = leader["keyword"]
    now = leader.get("direction_now")
    down = "dead now" if now == "no_interest" else "falling"
    challengers = [r for r in ranking if r["role"] == "rising challenger"]
    if now in _DOWN_NOW and challengers:
        ck = challengers[0]["keyword"]  # ranking order = highest share first
        winner = {
            "keyword": ck,
            "reason": f"{lk} is bigger but {down}; {ck} is rising — target it and mention {lk} for context",
        }
    elif now in _DOWN_NOW:
        winner = {
            "keyword": lk,
            "reason": f"highest interest, though {down}; no rising alternative in this set",
        }
    elif now in _UNKNOWN_NOW:
        winner = {"keyword": lk, "reason": "highest interest; recent trend unknown (too few points)"}
    else:
        winner = {"keyword": lk, "reason": "highest interest and not falling"}
    if all((r.get("mean_interest") or 0) < WINNER_NOISE_FLOOR for r in ranking):
        winner["reason"] += _NOISE_SUFFIX
    if len(ranking) == 1 and unavailable:
        winner["reason"] += (
            f"; the only term with data ({unavailable} unavailable), so this is not a comparison"
        )
    return {"winner": winner, "seo_interpretation": _seo_sentence(winner["keyword"], ranking, unavailable)}


def _seo_sentence(target: str, ranking: list[dict[str, Any]], unavailable: int = 0) -> str:
    row = next(r for r in ranking if r["keyword"] == target)
    now = row.get("direction_now")
    label = "trend unknown" if now in _UNKNOWN_NOW else "no recent interest" if now == "no_interest" else now
    parts = [f"Target '{target}' ({row['role']}, {label})"]
    lk = ranking[0]["keyword"]
    if target != lk:
        lead_now = ranking[0].get("direction_now")
        parts.append(f"'{lk}' leads but {'has no recent interest' if lead_now == 'no_interest' else 'is falling'}")
    for role, phrase in _ROLE_PHRASES:
        names = [f"'{r['keyword']}'" for r in ranking if r["role"] == role and r["keyword"] != target]
        if names:
            parts.append(f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} {phrase}")
    if len(ranking) == 1 and unavailable:
        parts.append(f"the only term with data ({unavailable} unavailable), not a comparison")
    return "; ".join(parts) + "."


# ---------------------------------------------------------------------------
# 0.7.0: validate_topic verdict (N7). Rules, not weights: every verdict can be
# reconstructed from ``reasons`` and the evidence in the same payload.
# ---------------------------------------------------------------------------

# A series whose weeks flicker between zero and something is Google's reporting threshold,
# not demand: stage, growth and seasonality computed on it are noise.
SPARSE_MIN_NONZERO = 8  # weeks above zero a series needs before it can be judged ...
SPARSE_FRESH_RUN = 3  # ... unless it ends in this many consecutive non-zero weeks (a new topic)
SPARSE_UNMEASURABLE = 0.40  # scattered-zero share at which the curve cannot be read at all
SPARSE_THIN = 0.10  # ... at which it can be read, but never as a confident "skip"
# Google scales the busiest week to 100, so values that only come in steps of 8+ mean the
# busiest week had a dozen searches or fewer: week-to-week moves are then mostly chance.
SPARSE_COARSE_GAP = 8.0
SPARSE_COARSE_MIN_POINTS = 12  # non-zero points needed before step size says anything
SPARSE_COARSE_MIN_LEVELS = 4  # distinct non-zero values needed (two levels are not a scale)


def sparsity(vals: list[float]) -> dict[str, Any]:
    """How much of a series is reporting noise.

    ``nonzero`` = points above zero; ``recent_run`` = consecutive non-zero points at
    the end; ``scattered_zero_share`` = zeros between the first and last non-zero
    point, not counting the single longest quiet spell (an off-season, or a topic
    that died), as a share of the points that remain; ``coarse`` = the non-zero values
    only come in large steps (a low-count series).
    """
    nonzero = sum(1 for x in vals if x > 0)
    if not nonzero:
        return {"nonzero": 0, "scattered_zero_share": 0.0, "recent_run": 0, "coarse": False}
    first = next(i for i, x in enumerate(vals) if x > 0)
    last = max(i for i, x in enumerate(vals) if x > 0)
    runs: list[int] = []
    run = 0
    for x in vals[first : last + 1]:
        if x > 0:
            if run:
                runs.append(run)
            run = 0
        else:
            run += 1
    longest = max(runs, default=0)
    rest = (last + 1 - first) - longest
    recent_run = 0
    for x in reversed(vals):
        if x <= 0:
            break
        recent_run += 1
    levels = sorted({round(x) for x in vals if x > 0})
    gaps = [b - a for a, b in zip(levels, levels[1:])]
    coarse = (
        nonzero >= SPARSE_COARSE_MIN_POINTS
        and len(levels) >= SPARSE_COARSE_MIN_LEVELS
        and statistics.median(gaps) >= SPARSE_COARSE_GAP
    )
    return {
        "nonzero": nonzero,
        "scattered_zero_share": round((sum(runs) - longest) / rest, 2) if rest else 0.0,
        "recent_run": recent_run,
        "coarse": coarse,
    }


def data_quality(vals: list[float]) -> str:
    """``ok`` / ``thin`` / ``unmeasurable`` for a weekly series, from :func:`sparsity`."""
    s = sparsity(vals)
    enough = s["nonzero"] >= SPARSE_MIN_NONZERO or s["recent_run"] >= SPARSE_FRESH_RUN
    if not enough or s["scattered_zero_share"] >= SPARSE_UNMEASURABLE:
        return "unmeasurable"
    return "thin" if s["scattered_zero_share"] >= SPARSE_THIN or s["coarse"] else "ok"


VERDICTS: tuple[str, ...] = ("write_now", "schedule", "update_existing", "watch", "skip")
_GO_VERDICTS = ("write_now", "schedule", "update_existing")
_CONFIDENCE = ("low", "medium", "high")
HN_MIN_STORIES = 3  # Hacker News stories (>= 5 points) in the window that count as discussion
SEASONAL_YOY_DROP = -25.0  # growth_12m at or below this lowers a seasonal verdict's confidence
_NEXT_STEP = {
    "write_now": (
        "Outline it with the content_brief prompt (answer_brief for a single question) and "
        "collect FAQ questions with mine_questions."
    ),
    "watch": (
        "Rerun validate_topic in a week or two; what_changed tracks it once the seed has a baseline."
    ),
    "skip": "Pick another candidate from discover_topics, or shortlist alternatives with compare_keywords.",
}


def _fresh_news(news: dict[str, Any] | None) -> bool:
    """Covered this week and by more than a handful of articles this month."""
    return bool(news) and int(news.get("articles_7d") or 0) >= 1 and news.get("coverage") in ("moderate", "high")


def corroboration(evidence: dict[str, Any]) -> dict[str, list[str]]:
    """Which signals besides web search back a topic up: ``supporting`` /
    ``contradicting`` / ``not_available`` lists of ``youtube``, ``news``, ``wikipedia``
    and (only when the key is present) ``hacker_news``.

    Only YouTube can contradict, and only for a non-seasonal topic: video search
    follows the same season, so an off-season fall says nothing. Silence from news,
    Wikipedia or Hacker News is never held against a topic.
    """
    seasonal = (evidence.get("seasonality") or {}).get("seasonal") is True
    supporting: list[str] = []
    contradicting: list[str] = []
    missing: list[str] = []

    youtube = evidence.get("youtube")
    if not youtube or not youtube.get("available"):
        missing.append("youtube")
    elif youtube.get("direction_now") in _RISING_NOW:
        supporting.append("youtube")
    elif youtube.get("direction_now") in _DOWN_NOW and not seasonal:
        contradicting.append("youtube")

    news = evidence.get("news")
    if news is None:
        missing.append("news")
    elif _fresh_news(news):
        supporting.append("news")

    wiki = evidence.get("wikipedia")
    if wiki is None:
        missing.append("wikipedia")
    elif wiki.get("has_article") and (wiki.get("direction_now") or wiki.get("direction")) == "rising":
        supporting.append("wikipedia")

    if "hacker_news" in evidence:
        hn = evidence["hacker_news"]
        if hn is None:
            missing.append("hacker_news")
        elif int(hn.get("stories") or 0) >= HN_MIN_STORIES:
            supporting.append("hacker_news")
    return {"supporting": supporting, "contradicting": contradicting, "not_available": missing}


def _pct(value: Any) -> str:
    return f"{float(value):+g}%"


def _verdict_reasons(
    stage: str,
    caveat: str | None,
    evidence: dict[str, Any],
    growth_12m: float | None,
    yoy_drop: bool,
    thin_data: bool = False,
    note: str | None = None,
    stale_data: bool = False,
) -> list[str]:
    """One line per signal that was read, in a fixed order: web, seasonality, site,
    YouTube, news, Wikipedia, Hacker News."""
    reasons: list[str] = []
    web = evidence.get("web") or {}
    detail = [f"direction_now {web['direction_now']}"] if web.get("direction_now") else []
    if web.get("growth_3m") is not None:
        detail.append(f"growth_3m {_pct(web['growth_3m'])}")
    reasons.append(f"web search: {stage}" + (f" ({', '.join(detail)})" if detail else ""))
    if note:
        reasons.append(f"note: {note}")
    if caveat:
        reasons.append(f"caveat: {caveat}")
    if thin_data:
        reasons.append(
            "data quality: thin (weeks fall below Google's reporting threshold, or the values "
            "move in large steps: few searches), so the stage and growth figures are unreliable"
        )
    if stale_data:
        reasons.append(
            "freshness: required trend data was served from an expired cache copy during a "
            "rate-limit cooldown; rerun once the cooldown expires for current numbers"
        )

    season = evidence.get("seasonality") or {}
    if season.get("seasonal") is True:
        months = ", ".join(season.get("peak_months") or []) or "the same months every year"
        if season.get("in_peak_now"):
            when = "the peak is happening now"
        elif season.get("publish_by") == "now":
            when = f"next peak {season.get('next_peak')}, inside the six-week lead window"
        else:
            when = f"next peak {season.get('next_peak')}, publish by {season.get('publish_by')}"
        line = f"seasonality: peaks in {months}; {when}"
        if yoy_drop:
            line += f"; year over year interest is down {abs(float(growth_12m or 0)):g}%"
        reasons.append(line)
    elif season.get("seasonal") is False:
        reasons.append("seasonality: no reliable yearly peak in five years of data")
    else:
        why = season.get("reason") or "not enough history"
        reasons.append(f"seasonality: could not be judged ({why})")

    site = evidence.get("site") or {}
    if site.get("coverage") == "covered":
        reasons.append(f"site: you already rank for '{site.get('matched')}'")
    elif site.get("coverage") == "partial":
        reasons.append(
            f"site: partly covered by '{site.get('matched')}'; consider expanding that page "
            "instead of writing a new one"
        )
    elif site.get("coverage") == "gap":
        reasons.append("site: no page covers it (gap)")

    youtube = evidence.get("youtube")
    if youtube and youtube.get("available"):
        growth = f", growth_3m {_pct(youtube['growth_3m'])}" if youtube.get("growth_3m") is not None else ""
        reasons.append(f"YouTube search: {youtube.get('direction_now')}{growth}")

    news = evidence.get("news")
    if news is not None:
        reasons.append(
            f"news: {int(news.get('articles_30d') or 0)} article(s) in 30 days, "
            f"{int(news.get('articles_7d') or 0)} this week ({news.get('coverage')})"
        )

    wiki = evidence.get("wikipedia")
    if wiki is not None:
        if wiki.get("has_article"):
            attention = wiki.get("direction_now") or wiki.get("direction")
            reasons.append(f"Wikipedia: article '{wiki.get('title')}', attention {attention}")
        elif wiki.get("related_article"):
            reasons.append(f"Wikipedia: no exact-title article (closest: '{wiki['related_article']}')")
        else:
            reasons.append("Wikipedia: no exact-title article")

    hn = evidence.get("hacker_news")
    if hn:
        n_stories = int(hn.get("stories") or 0)
        word = "story" if n_stories == 1 else "stories"
        reasons.append(f"Hacker News: {n_stories} {word} in {hn.get('window_days')} days")
    return reasons


def topic_verdict(
    topic: str,
    lifecycle: dict[str, Any],
    evidence: dict[str, Any],
    *,
    growth_12m: float | None = None,
    ambiguous: bool = False,
    evidence_incomplete: bool = False,
    thin_data: bool = False,
    stale_data: bool = False,
) -> dict[str, Any]:
    """Go / no-go for writing about one topic, from its lifecycle stage and evidence.

    Returns ``verdict`` (one of VERDICTS), ``confidence``, a one-sentence
    ``headline``, ``reasons``, ``next_step`` and the ``corroboration`` lists.
    First match wins: a seasonal topic follows the calendar at every stage (peak now
    or inside the lead window -> write_now, later -> schedule; update_existing when
    the site already ranks); then unknown -> watch; dormant -> skip (watch on fresh
    news); covered -> update_existing; declining -> skip (watch when the fall is a
    likely sampling artifact); emerging -> write_now only with another signal;
    accelerating / peaking / evergreen -> write_now.
    ``evidence`` keys: web, seasonality, youtube, news, wikipedia, hacker_news, site.
    ``thin_data`` (see :func:`data_quality`): the series is readable but noisy, so a
    ``skip`` becomes ``watch`` and confidence is capped at low.
    """
    stage = lifecycle.get("stage") or "unknown"
    caveat = lifecycle.get("caveat")
    season = evidence.get("seasonality") or {}
    seasonal = season.get("seasonal") is True
    site = evidence.get("site") or {}
    covered = site.get("coverage") == "covered"
    matched = site.get("matched")
    news = evidence.get("news")
    web = evidence.get("web") or {}
    signals = corroboration(evidence)
    supporting = signals["supporting"]
    months = ", ".join(season.get("peak_months") or []) or "its season"
    publish_by = season.get("publish_by")
    growth = f" ({_pct(web['growth_3m'])} in 3 months)" if web.get("growth_3m") is not None else ""

    if seasonal and (publish_by == "now" or season.get("in_peak_now")):
        where = "is happening now" if season.get("in_peak_now") else "is inside the six-week lead window"
        if covered:
            verdict = "update_existing"
            headline = f"Update now: you already rank for '{matched}' and the seasonal peak ({months}) {where}."
        else:
            verdict = "write_now"
            headline = f"Write now: '{topic}' is seasonal and its peak ({months}) {where}."
    elif seasonal:
        if covered:
            verdict = "update_existing"
            headline = (
                f"Update before {publish_by}: you already rank for '{matched}' and '{topic}' "
                f"peaks in {months}."
            )
        else:
            verdict = "schedule"
            headline = (
                f"Schedule it: '{topic}' peaks in {months}; publish by {publish_by} "
                f"(next peak {season.get('next_peak')})."
            )
    elif stage == "unknown":
        verdict = "watch"
        headline = f"Watch: too little data to judge '{topic}' yet."
    elif stage == "dormant":
        if _fresh_news(news):
            verdict = "watch"
            headline = f"Watch: '{topic}' has no recent search interest, but news covered it this week."
        else:
            verdict = "skip"
            headline = f"Skip: '{topic}' has had no search interest in recent months."
    elif covered:
        verdict = "update_existing"
        tail = {
            "declining": "demand is falling, so a light refresh at most",
            "evergreen": "demand is steady, so keep it current (no urgency)",
            "peaking": "demand is at its high, so refresh it now",
        }.get(stage, "demand is growing, so refresh it now")
        headline = f"Update what you have: you already rank for '{matched}'; {tail}."
    elif stage == "declining":
        if caveat:
            verdict = "watch"
            headline = (
                f"Watch: '{topic}' looks like it is falling, but the drop coincides with a likely "
                "Google sampling change."
            )
        else:
            verdict = "skip"
            headline = f"Skip: demand for '{topic}' is falling{growth}; don't start a new page."
    elif stage == "emerging":
        if supporting:
            verdict = "write_now"
            headline = (
                f"Write now: '{topic}' is new and still growing{growth}, and "
                f"{', '.join(s.replace('_', ' ') for s in supporting)} back it up."
            )
        else:
            verdict = "watch"
            headline = (
                f"Watch: only Google web search shows '{topic}' growing; a breakout from a tiny "
                "base is often noise."
            )
    elif stage == "peaking":
        verdict = "write_now"
        headline = (
            f"Write now, quickly: '{topic}' has stopped growing near its high, so the window "
            "for a new page is closing."
        )
    elif stage == "evergreen":
        verdict = "write_now"
        headline = f"Write it: '{topic}' has steady demand and nothing to wait for (no deadline)."
    else:  # accelerating
        verdict = "write_now"
        headline = f"Write now: '{topic}' is growing{growth}."
    if thin_data and verdict == "skip":
        verdict = "watch"
        headline = (
            f"Watch: the data for '{topic}' is too thin to call it dead or falling (too few "
            "searches for a week-to-week move to mean much)."
        )
    if ambiguous:
        headline += f" Confirm which '{topic}' is meant first."

    go = verdict in _GO_VERDICTS
    if ambiguous or caveat or evidence_incomplete or thin_data or stale_data or (go and signals["contradicting"]):
        confidence = "low"
    elif go:
        confidence = "high" if len(supporting) >= 2 else "medium"
    elif verdict == "skip":
        confidence = "medium" if supporting else "high"
    else:
        confidence = "medium"
    yoy_drop = seasonal and growth_12m is not None and growth_12m <= SEASONAL_YOY_DROP
    if yoy_drop:
        confidence = _CONFIDENCE[max(0, _CONFIDENCE.index(confidence) - 1)]

    if verdict == "schedule":
        next_step = f"Put it on the calendar for {publish_by} and rerun validate_topic a few weeks before."
    elif verdict == "update_existing":
        next_step = f"Refresh the page that ranks for '{matched}'; mine_questions shows what it may be missing."
        # Not when the peak is already here: the headline then says "update now".
        if seasonal and publish_by not in (None, "now") and not season.get("in_peak_now"):
            next_step += f" Do it before {publish_by}."
    else:
        next_step = _NEXT_STEP[verdict]

    return {
        "verdict": verdict,
        "confidence": confidence,
        "headline": headline,
        "reasons": _verdict_reasons(
            stage, caveat, evidence, growth_12m, yoy_drop, thin_data, lifecycle.get("note"), stale_data
        ),
        "next_step": next_step,
        "corroboration": signals,
    }
