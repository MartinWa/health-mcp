"""The metric vocabulary, the per-day source resolver and the selection filter.

Pure: no I/O. health-info owns the metric registry, so the eight codes and the
spellings they accept are copied from its `METRIC_ALIASES` verbatim rather than
invented here, and this is the only place in this repository they appear.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

# code -> every spelling health-info accepts for it (`records/registries.py`).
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
CODES: tuple[str, ...] = tuple(SPELLINGS)

# code -> the answer keys that metric fills, at any depth. Written out because the
# name differs per tool (`weight` in one answer, `weight_kg` in another) and a blood
# pressure panel has no shared stem.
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
    "workout_sessions": ("workout_sessions", "workouts"),
}

# Tools whose entire payload is one metric: refused when that metric is switched off.
TOOL_METRIC: dict[str, str] = {
    "get_weight_trend": "body_weight",
    "get_blood_pressure": "blood_pressure",
    "get_workouts": "workout_sessions",
}

# Default order per local day, best first: health-info's `Metric.authority` with the
# measuring scale ahead of it. A code absent here has one owner and is not a choice.
ORDER: dict[str, tuple[str, ...]] = {
    "body_fat_pct": ("omron", "openwearables"),
    "body_weight": ("omron", "openwearables", "records"),
    "blood_pressure": ("omron", "records"),
}

_ALIASES: dict[str, str] = {
    spelling: code for code, spellings in SPELLINGS.items() for spelling in spellings
}

# A lifted load and the body weight are different quantities that share a leaf name, so these
# are dropped only where they sit under a lifting key: `static.weight_kg` is the body weight.
LIFTED_KEYS: frozenset[str] = frozenset({"weight_kg", "top_weight_kg", "volume_kg", "est_1rm_kg"})
_LIFTING_MARKS: tuple[str, ...] = ("set", "record", "lift", "exercise")


def is_lifted(path: Sequence[str]) -> bool:
    """Whether an answer key at `path` holds a lifted load rather than a body reading."""
    return any(mark in str(part) for part in path for mark in _LIFTING_MARKS)


def normalise(name: str) -> str | None:
    """The registry code a settings file entry names, or None when it names nothing."""
    return _ALIASES.get(str(name).strip().casefold())


def require(name: str) -> str:
    code = normalise(name)
    if code is None:
        raise ValueError(f"Unknown metric {name!r}; valid codes: {', '.join(CODES)}")
    return code


def disabled_tool_error(
    tool_name: str, disabled: Iterable[str], *, metric_arg: str | None = None
) -> dict[str, str] | None:
    """Refuse a dedicated single-metric tool when its metric is switched off."""
    off = set(disabled)
    code = TOOL_METRIC.get(tool_name)
    if code is None and tool_name == "get_timeseries" and metric_arg is not None:
        code = normalise(metric_arg)
    if code and code in off:
        return {
            "error": (
                f"{code} is intentionally not recorded: it is switched off in the settings file"
            )
        }
    return None


def apply_disabled(payload: Any, disabled: Iterable[str], *, path: tuple[str, ...] = ()) -> Any:
    """Drop the answer keys the disabled codes would fill, at every depth.

    A key in `LIFTED_KEYS` is kept where its own path sits under a lifting key, so the lifted
    loads nested under sets, records and lifting_sets survive a disabled body weight.
    """
    keys = {key for code in disabled for key in ANSWER_KEYS.get(code, ())}
    if not keys:
        return payload
    if isinstance(payload, Mapping):
        return {
            key: apply_disabled(value, disabled, path=path + (str(key),))
            for key, value in payload.items()
            if key not in keys or (key in LIFTED_KEYS and is_lifted(path + (str(key),)))
        }
    if isinstance(payload, list):
        return [apply_disabled(item, disabled, path=path) for item in payload]
    return payload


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


def _day(value: str) -> date:
    return date.fromisoformat(str(value)[:10])
