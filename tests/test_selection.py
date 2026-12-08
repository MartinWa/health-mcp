"""A metric switched off on the settings page is absent, not empty."""

from __future__ import annotations

import asyncio

import pytest
from helpers import FakeSource, make_settings, owner, records_source, write_settings

from health_mcp import priority
from health_mcp.config import load_settings
from health_mcp.server import (
    _selection,
    compose_checkin,
    compose_overview,
    compose_profile,
    compose_status,
    create_server,
    merged_body_composition,
)
from health_mcp.store import CacheStore

pytestmark = pytest.mark.django_db


def run(coro):
    return asyncio.run(coro)


def disabled(tmp_path, monkeypatch, off: list[str]):
    monkeypatch.chdir(tmp_path)
    write_settings({"categories": {"disabled": off}})
    return load_settings(owner())


def test_the_disabled_list_is_normalised_to_registry_codes(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, ["weight", "bp"])
    assert settings.disabled_categories() == ["body_weight", "blood_pressure"]


def test_a_source_tool_answer_loses_the_disabled_metric(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, ["weight"])

    async def body_composition() -> dict[str, object]:
        return {
            "metrics": {"body_weight": {"n": 2}, "bmi": {"n": 2}},
            "sources_used": ["omron"],
        }

    out = run(_selection(body_composition, settings)())
    assert out["metrics"] == {"bmi": {"n": 2}}


def test_the_overview_weight_block_disappears_with_the_metric(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, ["weight"])
    ow = FakeSource(
        "openwearables",
        overview={"sleep": {"avg_hours": 7.0}, "activity": {"avg_steps": 9000}},
        weight_points=[("2026-01-01", 80.0), ("2026-01-02", 79.5)],
    )

    kept = run(compose_overview({"openwearables": ow}, "2026-01-01", "2026-01-31"))
    assert kept["weight"]["start_kg"] == 80.0

    out = run(
        _selection(compose_overview, settings)({"openwearables": ow}, "2026-01-01", "2026-01-31")
    )
    assert "weight" not in out
    assert out["sleep"] == {"avg_hours": 7.0}


def test_the_checkin_weight_disappears_with_the_metric(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, ["weight"])
    ow = FakeSource(
        "openwearables",
        daily={"weight_kg": 80.0, "sleep_hours": 7.0},
        weight_points=[("2026-01-01", 80.0), ("2026-01-02", 79.5)],
    )

    out = run(_selection(compose_checkin, settings)({"openwearables": ow}, "2026-01-01"))
    assert "weight_kg" not in out
    assert out["sleep_hours"] == 7.0


def test_the_profile_and_status_report_the_disabled_list(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, ["body_fat_pct"])
    cache = CacheStore(tmp_path / "cache")

    profile = run(compose_profile({}, settings))
    status = run(compose_status({}, cache, settings, 3))

    assert profile["disabled"] == ["body_fat_pct"]
    assert status["disabled_categories"] == ["body_fat_pct"]


def test_a_settings_object_without_a_file_has_nothing_disabled(tmp_path):
    settings = make_settings(tmp_path)
    assert settings.disabled_categories() == []
    assert settings.priority_order("body_weight") == ("omron", "openwearables", "records")


def test_the_configured_order_is_used_and_absent_sources_are_skipped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    document = {
        "metrics": {},
        "priority": {"weight": ["openwearables", "omron"]},
    }
    write_settings(document)
    settings = load_settings(owner())
    omron = FakeSource("omron", weight_points=[("2026-01-01", 79.0), ("2026-01-02", 79.2)])
    ow = FakeSource("openwearables", weight_points=[("2026-01-01", 80.0), ("2026-01-02", 80.2)])

    out = run(
        compose_overview(
            {"omron": omron, "openwearables": ow}, "2026-01-01", "2026-01-02", settings
        )
    )

    assert out["weight"]["points"] == 2
    assert [segment["source"] for segment in out["weight"]["segments"]] == ["openwearables"]
    assert "omron" not in out["weight"]["sources_used"]


@pytest.mark.parametrize("code", ["body_weight", "body_fat_pct", "blood_pressure"])
def test_each_overlapping_metric_has_a_default_order(code):
    from health_mcp import priority

    assert priority.ORDER[code]


@pytest.mark.parametrize("code", list(priority.CODES))
def test_every_disabled_code_drops_every_answer_key_it_names(code):
    """The output map is the contract: each key it lists must go when its code is off."""
    keys = priority.ANSWER_KEYS[code]
    payload = {key: 1 for key in keys}
    payload["nested"] = {"rows": [{key: 1 for key in keys}]}
    stripped = priority.apply_disabled(payload, [code])
    assert stripped == {"nested": {"rows": [{}]}}


def test_a_source_tool_registered_under_selection_loses_the_disabled_key(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, ["body_weight"])

    async def weight_trend() -> dict[str, object]:
        return {"weight_kg": 80.0, "sleep_hours": 7.0}

    out = run(_selection(weight_trend, settings)())
    assert out == {"sleep_hours": 7.0, "suppressed_categories": ["body_weight"]}


def test_the_correlation_tool_is_refused_through_the_one_filter(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, ["lifting"])

    async def get_sleep_training_correlation() -> dict[str, object]:
        return {"n": 5, "r": 0.4}

    out = run(_selection(get_sleep_training_correlation, settings)())

    assert "r" not in out
    assert "lifting" in out["error"]


def test_the_disabled_list_is_read_per_call_so_a_save_applies_without_a_rebuild(
    tmp_path, monkeypatch
):
    settings = disabled(tmp_path, monkeypatch, [])
    wrapped = _selection(_answer, settings)
    assert run(wrapped())["weight"]

    settings._document.categories.disabled = ["body_weight"]
    assert run(wrapped()) == {"sleep": 7.0, "suppressed_categories": ["body_weight"]}


async def _answer() -> dict[str, object]:
    return {"weight": 80.0, "sleep": 7.0}


def test_a_sources_environment_variable_no_longer_restricts_anything(tmp_path, monkeypatch):
    from health_mcp import sources as registry

    monkeypatch.setenv("SOURCES", "omron")
    plan = registry.plan_sources(make_settings(tmp_path))
    assert plan.names == []


def test_every_registered_tool_goes_through_the_one_filter(tmp_path, monkeypatch):
    """Wrapping the source tools is not enough: a composite carries metrics too."""
    mcp = create_server(make_settings(tmp_path), sources={})

    async def go() -> list[str]:
        return [tool.name for tool in await mcp.list_tools() if not hasattr(tool.fn, "__wrapped__")]

    assert run(go()) == []


def test_the_body_panel_weight_metric_comes_from_the_resolver(tmp_path, monkeypatch):
    """§6: the panel's weight must not disagree with the merged weight everywhere else."""
    settings = disabled(tmp_path, monkeypatch, [])
    ow = FakeSource("openwearables", weight_points=[("2026-01-01", 81.0), ("2026-01-02", 80.5)])
    answer = {
        "period": {"start": "2026-01-01", "end": "2026-01-02"},
        "metrics": {"body_weight": {"unit": "kg", "n": 1}, "bmi": {"n": 2}},
        "sources_used": ["omron"],
    }

    out = run(merged_body_composition({"openwearables": ow}, answer, settings))

    block = out["metrics"]["body_weight"]
    assert block["n"] == 2
    assert block["first"] == {"date": "2026-01-01", "value": 81.0}
    assert block["last"] == {"date": "2026-01-02", "value": 80.5}
    assert block["sources_used"] == ["openwearables"]
    assert block["unit"] == "kg"
    assert out["metrics"]["bmi"] == {"n": 2}
    assert out["sources_used"] == ["omron", "openwearables"]


def test_an_unmerged_panel_metric_is_dropped_not_left_behind(tmp_path, monkeypatch):
    """The panel is one source's read: its weight cannot stand in when the order says otherwise."""
    settings = disabled(tmp_path, monkeypatch, [])
    ow = FakeSource("openwearables", weight_points=[])
    answer = {
        "period": {"start": "2026-01-01", "end": "2026-01-02"},
        "metrics": {"body_weight": {"unit": "kg", "n": 9}, "bmi": {"n": 2}},
        "sources_used": ["omron"],
        "source": "omron",
    }

    out = run(merged_body_composition({"openwearables": ow}, answer, settings))

    assert "body_weight" not in out["metrics"]
    assert out["metrics"] == {"bmi": {"n": 2}}
    assert out["sources_used"] == ["omron"]


def test_merged_body_composition_propagates_weight_truncation(tmp_path, monkeypatch):
    settings = disabled(tmp_path, monkeypatch, [])
    ow = FakeSource("openwearables")

    async def capped(metric: str, start: str, end: str):
        return [("2026-01-01", 81.0), ("2026-01-02", 80.5)], True

    ow.metric_points = capped  # type: ignore[method-assign]
    answer = {
        "period": {"start": "2026-01-01", "end": "2026-01-02"},
        "metrics": {"body_weight": {"unit": "kg", "n": 1}},
        "sources_used": ["omron"],
        "fetch_truncated": False,
    }

    out = run(merged_body_composition({"openwearables": ow}, answer, settings))
    assert out["fetch_truncated"] is True


def test_one_merged_reading_still_replaces_the_panel_own_weight_block(tmp_path, monkeypatch):
    """A single day is a real question: weight_stats refuses it, the panel shaper does not."""
    settings = disabled(tmp_path, monkeypatch, [])
    ow = FakeSource("openwearables", weight_points=[("2026-01-01", 81.0)])
    answer = {
        "period": {"start": "2026-01-01", "end": "2026-01-02"},
        "metrics": {"body_weight": {"unit": "kg", "n": 1}},
    }

    out = run(merged_body_composition({"openwearables": ow}, answer, settings))

    block = out["metrics"]["body_weight"]
    assert block["n"] == 1
    assert block["first"] == {"date": "2026-01-01", "value": 81.0}
    assert block["sources_used"] == ["openwearables"]
    assert out["source"] == "openwearables"


@pytest.mark.parametrize(
    ("tool_name", "code"),
    [
        ("get_weight_trend", "body_weight"),
        ("get_blood_pressure", "blood_pressure"),
        ("get_workouts", "workout_sessions"),
    ],
)
def test_single_metric_source_tools_are_refused_when_their_metric_is_disabled(
    tmp_path, monkeypatch, tool_name, code
):
    settings = disabled(tmp_path, monkeypatch, [code])

    async def stub() -> dict[str, object]:
        return {"start_kg": 80.0, "count": 5}

    stub.__name__ = tool_name
    out = run(_selection(stub, settings)())
    assert set(out) == {"error", "reason"}
    assert out["reason"] == "disabled"
    assert code in out["error"]


def test_the_generic_trend_refuses_a_metric_switched_off_on_the_settings_page(
    tmp_path, monkeypatch
):
    """The metric is an argument, so the refusal cannot come from the tool-name map."""
    settings = disabled(tmp_path, monkeypatch, ["waist_cm"])
    source = FakeSource("records", series={"waist_cm": [("2026-01-01", 81.0)]})
    mcp = create_server(settings, sources={"records": source})

    async def go() -> dict[str, object]:
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        result = await tools["get_measurement_trend"].run(
            {"metric": "waist_cm", "start_date": "2026-01-01", "end_date": "2026-01-02"}
        )
        return result.structured_content or {}

    out = run(go())
    assert out["reason"] == "disabled"
    assert "waist_cm" in out["error"]
    assert "metrics" not in out


def test_a_metric_switched_off_leaves_the_vocabulary_whole(tmp_path, monkeypatch):
    """`units` is keyed by unit, not by metric, so no filtered name sits in the answer."""
    settings = disabled(tmp_path, monkeypatch, ["weight"])
    source = records_source(
        tmp_path,
        {
            "vocabulary": {
                "enums": {"EVENT_KIND": ["travel"], "GOAL_DIRECTION": ["increase"]},
                "units": {"display": {"kg": "kg"}, "aliases": {"kilogram": "kg"}},
                "context": {"posture": ["sitting"], "fasted": ["true", "false"]},
                "anchors": {"energy": ["drained", "plenty"]},
            }
        },
    )

    assert run(_selection(source.get_vocabulary, settings)()) == run(source.get_vocabulary())
