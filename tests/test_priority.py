"""The metric vocabulary, the per-day resolver and the selection filter."""

from __future__ import annotations

import asyncio

import pytest
from helpers import FakeSource, all_settings, owner, write_settings

from health_mcp import analysis, priority
from health_mcp.config import load_settings
from health_mcp.server import create_server

pytestmark = pytest.mark.django_db


def test_every_spelling_resolves_to_its_registry_code():
    assert priority.normalise("weight") == "body_weight"
    assert priority.normalise(" BodyWeight ") == "body_weight"
    assert priority.normalise("bp") == "blood_pressure"
    assert priority.normalise("heart_rate") == "pulse"
    assert priority.normalise("waistline") is None


def test_an_unknown_name_is_refused_by_name():
    with pytest.raises(ValueError, match="waistline"):
        priority.require("waistline")


def test_every_code_has_answer_keys_and_no_order_names_an_unknown_code():
    assert set(priority.ANSWER_KEYS) == set(priority.CODES)
    assert set(priority.ORDER) <= set(priority.CODES)


def test_waist_has_one_owner_so_the_generic_trend_can_resolve_it():
    """Without an order entry the resolver has nothing to resolve against: `order` is empty."""
    assert priority.ORDER["waist_cm"] == ("records",)


def test_the_first_source_in_order_wins_each_day():
    resolved = priority.resolve(
        {
            "omron": [("2026-01-02", 80.0)],
            "openwearables": [("2026-01-01", 81.0), ("2026-01-02", 79.0)],
            "records": [("2026-01-01", 82.0), ("2026-01-03", 83.0)],
        },
        ["omron", "openwearables", "records"],
    )
    assert resolved["points"] == [
        ["2026-01-01", 81.0, "openwearables"],
        ["2026-01-02", 80.0, "omron"],
        ["2026-01-03", 83.0, "records"],
    ]
    assert resolved["sources_used"] == ["openwearables", "omron", "records"]


def test_two_readings_on_one_day_keep_the_last_one_seen():
    resolved = priority.resolve(
        {"openwearables": [("2026-01-01", 80.0), ("2026-01-01", 79.0)]}, ["openwearables"]
    )
    assert resolved["points"] == [["2026-01-01", 79.0, "openwearables"]]


def test_a_source_change_between_two_segments_is_a_seam_with_its_step():
    resolved = priority.resolve(
        {
            "records": [("2024-02-20", 60.0), ("2024-02-21", 60.2), ("2024-02-22", 60.4)],
            "omron": [("2024-02-23", 66.0), ("2024-02-24", 66.1)],
        },
        ["omron", "records"],
    )
    assert [segment["source"] for segment in resolved["segments"]] == ["records", "omron"]
    assert resolved["seams"] == [
        {
            "date": "2024-02-23",
            "from_source": "records",
            "to_source": "omron",
            "step": 5.6,
        }
    ]
    assert resolved["switches"] == 0


def test_a_one_day_fallback_is_counted_not_seamed():
    resolved = priority.resolve(
        {
            "omron": [("2026-01-01", 80.0), ("2026-01-03", 80.4)],
            "openwearables": [("2026-01-02", 74.0)],
        },
        ["omron", "openwearables"],
    )
    assert resolved["seams"] == []
    assert resolved["switches"] == 2


def test_a_single_source_is_a_pass_through():
    resolved = priority.resolve({"records": [("2026-01-01", 70.0)]}, ["records"])
    assert resolved["sources_used"] == ["records"]
    assert resolved["seams"] == []
    assert resolved["switches"] == 0
    assert resolved["segments"] == [
        {"source": "records", "from": "2026-01-01", "to": "2026-01-01", "n": 1, "days": 1}
    ]


def test_an_empty_window_or_an_empty_order_answers_empty():
    empty = {"points": [], "segments": [], "seams": [], "switches": 0, "sources_used": []}
    assert priority.resolve({}, ["omron"]) == empty
    assert priority.resolve({"omron": [("2026-01-01", 80.0)]}, []) == empty


def test_disabling_a_metric_drops_its_keys_at_every_depth():
    payload = {
        "weight": {"start_kg": 80.0},
        "metrics": {"body_weight": {"n": 1}, "bmi": {"n": 1}},
        "sleep": {"avg_hours": 7.0},
        "rows": [{"body_weight": 80.0, "date": "2026-01-01"}],
    }
    dropped = priority.apply_disabled(payload, ["body_weight"])
    assert "weight" not in dropped
    assert dropped["metrics"] == {"bmi": {"n": 1}}
    assert dropped["sleep"] == {"avg_hours": 7.0}
    assert dropped["rows"] == [{"date": "2026-01-01"}]


def test_the_lifted_load_survives_where_the_body_weight_does_not():
    payload = {
        "weight_kg": 80.0,
        "lifting_sets": [{"weight_kg": 60.0, "reps": 5}],
        "records": [{"weight_kg": 62.5}],
    }
    dropped = priority.apply_disabled(payload, ["body_weight"])
    assert "weight_kg" not in dropped
    assert dropped["lifting_sets"] == [{"weight_kg": 60.0, "reps": 5}]
    assert dropped["records"] == [{"weight_kg": 62.5}]


def test_the_answer_map_covers_the_keys_the_panels_really_use():
    assert {"avg_systolic", "avg_diastolic"} <= set(priority.ANSWER_KEYS["blood_pressure"])
    assert {"avg_resting_hr", "resting_heart_rate_bpm"} <= set(priority.ANSWER_KEYS["pulse"])


def test_a_series_is_dropped_by_the_type_name_it_is_answered_under():
    payload = {
        "by_type": {
            "heart_rate": {"count": 3},
            "steps": {"count": 3},
            "active_energy": {"count": 3},
            "distance": {"count": 3},
            "heart_rate_variability_rmssd": {"count": 3},
        }
    }
    activity = priority.apply_disabled(payload, ["activity"])["by_type"]
    assert set(activity) == {"heart_rate", "heart_rate_variability_rmssd"}
    recovery = priority.apply_disabled(payload, ["recovery"])["by_type"]
    assert set(recovery) == {"heart_rate", "steps", "active_energy", "distance"}


def test_a_lifted_distance_survives_where_the_walked_distance_does_not():
    payload = {"by_type": {"distance": {"count": 3}}, "records": [{"distance": 500.0}]}
    dropped = priority.apply_disabled(payload, ["activity"])
    assert "distance" not in dropped["by_type"]
    assert dropped["records"] == [{"distance": 500.0}]


def test_nothing_is_dropped_when_nothing_is_disabled():
    payload = {"weight": {"start_kg": 80.0}}
    assert priority.apply_disabled(payload, []) == payload


# -- the answer walk: every registered tool, every key, against the output map ---------

# Keys that look like a metric but are not one, each with its own reason. The walk also
# fails when an entry here goes unused, so a future key cannot be exempted by adding a line.
EXEMPT_KEYS: dict[str, str] = {
    "weight_kg": "the lifted load under sets and records, not the body weight",
    "top_weight_kg": "the heaviest lifted set, not the body weight",
    "volume_kg": "the lifted volume, not the body weight",
    "est_1rm_kg": "an estimate computed from the lifted load, not the body weight",
    "sessions": "strong's list of lifting sessions, not the workout count",
    "last_session": "strong's newest lifting session, not the workout count",
    "workout_minutes": "minutes trained that day, not a session count",
    "weight_sources": "which source supplied the weight, not the weight",
}
METRIC_STEMS = (
    "weight",
    "body_fat",
    "bmi",
    "muscle",
    "water",
    "visceral",
    "metabolism",
    "impedance",
    "temperature",
    "systolic",
    "diastolic",
    "pulse",
    "resting",
    "heart_rate",
    "waist",
    "workout",
    "session",
)


def _stub_sources() -> dict[str, FakeSource]:
    """Every source as a double, carrying one of each metric the answers can report."""
    return {
        "openwearables": FakeSource(
            "openwearables",
            overview={
                "sleep": {"avg_hours": 7.0},
                "activity": {"avg_steps": 9000},
                "recovery": {"avg_resting_hr": 52},
                "workouts": {"count": 3},
                "muscle_mass_kg": 34.0,
            },
            daily={"weight_kg": 80.0, "sleep_hours": 7.0, "resting_heart_rate_bpm": 50},
            weight_points=[("2026-01-01", 80.0), ("2026-01-02", 79.5)],
            sleep_hours={"2026-01-01": 7.0},
            volume={"2026-01-01": 500.0},
        ),
        "strong": FakeSource(
            "strong",
            overview={
                "volume_kg": 1000.0,
                "sessions": 2,
                "exercises": [{"top_weight_kg": 100.0, "est_1rm_kg": 120.0, "volume_kg": 300.0}],
            },
            daily={
                "lifting_volume_kg": 100.0,
                "sets": [{"weight_kg": 60.0, "reps": 5, "volume_kg": 300.0}],
                "last_session": {"date": "2026-01-01"},
            },
            volume={"2026-01-01": 500.0},
        ),
        "records": FakeSource("records"),
        "omron": FakeSource("omron"),
    }


def _answers(mcp) -> dict[str, object]:
    """The answer of every registered tool, with a refused call counting as its error."""

    async def go() -> dict[str, object]:
        out: dict[str, object] = {}
        for tool in await mcp.list_tools():
            required = (tool.parameters or {}).get("required", [])
            try:
                result = await tool.run({name: "2026-01-01" for name in required})
            except Exception as exc:
                out[tool.name] = {"error": str(exc)}
                continue
            out[tool.name] = getattr(result, "structured_content", None) or {"error": "empty"}
        return out

    return asyncio.run(go())


def _paths(answer, path: tuple[str, ...] = ()):
    """Every dict key of an answer, with the keys above it as its path."""
    if isinstance(answer, dict):
        for key, value in answer.items():
            yield path + (str(key),)
            yield from _paths(value, path + (str(key),))
    elif isinstance(answer, list):
        for item in answer:
            yield from _paths(item, path + ("[]",))


def _is_metric_looking(leaf: str, names: set[str]) -> bool:
    return leaf in names or any(stem in leaf for stem in METRIC_STEMS)


def _metric_names() -> set[str]:
    names = {spelling for spellings in priority.SPELLINGS.values() for spelling in spellings}
    for keys in priority.ANSWER_KEYS.values():
        names.update(keys)
    return {name.casefold() for name in names}


def _settings(tmp_path, monkeypatch, disabled: list[str]):
    monkeypatch.chdir(tmp_path)
    write_settings({"categories": {"disabled": disabled}})
    return load_settings(owner())


def _stub_server(settings):
    return create_server(settings, sources=_stub_sources())


def test_no_answer_carries_a_metric_key_the_output_map_does_not_cover(tmp_path):
    mcp = _stub_server(all_settings(tmp_path))
    answers = _answers(mcp)
    assert sorted(answers) == sorted(tool.name for tool in asyncio.run(mcp.list_tools()))
    names = _metric_names()
    covered = {key for keys in priority.ANSWER_KEYS.values() for key in keys}
    unused = set(EXEMPT_KEYS)
    flagged: list[str] = []
    for tool, answer in answers.items():
        for path in _paths(answer):
            leaf = path[-1].casefold()
            if leaf in EXEMPT_KEYS:
                unused.discard(leaf)
                # A lifted load nested in an answer must sit under a lifting key; at the top
                # of one it is the body weight, which its own code owns.
                if leaf in priority.LIFTED_KEYS and len(path) > 1:
                    assert priority.is_lifted(path), f"{tool}.{'.'.join(path)} is a body weight"
                continue
            if leaf in covered or not _is_metric_looking(leaf, names):
                continue
            flagged.append(f"{tool}.{'.'.join(path)}")
    assert not flagged, f"metric keys the output map does not cover: {flagged}"
    assert not unused, f"exemptions no answer uses: {sorted(unused)}"


@pytest.mark.parametrize("code", list(priority.CODES))
def test_a_disabled_metric_leaves_no_answer_carrying_its_keys(tmp_path, monkeypatch, code):
    answers = _answers(_stub_server(_settings(tmp_path, monkeypatch, [code])))
    kept = [
        f"{tool}.{'.'.join(path)}"
        for tool, answer in answers.items()
        for path in _paths(answer)
        if path[-1] in priority.ANSWER_KEYS[code]
        and not (path[-1] in priority.LIFTED_KEYS and priority.is_lifted(path))
    ]
    assert not kept, f"{code} is disabled but still answered: {kept}"


def test_disabling_weight_keeps_what_was_lifted(tmp_path, monkeypatch):
    answers = _answers(_stub_server(_settings(tmp_path, monkeypatch, ["weight"])))
    checkin = answers["get_daily_checkin"]
    assert "weight_kg" not in checkin
    assert checkin["lifting_sets"] == [{"weight_kg": 60.0, "reps": 5, "volume_kg": 300.0}]


# -- readings near midnight land on their local day ------------------------------------


def test_body_composition_keeps_one_point_per_local_day():
    rows = [
        {"metric": "body_weight", "at": "2026-01-05T23:30:00Z", "value": 80.0},
        {"metric": "body_weight", "at": "2026-01-06T00:30:00Z", "value": 79.0},
    ]
    out = analysis.body_composition(
        rows, {"body_weight": "kg"}, "Europe/Berlin", include_series=True
    )
    weight = out["metrics"]["body_weight"]
    assert weight["n"] == 1
    assert weight["series"]["dates"] == ["2026-01-06"]
    assert weight["series"]["values"] == [79.0]
    assert weight["first"] == {"date": "2026-01-06", "value": 79.0}


def test_a_summer_reading_lands_on_the_day_it_wears_locally():
    rows = [
        {"metric": "body_weight", "at": "2026-07-01T22:30:00Z", "value": 78.0},
        {"metric": "body_weight", "at": "2026-07-03T23:30:00Z", "value": 77.0},
    ]
    out = analysis.body_composition(rows, {}, "Europe/Berlin", include_series=True)
    assert out["metrics"]["body_weight"]["series"]["dates"] == ["2026-07-02", "2026-07-04"]


def test_day_points_reads_a_date_row_and_a_stamps_local_day():
    rows = [
        {"metric": "body_weight", "date": "2026-01-01", "value": 60.0},
        {"metric": "body_weight", "at": "2026-07-01T22:30:00Z", "value": 78.0},
    ]
    assert analysis.day_points(rows, "Europe/Berlin") == [
        ("2026-01-01", 60.0),
        ("2026-07-02", 78.0),
    ]


def test_real_omron_tools_drop_disabled_metrics_and_bp_categories(tmp_path, monkeypatch):
    from helpers import omron_source

    settings = _settings(tmp_path, monkeypatch, ["blood_pressure", "body_fat_pct", "body_weight"])
    omron = omron_source(
        tmp_path,
        {
            "metrics": [
                {"code": "body_weight", "unit": "kg", "kind": "measurement"},
                {"code": "body_fat_pct", "unit": "%", "kind": "measurement"},
                {"code": "bmi", "unit": "kg/m2", "kind": "measurement"},
                {"code": "blood_pressure", "unit": None, "kind": "panel"},
            ],
            "measurements": [
                {"metric": "body_weight", "at": "2026-01-01T08:00:00Z", "value": 80.0},
                {"metric": "body_weight", "at": "2026-01-02T08:00:00Z", "value": 79.5},
                {"metric": "body_fat_pct", "at": "2026-01-01T08:00:00Z", "value": 18.0},
                {"metric": "bmi", "at": "2026-01-01T08:00:00Z", "value": 24.0},
                {
                    "metric": "blood_pressure",
                    "at": "2026-01-01T08:00:00Z",
                    "components": [
                        {"metric": "systolic_bp", "value": 122},
                        {"metric": "diastolic_bp", "value": 78},
                        {"metric": "pulse", "value": 60},
                    ],
                },
            ],
        },
        settings=settings,
    )
    mcp = create_server(settings, sources={"omron": omron})
    answers = _answers(mcp)
    assert set(answers["get_blood_pressure"]) == {"error", "reason"}
    assert answers["get_blood_pressure"]["reason"] == "disabled"
    assert "body_weight" not in answers["get_body_composition"]["metrics"]
    assert "body_fat_pct" not in answers["get_body_composition"]["metrics"]
    assert "bmi" in answers["get_body_composition"]["metrics"]

    # Disabling only systolic_bp drops systolic and AHA systolic categories.
    settings._document.categories.disabled = ["systolic_bp"]
    bp = _answers(mcp)["get_blood_pressure"]
    assert "systolic" not in bp
    assert "categories" not in bp
    assert "diastolic" in bp


def test_every_category_sits_in_exactly_one_group():
    grouped = [code for _heading, codes in priority.GROUPS for code in codes]

    assert sorted(grouped) == sorted(priority.CODES)


def test_a_switched_off_category_refuses_the_tools_that_are_only_it():
    for tool, code in priority.TOOL_CATEGORY.items():
        refusal = priority.disabled_tool_error(tool, [code])
        assert refusal is not None and code in refusal["error"]
        assert priority.disabled_tool_error(tool, []) is None


def test_a_switched_off_category_leaves_the_composites_that_carry_it(tmp_path, monkeypatch):
    answers = _answers(_stub_server(_settings(tmp_path, monkeypatch, ["sleep"])))

    assert "sleep" not in answers["get_overview"]
    assert "activity" in answers["get_overview"]
    assert "sleep_hours" not in answers["get_daily_checkin"]


# -- structure is never an answer key --------------------------------------------------


def test_no_category_lists_a_structural_name_as_an_answer_key():
    for code, keys in priority.ANSWER_KEYS.items():
        shared = sorted(set(keys) & priority.STRUCTURAL_KEYS)
        assert not shared, f"{code} lists payload structure as an answer: {shared}"


def test_disabling_a_category_keeps_the_structure_of_answers_that_survive():
    workouts = {
        "count": 3,
        "returned": 1,
        "offset": 0,
        "has_more": False,
        "weeks": [{"week_start": "2026-01-05", "count": 2, "minutes": 90.0}],
    }
    body = {"as_of": "2026-01-31", "weight": {"start_kg": 80.0}}
    status = {
        "sources": {"strong": {"ok": True}, "records": {"ok": True}},
        "skipped": {"omron": "no omron token stored"},
        "year": 2026,
        "pace": [{"year": 2026}],
        "totals_by_year": [{"year": 2026}],
        "groups": [{"label": "legs"}],
        "flag": "in_range",
        "suggestions": ["add a rest day"],
        "next_offset": 50,
        "limit": 50,
    }

    assert priority.apply_disabled(workouts, ["lifting"]) == workouts
    assert priority.apply_disabled(body, ["lifting"]) == body
    assert priority.apply_disabled(status, ["medicine", "lifting"]) == status


def test_disabling_lifting_still_drops_the_lifting_answers_beside_that_structure():
    body = {"as_of": "2026-01-31", "lifting_volume_kg": 500.0, "weight": {"start_kg": 80.0}}
    workouts = {"weeks": [], "workouts": 3}

    assert priority.apply_disabled(body, ["lifting"]) == {
        "as_of": "2026-01-31",
        "weight": {"start_kg": 80.0},
    }
    assert priority.apply_disabled(workouts, ["workout_sessions"]) == {"weeks": []}


def test_the_readiness_and_checkin_lifting_answers_are_filtered_too():
    readiness = {
        "averages": {"prior_day_volume_kg": 480.0, "recovery_score": 62},
        "days": [{"prior_day_volume_kg": 500.0, "sleep_hours": 7.0}],
    }
    checkin = {"date": "2026-01-05", "workout_minutes": 45, "sleep_hours": 7.0}

    assert priority.apply_disabled(readiness, ["lifting"]) == {
        "averages": {"recovery_score": 62},
        "days": [{"sleep_hours": 7.0}],
    }
    assert priority.apply_disabled(checkin, ["workout_sessions"]) == {
        "date": "2026-01-05",
        "sleep_hours": 7.0,
    }


def test_the_correlation_is_refused_with_either_side_switched_off():
    for code in ("sleep", "lifting"):
        refusal = priority.disabled_tool_error("get_sleep_training_correlation", [code])
        assert refusal is not None
        assert code in refusal["error"]
    assert priority.disabled_tool_error("get_sleep_training_correlation", ["medicine"]) is None


def test_resolve_days_gives_a_day_to_the_first_source_in_the_order():
    owner = priority.resolve_days(
        {"omron": ["2026-01-01", "2026-01-02"], "records": ["2026-01-02", "2026-01-03"]},
        ["records", "omron"],
    )
    assert owner == {
        "2026-01-01": "omron",
        "2026-01-02": "records",
        "2026-01-03": "records",
    }


def test_resolve_days_ignores_a_source_the_order_does_not_name():
    assert priority.resolve_days({"omron": ["2026-01-01"]}, ["records"]) == {}


def suppressed_codes_for(payload, disabled):
    """The pair `_selection` uses: one drop walk, then the names it removed."""
    dropped: set[str] = set()
    priority.apply_disabled(payload, disabled, dropped=dropped)
    return priority.suppressed_codes(dropped, disabled)


def test_suppressed_names_the_category_whose_keys_a_payload_lost():
    payload = {"total_points": 480, "by_type": {"heart_rate_variability_rmssd": [[1, 2]]}}
    assert suppressed_codes_for(payload, ["recovery"]) == ["recovery"]
    assert suppressed_codes_for(payload, ["activity"]) == []


def test_suppressed_stays_quiet_for_a_category_that_names_no_answer_keys():
    payload = {"by_category": {"activity": {"score": 70}, "sleep": {"score": 80}}}
    assert suppressed_codes_for(payload, ["health_scores"]) == []
    assert suppressed_codes_for(payload, ["activity"]) == ["activity"]


def test_suppressed_keeps_a_lifted_load_a_disabled_body_weight_does_not_touch():
    payload = {"sets": [{"exercise": "squat", "weight_kg": 100.0}], "weight_kg": 80.0}
    assert suppressed_codes_for(payload, ["body_weight"]) == ["body_weight"]
