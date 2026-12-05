"""The omron-data source: blood-pressure panels and body composition."""

from __future__ import annotations

import asyncio

from helpers import make_settings, omron_settings, omron_source

from health_mcp.server import create_server
from health_mcp.sources import omron as omron_module

CODES: dict[str, tuple[str, str]] = {
    "blood_pressure": ("", "panel"),
    "systolic_bp": ("mmHg", "component"),
    "diastolic_bp": ("mmHg", "component"),
    "pulse": ("/min", "component"),
    "body_weight": ("kg", "reading"),
    "bmi": ("", "reading"),
    "body_fat_pct": ("%", "reading"),
    "skeletal_muscle_pct": ("%", "reading"),
    "body_water_pct": ("%", "reading"),
    "visceral_fat": ("", "reading"),
    "resting_metabolism": ("kcal", "reading"),
    "impedance": ("ohm", "reading"),
    "fat_mass": ("kg", "reading"),
    "average_weight_reported": ("kg", "reading"),
    "average_fat_mass": ("kg", "reading"),
    "body_temperature": ("°C", "reading"),
}


def run(coro):
    return asyncio.run(coro)


def registry() -> list[dict[str, str]]:
    return [{"code": code, "unit": unit, "kind": kind} for code, (unit, kind) in CODES.items()]


def panel(
    at: str, systolic: float | None = 128, diastolic: float | None = 82, pulse: float | None = 61
):
    components = [
        {"metric": "systolic_bp", "value": systolic, "unit": "mmHg", "at": at, "parent_id": 1},
        {"metric": "diastolic_bp", "value": diastolic, "unit": "mmHg", "at": at, "parent_id": 1},
    ]
    if systolic is None or diastolic is None:
        components = [item for item in components if item["value"] is not None]
    if pulse is not None:
        components.append({"metric": "pulse", "value": pulse, "unit": "/min", "at": at})
    return {
        "id": 1,
        "metric": "blood_pressure",
        "value": None,
        "unit": "",
        "at": at,
        "note": "",
        "parent_id": None,
        "components": components,
    }


def reading(metric: str, value: float, at: str):
    return {"id": 2, "metric": metric, "value": value, "unit": "", "at": at, "parent_id": None}


def test_configured_needs_both_url_and_token(tmp_path):
    assert omron_module.configured(make_settings(tmp_path)) is False
    partial = make_settings(tmp_path, omron_api_url="https://omron.example.com")
    assert omron_module.configured(partial) is False
    assert "the token must both be entered on the sources page" in omron_module.skip_reason(partial)
    full = make_settings(tmp_path, omron_api_url="https://omron.example.com", omron_api_token="t")
    assert omron_module.configured(full) is True


def test_a_panel_and_its_components_count_as_one_reading(tmp_path):
    calls: list = []
    source = omron_source(
        tmp_path,
        {"metrics": registry(), "measurements": [panel("2026-08-01T06:00:00Z")]},
        calls=calls,
    )
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-01"))
    assert out["readings"] == 1
    assert out["systolic"] == {"n": 1, "avg": 128.0, "min": 128.0, "max": 128.0}
    assert out["diastolic"]["avg"] == 82.0
    assert out["pulse"]["avg"] == 61.0
    asked = [url for url in calls if url.path.endswith("/measurements")]
    assert len(asked) == 1
    query = dict(asked[0].params)
    assert query["metric"] == "blood_pressure"
    assert query["level"] == "panel"
    assert query["include"] == "components"


def test_a_panel_missing_a_component_still_counts_once(tmp_path):
    source = omron_source(
        tmp_path,
        {
            "metrics": registry(),
            "measurements": [
                panel("2026-08-01T06:00:00Z", diastolic=None),
                panel("2026-08-01T20:00:00Z", systolic=134),
            ],
        },
    )
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-01"))
    assert out["readings"] == 2
    assert out["partial_readings"] == 1
    assert out["systolic"]["n"] == 2 and out["systolic"]["avg"] == 131.0
    assert out["diastolic"] == {"n": 1, "avg": 82.0, "min": 82.0, "max": 82.0}
    assert out["pulse"]["n"] == 2
    assert out["by_period_of_day"]["evening"]["n"] == 1
    assert out["coverage"]["days_with_readings"] == 1


def test_a_panel_with_neither_pressure_is_not_a_reading(tmp_path):
    source = omron_source(
        tmp_path,
        {
            "metrics": registry(),
            "measurements": [panel("2026-08-01T06:00:00Z", systolic=None, diastolic=None)],
        },
    )
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-01"))
    assert out["readings"] == 0
    assert "no systolic and diastolic components" in out["note"]


def test_a_full_window_that_crosses_a_clock_change_reports_the_cutoff(tmp_path):
    calls: list = []
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": []}, calls=calls)
    out = run(source.get_blood_pressure("2024-10-25", "2029-10-28"))
    query = dict(calls[0].params)
    assert query["until"] == "2029-10-28T22:59:59.999999+01:00"
    assert out["window_clamped"] == {"until": query["until"]}
    assert "window_clamped.until" in out["warning"]


def test_a_two_hour_clock_change_reports_the_two_hours_it_lost(tmp_path):
    calls: list = []
    settings = omron_settings(tmp_path, tz="Antarctica/Troll")
    source = omron_source(
        tmp_path, {"metrics": registry(), "measurements": []}, calls=calls, settings=settings
    )
    out = run(source.get_blood_pressure("2024-10-25", "2029-10-28"))
    assert dict(calls[0].params)["until"] == "2029-10-28T21:59:59.999999+00:00"
    assert out["window_clamped"] == {"until": "2029-10-28T21:59:59.999999+00:00"}


def test_a_window_inside_the_cap_is_not_trimmed(tmp_path):
    calls: list = []
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": []}, calls=calls)
    out = run(source.get_blood_pressure("2024-10-25", "2029-10-27"))
    assert dict(calls[0].params)["until"] == "2029-10-27T23:59:59.999999+02:00"
    assert "window_clamped" not in out and "warning" not in out


def test_an_empty_window_says_so_instead_of_averaging_nothing(tmp_path):
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": []})
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-02"))
    assert out["note"] == "no readings in this range"
    assert out["readings"] == 0
    assert "systolic" not in out and "categories" not in out
    assert out["coverage"] == {"days_in_range": 2, "days_with_readings": 0, "pct": 0.0}


def test_the_window_is_both_local_days_in_the_installation_zone(tmp_path):
    calls: list = []
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": []}, calls=calls)
    run(source.get_blood_pressure("2026-08-01", "2026-08-02"))
    query = dict(calls[0].params)
    assert query["since"] == "2026-08-01T00:00:00+02:00"
    assert query["until"] == "2026-08-02T23:59:59.999999+02:00"


def test_a_late_utc_evening_reading_is_the_next_local_morning(tmp_path):
    source = omron_source(
        tmp_path, {"metrics": registry(), "measurements": [panel("2026-08-01T22:30:00Z")]}
    )
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-02"))
    assert out["last"]["date"] == "2026-08-02"
    assert out["last"]["time"] == "00:30"
    assert out["by_period_of_day"]["morning"]["n"] == 1
    assert out["by_period_of_day"]["evening"]["n"] == 0
    assert out["coverage"]["days_with_readings"] == 1


def test_categories_are_the_aha_systolic_bands(tmp_path):
    readings = [
        panel("2026-08-01T06:00:00Z", systolic=118),
        panel("2026-08-02T06:00:00Z", systolic=125),
        panel("2026-08-03T06:00:00Z", systolic=135),
        panel("2026-08-04T06:00:00Z", systolic=148),
    ]
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": readings})
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-04"))
    assert out["categories"] == {"normal": 1, "elevated": 1, "stage_1": 1, "stage_2": 1}
    assert out["readings"] == 4


def test_the_seven_day_delta_compares_the_last_week_with_the_one_before(tmp_path):
    readings = [panel(f"2026-08-{day:02d}T06:00:00Z", systolic=130) for day in range(8, 15)]
    readings += [panel(f"2026-08-{day:02d}T06:00:00Z", systolic=120) for day in range(15, 22)]
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": readings})
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-21"))
    delta = out["seven_day_delta"]
    assert delta["n_recent"] == 7 and delta["n_prior"] == 7
    assert delta["systolic"] == -10.0


def test_a_lone_week_has_no_delta_to_report(tmp_path):
    source = omron_source(
        tmp_path, {"metrics": registry(), "measurements": [panel("2026-08-21T06:00:00Z")]}
    )
    delta = run(source.get_blood_pressure("2026-08-01", "2026-08-21"))["seven_day_delta"]
    assert delta["n_prior"] == 0
    assert "note" in delta and "systolic" not in delta


def test_a_weight_window_spanning_a_long_break_reports_both_parts(tmp_path):
    readings = [
        reading("body_weight", 92.0, "2026-06-01T06:00:00Z"),
        reading("body_weight", 91.0, "2026-06-20T06:00:00Z"),
        reading("body_weight", 84.0, "2026-09-01T06:00:00Z"),
        reading("body_weight", 83.0, "2026-09-10T06:00:00Z"),
    ]
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": readings})
    weight = run(source.get_body_composition("2026-06-01", "2026-09-30"))["metrics"]["body_weight"]
    assert weight["n"] == 4
    assert weight["unit"] == "kg"
    assert len(weight["parts"]) == 2
    assert weight["parts"][0]["change"] == -1.0
    assert weight["parts"][1]["change"] == -1.0
    assert weight["parts"][0]["per_week"] == -0.37
    assert "change" not in weight and "per_week" not in weight


def test_an_unbroken_metric_reports_one_part_and_its_rate(tmp_path):
    readings = [
        reading("body_weight", 90.0, "2026-08-01T06:00:00Z"),
        reading("body_weight", 88.6, "2026-08-15T06:00:00Z"),
    ]
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": readings})
    weight = run(source.get_body_composition("2026-08-01", "2026-08-15"))["metrics"]["body_weight"]
    assert len(weight["parts"]) == 1
    assert weight["change"] == -1.4
    assert weight["per_week"] == -0.7
    assert weight["first"] == {"date": "2026-08-01", "value": 90.0}
    assert weight["last"] == {"date": "2026-08-15", "value": 88.6}


def test_the_three_ambiguous_codes_are_reported_as_skipped_never_as_values(tmp_path):
    readings = [
        reading("body_weight", 84.0, "2026-08-01T06:00:00Z"),
        reading("fat_mass", 20.0, "2026-08-01T06:00:00Z"),
        reading("average_weight_reported", 83.0, "2026-08-01T06:00:00Z"),
        reading("average_fat_mass", 19.0, "2026-08-01T06:00:00Z"),
        panel("2026-08-01T06:00:00Z"),
    ]
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": readings})
    out = run(source.get_body_composition("2026-08-01", "2026-08-01"))
    assert set(out["metrics"]) == {"body_weight"}
    assert set(out["skipped_metrics"]) == set(omron_module.SKIPPED_METRICS)
    assert "fat mass" in out["skipped_metrics"]["fat_mass"]


def test_a_body_window_with_no_readings_says_so(tmp_path):
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": []})
    out = run(source.get_body_composition("2026-08-01", "2026-08-02"))
    assert out["note"] == "no readings in this range"
    assert out["metrics"] == {}


def test_the_metric_registry_is_read_once_and_cached(tmp_path):
    calls: list = []
    source = omron_source(
        tmp_path,
        {
            "metrics": registry(),
            "measurements": [reading("body_weight", 84.0, "2026-08-01T06:00:00Z")],
        },
        calls=calls,
    )
    run(source.get_body_composition("2026-08-01", "2026-08-01"))
    run(source.get_body_composition("2026-08-01", "2026-08-01"))
    assert len([url for url in calls if url.path.endswith("/metrics")]) == 1


def test_the_series_is_opt_in_and_capped(tmp_path):
    readings = [
        reading("body_weight", 80.0 + day * 0.1, f"2026-08-{day:02d}T06:00:00Z")
        for day in range(1, 11)
    ]
    source = omron_source(tmp_path, {"metrics": registry(), "measurements": readings})
    plain = run(source.get_body_composition("2026-08-01", "2026-08-10"))["metrics"]["body_weight"]
    assert "series" not in plain
    asked = run(
        source.get_body_composition("2026-08-01", "2026-08-10", include_series=True, max_points=10)
    )
    series = asked["metrics"]["body_weight"]["series"]
    assert series["total_points"] == 10
    assert series["truncated"] is False
    assert series["dates"][0] == "2026-08-01"


def test_an_unreachable_source_answers_with_an_error_not_a_traceback(tmp_path):
    def boom(_):
        raise RuntimeError("connection refused")

    source = omron_source(tmp_path, {"metrics": registry(), "measurements": boom})
    out = run(source.get_blood_pressure("2026-08-01", "2026-08-02"))
    assert out["source"] == "omron"
    assert "connection refused" in out["error"]
    assert out["cache_empty"] is True


def test_a_reversed_range_is_rejected_before_any_call(tmp_path):
    calls: list = []
    source = omron_source(tmp_path, {"metrics": registry()}, calls=calls)
    out = run(source.get_blood_pressure("2026-08-02", "2026-08-01"))
    assert "after end_date" in out["error"]
    assert calls == []


def test_status_probes_a_read_the_token_must_authorise(tmp_path):
    calls: list = []
    source = omron_source(tmp_path, {"metrics": registry()}, calls=calls)
    out = run(source.status())
    assert out["ok"] is True
    assert out["contract_version"] == "2.0"
    assert out["metric_codes"] == len(CODES)
    assert calls[0].path.endswith("/metrics")


def test_a_revoked_token_makes_status_report_the_failure(tmp_path):
    def boom(_):
        raise RuntimeError("omron rejected the token")

    out = run(omron_source(tmp_path, {"metrics": boom}).status())
    assert out["ok"] is False
    assert "rejected the token" in out["error"]


def test_the_tools_are_the_two_this_source_owns(tmp_path):
    source = omron_source(tmp_path, {"metrics": registry()})
    names = [tool.__name__ for tool in source.tools()]
    assert names == ["get_blood_pressure", "get_body_composition"]


def test_the_server_registers_both_omron_tools(tmp_path):
    source = omron_source(tmp_path, {"metrics": registry()})
    mcp = create_server(omron_settings(tmp_path), sources={"omron": source})
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert {"get_blood_pressure", "get_body_composition"} <= names


def test_a_single_reading_has_no_change_to_report(tmp_path):
    source = omron_source(
        tmp_path,
        {
            "metrics": registry(),
            "measurements": [reading("body_weight", 84.0, "2026-08-01T06:00:00Z")],
        },
    )
    weight = run(source.get_body_composition("2026-08-01", "2026-08-01"))["metrics"]["body_weight"]
    assert weight["parts"][0]["change"] is None
    assert weight["change"] is None and weight["per_week"] is None


def test_an_empty_fetch_is_not_cached_as_truth(tmp_path):
    """No rows means "not synced yet", not "absent": the next call must ask again."""
    seen = {"calls": 0}
    rows = [{"metric": "body_weight", "at": "2026-01-05T08:00:00Z", "value": 80.0}]

    def measurements(request):
        seen["calls"] += 1
        return rows if seen["calls"] > 1 else []

    source = omron_source(tmp_path, {"measurements": measurements})

    async def go():
        try:
            first = await source.metric_points("body_weight", "2026-01-05", "2026-01-06")
            second = await source.metric_points("body_weight", "2026-01-05", "2026-01-06")
            return first, second
        finally:
            await source.close()

    first, second = run(go())
    assert first == ([], False)
    assert second[0] == [("2026-01-05", 80.0)]
    assert seen["calls"] == 2


def test_the_body_panel_warms_both_metrics_the_resolver_asks_for(tmp_path):
    """The panel read is the fetch: resolving weight and fat afterwards must not repeat it."""
    calls: list = []
    rows = [
        {"metric": "body_weight", "at": "2026-01-05T08:00:00Z", "value": 80.0},
        {"metric": "body_fat_pct", "at": "2026-01-05T08:00:00Z", "value": 18.0},
    ]
    source = omron_source(
        tmp_path,
        {
            "metrics": [
                {"code": "body_weight", "unit": "kg", "kind": "measurement"},
                {"code": "body_fat_pct", "unit": "%", "kind": "measurement"},
            ],
            "measurements": rows,
        },
        calls=calls,
    )

    async def go():
        try:
            await source.get_body_composition("2026-01-05", "2026-01-06")
            after_panel = len(calls)
            weight = await source.metric_points("body_weight", "2026-01-05", "2026-01-06")
            fat = await source.metric_points("body_fat_pct", "2026-01-05", "2026-01-06")
            return after_panel, weight, fat
        finally:
            await source.close()

    after_panel, weight, fat = run(go())
    assert weight[0] == [("2026-01-05", 80.0)]
    assert fat[0] == [("2026-01-05", 18.0)]
    assert len(calls) == after_panel


def test_blood_pressure_panels_are_cached_like_records_are(tmp_path):
    calls: list = []
    panels = [
        {"at": "2026-01-05T08:00:00Z", "components": [{"metric": "systolic_bp", "value": 122.0}]}
    ]
    source = omron_source(tmp_path, {"measurements": panels}, calls=calls)

    async def go():
        try:
            first = await source.blood_pressure_panels("2026-01-05", "2026-01-06")
            after_first = len(calls)
            second = await source.blood_pressure_panels("2026-01-05", "2026-01-06")
            return first, after_first, second
        finally:
            await source.close()

    first, after_first, second = run(go())
    assert len(first[0]) == 1
    assert second[0] == first[0]
    assert len(calls) == after_first
