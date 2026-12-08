from __future__ import annotations

import pytest
from helpers import (
    both_settings,
    make_settings,
    omron_settings,
    ow_settings,
    owner,
    records_settings,
    strong_settings,
    write_settings,
)

from health_mcp import sources as registry
from health_mcp.config import load_settings
from health_mcp.store import CacheStore

pytestmark = pytest.mark.django_db


def test_registry_names_and_exposure():
    assert registry.NAMES == ("openwearables", "strong", "records", "omron")
    assert registry.get("strong").name == "strong"
    merged: set[str] = set()
    for spec in registry.MODULES:
        merged |= set(spec.exposure)
    assert set(registry.exposure()) == merged
    exposure = registry.get("records").exposure
    assert set(exposure) == {
        "get_medicine_logs",
        "get_labs",
        "get_health_timeline",
        "get_memory",
        "get_vocabulary",
        "health_info_rows",
        "health_info_schema",
        "get_blood_pressure",
        "get_weight_trend",
        "get_measurement_trend",
    }
    assert exposure["get_medicine_logs"] == frozenset({"health-coach"})
    with pytest.raises(ValueError, match="Unknown source"):
        registry.get("hevy")


def test_no_credentials_enables_no_sources(tmp_path):
    assert registry.configured_modules(make_settings(tmp_path)) == []


def test_openwearables_only(tmp_path):
    modules = registry.configured_modules(ow_settings(tmp_path))
    assert [module.name for module in modules] == ["openwearables"]


def test_strong_only(tmp_path):
    modules = registry.configured_modules(strong_settings(tmp_path))
    assert [module.name for module in modules] == ["strong"]


def test_both_sources(tmp_path):
    modules = registry.configured_modules(both_settings(tmp_path))
    assert [module.name for module in modules] == ["openwearables", "strong"]


def test_omron_is_enabled_by_its_url_and_token(tmp_path):
    modules = registry.configured_modules(omron_settings(tmp_path))
    assert [module.name for module in modules] == ["omron"]
    plan = registry.plan_sources(make_settings(tmp_path))
    assert plan.names == []
    assert plan.skipped["omron"] == "the URL and the token must both be entered on the sources page"


def test_a_source_switched_off_in_the_file_is_not_built(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    document = {"sources": {"strong": {"url": "https://strong.test", "enabled": False}}}
    write_settings(document)
    settings = load_settings(owner())
    assert settings.strong_api_url == "https://strong.test"
    assert registry.configured_modules(settings) == []
    plan = registry.plan_sources(settings)
    assert plan.skipped["strong"] == "turned off on the sources page"


@pytest.mark.parametrize("unknown", ["hevy", "omronx"])
def test_an_unknown_source_name_in_the_document_is_refused_by_name(tmp_path, unknown):
    with pytest.raises(ValueError, match=unknown):
        write_settings({"sources": {unknown: {"url": "https://unknown.example.com"}}})


def test_plan_names_why_every_source_but_the_configured_one_is_missing(tmp_path):
    plan = registry.plan_sources(strong_settings(tmp_path))
    assert plan.names == ["strong"]
    assert set(plan.skipped) == {"openwearables", "records", "omron"}
    assert (
        plan.skipped["records"] == "the URL and the token must both be entered on the sources page"
    )


def test_startup_log_names_enabled_and_skipped_sources(tmp_path, caplog):
    import logging

    from health_mcp.store import CacheStore

    settings = strong_settings(tmp_path)
    cache = CacheStore(tmp_path / "cache")
    caplog.set_level(logging.INFO, logger="health_mcp.sources")
    registry.build_sources(settings, cache)

    records = {record.getMessage(): record for record in caplog.records}
    started = records["sources"]
    assert started.fields["enabled"] == ["strong"]
    assert (
        started.fields["skipped"]["records"]
        == "the URL and the token must both be entered on the sources page"
    )


@pytest.mark.parametrize(
    ("name", "settings_factory"),
    [
        ("openwearables", ow_settings),
        ("strong", strong_settings),
        ("records", records_settings),
        ("omron", omron_settings),
    ],
)
def test_every_tool_a_module_registers_is_in_its_exposure(name, settings_factory, tmp_path):
    """One surface, not two lists: a tool in `tools()` but not in `EXPOSURE` vanishes from
    every client allowlist while still registering, and that is silent."""
    spec = registry.get(name)
    source = spec.build(settings_factory(tmp_path), CacheStore(tmp_path / f"cache-{name}"))
    registered = {tool.__name__ for tool in source.tools()}
    documented = set(spec.exposure)
    # The merged tools in EXPOSURE document what the server registers when this source's
    # SERIES supplies the metric, and a source's own tools() may or may not carry a copy
    # (omron's carries get_blood_pressure, openwearables' carries get_weight_trend,
    # records' carries none), which is why the union is taken below.
    server_registered = {
        tool_name
        for tool_name, metric in (
            ("get_blood_pressure", "blood_pressure"),
            ("get_weight_trend", "body_weight"),
            ("get_measurement_trend", "waist_cm"),
        )
        if metric in getattr(source, "SERIES", frozenset())
    }
    # A source's own copies are never registered as theirs: apply_tools skips
    # them, so a SERIES that drops the metric unregisters the name even while
    # tools() and EXPOSURE still list it.
    overridden = {"get_blood_pressure", "get_weight_trend", "get_measurement_trend"}
    assert (registered - overridden) | server_registered == documented, (
        f"{name}: registered but not documented: "
        f"{sorted((registered - overridden) - documented)}; "
        f"documented but never registered: {sorted(documented - registered - server_registered)}"
    )
