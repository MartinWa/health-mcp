"""The health-info source: the tools it adds and the shapes it reads."""

from __future__ import annotations

import asyncio

import pytest
from helpers import make_settings, records_source

from health_mcp.sources import records as records_module


def run(coro):
    return asyncio.run(coro)


def test_configured_needs_both_url_and_token(tmp_path):
    assert records_module.configured(make_settings(tmp_path)) is False
    partial = make_settings(tmp_path, records_api_url="https://records.test")
    assert records_module.configured(partial) is False
    assert "RECORDS_API_TOKEN" in records_module.skip_reason(partial)
    full = make_settings(tmp_path, records_api_url="https://records.test", records_api_token="t")
    assert records_module.configured(full) is True


def test_status_reports_the_contract_registry_and_version(tmp_path):
    source = records_source(
        tmp_path,
        {
            "health": {
                "status": "ok",
                "version": "0.3.1",
                "registry_version": 1,
                "counts": {"goals": 2},
            }
        },
    )
    out = run(source.status())
    assert out["ok"] is True
    assert out["app_version"] == "0.3.1"
    assert out["registry_version"] == 1
    assert out["contract_version"] == "1.0"


def test_status_reports_an_unreachable_service_without_raising(tmp_path):
    def boom(_):
        raise RuntimeError("connection refused")

    source = records_source(tmp_path, {"health": boom})
    out = run(source.status())
    assert out["ok"] is False
    assert "connection refused" in out["error"]


def test_labs_are_grouped_by_panel_and_never_interpreted(tmp_path):
    rows = [
        {
            "panel": "lipids",
            "analyte": "LDL cholesterol",
            "value": 3.1,
            "unit": "mmol/L",
            "ref_low": 0.0,
            "ref_high": 3.0,
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
        {
            "panel": "lipids",
            "analyte": "HDL cholesterol",
            "value": 1.4,
            "unit": "mmol/L",
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
        {
            "panel": "metabolic",
            "analyte": "HbA1c",
            "value": 5.2,
            "unit": "%",
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
    ]
    source = records_source(tmp_path, {"labs": rows})
    out = run(source.get_labs())
    assert out["count"] == 3
    assert sorted(out["panels"]) == ["lipids", "metabolic"]
    ldl = out["panels"]["lipids"][0]
    assert ldl["ref_high"] == 3.0
    assert out["last_collected_at"].startswith("2026-10-01")
    assert (
        "not interpreted" in out["narrative"] or "Nothing here is interpreted" in out["narrative"]
    )


def test_labs_can_be_filtered_by_analyte(tmp_path):
    rows = [
        {"panel": "lipids", "analyte": "LDL cholesterol", "value": 3.1},
        {"panel": "metabolic", "analyte": "HbA1c", "value": 5.2},
    ]
    source = records_source(tmp_path, {"labs": rows})
    out = run(source.get_labs(analyte="hba1c"))
    assert out["count"] == 1
    assert list(out["panels"]) == ["metabolic"]


def test_timeline_merges_entities_and_counts_each(tmp_path):
    source = records_source(
        tmp_path,
        {
            "doses": [
                {
                    "substance": "example-med",
                    "status": "taken",
                    "at": "2026-11-02T08:00:00+01:00",
                }
            ],
            "symptoms": [
                {
                    "name": "headache",
                    "severity": 4,
                    "interference": "mild",
                    "onset_at": "2026-11-02T18:00:00+01:00",
                }
            ],
            "notes": [
                {"at": "2026-11-03T09:00:00+01:00", "body": "slept badly", "tags": ["sleep"]}
            ],
            "events": [{"kind": "travel", "start": "2026-11-01", "end": "2026-11-03"}],
            "appointments": [
                {"at": "2026-11-04T10:00:00+01:00", "reason": "review", "status": "planned"}
            ],
            "vaccinations": [
                {"vaccine": "example", "at": "2026-11-05", "status": "completed"},
                {"vaccine": "outside", "at": "2025-01-01", "status": "completed"},
            ],
        },
    )
    out = run(source.get_health_timeline("2026-11-01", "2026-11-30"))
    assert out["counts"]["doses"] == 1
    assert out["counts"]["symptoms"] == 1
    assert out["counts"]["notes"] == 1
    assert out["counts"]["vaccinations"] == 1  # the 2025 row is filtered out
    assert set(out["days"]) == {
        "2026-11-01",
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
        "2026-11-05",
    }
    assert out["truncated"] is False


def test_timeline_rejects_a_reversed_range(tmp_path):
    source = records_source(tmp_path, {})
    out = run(source.get_health_timeline("2026-11-30", "2026-11-01"))
    assert "after" in out["error"]


def test_medicine_logs_counts_only_taken_doses(tmp_path):
    source = records_source(
        tmp_path,
        {
            "doses": [
                {"substance": "example-med", "status": "taken", "at": "2026-11-01T08:00:00Z"},
                {"substance": "example-med", "status": "skipped", "at": "2026-11-02T08:00:00Z"},
            ],
            "symptoms": [],
            "adherence": {
                "expected": 2,
                "taken": 1,
                "skipped": 1,
                "unlogged": 0,
                "coverage": 1.0,
            },
        },
    )
    out = run(source.get_medicine_logs("2026-11-01", "2026-11-30"))
    assert out["doses_logged"] == 2
    assert out["by_substance"]["example-med"] == {"logged": 2, "taken": 1, "skipped": 1}
    assert out["adherence"]["coverage"] == 1.0
    assert out["symptoms"] == []


def test_dose_rows_land_on_the_local_day(tmp_path):
    # 23:30Z is the next day in a zone east of UTC, which is what the impact
    # analysis compares against.
    settings = make_settings(
        tmp_path,
        tz="Europe/Berlin",
        records_api_url="https://records.test",
        records_api_token="records-token",
    )
    source = records_source(
        tmp_path,
        {"doses": [{"substance": "example-med", "status": "taken", "at": "2026-11-01T23:30:00Z"}]},
        settings=settings,
    )
    rows, truncated = run(source.dose_rows("2026-11-01", "2026-11-03"))
    assert rows == [
        {
            "substance": "example-med",
            "kind": "medication",
            "date": "2026-11-02",
            "end_date": "2026-11-02",
            "every_days": None,
        }
    ]
    assert truncated is False


def test_a_window_longer_than_the_upstream_cap_is_split(tmp_path):
    seen: list[tuple[str, str]] = []

    def doses(request):
        seen.append((request.url.params["start"], request.url.params["end"]))
        return []

    source = records_source(tmp_path, {"doses": doses})
    run(source.doses("2018-01-01", "2026-12-01"))
    assert len(seen) == 2
    assert seen[0][0] == "2018-01-01"
    assert seen[-1][1] == "2026-12-01"


def test_the_context_bundle_is_returned_flat_for_composites(tmp_path):
    source = records_source(
        tmp_path,
        {"summary": {"summary": {"person": {"age_years": 41}, "goals": [], "missing": ["labs"]}}},
    )
    payload = run(source.summary())
    assert payload["summary"]["missing"] == ["labs"]
    assert payload["registry_version"] == 1


def test_an_unconfigured_source_does_not_construct_a_client(tmp_path):
    settings = make_settings(tmp_path)
    from health_mcp.store import CacheStore

    with pytest.raises(Exception, match="token"):
        records_module.build(settings, CacheStore(settings.cache_dir, {"records": 1}))
