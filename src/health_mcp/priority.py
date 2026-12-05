"""The metric vocabulary, the per-day source resolver and the selection filter.

Pure: no I/O. health-info owns the metric registry, so the eight metric codes and the
spellings they accept are copied from its `METRIC_ALIASES` verbatim rather than
invented here, and this is the only place in this repository they appear.

A *category* is one kind of data this server serves. Eight of them are health-info
metrics, which a second source can also fill; the rest are only ever one source's data
and exist so the person can say "I do not record this". Every category drops its answer
keys from every payload and refuses the tools whose whole payload it is.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

# code -> every spelling health-info accepts for it (`records/registries.py`). A code
# here is a health-info metric; a code absent here is served by one source only.
SPELLINGS: dict[str, tuple[str, ...]] = {
    "blood_pressure": ("blood_pressure", "bp", "bloodpressure"),
    "body_fat_pct": ("body_fat_pct", "bf", "body_fat"),
    "body_weight": ("body_weight", "weight", "bodyweight", "body_weight_kg"),
    "diastolic_bp": ("diastolic_bp", "dia", "diastolic"),
    "pulse": ("pulse", "hr", "heart_rate"),
    "systolic_bp": ("systolic_bp", "sys", "systolic"),
    "waist_cm": ("waist_cm", "waist"),
    "workout_sessions": ("workout_sessions", "workout", "workouts", "sessions"),
}

# code -> the answer keys that category fills, at any depth. Written out because the
# name differs per tool (`weight` in one answer, `weight_kg` in another) and a blood
# pressure panel has no shared stem. Only leaf names no other category uses belong here:
# `sessions`, `hours`, `days`, `points` and `count` sit in payloads of several
# categories, so a category that listed one would strip another's data.
#
# A key listed here is dropped from *every* answer, so a name that is payload structure
# somewhere does not belong in it: a lifting-only tool's period, paging and by-year
# envelope is refused wholesale when lifting is off, and listing those names would strip
# the same-named structure out of an unrelated answer that is still served. They sit in
# `STRUCTURAL_KEYS` instead.
ANSWER_KEYS: dict[str, tuple[str, ...]] = {
    "blood_pressure": (
        "blood_pressure",
        "systolic",
        "diastolic",
        "systolic_bp",
        "diastolic_bp",
        "avg_systolic",
        "avg_diastolic",
        "categories",
    ),
    "body_fat_pct": ("body_fat_pct",),
    "body_weight": ("body_weight", "weight", "weight_kg"),
    "diastolic_bp": ("diastolic", "diastolic_bp"),
    "pulse": ("pulse", "heart_rate", "avg_resting_hr", "resting_heart_rate_bpm"),
    "systolic_bp": ("systolic", "systolic_bp", "categories"),
    "waist_cm": ("waist", "waist_cm"),
    "workout_sessions": ("workout_sessions", "workouts", "workout_minutes"),
    "sleep": (
        "sleep",
        "sleep_hours",
        "sleep_efficiency_pct",
        "avg_hours",
        "avg_efficiency",
        "avg_efficiency_pct",
        "avg_deep_min",
        "avg_rem_min",
        "avg_light_min",
        "avg_awake_min",
        "deep_min",
        "rem_min",
        "light_min",
        "awake_min",
        "stages",
        "is_nap",
        "nights",
        "main_sessions",
    ),
    "activity": (
        "activity",
        "steps",
        "avg_steps",
        "avg_active_kcal",
        "avg_total_kcal",
        "total_active_minutes",
        "avg_active_minutes",
        "avg_sedentary_minutes",
        "total_distance_km",
        "avg_distance_km",
        "distance",
        "active_energy",
        "total_floors",
        "days_with_activity",
    ),
    "recovery": (
        "recovery",
        "recovery_score",
        "avg_score",
        "scores",
        "avg_hrv_ms",
        "avg_hrv_sdnn_ms",
        "avg_hrv_rmssd_ms",
        "heart_rate_variability_rmssd",
        "oxygen_saturation",
        "avg_spo2",
        "avg_resting_hr",
        "resting_heart_rate_bpm",
    ),
    "health_scores": (),
    "lifting": (
        "lifting",
        "lifting_volume_kg",
        "lifting_sets",
        "last_session",
        "total_volume_kg",
        "total_volume_t",
        "volume_kg",
        "top_weight_kg",
        "est_1rm_kg",
        "best_est_1rm_kg",
        "best_est_1rm",
        "top_weight",
        "weekly_volume",
        "weekly_truncated",
        "weekly_partial_note",
        "sessions_per_week",
        "avg_volume_per_session",
        "avg_session_min",
        "days_since_last_session",
        "top_exercises",
        "muscle_balance",
        "max_reps",
        "reps",
        "rpe",
        "sets",
        "set_count",
        "set_time",
        "set_order",
        "exercise",
        "muscle",
        "muscle_group",
        "workout_name",
        "duration_min",
        "record_rows",
        "records_truncated",
        "record_definition",
        "bucket",
        "bucket_start",
        "group_by",
        "dimension",
        "share_pct",
        "sessions_are_summed_per_exercise",
        "pace_definition",
        "ytd",
        "last_year_to_date",
        "projected",
        "needed_per_week",
        "curve",
        "cumulative_sessions",
        "cumulative_volume_kg",
        "day_of_year",
        "acwr",
        "baseline_4w",
        "known_exercise",
        "sets_omitted",
        "sets_hint",
        "moving_avg_4w",
        "change_pct",
        "prior_day_volume_kg",
    ),
    "medicine": (
        "expected",
        "taken",
        "unlogged",
        "doses_logged",
        "by_substance",
        "n_substances",
        "subjects",
        "subjects_truncated",
    ),
    "labs": ("panels", "last_collected_at", "narrative"),
    "timeline": (),
}
# Names that are payload structure somewhere: a source name in `get_status`, a page cursor,
# a period echo, a grouping of weeks. The filter reads a key's name at every depth and
# cannot tell structure from data, so these are never dropped — the tool that owns the
# metric is refused wholesale instead, and a composite keeps the structure it needs.
STRUCTURAL_KEYS: frozenset[str] = frozenset(
    {
        "as_of",
        "flag",
        "groups",
        "limit",
        "next_offset",
        "pace",
        "records",
        "sessions",
        "skipped",
        "suggestions",
        "totals_by_year",
        "weeks",
        "year",
    }
)

# shortcut: a timeseries request for only switched-off series answers an empty `by_type`
# instead of a refusal; map its `types` argument to a category if an agent keeps asking.
CODES: tuple[str, ...] = tuple(ANSWER_KEYS)

# The page's headings. Every code appears in exactly one group, so a new category cannot
# be left without a checkbox.
GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Body",
        (
            "body_weight",
            "body_fat_pct",
            "waist_cm",
            "blood_pressure",
            "systolic_bp",
            "diastolic_bp",
            "pulse",
        ),
    ),
    ("Activity and sleep", ("sleep", "activity", "recovery", "health_scores")),
    ("Training", ("workout_sessions", "lifting")),
    ("Records", ("medicine", "labs", "timeline")),
)

# Tools whose entire payload is one category: refused when that category is switched off.
# A composite tool that mixes categories is filtered by `ANSWER_KEYS` instead.
TOOL_CATEGORY: dict[str, str] = {
    "get_weight_trend": "body_weight",
    "get_blood_pressure": "blood_pressure",
    "get_workouts": "workout_sessions",
    "get_sleep_summary": "sleep",
    "get_sleep_sessions": "sleep",
    "get_activity_summary": "activity",
    "get_recovery_summary": "recovery",
    "get_health_scores": "health_scores",
    "get_lifting_summary": "lifting",
    "get_lifting_trend": "lifting",
    "get_lifting_breakdown": "lifting",
    "get_lifting_sessions": "lifting",
    "get_exercise_detail": "lifting",
    "get_lifting_records": "lifting",
    "get_lifting_sets": "lifting",
    "get_yearly_progress": "lifting",
    "get_workload": "lifting",
    "get_medicine_logs": "medicine",
    "get_medication_adherence": "medicine",
    "get_medicine_impact": "medicine",
    "get_labs": "labs",
    "get_health_timeline": "timeline",
}

# Tools that answer by combining categories, so half of one is not an answer: refused when
# any category it reads is switched off. A correlation of sleep against lifting volume is
# exactly that pair, so it goes quiet with either side.
TOOL_CATEGORIES: dict[str, tuple[str, ...]] = {
    "get_sleep_training_correlation": ("sleep", "lifting"),
}

# Default order per local day, best first: health-info's `Metric.authority` with the
# measuring scale ahead of it. A code absent here has one owner and is not a choice.
ORDER: dict[str, tuple[str, ...]] = {
    "body_fat_pct": ("omron", "records"),
    "body_weight": ("omron", "openwearables", "records"),
    "blood_pressure": ("omron", "records"),
}

_ALIASES: dict[str, str] = {code: code for code in CODES} | {
    spelling: code for code, spellings in SPELLINGS.items() for spelling in spellings
}

# A lifted load, or a distance covered with one, and the body reading it shares a leaf name
# with are different quantities, so these are dropped only where they sit under a lifting key:
# `static.weight_kg` is the body weight and `by_type.distance` the walked distance.
LIFTED_KEYS: frozenset[str] = frozenset(
    {"weight_kg", "top_weight_kg", "volume_kg", "est_1rm_kg", "distance"}
)
_LIFTING_MARKS: tuple[str, ...] = ("set", "record", "lift", "exercise")


def is_lifted(path: Sequence[str]) -> bool:
    """Whether an answer key at `path` holds a lifted load rather than a body reading."""
    return any(mark in str(part) for part in path for mark in _LIFTING_MARKS)


def normalise(name: str) -> str | None:
    """The category code a settings document entry names, or None when it names nothing."""
    return _ALIASES.get(str(name).strip().casefold())


def require(name: str) -> str:
    code = normalise(name)
    if code is None:
        raise ValueError(f"Unknown category {name!r}; valid codes: {', '.join(CODES)}")
    return code


def disabled_tool_error(tool_name: str, disabled: Iterable[str]) -> dict[str, str] | None:
    """Refuse a tool whose whole payload is a switched-off category, or a pair of them."""
    off = set(disabled)
    codes = TOOL_CATEGORIES.get(tool_name) or (
        (TOOL_CATEGORY[tool_name],) if tool_name in TOOL_CATEGORY else ()
    )
    for code in codes:
        if code in off:
            return {
                "error": (
                    f"{code} is intentionally not recorded: it is switched off on the settings page"
                )
            }
    return None


def apply_disabled(
    payload: Any,
    disabled: Iterable[str],
    *,
    path: tuple[str, ...] = (),
    dropped: set[str] | None = None,
) -> Any:
    """Drop the answer keys the disabled codes would fill, at every depth.

    A key in `LIFTED_KEYS` is kept where its own path sits under a lifting key, so the lifted
    loads nested under sets, records and lifting_sets survive a disabled body weight. A set
    passed as `dropped` receives the names this removed, so `suppressed` can report which
    category an answer lost without a second copy of this rule.
    """
    keys = {key for code in disabled for key in ANSWER_KEYS.get(code, ())} - STRUCTURAL_KEYS
    if not keys:
        return payload
    if isinstance(payload, Mapping):
        kept: dict[Any, Any] = {}
        for key, value in payload.items():
            lifted = key in LIFTED_KEYS and is_lifted(path + (str(key),))
            if key in keys and not lifted:
                if dropped is not None:
                    dropped.add(str(key))
                continue
            kept[key] = apply_disabled(value, disabled, path=path + (str(key),), dropped=dropped)
        return kept
    if isinstance(payload, list):
        return [apply_disabled(item, disabled, path=path, dropped=dropped) for item in payload]
    return payload


def suppressed(payload: Any, disabled: Iterable[str]) -> list[str]:
    """The disabled codes whose answer keys this payload actually lost.

    `apply_disabled` drops matching key names at any depth, and a name can sit in a tool
    that is not that category's own answer: an hrv series goes with `recovery`, an
    `activity` entry goes out of a category map. The answer then has to say which
    categories it lost, or a point count with nothing under it reads as a defect.
    """
    codes = [code for code in dict.fromkeys(disabled) if ANSWER_KEYS.get(code)]
    if not codes:
        return []
    dropped: set[str] = set()
    apply_disabled(payload, codes, dropped=dropped)
    return [code for code in codes if dropped.intersection(ANSWER_KEYS[code])]


def resolve(
    series: Mapping[str, Sequence[tuple[str, float]]], order: Sequence[str]
) -> dict[str, Any]:
    """One value per local day: the first source in `order` that has that day.

    A source change is reported rather than smoothed. A boundary is a `seam` only when
    both sides cover more than one day; a one-day fallback is counted in `switches`,
    because a missed sync day would otherwise put a multi-kilo "seam" in every month.
    """
    by_day: dict[str, tuple[float, str]] = {}
    claimed: dict[str, str] = {}
    for source in order:
        for day, value in series.get(source) or ():
            if not day or claimed.get(day, source) != source:
                continue
            # The reader already keeps the newest reading of a day, in order, so the
            # last one seen for the claiming source is the one to use.
            claimed[day] = source
            by_day[day] = (round(float(value), 2), source)
    days = sorted(by_day)
    points = [[day, by_day[day][0], by_day[day][1]] for day in days]

    segments: list[dict[str, Any]] = []
    for day in days:
        source = by_day[day][1]
        if not segments or segments[-1]["source"] != source:
            segments.append({"source": source, "from": day, "to": day, "n": 0, "days": 0})
        segment = segments[-1]
        segment["to"] = day
        segment["n"] += 1
    for segment in segments:
        segment["days"] = (_day(segment["to"]) - _day(segment["from"])).days + 1

    seams: list[dict[str, Any]] = []
    switches = 0
    end_of = 0
    for left, right in zip(segments, segments[1:], strict=False):
        end_of += left["n"]
        if left["days"] < 2 or right["days"] < 2:
            switches += 1
            continue
        seams.append(
            {
                "date": right["from"],
                "from_source": left["source"],
                "to_source": right["source"],
                "step": round(points[end_of][1] - points[end_of - 1][1], 2),
            }
        )
    return {
        "points": points,
        "segments": segments,
        "seams": seams,
        "switches": switches,
        "sources_used": list(dict.fromkeys(segment["source"] for segment in segments)),
    }


def resolve_days(available: Mapping[str, Sequence[str]], order: Sequence[str]) -> dict[str, str]:
    """One source per local day: the first in `order` that has that day.

    The rule `resolve` applies to a scalar series, for a metric whose reading is a panel
    rather than a value, so a blood-pressure answer and a weight answer agree about which
    source owns a day.
    """
    owner: dict[str, str] = {}
    for source in order:
        for day in available.get(source) or ():
            if day:
                owner.setdefault(str(day), source)
    return owner


def _day(value: str) -> date:
    return date.fromisoformat(str(value)[:10])
