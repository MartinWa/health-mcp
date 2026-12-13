from __future__ import annotations

import asyncio
import logging
import os
import time

import pytest
from helpers import (
    FakeSource,
    both_settings,
    make_settings,
    ow_settings,
    owner,
    records_settings,
    records_source,
    strong_settings,
    write_settings,
)

from health_mcp import __version__
from health_mcp import sources as registry
from health_mcp import tools as tools_module
from health_mcp.config import load_settings
from health_mcp.server import (
    COMPOSITE_EXPOSURE,
    compose_checkin,
    compose_correlation,
    compose_data_quality,
    compose_goal_progress,
    compose_overview,
    compose_refresh,
    compose_status,
    create_server,
    merged_blood_pressure,
    merged_body_composition,
    merged_measurement_trend,
    merged_panel_metric,
    merged_series,
    merged_weight,
    merged_weight_trend,
    tool_annotations,
)
from health_mcp.store import CacheStore
from health_mcp.utils import today_local
from health_mcp.web.source_config import set_source_config

pytestmark = pytest.mark.django_db


def run(coro):
    return asyncio.run(coro)


def registered(mcp) -> list[str]:
    return sorted(tool.name for tool in run(mcp.list_tools()))


def test_both_sources_registers_exactly_the_documented_surface(tmp_path):
    settings = both_settings(tmp_path)
    mcp = create_server(settings)
    assert registered(mcp) == tools_module.names(settings)


def test_a_read_only_install_with_every_source_registers_forty_one_tools(tmp_path):
    """Four source modules and the composites: 41 tools, none of the write tools among them."""
    from helpers import all_settings

    settings = all_settings(
        tmp_path, omron_api_url="https://omron.example.com", omron_api_token="omron-token"
    )

    names = registered(create_server(settings))

    assert len(names) == 41
    assert "get_memory" in names
    assert "get_vocabulary" in names
    assert "health_info_rows" in names
    assert "health_info_schema" in names
    assert "health_info_create" not in names
    assert "health_info_propose" not in names
    assert "set_domain_state" not in names
    # The generator still counts the write tools unconditionally: the one known gap.
    assert len(tools_module.names(None, all_sources=True)) == 44


def test_strong_only_install_registers_no_openwearables_tools(tmp_path):
    mcp = create_server(strong_settings(tmp_path))
    names = registered(mcp)
    assert "get_lifting_summary" in names
    assert "get_weight_trend" not in names
    assert "get_overview" in names
    write_tools = {"health_info_create", "health_info_propose", "set_domain_state"}
    for name in set(COMPOSITE_EXPOSURE) - write_tools:
        assert name in names
    assert "health_info_create" not in names
    assert "health_info_propose" not in names
    assert "set_domain_state" not in names


def test_openwearables_only_install_registers_no_lifting_tools(tmp_path):
    mcp = create_server(ow_settings(tmp_path))
    names = registered(mcp)
    assert "get_weight_trend" in names
    assert "get_lifting_summary" not in names


def test_records_only_install_registers_the_merged_blood_pressure_and_weight_tools(tmp_path):
    records = records_source(tmp_path, {})
    names = registered(create_server(records_settings(tmp_path), sources={"records": records}))
    assert "get_blood_pressure" in names
    assert "get_weight_trend" in names
    # Body composition still needs omron's panel answer, so it stays owner-gated.
    assert "get_body_composition" not in names


def test_no_sources_still_builds_a_server_that_can_answer_status(tmp_path):
    mcp = create_server(make_settings(tmp_path))
    names = registered(mcp)
    assert "get_status" in names
    assert "get_overview" in names

    async def go():
        from fastmcp import Client

        async with Client(mcp) as client:
            return await client.call_tool("get_status", {})

    status = run(go()).data
    assert status["sources"] == {}
    assert "records" in status["skipped"]


def test_exposure_sets_match_the_registered_surface(tmp_path):
    settings = both_settings(tmp_path)
    registered_names = set(registered(create_server(settings)))
    for agent in ("health", "health-coach"):
        exposed = set(tools_module.names(settings, agent=agent))
        assert exposed <= registered_names
    write_tools = {"health_info_create", "health_info_propose", "set_domain_state"}
    assert set(COMPOSITE_EXPOSURE) - write_tools <= registered_names
    assert all(
        agents and agents <= {"health", "health-coach"} for agents in COMPOSITE_EXPOSURE.values()
    )


def test_tools_cli_prefix_and_json(capsys, tmp_path, monkeypatch):
    settings = both_settings(tmp_path)
    owner()
    monkeypatch.setattr(tools_module, "load_settings", lambda user: settings)
    assert tools_module.main(["--names", "--agent", "health", "--prefix", "health__"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert "health__get_overview" in lines
    assert all(line.startswith("health__") for line in lines)

    assert tools_module.main(["--names", "--json", "--all-sources"]) == 0
    assert '"get_lifting_summary"' in capsys.readouterr().out


def test_overview_composite_merges_sources_and_marks_missing(tmp_path):
    ow = FakeSource(
        "openwearables",
        overview={
            "weight": {"start_kg": 80.0},
            "sleep": {"avg_hours": 7.5},
            "activity": {"avg_steps": 9000},
            "recovery": {"avg_score": 70},
            "workouts": {"count": 2},
            "logging": {"days": 31, "sleep_days": 20},
        },
        weight_points=[("2026-01-01", 80.0), ("2026-01-31", 79.0)],
    )
    strong = FakeSource("strong", overview={"total_volume_kg": 1000.0, "sessions": 3})
    out = run(compose_overview({"openwearables": ow, "strong": strong}, "2026-01-01", "2026-01-31"))
    assert out["period"] == {"start": "2026-01-01", "end": "2026-01-31", "days": 31}
    assert out["weight"]["start_kg"] == 80.0
    assert out["weight"]["change_kg"] == -1.0
    assert out["weight"]["points"] == 2
    assert out["weight"]["sources_used"] == ["openwearables"]
    assert [segment["source"] for segment in out["weight"]["segments"]] == ["openwearables"]
    assert out["lifting"]["total_volume_kg"] == 1000.0
    assert out["missing"] == []

    ow_only = run(compose_overview({"openwearables": ow}, "2026-01-01", "2026-01-31"))
    assert ow_only["missing"] == ["strong"]
    assert ow_only["weight"]["start_kg"] == 80.0


def test_overview_composite_marks_a_failed_block_in_missing(tmp_path):
    ow = FakeSource(
        "openwearables",
        overview={
            "weight": {"start_kg": 80.0},
            "activity": {"error": "Open Wearables returned 500"},
            "failed_blocks": ["activity"],
            "error": "Open Wearables returned 500",
        },
        weight_points=[("2026-01-01", 80.0), ("2026-01-02", 80.5)],
    )
    out = run(compose_overview({"openwearables": ow}, "2026-01-01", "2026-01-31"))
    assert out["missing"] == ["openwearables.activity", "strong"]
    assert out["activity"] == {"error": "Open Wearables returned 500"}
    assert out["openwearables_error"] == "Open Wearables returned 500"
    assert out["weight"]["start_kg"] == 80.0


def test_overview_composite_carries_the_truncation_flags():
    ow = FakeSource(
        "openwearables",
        overview={
            "weight": {"start_kg": 80.0},
            "activity": {"avg_steps": 9000},
            "fetch_truncated": {"weight": False, "activity": True},
        },
    )
    out = run(compose_overview({"openwearables": ow}, "2026-01-01", "2026-01-31"))
    assert out["fetch_truncated"] == {"weight": False, "activity": True}
    assert out["activity"] == {"avg_steps": 9000}


def test_correlation_composite_reports_truncated_sleep():
    ow = FakeSource(
        "openwearables",
        sleep_hours={"2026-01-02": 7.0, "2026-01-04": 8.0, "2026-01-06": 9.0},
        sleep_truncated=True,
    )
    strong = FakeSource(
        "strong", volume={"2026-01-01": 100.0, "2026-01-03": 300.0, "2026-01-05": 500.0}
    )
    out = run(
        compose_correlation({"openwearables": ow, "strong": strong}, "2026-01-01", "2026-01-06", 1)
    )
    assert out["n"] == 3
    assert out["fetch_truncated"] == {"sleep": True}


def test_overview_composite_rejects_a_bad_range():
    out = run(compose_overview({}, "2026-02-01", "2026-01-01"))
    assert "after end_date" in out["error"]


def test_checkin_composite_adds_lifting_fields(tmp_path):
    ow = FakeSource(
        "openwearables",
        daily={
            "weight_kg": 80.1,
            "sleep_hours": 7.2,
            "workout_minutes": 45.0,
            "recovery_score": 68,
        },
        weight_points=[("2026-01-05", 80.1)],
    )
    strong = FakeSource(
        "strong",
        daily={
            "lifting_volume_kg": 2500.0,
            "sets": 18,
            "last_session": {"id": 1, "date": "2026-01-05"},
        },
    )
    out = run(compose_checkin({"openwearables": ow, "strong": strong}, "2026-01-05"))
    assert out["weight_kg"] == 80.1
    assert out["lifting_volume_kg"] == 2500.0
    assert out["lifting_sets"] == 18
    assert out["last_session"]["id"] == 1
    assert out["missing"] == []


def test_checkin_does_not_leak_openwearables_weight_when_priority_excludes_it(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    write_settings({"priority": {"weight": ["omron"]}})
    settings = load_settings(owner())
    ow = FakeSource(
        "openwearables",
        daily={"weight_kg": 80.1, "sleep_hours": 7.2},
        weight_points=[("2026-01-05", 80.1)],
    )
    omron = FakeSource("omron", weight_points=[])

    out = run(compose_checkin({"openwearables": ow, "omron": omron}, "2026-01-05", settings))
    assert out["weight_kg"] is None
    assert "weight_sources" not in out


def test_correlation_composite_returns_n_r_and_period():
    ow = FakeSource(
        "openwearables",
        sleep_hours={"2026-01-02": 7.0, "2026-01-04": 8.0, "2026-01-06": 9.0},
    )
    strong = FakeSource(
        "strong", volume={"2026-01-01": 100.0, "2026-01-03": 300.0, "2026-01-05": 500.0}
    )
    out = run(
        compose_correlation({"openwearables": ow, "strong": strong}, "2026-01-01", "2026-01-06", 1)
    )
    assert out["n"] == 3
    assert out["r"] == 1.0
    assert out["period"] == {"start": "2026-01-01", "end": "2026-01-06"}


def test_correlation_composite_needs_both_sources():
    out = run(compose_correlation({"strong": FakeSource("strong")}, "2026-01-01", "2026-01-31", 1))
    assert out["missing"] == ["openwearables"]
    assert "error" in out


def test_status_composite_reports_sources_cache_and_today(tmp_path):
    settings = both_settings(tmp_path, tz="Europe/Berlin")
    cache = CacheStore(tmp_path / "cache")
    out = run(
        compose_status(
            {
                "openwearables": FakeSource("openwearables"),
                "strong": FakeSource("strong", status={"ok": False, "error": "down"}),
            },
            cache,
            settings,
            16,
        )
    )
    assert out["tool_count"] == 16
    assert out["sources"]["strong"] == {"ok": False, "error": "down"}
    assert out["cache"]["files"] == 0
    assert out["context"] is None
    assert len(out["today"]) == 10


def test_status_publishes_the_write_surface_and_the_names_it_serves(tmp_path):
    """The two questions a session spent probes on: what may I write, and does my catalogue
    hold every tool this server lists."""
    settings = both_settings(tmp_path)
    cache = CacheStore(tmp_path / "cache")

    out = run(
        compose_status({"strong": FakeSource("strong")}, cache, settings, 2, None, ["b", "a"])
    )

    assert out["writes_enabled"] is False
    assert out["write_collections"] == []
    assert out["tool_names"] == ["a", "b"]


def test_status_names_every_tool_the_server_registers(tmp_path):
    """A client can diff its own catalogue against this instead of trusting a count."""
    mcp = create_server(make_settings(tmp_path))
    names = registered(mcp)

    async def go():
        from fastmcp import Client

        async with Client(mcp) as client:
            return await client.call_tool("get_status", {})

    out = run(go()).data
    assert out["tool_names"] == sorted(names)
    assert out["tool_count"] == len(names)


def test_status_names_health_infos_own_account_zone_where_it_disagrees(tmp_path):
    """Two answers in one call carry two day boundaries, so the note names both zones."""
    settings = make_settings(tmp_path)
    source = records_source(
        tmp_path,
        {
            "health": {"status": "ok", "registry_version": 1},
            "summary": {"summary": {"person": {"timezone": "Pacific/Auckland"}}},
        },
    )

    out = run(compose_status({"records": source}, CacheStore(tmp_path / "cache"), settings, 1))

    assert out["timezone"] == "Europe/Berlin"
    assert out["account_timezone"] == "Pacific/Auckland"
    note = out["timezone_note"]
    assert "Pacific/Auckland" in note
    assert "Europe/Berlin" in note
    # The grid and adherence are that account's; `unlogged_today` counts by our own day.
    assert "dose grid" in note
    assert "unlogged_today" in note


def test_status_states_no_second_zone_when_health_info_keeps_the_same_day(tmp_path):
    settings = make_settings(tmp_path)
    source = records_source(
        tmp_path,
        {
            "health": {"status": "ok", "registry_version": 1},
            "summary": {"summary": {"person": {"timezone": "Europe/Berlin"}}},
        },
    )

    out = run(compose_status({"records": source}, CacheStore(tmp_path / "cache"), settings, 1))

    assert out["account_timezone"] == "Europe/Berlin"
    assert "Pacific/Auckland" not in out.get("timezone_note", "")


def test_status_short_circuits_the_context_read_when_health_info_reports_not_ok(tmp_path):
    from fastmcp import Client

    calls: list[str] = []

    async def summary():
        calls.append("summary")
        return {}

    records = records_source(tmp_path, {})
    records.summary = summary  # type: ignore[method-assign]
    mcp = create_server(records_settings(tmp_path), sources={"records": records})

    async def go():
        async with Client(mcp) as client:
            # The lifespan reads the account's zone once, which is not the read under test.
            calls.clear()
            return await client.call_tool("get_status", {})

    out = run(go()).data
    assert out["context"] == {"available": False, "error": "no route"}
    assert calls == []


def test_refresh_composite_only_clears_the_named_source():
    ow = FakeSource("openwearables")
    strong = FakeSource("strong")
    out = compose_refresh({"openwearables": ow, "strong": strong}, "strong")
    assert out == {"cleared_files": 1, "source": "strong"}
    assert strong.refreshed == 1
    assert ow.refreshed == 0
    assert compose_refresh({"strong": strong}, "nope")["allowed"] == ["all", "strong"]


def test_instructions_name_only_live_sources(tmp_path):
    from health_mcp.server import instructions_for

    assert "Live sources in this deployment: strong." in instructions_for(["strong"])
    assert "Live sources in this deployment: none." in instructions_for([])


def test_in_memory_client_lists_tools_and_calls_one_per_source(tmp_path):
    import httpx
    from fastmcp import Client
    from helpers import envelope, strong_client, strong_settings

    from health_mcp.sources.strong import StrongSource

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/me":
            return httpx.Response(200, json=envelope(id=1, username="tester"))
        if path == "/api/v1/summary":
            return httpx.Response(
                200,
                json=envelope(
                    sessions=1,
                    sets=2,
                    volume_kg=500.0,
                    volume_t=0.5,
                    hours=1.0,
                    sessions_per_week=1.0,
                    avg_volume_per_session=500.0,
                    avg_session_min=60.0,
                    days_since_last_session=0,
                ),
            )
        if path == "/api/v1/series/volume":
            return httpx.Response(
                200,
                json=envelope(
                    bucket="week",
                    group_by=None,
                    count=1,
                    items=[{"bucket_start": "2026-01-05", "value": 500.0, "groups": None}],
                ),
            )
        if path.startswith("/api/v1/breakdown/"):
            return httpx.Response(
                200,
                json=envelope(
                    count=1,
                    items=[{"key": "Squat", "sessions": 1, "sets": 2, "volume_kg": 500.0}],
                ),
            )
        raise AssertionError(path)

    settings = strong_settings(tmp_path)
    cache = CacheStore(tmp_path / "cache")
    source = StrongSource(settings, cache, client=strong_client(handler))
    mcp = create_server(settings, sources={"strong": source})

    async def go():
        async with Client(mcp) as client:
            tools = await client.list_tools()
            lifting = await client.call_tool(
                "get_lifting_summary", {"start_date": "2026-01-01", "end_date": "2026-01-31"}
            )
            status = await client.call_tool("get_status", {})
            return tools, lifting, status

    tools, lifting, status = run(go())
    assert any(tool.name == "get_lifting_summary" for tool in tools)
    assert lifting.data["total_volume_kg"] == 500.0
    assert status.data["sources"]["strong"]["ok"] is True
    assert status.data["tool_count"] == len(tools)


def test_tier_b_tools_are_exposed_to_the_health_agent_only(tmp_path):
    settings = both_settings(tmp_path)
    health = set(tools_module.names(settings, agent="health"))
    coach = set(tools_module.names(settings, agent="health-coach"))
    tier_b = {
        "get_exercise_detail",
        "get_lifting_records",
        "get_lifting_sets",
        "get_yearly_progress",
    }
    assert tier_b <= health
    assert not tier_b & coach
    assert {"get_lifting_summary", "get_overview", "get_status"} <= health & coach


def test_status_names_the_sources_that_were_skipped(tmp_path):
    from fastmcp import Client

    settings = both_settings(tmp_path, sources="openwearables,strong,records")
    mcp = create_server(settings)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("get_status", {})

    status = run(go())
    assert set(status.data["sources"]) == {"openwearables", "strong"}
    assert "records" in status.data["skipped"]
    assert (
        status.data["skipped"]["records"]
        == "the URL and the token must both be entered on the sources page"
    )
    assert status.data["server_version"] == __import__("health_mcp").__version__


def test_data_quality_reports_the_cache_and_names_a_skipped_source(tmp_path):
    cache = CacheStore(tmp_path / "cache")
    settings = make_settings(tmp_path, sources="strong,records")
    out = compose_data_quality(
        {"strong": FakeSource("strong")},
        cache,
        settings,
        {"records": "the URL and the token must both be entered on the sources page"},
    )
    assert out["sources"]["strong"] == {
        "enabled": True,
        "cache_entries": 0,
        "newest_entry_age_hours": None,
        "cache_ttl_minutes": 5,
    }
    assert out["sources"]["records"] == {
        "enabled": False,
        "skip_reason": "the URL and the token must both be entered on the sources page",
    }
    assert out["timezone"] == "Europe/Berlin"
    assert "not the age of the entry a particular query will read" in out["note"]


def test_data_quality_counts_the_entries_and_ages_the_newest(tmp_path):
    cache = CacheStore(tmp_path / "cache")
    cache.write_json("strong", "summary", {"payload": {}})
    cache.write_json("strong", "detail", {"payload": {}})
    settings = make_settings(tmp_path)
    sources = {"strong": FakeSource("strong")}
    fresh = compose_data_quality(sources, cache, settings)
    assert fresh["sources"]["strong"]["cache_entries"] == 2
    assert fresh["sources"]["strong"]["newest_entry_age_hours"] < 6

    old = time.time() - 7 * 3600
    for name in ("summary.json", "detail.json"):
        os.utime(tmp_path / "cache" / "strong" / name, (old, old))
    stale = compose_data_quality(sources, cache, settings)
    assert stale["sources"]["strong"]["newest_entry_age_hours"] >= 6


def test_data_quality_answers_over_mcp_without_calling_a_source(tmp_path):
    from fastmcp import Client

    settings = both_settings(tmp_path)
    mcp = create_server(settings)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("get_data_quality", {})

    out = run(go()).data
    assert out["sources"]["openwearables"]["enabled"] is True
    assert out["sources"]["strong"]["newest_entry_age_hours"] is None
    assert out["sources"]["records"]["enabled"] is False
    assert (
        out["sources"]["records"]["skip_reason"]
        == "the URL and the token must both be entered on the sources page"
    )


def test_a_zero_source_start_warns_once_about_the_sources_page(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        create_server(make_settings(tmp_path))
    mentions = [
        record.getMessage() for record in caplog.records if "/sources" in record.getMessage()
    ]
    assert len(mentions) == 1
    assert mentions[0] == "no source is configured; set one up on /sources"


# A reload reads the row from a worker thread, which a wrapping test transaction blocks.
@pytest.mark.django_db(transaction=True)
def test_a_failed_reload_leaves_the_previous_sources_in_place(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = make_settings(
        tmp_path, omron_api_url="https://omron.test", omron_api_token="omron-token"
    )
    mcp = create_server(settings)
    write_settings({"sources": {"strong": {"url": "https://strong.test"}}})
    set_source_config(owner(), "strong", token="synthetic")

    def boom(*args, **kwargs):
        raise RuntimeError("the new settings could not build a source")

    monkeypatch.setattr(registry, "build_sources", boom)
    with pytest.raises(RuntimeError):
        run(mcp.reload_sources(owner()))

    names = registered(mcp)
    assert "get_lifting_summary" not in names
    assert settings.omron_api_token.get_secret_value() == "omron-token"


# A reload reads the row from a worker thread, which a wrapping test transaction blocks.
@pytest.mark.django_db(transaction=True)
def test_the_merged_pair_follows_the_enabled_sources_across_reloads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_settings({"sources": {"records": {"url": "https://records.test"}}})
    set_source_config(owner(), "records", token="records-token")
    mcp = create_server(records_settings(tmp_path))

    names = registered(mcp)
    assert "get_blood_pressure" in names
    assert "get_weight_trend" in names

    write_settings({"sources": {"strong": {"url": "https://strong.test"}}})
    set_source_config(owner(), "strong", token="strong-token")
    run(mcp.reload_sources(owner()))
    names = registered(mcp)
    assert "get_blood_pressure" not in names
    assert "get_weight_trend" not in names
    assert "get_lifting_summary" in names

    write_settings({"sources": {"records": {"url": "https://records.test"}}})
    run(mcp.reload_sources(owner()))
    names = registered(mcp)
    assert "get_blood_pressure" in names
    assert "get_weight_trend" in names


def test_weight_goal_progress_no_longer_needs_openwearables(tmp_path):
    settings = make_settings(tmp_path)
    source = FakeSource("omron", weight_points=[("2026-11-01", 80.0), ("2026-11-15", 79.0)])
    out = run(
        compose_goal_progress(
            {"omron": source}, "2026-11-01", "2026-11-30", "weight", 78.0, settings
        )
    )
    assert "error" not in out
    assert out["target_source"] == "argument_override"


def test_workout_goal_progress_still_needs_openwearables(tmp_path):
    out = run(
        compose_goal_progress(
            {}, "2026-11-01", "2026-11-30", "workouts", 10.0, make_settings(tmp_path)
        )
    )
    assert "openwearables" in out["error"]


def test_a_switched_off_workout_metric_is_refused_by_goal_progress(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_settings({"metrics": {"disabled": ["workouts"]}})
    settings = load_settings(owner())
    out = run(compose_goal_progress({}, "2026-11-01", "2026-11-30", "workouts", 10.0, settings))
    assert "workout_sessions is intentionally not recorded" in out["error"]
    assert out["reason"] == "disabled"


def test_overview_flags_a_weight_fetch_that_hit_the_ceiling(tmp_path):
    source = FakeSource("omron")

    async def capped(metric: str, start: str, end: str):
        return [("2026-11-01", 81.0), ("2026-11-02", 80.0)], True

    source.metric_points = capped  # type: ignore[method-assign]
    out = run(compose_overview({"omron": source}, "2026-11-01", "2026-11-03"))
    assert out["fetch_truncated"]["weight"] is True
    assert out["weight"]["end_kg"] == 80.0


def test_checkin_flags_a_weight_fetch_that_hit_the_ceiling(tmp_path):
    source = FakeSource("omron", weight_points=[("2026-11-02", 80.0)])

    async def capped(metric: str, start: str, end: str):
        return [("2026-11-02", 80.0)], True

    source.metric_points = capped  # type: ignore[method-assign]
    out = run(compose_checkin({"omron": source}, "2026-11-02"))
    assert out["fetch_truncated"]["weight"] is True


OTHER_ENCRYPTION_KEY = "11x1nQbajnrPI0LIZ0UqDToAnatwT9UKJ7zM3YhR-E8="


# A reload reads the row from a worker thread, which a wrapping test transaction blocks.
@pytest.mark.django_db(transaction=True)
def test_a_reload_survives_a_stored_token_this_key_ring_cannot_open(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suite_key = os.environ["HEALTH_MCP_ENCRYPTION_KEYS"]
    write_settings(
        {
            "sources": {
                "omron": {"url": "https://omron.test"},
                "strong": {"url": "https://strong.test"},
            }
        }
    )
    set_source_config(owner(), "omron", token="synthetic-omron-token")
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", OTHER_ENCRYPTION_KEY)
    set_source_config(owner(), "strong", token="synthetic-strong-token")
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", suite_key)
    settings = make_settings(tmp_path)
    mcp = create_server(settings)

    out = run(mcp.reload_sources(owner()))

    assert out["sources"] == ["omron"]
    assert out["skipped"]["strong"] == registry.UNREADABLE_SKIP_REASON
    assert settings.strong_api_token is None


def test_an_empty_weight_answer_names_the_priority_and_what_each_source_returned(tmp_path):
    """The bug: a priority pointing at an empty source looked like owning no scale."""
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["records"]
    sources = {
        "records": FakeSource("records"),
        "omron": FakeSource("omron", weight_points=[("2026-01-01", 80.0), ("2026-01-02", 79.5)]),
    }

    out = run(merged_weight_trend(sources, settings, "2026-01-01", "2026-01-02"))

    assert "error" in out
    assert out["order"] == ["records"]
    assert out["rows_by_source"] == {"records": 0, "omron": 2}
    assert out["sources_used"] == []


def test_a_source_that_raises_is_named_instead_of_swallowed(tmp_path):
    settings = make_settings(tmp_path)

    class Broken(FakeSource):
        async def metric_points(self, metric: str, start: str, end: str):
            raise RuntimeError("upstream said no")

    _points, resolved, _truncated = run(
        merged_weight({"omron": Broken("omron")}, "2026-01-01", "2026-01-02", settings)
    )
    assert resolved["failed_sources"] == {"omron": "upstream said no"}


def test_a_source_that_cannot_supply_a_metric_is_named_rather_than_read_as_empty(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["openwearables"]

    class NoPanel(FakeSource):
        SERIES: frozenset[str] = frozenset({"blood_pressure"})

        async def metric_points(self, metric: str, start: str, end: str):
            raise AssertionError("a source that does not declare the metric is not asked")

    _points, resolved, _truncated = run(
        merged_weight(
            {"openwearables": NoPanel("openwearables")}, "2026-01-01", "2026-01-02", settings
        )
    )
    assert resolved["unavailable_sources"] == {
        "openwearables": "body_weight is not a per-day series in this source"
    }
    assert resolved["rows_by_source"] == {"openwearables": 0}


def _panel(day: str, systolic: float) -> dict:
    return {
        "at": f"{day}T08:00:00Z",
        "components": [
            {"metric": "systolic_bp", "value": systolic},
            {"metric": "diastolic_bp", "value": 78},
        ],
    }


def _pressure_sources(records: list[dict], omron: list[dict]) -> dict:
    async def rec(start: str, end: str):
        return records, False, None

    async def omr(start: str, end: str):
        return omron, False, None

    records_source = FakeSource("records")
    records_source.SERIES = frozenset({"blood_pressure"})
    records_source.blood_pressure_panels = rec  # type: ignore[method-assign]
    omron_source = FakeSource("omron")
    omron_source.SERIES = frozenset({"blood_pressure"})
    omron_source.blood_pressure_panels = omr  # type: ignore[method-assign]
    return {"records": records_source, "omron": omron_source}


def test_blood_pressure_honours_the_priority_order_per_day(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["blood_pressure"] = ["records", "omron"]
    sources = _pressure_sources(
        records=[_panel("2026-01-02", 130.0)],
        omron=[_panel("2026-01-01", 120.0), _panel("2026-01-02", 125.0)],
    )

    out = run(merged_blood_pressure(sources, settings, "2026-01-01", "2026-01-02"))

    assert out["order"] == ["records", "omron"]
    assert out["sources_used"] == ["records", "omron"]
    assert out["rows_by_source"] == {"records": 1, "omron": 2}
    assert out["readings"] == 2
    assert out["last"]["systolic"] == 130.0


def test_blood_pressure_lets_the_higher_priority_source_own_the_whole_range(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["blood_pressure"] = ["omron", "records"]
    sources = _pressure_sources(
        records=[_panel("2026-01-02", 130.0)],
        omron=[_panel("2026-01-01", 120.0), _panel("2026-01-02", 125.0)],
    )

    out = run(merged_blood_pressure(sources, settings, "2026-01-01", "2026-01-02"))

    assert out["sources_used"] == ["omron"]
    assert out["source"] == "omron"
    assert out["last"]["systolic"] == 125.0


def test_every_tool_says_whether_it_only_reads(tmp_path):
    sources = {"openwearables": FakeSource("openwearables")}
    mcp = create_server(both_settings(tmp_path), sources=sources)
    by_name = {tool.name: tool for tool in run(mcp.list_tools())}

    assert by_name["get_overview"].annotations.read_only_hint is True
    assert by_name["get_overview"].annotations.destructive_hint is False
    assert by_name["refresh_cache"].annotations.read_only_hint is False
    assert by_name["refresh_cache"].annotations.destructive_hint is True


def test_initialize_reports_this_server_version_not_the_framework(tmp_path):
    sources = {"openwearables": FakeSource("openwearables")}
    mcp = create_server(both_settings(tmp_path), sources=sources)
    assert mcp.version == __version__


def test_health_info_weight_reaches_the_merged_series(tmp_path):
    """Records declared body_weight; a reader under another name would drop every row."""
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["records"]
    source = records_source(
        tmp_path,
        {
            "measurements": [
                {"metric": "body_weight", "value": 80.0, "at": "2026-01-05T08:00:00Z"},
                {"metric": "body_weight", "value": 79.5, "at": "2026-01-06T08:00:00Z"},
            ]
        },
    )

    points, resolved, _truncated = run(
        merged_weight({"records": source}, "2026-01-05", "2026-01-06", settings)
    )

    assert points == [("2026-01-05", 80.0), ("2026-01-06", 79.5)]
    assert resolved["sources_used"] == ["records"]
    assert "failed_sources" not in resolved


def test_a_metric_no_order_names_is_answered_by_every_declarer(tmp_path):
    """`pulse` is in no `ORDER`, so both sources that declare it answer, ranked by name."""
    settings = make_settings(tmp_path)
    sources = {
        "records": FakeSource("records", series={"pulse": [("2026-01-06", 61.0)]}),
        "omron": FakeSource("omron", series={"pulse": [("2026-01-05", 58.0)]}),
    }

    resolved, _truncated = run(
        merged_series(sources, "pulse", "2026-01-05", "2026-01-06", settings)
    )

    assert resolved["order"] == ["omron", "records"]
    assert resolved["points"] == [
        ["2026-01-05", 58.0, "omron"],
        ["2026-01-06", 61.0, "records"],
    ]
    assert resolved["sources_used"] == ["omron", "records"]
    assert "unavailable_sources" not in resolved


def test_body_fat_reports_the_same_local_days_as_weight_west_of_utc(tmp_path):
    """A bare day handed to the panel shaper reads as UTC midnight and slips a day back."""
    settings = make_settings(tmp_path, tz="America/New_York")
    days = [("2026-01-05", 80.0), ("2026-01-12", 79.0)]
    fat = [("2026-01-05", 18.0), ("2026-01-12", 17.5)]
    sources = {
        "omron": FakeSource("omron", series={"body_weight": days, "body_fat_pct": fat}),
    }
    answer = {
        "period": {"start": "2026-01-05", "end": "2026-01-12"},
        "metrics": {"body_weight": {"unit": "kg", "n": 2}, "body_fat_pct": {"unit": "%", "n": 2}},
    }

    out = run(merged_body_composition(sources, answer, settings, include_series=True))

    weight_dates = out["metrics"]["body_weight"]["series"]["dates"]
    assert weight_dates == ["2026-01-05", "2026-01-12"]
    assert out["metrics"]["body_fat_pct"]["series"]["dates"] == weight_dates
    assert out["metrics"]["body_fat_pct"]["first"]["date"] == "2026-01-05"
    assert out["metrics"]["body_fat_pct"]["last"]["date"] == "2026-01-12"


def test_body_fat_takes_the_day_from_the_first_source_in_the_order(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["body_fat_pct"] = ["records", "omron"]
    sources = {
        "records": FakeSource("records", series={"body_fat_pct": [("2026-01-06", 19.0)]}),
        "omron": FakeSource(
            "omron", series={"body_fat_pct": [("2026-01-05", 18.0), ("2026-01-06", 18.5)]}
        ),
    }
    _resolved, block, _truncated = run(
        merged_panel_metric(
            sources,
            "body_fat_pct",
            "2026-01-05",
            "2026-01-06",
            settings,
            include_series=False,
            max_points=100,
        )
    )

    assert block is not None
    assert block["rows_by_source"] == {"records": 1, "omron": 2}
    assert block["sources_used"] == ["omron", "records"]
    assert block["last"] == {"date": "2026-01-06", "value": 19.0}


def test_a_panel_without_a_reading_cannot_take_the_day_from_a_source_that_measured(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["blood_pressure"] = ["records", "omron"]
    empty = {"at": "2026-01-02T08:00:00Z", "components": [{"metric": "pulse", "value": 60}]}
    sources = _pressure_sources(
        records=[empty],
        omron=[_panel("2026-01-02", 125.0)],
    )

    out = run(merged_blood_pressure(sources, settings, "2026-01-01", "2026-01-02"))

    assert out["sources_used"] == ["omron"]
    assert out["readings"] == 1
    assert out["last"]["systolic"] == 125.0


def test_the_three_write_tools_are_the_only_ones_that_are_not_reads():
    for name in ("health_info_create", "health_info_propose"):
        annotations = tool_annotations(name)

        assert annotations.read_only_hint is False
        assert annotations.idempotent_hint is False
        assert annotations.destructive_hint is False

    # A state is set rather than appended, so the same answer again changes nothing.
    state = tool_annotations("set_domain_state")
    assert state.read_only_hint is False
    assert state.destructive_hint is False
    assert state.idempotent_hint is True


def test_every_source_in_the_order_is_accounted_for_even_when_it_is_not_built(tmp_path):
    """A default order names sources an install may not have: each must still report a count."""
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["omron", "openwearables"]
    sources = {"omron": FakeSource("omron", weight_points=[("2026-01-05", 80.0)])}

    _points, resolved, _truncated = run(
        merged_weight(sources, "2026-01-05", "2026-01-06", settings)
    )

    assert resolved["order"] == ["omron", "openwearables"]
    assert resolved["rows_by_source"] == {"omron": 1, "openwearables": 0}


def test_a_single_day_panel_resolves_both_metrics(tmp_path):
    """weight_stats refuses one point, so the panel shaper keeps a single day working."""
    settings = make_settings(tmp_path)
    day = [("2026-01-05", 80.0)]
    fat = [("2026-01-05", 18.0)]
    sources = {"omron": FakeSource("omron", series={"body_weight": day, "body_fat_pct": fat})}
    answer = {
        "period": {"start": "2026-01-05", "end": "2026-01-05"},
        "metrics": {"body_weight": {"unit": "kg", "n": 1}, "body_fat_pct": {"unit": "%", "n": 1}},
    }

    out = run(merged_body_composition(sources, answer, settings))

    assert out["metrics"]["body_weight"]["n"] == 1
    assert out["metrics"]["body_fat_pct"]["n"] == 1
    assert out["metrics"]["body_fat_pct"]["first"]["date"] == "2026-01-05"


def test_the_panel_names_only_the_sources_that_won(tmp_path):
    """A panel metric the order answers elsewhere must not keep the panel's source listed."""
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["records"]
    settings._document.priority["body_fat_pct"] = ["records"]
    sources = {
        "records": FakeSource(
            "records",
            series={
                "body_weight": [("2026-01-05", 80.0)],
                "body_fat_pct": [("2026-01-05", 18.0)],
            },
        )
    }
    answer = {
        "period": {"start": "2026-01-05", "end": "2026-01-05"},
        "metrics": {"body_weight": {"unit": "kg", "n": 9}, "body_fat_pct": {"unit": "%", "n": 9}},
        "sources_used": ["omron"],
        "source": "omron",
    }

    out = run(merged_body_composition(sources, answer, settings))

    assert out["sources_used"] == ["records"]
    assert out["source"] == "records"
    assert out["metrics"]["body_weight"]["n"] == 1


def test_a_panel_with_no_resolved_metric_says_so_instead_of_the_panel_note(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["records"]
    settings._document.priority["body_fat_pct"] = ["records"]
    answer = {
        "period": {"start": "2026-01-05", "end": "2026-01-05"},
        "metrics": {"body_weight": {"unit": "kg", "n": 9}, "body_fat_pct": {"unit": "%", "n": 9}},
        "note": "no readings in this range",
        "sources_used": ["omron"],
    }

    out = run(merged_body_composition({"records": FakeSource("records")}, answer, settings))

    assert out["metrics"] == {}
    assert "no body weight or body fat readings" in out["note"]


def test_blood_pressure_with_every_source_down_is_an_error(tmp_path):
    """AGENTS.md: an unavailable source is an error, not an empty range."""
    settings = make_settings(tmp_path)
    settings._document.priority["blood_pressure"] = ["omron", "records"]

    class Broken(FakeSource):
        SERIES: frozenset[str] = frozenset({"blood_pressure"})

        async def blood_pressure_panels(self, start: str, end: str):
            raise RuntimeError("connection refused")

    out = run(
        merged_blood_pressure({"omron": Broken("omron")}, settings, "2026-01-01", "2026-01-02")
    )

    assert "error" in out
    assert "omron" in out["error"]
    assert out["failed_sources"] == {"omron": "connection refused"}


def test_a_panel_stamped_with_a_bare_date_keeps_its_local_day(tmp_path):
    settings = make_settings(tmp_path, tz="America/New_York")
    settings._document.priority["blood_pressure"] = ["omron"]
    bare = {
        "date": "2026-01-05",
        "components": [
            {"metric": "systolic_bp", "value": 120.0},
            {"metric": "diastolic_bp", "value": 80.0},
        ],
    }
    sources = _pressure_sources(records=[], omron=[bare])

    out = run(merged_blood_pressure(sources, settings, "2026-01-05", "2026-01-05"))

    assert out["last"]["date"] == "2026-01-05"
    assert out["coverage"]["pct"] == 100.0


def test_a_day_outside_the_window_is_clipped_from_the_answer(tmp_path):
    settings = make_settings(tmp_path)
    sources = {
        "omron": FakeSource("omron", weight_points=[("2026-01-04", 81.0), ("2026-01-05", 80.0)])
    }

    points, resolved, _truncated = run(merged_weight(sources, "2026-01-05", "2026-01-05", settings))

    assert points == [("2026-01-05", 80.0)]
    assert resolved["rows_by_source"]["omron"] == 1


def test_a_capped_source_outside_the_order_does_not_flag_the_answer(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["omron"]
    sources = {
        "omron": FakeSource("omron", weight_points=[("2026-01-05", 80.0)]),
        "records": FakeSource(
            "records",
            series={"body_weight": [("2026-01-06", 79.0)]},
            truncated_metrics={"body_weight"},
        ),
    }

    _points, _resolved, truncated = run(
        merged_weight(sources, "2026-01-05", "2026-01-06", settings)
    )

    assert truncated == set()


def test_a_capped_source_inside_the_order_does_flag_the_answer(tmp_path):
    settings = make_settings(tmp_path)
    capped = FakeSource(
        "omron", weight_points=[("2026-01-05", 80.0)], truncated_metrics={"body_weight"}
    )

    _points, _resolved, truncated = run(
        merged_weight({"omron": capped}, "2026-01-05", "2026-01-05", settings)
    )

    assert truncated == {"omron"}


def test_the_panel_reports_merged_when_the_panel_source_still_fills_another_metric(tmp_path):
    """bmi keeps omron in `sources_used`, so `source` cannot name records alone."""
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["records"]
    settings._document.priority["body_fat_pct"] = ["records"]
    sources = {
        "records": FakeSource(
            "records",
            series={
                "body_weight": [("2026-01-05", 80.0)],
                "body_fat_pct": [("2026-01-05", 18.0)],
            },
        )
    }
    answer = {
        "period": {"start": "2026-01-05", "end": "2026-01-05"},
        "metrics": {
            "body_weight": {"unit": "kg", "n": 1},
            "body_fat_pct": {"unit": "%", "n": 1},
            "bmi": {"n": 2},
        },
        "sources_used": ["omron"],
        "source": "omron",
    }

    out = run(merged_body_composition(sources, answer, settings))

    assert out["sources_used"] == ["omron", "records"]
    assert out["source"] == "merged"


def test_every_ranked_blood_pressure_source_down_is_an_error(tmp_path):
    """An unranked source answering with nothing must not hide a ranked source's failure."""
    settings = make_settings(tmp_path)
    settings._document.priority["blood_pressure"] = ["omron"]

    class Broken(FakeSource):
        SERIES: frozenset[str] = frozenset({"blood_pressure"})

        async def blood_pressure_panels(self, start: str, end: str):
            raise RuntimeError("connection refused")

    records = FakeSource("records")
    records.SERIES = frozenset({"blood_pressure"})

    async def empty(start: str, end: str):
        return [], False, None

    records.blood_pressure_panels = empty  # type: ignore[method-assign]

    out = run(
        merged_blood_pressure(
            {"omron": Broken("omron"), "records": records}, settings, "2026-01-01", "2026-01-02"
        )
    )

    assert "error" in out
    assert "omron" in out["error"]
    assert "records" not in out["error"]


def test_a_failure_outside_the_order_does_not_claim_no_weight_source_answered(tmp_path):
    settings = make_settings(tmp_path)
    settings._document.priority["body_weight"] = ["omron"]

    class Broken(FakeSource):
        SERIES: frozenset[str] = frozenset({"body_weight"})

        async def metric_points(self, metric: str, start: str, end: str):
            raise RuntimeError("connection refused")

    out = run(
        merged_weight_trend(
            {"omron": FakeSource("omron", weight_points=[]), "records": Broken("records")},
            settings,
            "2026-01-05",
            "2026-01-06",
        )
    )

    assert out["error"] == "No data for this period"
    assert "records" not in out["error"]
    assert out["failed_sources"] == {"records": "connection refused"}


# -- the generic per-day trend ---------------------------------------------------------


def _waist_source(tmp_path, rows: list[dict]) -> object:
    return records_source(tmp_path, {"measurements": rows})


def test_the_generic_trend_reads_one_value_per_local_day_and_names_the_order(tmp_path):
    settings = make_settings(tmp_path)
    source = _waist_source(
        tmp_path,
        [
            {"metric": "waist_cm", "value": 81.0, "at": "2026-01-05T08:00:00Z"},
            {"metric": "waist_cm", "value": 80.5, "at": "2026-01-06T08:00:00Z"},
            {"metric": "body_weight", "value": 78.0, "at": "2026-01-06T08:00:00Z"},
        ],
    )

    out = run(
        merged_measurement_trend(
            {"records": source},
            settings,
            "waist_cm",
            "2026-01-01",
            "2026-01-10",
            include_series=True,
        )
    )

    block = out["metrics"]["waist_cm"]
    assert block["series"]["dates"] == ["2026-01-05", "2026-01-06"]
    assert block["series"]["values"] == [81.0, 80.5]
    assert block["unit"] == "cm"
    assert out["metric"] == "waist_cm"
    assert out["order"] == ["records"]
    assert out["rows_by_source"] == {"records": 2}


def test_a_logged_pulse_resolves_as_a_per_day_series_of_its_own(tmp_path):
    """health-info logs pulse, so it resolves like any series and not as a panel component."""
    settings = make_settings(tmp_path)
    source = _waist_source(
        tmp_path,
        [
            {"metric": "pulse", "value": 58.0, "at": "2026-01-05T08:00:00Z"},
            {"metric": "pulse", "value": 61.0, "at": "2026-01-06T08:00:00Z"},
        ],
    )

    out = run(
        merged_measurement_trend(
            {"records": source},
            settings,
            "pulse",
            "2026-01-01",
            "2026-01-10",
            include_series=True,
        )
    )

    block = out["metrics"]["pulse"]
    assert block["series"]["values"] == [58.0, 61.0]
    assert block["unit"] == "/min"
    assert out["order"] == ["records"]


def test_an_unknown_trend_metric_answers_with_what_this_install_serves(tmp_path):
    settings = make_settings(tmp_path)
    source = _waist_source(tmp_path, [])

    out = run(
        merged_measurement_trend({"records": source}, settings, "bmi", "2026-01-01", "2026-01-02")
    )

    assert "bmi" in out["error"]
    assert out["allowed"] == ["body_fat_pct", "body_weight", "pulse", "waist_cm"]


def test_the_generic_trend_refuses_a_panel_metric_instead_of_answering_empty(tmp_path):
    """A blood-pressure row has no `value`, so this tool would report a year of data missing."""
    settings = make_settings(tmp_path)
    source = _waist_source(
        tmp_path,
        [
            {
                "metric": "blood_pressure",
                "at": "2026-01-05T08:00:00Z",
                "components": [
                    {"metric": "systolic_bp", "value": 122},
                    {"metric": "diastolic_bp", "value": 78},
                ],
            }
        ],
    )

    out = run(
        merged_measurement_trend(
            {"records": source}, settings, "blood_pressure", "2026-01-01", "2026-01-10"
        )
    )

    assert "blood_pressure" in out["error"]
    assert "blood_pressure" not in out["allowed"]
    assert "metrics" not in out


def test_the_generic_trend_registers_only_where_a_source_declares_waist(tmp_path):
    records = records_source(tmp_path, {})
    wired = registered(create_server(records_settings(tmp_path), sources={"records": records}))
    assert "get_measurement_trend" in wired

    # Open Wearables declares body_weight only, so there is no waist series to resolve.
    assert "get_measurement_trend" not in registered(create_server(ow_settings(tmp_path)))


def test_the_merged_answer_keeps_the_context_the_panels_carried(tmp_path):
    """The panels are reshaped on the way in; dropping `context` there reads as comparable."""
    settings = make_settings(tmp_path)
    settings._document.priority["blood_pressure"] = ["records"]
    # The read endpoint renders the context flat, which is the shape that has to survive.
    source = records_source(
        tmp_path,
        {
            "measurements": [
                {
                    "metric": "blood_pressure",
                    "at": "2026-01-01T08:00:00Z",
                    "posture": "sitting",
                    "side": "left",
                    "fasted": True,
                    "components": [
                        {"metric": "systolic_bp", "value": 122},
                        {"metric": "diastolic_bp", "value": 78},
                    ],
                },
                {
                    "metric": "blood_pressure",
                    "at": "2026-01-01T18:00:00Z",
                    "posture": "standing",
                    "components": [
                        {"metric": "systolic_bp", "value": 130},
                        {"metric": "diastolic_bp", "value": 80},
                    ],
                },
            ]
        },
        settings=settings,
    )
    sources = {"records": source}

    out = run(merged_blood_pressure(sources, settings, "2026-01-01", "2026-01-01"))

    assert out["context"] == {
        "postures": {"sitting": 1, "standing": 1},
        "without_context": 0,
        "mixed_posture_days": ["2026-01-01"],
    }


def test_status_names_the_accounts_day_and_where_it_came_from(tmp_path):
    settings = both_settings(tmp_path, tz="Europe/Berlin")
    out = run(compose_status({}, CacheStore(tmp_path / "cache"), settings, 3))

    assert out["timezone"] == "Europe/Berlin"
    assert out["timezone_source"] == "default"
    assert out["today"] == today_local("Europe/Berlin")


def test_status_names_both_zones_when_the_document_and_the_deployment_differ(tmp_path, monkeypatch):
    """One account's day is its own: the deployment's TZ is named beside it, not silently used."""
    from helpers import write_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TZ", "UTC")
    owner()
    write_settings({"tz": "Pacific/Auckland"})
    settings = load_settings(owner())

    out = run(compose_status({}, CacheStore(tmp_path / "cache"), settings, 3))

    assert out["timezone"] == "Pacific/Auckland"
    assert out["timezone_source"] == "settings document"
    assert out["environment_timezone"] == "UTC"
    assert out["today"] == today_local("Pacific/Auckland")


@pytest.mark.django_db(transaction=True)
def test_a_reload_carries_the_accounts_day_and_where_it_came_from(tmp_path, monkeypatch):
    """A save that adds a zone must not leave `get_status` calling it the default."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TZ", "UTC")
    settings = make_settings(tmp_path)
    mcp = create_server(settings)
    assert settings.timezone_note() == {"timezone": "Europe/Berlin", "timezone_source": "default"}

    write_settings({"tz": "Pacific/Auckland"})
    run(mcp.reload_sources(owner()))

    assert settings.timezone_note() == {
        "timezone": "Pacific/Auckland",
        "timezone_source": "settings document",
        "environment_timezone": "UTC",
        "timezone_note": "the settings document sets this account's day; TZ is the deployment "
        "default",
    }


def test_the_server_takes_health_infos_zone_when_the_settings_name_none(tmp_path, monkeypatch):
    """One day boundary: the grid's own zone is the day, not the deployment's fallback."""
    from fastmcp import Client

    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path, tz="UTC")
    source = records_source(
        tmp_path,
        {
            "health": {"status": "ok", "registry_version": 1},
            "summary": {"summary": {"person": {"timezone": "Pacific/Auckland"}}},
        },
        settings=settings,
    )
    mcp = create_server(settings, sources={"records": source})

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("get_status", {})

    out = run(go()).data

    assert out["timezone"] == "Pacific/Auckland"
    assert out["timezone_source"] == "health-info account"
    assert out["today"] == today_local("Pacific/Auckland")
    assert out["account_timezone"] == "Pacific/Auckland"
    # The two zones in one call agree, so there is no note explaining a disagreement.
    assert "timezone_note" not in out
    # Every source reads the live settings, so the grid moved with the adopted zone.
    assert source.tz == "Pacific/Auckland"


def test_an_unreachable_health_info_keeps_the_day_it_falls_back_to(tmp_path, monkeypatch):
    """Nothing is invented when the read fails: the fallback is named as it always was."""
    from fastmcp import Client

    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path, tz="UTC")
    source = records_source(
        tmp_path, {"health": {"status": "ok", "registry_version": 1}}, settings=settings
    )
    mcp = create_server(settings, sources={"records": source})

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("get_status", {})

    out = run(go()).data

    assert out["timezone"] == "UTC"
    assert out["timezone_source"] == "default"
    assert "account_timezone" not in out


@pytest.mark.django_db(transaction=True)
def test_a_reload_keeps_health_infos_zone_where_the_save_names_none(tmp_path, monkeypatch):
    """A save must not drop the account's day back to the deployment's `TZ`."""
    monkeypatch.chdir(tmp_path)
    # No `TZ` and no stored zone: the day is the model's own default until the read answers.
    monkeypatch.delenv("TZ", raising=False)
    owner()
    write_settings({"sources": {"records": {"url": "https://records.test"}}})
    set_source_config(owner(), "records", token="records-token")
    settings = make_settings(
        tmp_path,
        tz="UTC",
        records_api_url="https://records.test",
        records_api_token="records-token",
    )

    def build(fresh, cache, *, plan=None):
        return {
            "records": records_source(
                tmp_path,
                {
                    "health": {"status": "ok", "registry_version": 1},
                    "summary": {"summary": {"person": {"timezone": "Pacific/Auckland"}}},
                },
                settings=fresh,
            )
        }

    monkeypatch.setattr(registry, "build_sources", build)
    mcp = create_server(settings)
    run(mcp.reload_sources(owner()))

    assert settings.tz == "Pacific/Auckland"
    assert settings.timezone_note() == {
        "timezone": "Pacific/Auckland",
        "timezone_source": "health-info account",
    }
