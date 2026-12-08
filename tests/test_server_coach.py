"""Tier C/D OW accessors and the coach composites, with synthetic doubles."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from helpers import (
    all_settings,
    both_settings,
    ow_client,
    owner,
    page,
    paged,
    records_settings,
    records_source,
)

from health_mcp import sources as registry
from health_mcp import tools as tools_module
from health_mcp.config import Settings
from health_mcp.server import (
    compose_goal_progress,
    compose_medicine_impact,
    compose_readiness,
    compose_workload,
    create_server,
)
from health_mcp.sources.openwearables import OpenWearablesSource
from health_mcp.store import CacheStore

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def one_account():
    """A server built with no settings loads the one account's, so the table must hold one."""
    owner()


GOALS = [
    {
        "metric": "body_weight",
        "direction": "decrease",
        "target": 78.0,
        "by": "2027-03-01",
        "priority": 1,
        "status": "active",
    },
    {
        "metric": "workout_sessions",
        "direction": "increase",
        "target": 20,
        "by": "2026-12-31",
        "priority": 2,
        "status": "active",
    },
]
BLANK_CONTEXT: dict[str, Any] = {
    "person": {"age_years": 41, "sex_at_birth": "male", "height_cm": 188},
    "goals": GOALS,
    "program": None,
    "environment": {"gym_access": "full", "work_pattern": "shift"},
    "constraints": {},
    "regimen": {"active_medications": 1, "indication_recorded": True},
    "availability": {"labs": {"state": "unknown", "count": 0}, "measurements": {"state": "none"}},
    "missing": ["labs"],
}
PROGRAM = {
    "id": 4,
    "name": "Weight lifting",
    "phase": "base",
    "started": "2026-01-05",
    "ended": None,
    "sessions_per_week": 3,
    "workout_types": ["strength_training"],
    "created_at": "2026-01-05T09:00:00+01:00",
}


def run(coro):
    return asyncio.run(coro)


def sources_with_context(
    tmp_path,
    *,
    routes: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """OW and strong from the registry, health-info over a synthetic transport."""
    resolved = settings or all_settings(tmp_path)
    cache = CacheStore(tmp_path / "cache")
    sources = registry.build_sources(resolved, cache)
    table: dict[str, Any] = {"goals": GOALS, "programs": [], "summary": context or BLANK_CONTEXT}
    table.update(routes or {})
    sources["records"] = records_source(tmp_path, table, settings=resolved)
    return sources


def async_return(value):
    async def accessor(*args, **kwargs):
        return value

    return accessor


def test_ow_client_endpoints_use_the_documented_paths(tmp_path):
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/data-sources"):
            return httpx.Response(200, json={"items": [], "total": 0})
        if request.url.path.endswith("/connections"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/summaries/data"):
            return httpx.Response(200, json={})
        if request.url.path.endswith("/summaries/body"):
            return httpx.Response(200, json={"slow_changing": {}})
        if request.url.path.endswith("/events/sleep"):
            return httpx.Response(200, json=page([], has_more=False))
        raise AssertionError(request.url.path)

    client = ow_client(handler)

    async def go():
        try:
            await client.data_sources("user-1")
            await client.connections("user-1")
            await client.data_summary("user-1")
            await client.data_summary("user-1", start="2026-11-01", end="2026-11-30")
            await client.body("user-1", average_period=3, latest_window_hours=6)
            await client.sleep_sessions("user-1", "2026-11-01", "2026-11-30")
        finally:
            await client.aclose()

    run(go())
    assert [path for path, _ in seen] == [
        "/api/v1/users/user-1/data-sources",
        "/api/v1/users/user-1/connections",
        "/api/v1/users/user-1/summaries/data",
        "/api/v1/users/user-1/summaries/data",
        "/api/v1/users/user-1/summaries/body",
        "/api/v1/users/user-1/events/sleep",
    ]
    assert seen[2][1] == {}
    assert seen[3][1] == {"start_date": "2026-11-01", "end_date": "2026-11-30"}
    assert seen[4][1] == {"average_period": "3", "latest_window_hours": "6"}
    assert seen[5][1] == {
        "start_date": "2026-11-01",
        "end_date": "2026-11-30",
        "include": "stages",
    }


def make_ow_source(tmp_path, handler):
    settings = both_settings(tmp_path)
    cache = CacheStore(tmp_path / "cache")
    return OpenWearablesSource(settings, cache, client=ow_client(handler))


def test_get_body_uses_slow_changing_and_caches_for_an_hour(tmp_path):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            200,
            json={
                "source": {"provider": "withings", "device_name": "Body+"},
                "slow_changing": {"weight_kg": 72.5, "height_cm": 175.5, "age": 36},
                "averaged": {"period_days": 7, "resting_heart_rate_bpm": 62},
                "latest": {},
            },
        )

    source = make_ow_source(tmp_path, handler)

    async def go():
        try:
            return await source.get_body(), await source.get_body()
        finally:
            await source.close()

    first, second = run(go())
    assert first["static"]["weight_kg"] == 72.5
    assert first["averaged"]["resting_heart_rate_bpm"] == 62
    assert "as_of" in first
    assert second == first
    assert calls["n"] == 1


def test_get_data_sources_reports_a_partial_failure(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/data-sources"):
            return httpx.Response(
                200, json={"items": [{"provider": "apple", "device_name": "Watch"}], "total": 1}
            )
        if request.url.path.endswith("/connections"):
            return httpx.Response(200, json=[{"provider": "apple", "status": "active"}])
        return httpx.Response(500, json={"title": "Internal Server Error"})

    source = make_ow_source(tmp_path, handler)

    async def go():
        try:
            return await source.get_data_sources()
        finally:
            await source.close()

    out = run(go())
    assert out["sources"]["providers"] == {"apple": 1}
    assert out["connections"]["items"][0]["status"] == "active"
    assert "Open Wearables returned 500" in out["error"]


def test_get_sleep_sessions_summarises_and_caps(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=page(
                [
                    {
                        "start_time": "2026-11-01T23:00:00Z",
                        "end_time": "2026-11-02T07:00:00Z",
                        "sleep_duration_seconds": 25200,
                        "duration_seconds": 28800,
                        "efficiency_percent": 90,
                        "is_nap": False,
                        "stages": {"deep_minutes": 60},
                        "source": {"provider": "apple"},
                    },
                    {
                        "start_time": "2026-11-02T14:00:00Z",
                        "end_time": "2026-11-02T14:30:00Z",
                        "sleep_duration_seconds": 1800,
                        "duration_seconds": 1800,
                        "is_nap": True,
                        "source": {"provider": "apple"},
                    },
                ],
                has_more=False,
            ),
        )

    source = make_ow_source(tmp_path, handler)

    async def go():
        try:
            return await source.get_sleep_sessions("2026-11-01", "2026-11-03")
        finally:
            await source.close()

    out = run(go())
    assert out["count"] == 2
    assert out["main_sessions"] == 1
    assert out["naps"] == 1
    assert out["period"] == {"start": "2026-11-01", "end": "2026-11-03"}
    assert out["fetch_truncated"] is False
    assert out["sessions"][-1]["is_nap"] is True


def test_get_consistency_counts_local_days(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/summaries/sleep"):
            return httpx.Response(
                200,
                json=page(
                    [
                        {"date": "2026-11-01", "duration_minutes": 420},
                        {"date": "2026-11-02", "duration_minutes": 400},
                        {"date": "2026-11-03", "duration_minutes": 430},
                    ]
                ),
            )
        if path.endswith("/timeseries"):
            return httpx.Response(
                200,
                json=page(
                    [
                        {
                            "type": "weight",
                            "timestamp": "2026-11-02T07:00:00Z",
                            "value": 80.0,
                        }
                    ]
                ),
            )
        if path.endswith("/events/workouts"):
            return httpx.Response(
                200,
                json=page(
                    [
                        {
                            "start_time": "2026-11-01T18:00:00Z",
                            "duration_seconds": 3600,
                            "type": "strength",
                        },
                        {
                            "start_time": "2026-11-03T18:00:00Z",
                            "duration_seconds": 3600,
                            "type": "strength",
                        },
                    ]
                ),
            )
        raise AssertionError(path)

    source = make_ow_source(tmp_path, handler)

    async def go():
        try:
            return await source.get_consistency("2026-11-01", "2026-11-04")
        finally:
            await source.close()

    out = run(go())
    assert out["period"]["days"] == 4
    assert out["sleep"]["days_logged"] == 3
    assert out["sleep"]["current_streak"] == 0
    assert out["workouts"]["days_logged"] == 2
    assert out["weight"]["days_logged"] == 1
    assert out["workouts"]["pct"] == 50.0


def test_goal_progress_uses_the_health_info_goal_and_labels_overrides(tmp_path):
    sources = sources_with_context(tmp_path)
    sources["openwearables"].metric_points = async_return(  # type: ignore[method-assign]
        ([("2026-11-01", 80.0), ("2026-11-15", 79.0)], False)
    )

    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "weight"))
    assert out["target_kg"] == 78.0
    assert out["target_source"] == "health-info"
    assert out["deadline"] == "2027-03-01"
    assert out["goal_metric"] == "body_weight"
    assert out["goal_direction"] == "decrease"
    assert out["projected_date"] == "2026-11-29"

    override = run(
        compose_goal_progress(sources, "2026-11-01", "2026-11-30", "weight", target=77.0)
    )
    assert override["target_kg"] == 77.0
    assert override["target_source"] == "argument_override"


def test_goal_progress_refuses_weight_when_the_metric_is_switched_off(tmp_path):
    settings = all_settings(tmp_path)
    settings._document.categories.disabled = ["body_weight"]
    sources = sources_with_context(tmp_path, settings=settings)

    out = run(
        compose_goal_progress(sources, "2026-11-01", "2026-11-30", "weight", settings=settings)
    )

    assert set(out) == {"error", "reason"}
    assert out["reason"] == "disabled"
    assert "body_weight" in out["error"]


def test_goal_progress_for_workouts_comes_from_health_info_too(tmp_path):
    sources = sources_with_context(tmp_path)
    calls: list[list[str] | None] = []

    async def count(start, end, types=None):
        calls.append(types)
        return 10, False

    sources["openwearables"].workout_count = count  # type: ignore[method-assign]
    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "workouts"))
    assert out["sessions"] == 10
    assert out["target"] == 20
    assert out["progress_pct"] == 50.0
    assert out["deadline"] == "2026-12-31"
    assert calls == [None]
    assert out["target_period"] == {
        "start": "2026-01-01",
        "end": "2026-12-31",
        "days": 365,
    }
    assert out["target_applies"] is True
    assert "does not measure that goal" not in out.get("warning", "")
    assert "no programme is available from health-info" in out["warning"]


def test_goal_progress_counts_only_the_declared_workout_types(tmp_path):
    sources = sources_with_context(tmp_path, routes={"programs": [PROGRAM]})
    calls: list[list[str] | None] = []

    async def count(start, end, types=None):
        calls.append(types)
        return 68, False

    sources["openwearables"].workout_count = count  # type: ignore[method-assign]
    out = run(compose_goal_progress(sources, "2026-01-01", "2026-11-23", "workouts"))
    assert calls == [["strength_training"]]
    assert out["counted_types"] == ["strength_training"]
    assert out["sessions"] == 68
    assert out["progress_pct"] == 340.0
    assert "counts only the declared workout types" in out["warning"]


def test_goal_progress_takes_workout_types_from_programs_not_the_summary_block(tmp_path):
    """/summary carries name, phase and sessions_per_week only: the types live on /programs."""
    context = dict(BLANK_CONTEXT)
    context["program"] = {"name": "Weight lifting", "phase": "base", "sessions_per_week": 3}
    sources = sources_with_context(tmp_path, context=context, routes={"programs": [PROGRAM]})
    calls: list[list[str] | None] = []

    async def must_not_read_summary():
        raise AssertionError("workout types must come from /programs")

    async def count(start, end, types=None):
        calls.append(types)
        return 26, False

    sources["records"].summary = must_not_read_summary  # type: ignore[method-assign]
    sources["openwearables"].workout_count = count  # type: ignore[method-assign]
    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "workouts"))
    assert out["counted_types"] == ["strength_training"]
    assert calls == [["strength_training"]]
    assert (
        "counts only the declared workout types (strength_training) from the health-info programme"
        in out["warning"]
    )
    assert "no programme is available" not in out["warning"]


def test_goal_progress_says_a_programme_without_types_counts_every_type(tmp_path):
    """The summary's own programme types are ignored: the list comes from /programs."""
    context = dict(BLANK_CONTEXT)
    context["program"] = {"name": "Weight lifting", "phase": "base", "sessions_per_week": 3}
    program = {**PROGRAM, "workout_types": []}
    sources = sources_with_context(tmp_path, context=context, routes={"programs": [program]})
    sources["openwearables"].workout_count = async_return((10, False))  # type: ignore[method-assign]
    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "workouts"))
    assert "counted_types" not in out
    assert "declares no workout_types" in out["warning"]
    assert "no programme is available" not in out["warning"]


def test_goal_progress_names_the_programme_row_it_counted(tmp_path):
    """A second programme row is a duplicate, not a version: the answer names the one used."""
    second = {**PROGRAM, "id": 9, "name": "Strength block", "started": "2026-06-01"}
    sources = sources_with_context(tmp_path, routes={"programs": [PROGRAM, second]})
    sources["openwearables"].workout_count = async_return((10, False))  # type: ignore[method-assign]

    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "workouts"))

    assert out["programme"] == {
        "id": 9,
        "name": "Strength block",
        "started": "2026-06-01",
        "rows": 2,
        "workout_types": ["strength_training"],
    }
    assert "holds 2 programme rows" in out["warning"]
    assert "health_info_rows" in out["warning"]
    # Both feeds are named: the count is openwearables', the target and types are health-info's.
    assert out["sources_used"] == ["openwearables", "records"]
    assert out["timezone"]


def test_goal_progress_names_only_the_feed_that_counted_without_health_info(tmp_path):
    """With an override target and no health-info, one source decided the whole figure."""
    sources = sources_with_context(tmp_path)
    del sources["records"]
    sources["openwearables"].workout_count = async_return((10, False))  # type: ignore[method-assign]

    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "workouts", 20))

    assert out["sources_used"] == ["openwearables"]
    assert "programme" not in out
    assert out["target_source"] == "argument_override"


def test_goal_progress_says_a_window_outside_the_goal_period_does_not_apply(tmp_path):
    sources = sources_with_context(tmp_path)
    sources["openwearables"].workout_count = async_return((671, False))  # type: ignore[method-assign]
    out = run(compose_goal_progress(sources, "2025-01-01", "2025-12-31", "workouts"))
    assert out["target_applies"] is False
    assert "falls outside it" in out["warning"]
    # 671 sessions against a 20-session year is 3355%: a percentage of another period.
    assert out["progress_pct"] is None
    assert "no percentage is reported" in out["progress_withheld"]


def test_goal_progress_without_a_matching_goal_explains_itself(tmp_path):
    goals = [{"metric": "waist_cm", "direction": "decrease", "target": 95, "priority": 1}]
    sources = sources_with_context(tmp_path, routes={"goals": goals})
    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "weight"))
    assert "no active weight goal" in out["error"]
    assert out["available_metrics"] == ["waist_cm"]
    assert "target=" in out["hint"]


def test_goal_progress_survives_a_goal_with_an_unreadable_priority(tmp_path):
    goals = [
        {"metric": "workout_sessions", "direction": "increase", "target": 30, "priority": "high"},
        {"metric": "workout_sessions", "direction": "increase", "target": 40},
        {"metric": "workout_sessions", "direction": "increase", "target": 20, "priority": 2},
    ]
    sources = sources_with_context(tmp_path, routes={"goals": goals})
    sources["openwearables"].workout_count = async_return((10, False))  # type: ignore[method-assign]
    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "workouts"))
    assert "error" not in out
    assert out["target"] == 20
    assert out["progress_pct"] == 50.0


def test_goal_progress_reports_a_non_numeric_goal_target_as_an_error(tmp_path):
    from fastmcp import Client

    goals = [
        {
            "metric": "body_weight",
            "direction": "decrease",
            "target": "78 kg",
            "by": "2027-03-01",
            "priority": 1,
        }
    ]
    sources = sources_with_context(tmp_path, routes={"goals": goals})
    mcp = create_server(sources=sources)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "get_goal_progress",
                {"start_date": "2026-11-01", "end_date": "2026-11-30", "metric": "weight"},
            )

    out = run(go()).data
    assert out["source"] == "records"
    assert "78 kg" in out["error"]


def test_goal_progress_reports_a_timestamp_deadline_as_an_error(tmp_path):
    from fastmcp import Client

    goals = [
        {
            "metric": "body_weight",
            "direction": "decrease",
            "target": 78.0,
            "by": "2027-03-01T00:00:00Z",
            "priority": 1,
        }
    ]
    sources = sources_with_context(tmp_path, routes={"goals": goals})
    mcp = create_server(sources=sources)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "get_goal_progress",
                {"start_date": "2026-11-01", "end_date": "2026-11-30", "metric": "weight"},
            )

    out = run(go()).data
    assert out["source"] == "records"
    assert "expected YYYY-MM-DD" in out["error"]


def test_goal_progress_warns_and_counts_every_type_when_the_programme_is_unreadable(tmp_path):
    from fastmcp import Client

    sources = sources_with_context(tmp_path)
    calls: list[list[str] | None] = []

    async def failing_programs():
        raise RuntimeError("programs timed out")

    async def count(start, end, types=None):
        calls.append(types)
        return 10, False

    sources["records"].programs = failing_programs  # type: ignore[method-assign]
    sources["openwearables"].workout_count = count  # type: ignore[method-assign]
    mcp = create_server(sources=sources)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "get_goal_progress",
                {"start_date": "2026-11-01", "end_date": "2026-11-30", "metric": "workouts"},
            )

    out = run(go()).data
    assert "error" not in out
    assert out["sessions"] == 10
    assert out["progress_pct"] == 50.0
    assert calls == [None]
    assert "programme could not be read (programs timed out)" in out["warning"]


def test_goal_progress_finds_the_active_goal_on_a_later_goals_page(tmp_path):
    """Upstream pages goals by id and keeps inactive ones: page one can be all of them."""
    inactive = [
        {
            "id": index,
            "metric": "workout_sessions",
            "direction": "increase",
            "target": 99,
            "priority": 1,
            "status": "paused",
        }
        for index in range(1, 61)
    ]
    active = {
        "id": 99,
        "metric": "workout_sessions",
        "direction": "increase",
        "target": 20,
        "by": "2026-12-31",
        "priority": 1,
        "status": "active",
    }
    sources = sources_with_context(tmp_path, routes={"goals": paged(inactive + [active], 60)})
    sources["openwearables"].workout_count = async_return((10, False))  # type: ignore[method-assign]
    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "workouts"))
    assert "error" not in out
    assert out["target"] == 20
    assert out["progress_pct"] == 50.0


def test_goal_progress_refuses_to_pick_a_target_from_a_short_goals_read(tmp_path):
    def endless_goals(request):
        offset = int(request.url.params.get("offset", 0))
        row = {"id": offset + 1, "metric": "body_weight", "status": "paused"}
        return {"items": [row], "count": 10_000, "has_more": True}

    sources = sources_with_context(tmp_path, routes={"goals": endless_goals})
    out = run(compose_goal_progress(sources, "2026-11-01", "2026-11-30", "weight"))
    assert "page ceiling" in out["error"]
    assert out["fetch_truncated"] == {"goals": True}
    assert out["source"] == "records"


def test_readiness_shows_inputs_and_prior_day_volume(tmp_path):
    settings = all_settings(tmp_path)
    sources = sources_with_context(tmp_path, settings=settings)
    sources["openwearables"].recovery_days = async_return(  # type: ignore[method-assign]
        (
            {
                "2026-11-09": {"recovery_score": 55, "resting_heart_rate_bpm": 60},
                "2026-11-10": {"recovery_score": 70, "resting_heart_rate_bpm": 58},
            },
            False,
        )
    )
    sources["openwearables"].sleep_hours_with_truncation = async_return(  # type: ignore[method-assign]
        ({"2026-11-09": 6.5, "2026-11-10": 8.0}, False)
    )
    sources["strong"].volume_by_date = async_return(  # type: ignore[method-assign]
        {"2026-11-09": 5000.0, "2026-11-10": 0.0}
    )

    out = run(compose_readiness(sources, "2026-11-10", "2026-11-11"))
    assert out["period"] == {"start": "2026-11-10", "end": "2026-11-11"}
    assert out["sources"] == {"openwearables": True, "strong": True}
    assert out["days"][0]["prior_day_volume_kg"] == 5000.0
    assert out["days"][0]["recovery_score"] == 70
    assert out["days"][0]["sleep_hours"] == 8.0
    assert out["days"][1]["prior_day_volume_kg"] == 0.0
    assert out["averages"]["recovery_score"] == 70.0
    assert "No readiness score" in out["definition"]


def test_workload_trims_weeks_before_the_period(tmp_path):
    settings = all_settings(tmp_path)
    sources = sources_with_context(tmp_path, settings=settings)
    sources["strong"].weekly_volume_series = async_return(  # type: ignore[method-assign]
        {
            "items": [
                {"bucket_start": "2026-10-05", "value": 100.0},
                {"bucket_start": "2026-10-12", "value": 100.0},
                {"bucket_start": "2026-10-19", "value": 100.0},
                {"bucket_start": "2026-10-26", "value": 100.0},
                {"bucket_start": "2026-11-02", "value": 140.0},
            ]
        }
    )
    out = run(compose_workload(sources, "2026-11-02", "2026-11-30"))
    assert [row["week_start"] for row in out["weeks"]] == ["2026-11-02"]
    assert out["current"]["flag"] == "spike"
    assert out["current"]["acwr"] == 1.4


def test_medicine_impact_compares_doses_and_daily_metrics(tmp_path):
    doses = [
        {"medication_id": 7, "status": "taken", "at": f"2026-11-0{day}T08:00:00Z"}
        for day in (1, 2, 3)
    ]
    sources = sources_with_context(
        tmp_path,
        routes={"doses": doses, "medications": [{"id": 7, "substance": "example-med"}]},
    )
    sources["openwearables"].daily_metrics = async_return(  # type: ignore[method-assign]
        (
            {
                "recovery_score": {
                    "2026-11-01": 40,
                    "2026-11-02": 50,
                    "2026-11-03": 60,
                    "2026-11-04": 70,
                    "2026-11-05": 80,
                    "2026-11-06": 90,
                },
                "sleep_efficiency_pct": {},
                "resting_heart_rate_bpm": {},
            },
            {"recovery": False, "sleep": False},
        )
    )
    out = run(compose_medicine_impact(sources, "2026-11-01", "2026-11-06"))
    assert out["n_substances"] == 1
    metric = out["subjects"][0]["metrics"]["recovery_score"]
    assert metric["mean_with"] == 50.0
    assert metric["mean_without"] == 80.0
    assert out["subjects"][0]["metrics"]["sleep_efficiency_pct"]["status"] == "insufficient_days"


def test_medicine_impact_without_logged_doses_says_so(tmp_path):
    sources = sources_with_context(tmp_path, routes={"doses": []})
    out = run(compose_medicine_impact(sources, "2026-11-01", "2026-11-06"))
    assert "no taken doses logged" in out["error"]


def test_medicine_impact_does_not_claim_nothing_was_logged_when_doses_were_skipped(tmp_path):
    """A skipped dose is a logged dose with no exposure; it is not an empty window."""
    sources = sources_with_context(
        tmp_path,
        routes={
            "doses": [
                {"medication_id": 7, "status": "skipped", "at": "2026-11-02T08:00:00Z"},
            ],
            "medications": [{"id": 7, "substance": "example-med"}],
        },
    )
    out = run(compose_medicine_impact(sources, "2026-11-01", "2026-11-06"))
    assert "no taken doses logged" in out["error"]
    assert "no doses logged" not in out["error"]


def test_tier_c_and_d_are_registered_on_the_coach_agent_only(tmp_path):
    settings = all_settings(tmp_path)
    mcp = create_server(settings)
    names = {tool.name for tool in run(mcp.list_tools())}
    assert {"get_labs", "get_health_timeline", "get_medicine_logs"} <= names
    exposure = tools_module.all_exposure()
    coach_only = {name for name, sets in exposure.items() if sets == frozenset({"health-coach"})}
    assert "get_medicine_logs" in coach_only
    assert "get_profile" not in coach_only


def test_registered_surface_equals_the_generator_for_all_four_sources(tmp_path):
    settings = all_settings(tmp_path)
    mcp = create_server(settings)
    names = {tool.name for tool in run(mcp.list_tools())}
    assert names == set(tools_module.names(settings))


def test_medicine_logs_is_callable_through_the_mcp_server(tmp_path):
    from fastmcp import Client

    doses = [
        {
            "medication_id": 7,
            "status": "taken",
            "at": "2026-11-02T08:00:00Z",
            "scheduled_for": "2026-11-02T08:00:00Z",
        }
    ]
    sources = sources_with_context(
        tmp_path,
        routes={
            "expected-doses": [
                {
                    "medication_id": 7,
                    "substance": "example-med",
                    "strength": 10.0,
                    "unit": "mg",
                    "date": "2026-11-02",
                    "scheduled_for": "2026-11-02T08:00:00Z",
                },
                {
                    "medication_id": 7,
                    "substance": "example-med",
                    "strength": 10.0,
                    "unit": "mg",
                    "date": "2026-11-03",
                    "scheduled_for": "2026-11-03T08:00:00Z",
                },
            ],
            "doses": doses,
            "medications": [{"id": 7, "substance": "example-med"}],
            "symptoms": [{"name": "headache", "severity": 4, "onset_at": "2026-11-02T18:00:00Z"}],
            "adherence": {"expected": 3, "taken": 3, "skipped": 0, "unlogged": 0, "coverage": 1.0},
        },
    )
    mcp = create_server(sources=sources)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "get_medicine_logs", {"start_date": "2026-11-01", "end_date": "2026-11-30"}
            )

    out = run(go()).data
    assert out["doses_logged"] == 1
    assert out["by_substance"]["example-med"]["taken"] == 1
    assert out["adherence"]["coverage"] == 1.0
    assert out["symptoms"][0]["name"] == "headache"
    # The new keys sit beside the old ones: a client that only reads scalars still works.
    assert [slot["status"] for slot in out["slots"]] == ["taken", "unlogged"]
    assert out["unlogged_today"] == 0


def test_readiness_flags_truncated_inputs(tmp_path):
    settings = all_settings(tmp_path)
    sources = sources_with_context(tmp_path, settings=settings)
    sources["openwearables"].recovery_days = async_return(  # type: ignore[method-assign]
        ({"2026-11-10": {"recovery_score": 70, "resting_heart_rate_bpm": 58}}, True)
    )
    sources["openwearables"].sleep_hours_with_truncation = async_return(  # type: ignore[method-assign]
        ({"2026-11-10": 8.0}, False)
    )
    sources["strong"].volume_by_date = async_return({})  # type: ignore[method-assign]
    out = run(compose_readiness(sources, "2026-11-10", "2026-11-11"))
    assert out["complete"] is False
    assert out["fetch_truncated"] == {"recovery": True, "sleep": False}
    assert "page ceiling" in out["warning"]


def test_medicine_impact_flags_truncated_metrics(tmp_path):
    doses = [{"medication_id": 7, "status": "taken", "at": "2026-11-02T08:00:00Z"}]
    sources = sources_with_context(
        tmp_path,
        routes={"doses": doses, "medications": [{"id": 7, "substance": "example-med"}]},
    )
    sources["openwearables"].daily_metrics = async_return(  # type: ignore[method-assign]
        (
            {
                "recovery_score": {
                    "2026-11-01": 40,
                    "2026-11-02": 50,
                    "2026-11-03": 60,
                    "2026-11-04": 70,
                    "2026-11-05": 80,
                    "2026-11-06": 90,
                }
            },
            {"recovery": True, "sleep": False},
        )
    )
    out = run(compose_medicine_impact(sources, "2026-11-01", "2026-11-06"))
    assert out["complete"] is False
    assert out["fetch_truncated"] == {"recovery": True, "sleep": False, "doses": False}
    assert "page ceiling" in out["warning"]


def test_medication_adherence_maps_the_fields_the_service_returns(tmp_path):
    from fastmcp import Client

    adherence = {"expected": 28, "taken": 25, "skipped": 1, "unlogged": 2, "coverage": 0.89}
    sources = sources_with_context(tmp_path, routes={"adherence": adherence})
    mcp = create_server(sources=sources)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "get_medication_adherence",
                {"start_date": "2026-11-01", "end_date": "2026-11-30"},
            )

    out = run(go()).data
    assert out == {
        **adherence,
        "period": {"start": "2026-11-01", "end": "2026-11-30"},
        "source": "records",
        "contract_version": "1.0",
    }


def test_profile_merges_health_info_context_and_keeps_the_versions(tmp_path):
    from fastmcp import Client

    sources = sources_with_context(tmp_path, context=BLANK_CONTEXT)
    sources["openwearables"].person = async_return(  # type: ignore[method-assign]
        {"available": True, "source": "openwearables"}
    )
    mcp = create_server(sources=sources)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("get_profile", {})

    out = run(go()).data
    assert out["context"]["available"] is True
    assert out["context"]["goals"] == GOALS
    assert out["context"]["regimen"] == {"active_medications": 1, "indication_recorded": True}
    assert out["context"]["missing"] == ["labs"]
    assert out["contract_version"] == "1.0"
    assert out["registry_version"] == 1
    assert out["person"] == {"available": True, "source": "openwearables"}


def test_profile_uses_the_authored_person_block_when_openwearables_is_absent(tmp_path):
    from fastmcp import Client

    settings = records_settings(tmp_path)
    sources = sources_with_context(tmp_path, settings=settings)
    assert "openwearables" not in sources
    mcp = create_server(settings, sources=sources)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("get_profile", {})

    person = run(go()).data["person"]
    assert person["available"] is True
    assert person["authored"] == BLANK_CONTEXT["person"]
    assert "Open Wearables is not configured" in person["note"]


def call_profile_and_adherence(sources):
    from fastmcp import Client

    mcp = create_server(sources=sources)

    async def go():
        async with Client(mcp) as client:
            profile = await client.call_tool("get_profile", {})
            adherence = await client.call_tool(
                "get_medication_adherence",
                {"start_date": "2026-11-01", "end_date": "2026-11-30"},
            )
            return profile.data, adherence.data

    return run(go())


def test_profile_and_adherence_report_a_missing_or_failing_health_info(tmp_path):
    absent = sources_with_context(tmp_path)
    del absent["records"]
    absent["openwearables"].person = async_return(  # type: ignore[method-assign]
        {"available": True, "source": "openwearables"}
    )
    profile, adherence = call_profile_and_adherence(absent)
    assert profile["context"]["available"] is False
    assert "health-info is not configured" in profile["context"]["note"]
    assert adherence["error"] == "get_medication_adherence needs health-info"
    assert adherence["missing"] == ["records"]

    failing = sources_with_context(tmp_path)
    failing["records"] = records_source(tmp_path, {})
    failing["openwearables"].person = async_return(  # type: ignore[method-assign]
        {"available": True, "source": "openwearables"}
    )
    profile, adherence = call_profile_and_adherence(failing)
    assert profile["context"]["available"] is False
    assert profile["context"]["error"] == "no route"
    assert profile["context"]["source"] == "records"
    assert adherence["error"] == "no route"
    assert adherence["source"] == "records"
