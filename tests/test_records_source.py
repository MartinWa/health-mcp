"""The health-info source: the tools it adds and the shapes it reads."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest
from helpers import make_settings, marked, paged, records_envelope, records_source

from health_mcp.config import WRITE_COLLECTIONS
from health_mcp.sibling import MAX_PAGE_SIZE, SiblingValidationError
from health_mcp.sources import records as records_module
from health_mcp.sources.records import ROWS
from health_mcp.utils import today_local


def run(coro):
    return asyncio.run(coro)


# A dose row names its course by id; the substance lives on the medication row.
MEDICATIONS = [{"id": 7, "substance": "example-med"}]


def local_zone_source(tmp_path, routes, tz="Europe/Berlin"):
    """A source installed in `tz`, by default a zone east of UTC where 23:30Z is tomorrow."""
    settings = make_settings(
        tmp_path,
        tz=tz,
        records_api_url="https://records.test",
        records_api_token="records-token",
    )
    return records_source(tmp_path, routes, settings=settings)


def test_configured_needs_both_url_and_token(tmp_path):
    assert records_module.configured(make_settings(tmp_path)) is False
    partial = make_settings(tmp_path, records_api_url="https://records.test")
    assert records_module.configured(partial) is False
    assert "the token must both be entered on the sources page" in records_module.skip_reason(
        partial
    )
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


def test_labs_send_the_analyte_filter_and_answer_what_it_returns(tmp_path):
    """The route's filter, not a copy of it: it matches without case and covers the family."""
    asked: list[str | None] = []

    def labs(request):
        asked.append(request.url.params.get("analyte"))
        return [
            {"panel": "liver", "analyte": "P-ALAT", "analyte_code": "P-ALAT"},
            {"panel": "liver", "analyte": "S-ALAT", "analyte_code": "S-ALAT"},
        ]

    source = records_source(tmp_path, {"labs": labs})

    out = run(source.get_labs(analyte="P-ALAT"))

    assert asked == ["P-ALAT"]
    assert out["count"] == 2
    assert list(out["panels"]) == ["liver"]


def test_labs_send_no_analyte_filter_when_the_name_is_blank(tmp_path):
    asked: list[str | None] = []

    def labs(request):
        asked.append(request.url.params.get("analyte"))
        return [{"panel": "lipids", "analyte": "LDL cholesterol"}]

    source = records_source(tmp_path, {"labs": labs})

    out = run(source.get_labs(analyte="   "))

    assert asked == [None]
    assert out["count"] == 1


def paged_labs(rows):
    """A labs route that pages like the real one: offset/limit plus `has_more`."""

    def handler(request):
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        page = rows[offset : offset + limit]
        return {"items": page, "count": len(rows), "has_more": offset + len(page) < len(rows)}

    return handler


def marker_rows(count):
    return [
        {"panel": "metabolic", "analyte": f"marker-{index}", "value": 1.0} for index in range(count)
    ]


def test_labs_honour_the_row_cap_the_limit_promises(tmp_path):
    rows = marker_rows(120)
    source = records_source(tmp_path, {"labs": paged_labs(rows)})
    out = run(source.get_labs(limit=10))
    assert out["count"] == 10
    assert out["truncated"] is True


def test_labs_say_so_when_the_panel_cap_bites_before_the_fetch_does(tmp_path):
    rows = marker_rows(1200)
    source = records_source(tmp_path, {"labs": paged_labs(rows)})
    out = run(source.get_labs())
    assert out["truncated"] is True
    assert out["count"] < len(rows)
    assert out["fetch_truncated"] is False


def endless_labs(request):
    """A labs route that never stops paging: every page answers `has_more: true`, so the
    read ends only at the page cap. pages() trusts a bool has_more, so no count is needed."""
    offset = int(request.url.params["offset"])
    limit = int(request.url.params["limit"])
    return {
        "items": [
            {"panel": "metabolic", "analyte": f"marker-{index}", "value": 1.0}
            for index in range(offset, offset + limit)
        ],
        "has_more": True,
    }


def test_labs_say_when_upstream_paging_stops_short(tmp_path):
    source = records_source(tmp_path, {"labs": endless_labs})
    out = run(source.get_labs())
    assert out["fetch_truncated"] is True
    assert out["truncated"] is True


def panel_rows(panel, count, prefix):
    return [
        {"panel": panel, "analyte": f"{prefix}-{index}", "value": 1.0} for index in range(count)
    ]


def test_labs_return_whole_panels_and_name_the_ones_that_do_not_fit(tmp_path):
    rows = (
        panel_rows("metabolic", 4, "marker")
        + panel_rows("lipids", 3, "lipid")
        + panel_rows("thyroid", 2, "thyroid")
    )
    source = records_source(tmp_path, {"labs": paged_labs(rows)})
    out = run(source.get_labs(limit=8))
    assert out["count"] == 7
    assert out["count"] <= 8
    assert list(out["panels"]) == ["metabolic", "lipids"]
    assert len(out["panels"]["metabolic"]) == 4
    assert len(out["panels"]["lipids"]) == 3
    assert out["panels_omitted"] == ["thyroid"]
    assert out["partial_panels"] == []
    assert out["truncated"] is True


def test_labs_cut_a_panel_that_is_larger_than_the_limit_itself(tmp_path):
    rows = panel_rows("metabolic", 20, "marker") + panel_rows("lipids", 1, "lipid")
    source = records_source(tmp_path, {"labs": paged_labs(rows)})
    out = run(source.get_labs(limit=10))
    assert out["count"] == 10
    assert list(out["panels"]) == ["metabolic"]
    assert len(out["panels"]["metabolic"]) == 10
    assert out["partial_panels"] == ["metabolic"]
    assert out["panels_omitted"] == ["lipids"]
    assert out["truncated"] is True


def family_rows():
    """Two spellings of one test, and one row of another, all synthetic."""
    return [
        {
            "id": 1,
            "panel": "liver",
            "analyte": "P-ALAT",
            "analyte_code": "P-ALAT",
            "analyte_family": "ALAT",
            "value": 0.4,
            "unit": "µkat/L",
            "ref_low": 0.0,
            "ref_high": 0.75,
            "collected_at": "2026-09-01T08:00:00+02:00",
        },
        {
            "id": 2,
            "panel": "liver",
            "analyte": "S-ALAT",
            "analyte_code": "S-ALAT",
            "analyte_family": "ALAT",
            "value": 0.5,
            "unit": "µkat/L",
            "ref_low": 0.0,
            "ref_high": 0.75,
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
        {
            "id": 3,
            "panel": "lipids",
            "analyte": "LDL cholesterol",
            "analyte_code": "LDL",
            "analyte_family": "LDL",
            "value": 3.1,
            "unit": "mmol/L",
            "ref_low": 0.0,
            "ref_high": 3.0,
            "collected_at": "2026-08-01T08:00:00+02:00",
        },
    ]


def test_analytes_answers_one_entry_per_family_from_the_full_read(tmp_path):
    """Two spellings of one test are one entry: the count sums, the newest row speaks."""
    source = records_source(tmp_path, {"labs": family_rows()})

    out = run(source.get_labs(limit=1))

    assert out["count"] == 1
    assert [entry["family"] for entry in out["analytes"]] == ["ALAT", "LDL"]
    alat = out["analytes"][0]
    assert alat["count"] == 2
    assert alat["newest"] == "2026-10-01T08:00:00+02:00"
    assert alat["value"] == 0.5
    assert alat["code"] == "S-ALAT"
    assert alat["unit"] == "µkat/L"
    assert alat["ref_high"] == 0.75
    assert out["analytes"][1]["count"] == 1


def test_analytes_break_a_same_day_tie_on_the_higher_id(tmp_path):
    """Two rows of one family collected together: the higher id's row speaks."""
    rows = [
        {
            "id": 5,
            "panel": "liver",
            "analyte": "P-ALAT",
            "analyte_code": "P-ALAT",
            "analyte_family": "ALAT",
            "value": 0.9,
            "unit": "µkat/L",
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
        {
            "id": 9,
            "panel": "liver",
            "analyte": "S-ALAT",
            "analyte_code": "S-ALAT",
            "analyte_family": "ALAT",
            "value": 0.7,
            "unit": "µkat/L",
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
    ]
    source = records_source(tmp_path, {"labs": rows})

    out = run(source.get_labs())

    entry = out["analytes"][0]
    assert entry["count"] == 2
    assert entry["value"] == 0.7
    assert entry["code"] == "S-ALAT"


def test_analytes_carry_a_text_valued_newest_row_as_value_text(tmp_path):
    rows = [
        {
            "id": 1,
            "panel": "microbiology",
            "analyte": "U-Bakterie",
            "analyte_code": "U-Bakterie",
            "analyte_family": "Bakterie",
            "value": 12.0,
            "value_text": None,
            "unit": "mill/L",
            "collected_at": "2026-09-01T08:00:00+02:00",
        },
        {
            "id": 2,
            "panel": "microbiology",
            "analyte": "U-Bakterie",
            "analyte_code": "U-Bakterie",
            "analyte_family": "Bakterie",
            "value": None,
            "value_text": "Negative",
            "unit": None,
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
    ]
    source = records_source(tmp_path, {"labs": rows})

    out = run(source.get_labs())

    entry = out["analytes"][0]
    assert entry["count"] == 2
    assert entry["newest"] == "2026-10-01T08:00:00+02:00"
    assert entry["value"] is None
    assert entry["value_text"] == "Negative"


def test_analytes_rank_an_unparseable_collected_at_last_but_still_count_it(tmp_path):
    """The unparseable row carries the higher id: only the stamp ranking picks the other."""
    rows = [
        {
            "id": 2,
            "panel": "liver",
            "analyte": "P-ALAT",
            "analyte_code": "P-ALAT",
            "analyte_family": "ALAT",
            "value": 0.4,
            "collected_at": "not-a-date",
        },
        {
            "id": 1,
            "panel": "liver",
            "analyte": "S-ALAT",
            "analyte_code": "S-ALAT",
            "analyte_family": "ALAT",
            "value": 0.5,
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
    ]
    source = records_source(tmp_path, {"labs": rows})

    out = run(source.get_labs())

    entry = out["analytes"][0]
    assert entry["count"] == 2
    assert entry["newest"] == "2026-10-01T08:00:00+02:00"
    assert entry["value"] == 0.5


def test_a_censored_value_is_reported_with_its_mark(tmp_path):
    rows = [
        {
            "id": 1,
            "panel": "liver",
            "analyte": "S-GT",
            "analyte_code": "S-GT",
            "analyte_family": "GT",
            "qualifier": ">",
            "value": 90,
            "unit": "U/L",
            "collected_at": "2026-10-01T08:00:00+02:00",
        }
    ]
    source = records_source(tmp_path, {"labs": rows})

    out = run(source.get_labs())

    entry = out["analytes"][0]
    assert entry["qualifier"] == ">"
    assert entry["value"] == 90
    assert ">90" in out["narrative"]


def test_a_row_without_analyte_family_stays_in_panels_but_out_of_analytes(tmp_path):
    """An `analyte_code` without `analyte_family` must not fall back to code grouping."""
    rows = family_rows() + [
        {
            "id": 4,
            "panel": "liver",
            "analyte": "old row, predating the family field",
            "analyte_code": "P-ALAT",
            "value": 1.0,
            "collected_at": "2026-07-01T08:00:00+02:00",
        }
    ]
    source = records_source(tmp_path, {"labs": rows})

    out = run(source.get_labs())

    assert out["count"] == 4
    assert len(out["panels"]["liver"]) == 3
    assert [entry["family"] for entry in out["analytes"]] == ["ALAT", "LDL"]
    assert out["analytes"][0]["count"] == 2


def test_labs_send_the_window_they_are_given_and_none_when_undated(tmp_path):
    asked: list[httpx.Request] = []

    def labs(request):
        asked.append(request)
        return family_rows()

    source = records_source(tmp_path, {"labs": labs})
    today = today_local("Europe/Berlin")
    recent = (date.fromisoformat(today) - timedelta(days=10)).isoformat()

    undated = run(source.get_labs())
    dated = run(source.get_labs(start_date="2026-01-01", end_date="2026-12-31"))
    open_end = run(source.get_labs(start_date=recent))

    assert "start" not in asked[0].url.params
    assert "end" not in asked[0].url.params
    assert undated["count"] == 3
    assert asked[1].url.params["start"] == "2026-01-01"
    assert asked[1].url.params["end"] == "2026-12-31"
    assert dated["count"] == 3
    assert asked[2].url.params["start"] == recent
    assert asked[2].url.params["end"] == today
    assert open_end["count"] == 3


def test_labs_refuse_a_span_wider_than_1830_days_by_name(tmp_path):
    source = records_source(tmp_path, {"labs": lambda request: family_rows()})
    start = date(2020, 1, 1)
    too_wide = (start + timedelta(days=1830)).isoformat()
    at_the_cap = (start + timedelta(days=1829)).isoformat()

    refused = run(source.get_labs(start_date=start.isoformat(), end_date=too_wide))
    accepted = run(source.get_labs(start_date=start.isoformat(), end_date=at_the_cap))
    refused_rows = run(source.health_info_rows("labs", start.isoformat(), too_wide))
    accepted_rows = run(source.health_info_rows("labs", start.isoformat(), at_the_cap))

    assert "Date range too large" in refused["error"]
    assert start.isoformat() in refused["error"]
    assert too_wide in refused["error"]
    assert "error" not in accepted
    assert "Date range too large" in refused_rows["error"]
    assert "error" not in accepted_rows
    assert accepted_rows["window"] == {"start": start.isoformat(), "end": at_the_cap}


def test_labs_anchor_an_end_with_no_start_to_the_30_days_before_it(tmp_path):
    asked: list[httpx.Request] = []

    def labs(request):
        asked.append(request)
        return family_rows()

    source = records_source(tmp_path, {"labs": labs})

    out = run(source.get_labs(end_date="2026-06-30"))

    assert asked[0].url.params["end"] == "2026-06-30"
    assert asked[0].url.params["start"] == "2026-06-01"
    assert out["count"] == 3


def test_labs_refuse_a_start_after_the_end_by_name(tmp_path):
    asked: list[httpx.Request] = []

    def labs(request):
        asked.append(request)
        return family_rows()

    source = records_source(tmp_path, {"labs": labs})

    out = run(source.get_labs(start_date="2026-02-01", end_date="2026-01-01"))

    assert "2026-02-01" in out["error"]
    assert "2026-01-01" in out["error"]
    assert asked == []


def test_rows_reads_labs_window_on_demand(tmp_path):
    """Undated, labs reads everything with no window; a named date is a real window."""
    asked: list[httpx.Request] = []

    def labs(request):
        asked.append(request)
        return family_rows()

    source = local_zone_source(tmp_path, {"labs": labs})
    today = today_local("Europe/Berlin")
    recent = (date.fromisoformat(today) - timedelta(days=10)).isoformat()

    undated = run(source.health_info_rows("labs"))
    dated = run(source.health_info_rows("labs", "2026-01-01", "2026-12-31"))
    open_end = run(source.health_info_rows("labs", start_date=recent))

    assert undated["window"] is None
    assert "ignored_dates" not in undated
    assert "start" not in asked[0].url.params
    assert undated["count"] == 3
    assert dated["window"] == {"start": "2026-01-01", "end": "2026-12-31"}
    assert "ignored_dates" not in dated
    assert asked[1].url.params["start"] == "2026-01-01"
    assert asked[1].url.params["end"] == "2026-12-31"
    assert open_end["window"] == {"start": recent, "end": today}
    assert asked[2].url.params["start"] == recent
    assert asked[2].url.params["end"] == today


def test_timeline_merges_entities_and_counts_each(tmp_path):
    source = records_source(
        tmp_path,
        {
            "doses": [
                {
                    "medication_id": 7,
                    "status": "taken",
                    "at": "2026-11-02T08:00:00+01:00",
                }
            ],
            "medications": MEDICATIONS,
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
                {"medication_id": 7, "status": "taken", "at": "2026-11-01T08:00:00Z"},
                {"medication_id": 7, "status": "skipped", "at": "2026-11-02T08:00:00Z"},
            ],
            "medications": MEDICATIONS,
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


def test_medicine_logs_resolve_each_dose_through_its_medication_row(tmp_path):
    """A dose carries only `medication_id`, and an ended course still owns its doses."""
    source = records_source(
        tmp_path,
        {
            "doses": [
                {"medication_id": 7, "status": "taken", "at": "2026-11-01T08:00:00Z"},
                {"medication_id": 8, "status": "taken", "at": "2026-11-01T09:00:00Z"},
                {"medication_id": 8, "status": "skipped", "at": "2026-11-02T09:00:00Z"},
            ],
            "medications": [
                {"id": 7, "kind": "medication", "substance": "example-med", "stopped": None},
                {
                    "id": 8,
                    "kind": "supplement",
                    "substance": "example-supplement",
                    "stopped": "2026-10-15",
                },
            ],
            "symptoms": [],
            "adherence": {
                "expected": 3,
                "taken": 2,
                "skipped": 1,
                "unlogged": 0,
                "coverage": 1.0,
            },
        },
    )
    out = run(source.get_medicine_logs("2026-11-01", "2026-11-30"))
    assert out["by_substance"]["example-med"] == {"logged": 1, "taken": 1, "skipped": 0}
    assert out["by_substance"]["example-supplement"] == {"logged": 2, "taken": 1, "skipped": 1}
    assert "unknown" not in out["by_substance"]
    assert out["truncated"] == {
        "doses": False,
        "symptoms": False,
        "medications": False,
        "expected_doses": False,
        "slots": False,
    }


def test_dose_rows_land_on_the_local_day(tmp_path):
    # 23:30Z is the next day in a zone east of UTC, which is what the impact
    # analysis compares against.
    source = local_zone_source(
        tmp_path,
        {
            "doses": [{"medication_id": 7, "status": "taken", "at": "2026-11-01T23:30:00Z"}],
            "medications": MEDICATIONS,
        },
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


def test_dose_rows_take_the_substance_from_the_medication_row(tmp_path):
    source = local_zone_source(
        tmp_path,
        {
            "doses": [{"medication_id": 7, "status": "taken", "at": "2026-11-01T08:00:00Z"}],
            "medications": [{"id": 7, "substance": "example-med"}],
        },
    )
    rows, truncated = run(source.dose_rows("2026-11-01", "2026-11-03"))
    assert [row["substance"] for row in rows] == ["example-med"]
    assert truncated is False


def test_dose_rows_keep_a_date_only_dose_in_a_zone_west_of_utc(tmp_path):
    # A timestamp in the same batch must not drag a date-only dose back a day.
    source = local_zone_source(
        tmp_path,
        {
            "doses": [
                {"medication_id": 7, "status": "taken", "at": "2026-11-02"},
                {"medication_id": 7, "status": "taken", "at": "2026-11-03T02:00:00Z"},
            ],
            "medications": MEDICATIONS,
        },
        tz="America/New_York",
    )
    rows, _ = run(source.dose_rows("2026-11-01", "2026-11-05"))
    assert [row["date"] for row in rows] == ["2026-11-02", "2026-11-02"]


def test_timeline_puts_a_late_utc_dose_on_the_same_day_as_dose_rows(tmp_path):
    routes = {
        "doses": [{"medication_id": 7, "status": "taken", "at": "2026-11-01T23:30:00Z"}],
        "medications": MEDICATIONS,
        "symptoms": [],
        "notes": [],
        "events": [],
        "appointments": [],
        "vaccinations": [],
    }
    source = local_zone_source(tmp_path, routes)
    out = run(source.get_health_timeline("2026-11-01", "2026-11-03"))
    assert list(out["days"]) == ["2026-11-02"]
    rows, _ = run(source.dose_rows("2026-11-01", "2026-11-03"))
    assert rows[0]["date"] == "2026-11-02"


def test_timeline_filters_vaccinations_on_the_local_day(tmp_path):
    routes = {
        "doses": [],
        "medications": [],
        "symptoms": [],
        "notes": [],
        "events": [],
        "appointments": [],
        "vaccinations": [
            {"vaccine": "example", "at": "2026-11-01T23:30:00Z"},
            {"vaccine": "later", "at": "2026-11-04T00:30:00Z"},
        ],
    }
    source = local_zone_source(tmp_path, routes)
    out = run(source.get_health_timeline("2026-11-02", "2026-11-03"))
    assert out["counts"]["vaccinations"] == 1
    assert list(out["days"]) == ["2026-11-02"]


def test_timeline_reports_a_short_medication_read_on_the_dose_rows(tmp_path):
    def endless_medications(request):
        return {"items": MEDICATIONS, "count": 5000, "has_more": True}

    routes = {
        "doses": [{"medication_id": 7, "status": "taken", "at": "2026-11-02T08:00:00Z"}],
        "medications": endless_medications,
        "symptoms": [],
        "notes": [],
        "events": [],
        "appointments": [],
        "vaccinations": [],
    }
    source = local_zone_source(tmp_path, routes)
    out = run(source.get_health_timeline("2026-11-01", "2026-11-30"))
    assert out["fetch_truncated"] == {"doses": True}


def test_timeline_orders_by_parsed_time_before_applying_the_limit(tmp_path):
    """The newer stamp is a fractional second, which sorts before `Z` as text."""
    routes = {
        "doses": [
            {"medication_id": 7, "status": "taken", "at": "2026-11-02T12:00:00Z"},
            {"medication_id": 7, "status": "taken", "at": "2026-11-02T12:00:00.500Z"},
        ],
        "medications": MEDICATIONS,
        "symptoms": [],
        "notes": [],
        "events": [],
        "appointments": [],
        "vaccinations": [],
    }
    source = local_zone_source(tmp_path, routes)
    out = run(source.get_health_timeline("2026-11-01", "2026-11-30", limit=1))
    shown = out["days"]["2026-11-02"]
    assert [row["at"] for row in shown] == ["2026-11-02T12:00:00.500Z"]


def test_timeline_sorts_by_local_day_before_applying_the_limit(tmp_path):
    """A date-only row is its local day, not midnight UTC, so it outranks tonight's dose."""
    routes = {
        "doses": [{"medication_id": 7, "status": "taken", "at": "2026-11-01T23:00:00-08:00"}],
        "medications": MEDICATIONS,
        "symptoms": [],
        "notes": [],
        "events": [{"kind": "travel", "start": "2026-11-02", "end": "2026-11-03"}],
        "appointments": [],
        "vaccinations": [],
    }
    source = local_zone_source(tmp_path, routes, tz="America/Los_Angeles")
    out = run(source.get_health_timeline("2026-11-01", "2026-11-30", limit=1))
    assert list(out["days"]) == ["2026-11-02"]
    assert [row["entity"] for row in out["days"]["2026-11-02"]] == ["events"]


def test_a_long_window_is_read_in_one_request_at_the_upstream_page_size(tmp_path):
    seen: list[tuple[str, str, str]] = []

    def doses(request):
        params = request.url.params
        seen.append((params["start"], params["end"], params["limit"]))
        return []

    source = records_source(tmp_path, {"doses": doses})
    run(source.doses("2018-01-01", "2026-12-01"))
    assert seen == [("2018-01-01", "2026-12-01", str(MAX_PAGE_SIZE))]


def test_the_context_bundle_is_returned_flat_for_composites(tmp_path):
    source = records_source(
        tmp_path,
        {"summary": {"summary": {"person": {"age_years": 41}, "goals": [], "missing": ["labs"]}}},
    )
    payload = run(source.summary())
    assert payload["summary"]["missing"] == ["labs"]
    assert payload["registry_version"] == 1


def test_goals_read_a_goal_that_is_only_on_a_later_page(tmp_path):
    """Upstream pages goals by limit/offset, sorted by id, and keeps inactive goals."""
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
        "priority": 1,
        "status": "active",
    }
    source = records_source(tmp_path, {"goals": paged(inactive + [active], 60)})
    goals, truncated = run(source.goals())
    assert truncated is False
    assert len(goals) == 61
    assert [goal for goal in goals if goal["status"] == "active"] == [active]


def test_goals_report_a_read_that_stopped_before_the_end(tmp_path):
    def endless(request):
        offset = int(request.url.params.get("offset", 0))
        row = {"id": offset + 1, "metric": "body_weight", "status": "paused"}
        return {"items": [row], "count": 10_000, "has_more": True}

    source = records_source(tmp_path, {"goals": endless})
    goals, truncated = run(source.goals())
    assert truncated is True
    assert len(goals) < 10_000


def test_two_upstreams_sharing_a_cache_directory_do_not_share_a_cached_payload(tmp_path):
    first = records_source(tmp_path, {"adherence": {"expected": 3}})
    second = records_source(
        tmp_path,
        {"adherence": {"expected": 9}},
        base_url="https://records.example.com",
        token="other-token",
    )
    other_url = records_source(
        tmp_path, {"adherence": {"expected": 27}}, base_url="https://records.example.com"
    )
    other_token = records_source(tmp_path, {"adherence": {"expected": 11}}, token="other-token")
    same_upstream = records_source(tmp_path, {"adherence": {"expected": 99}})
    assert run(first.adherence("2026-11-01", "2026-11-30"))["expected"] == 3
    assert run(second.adherence("2026-11-01", "2026-11-30"))["expected"] == 9
    assert run(other_url.adherence("2026-11-01", "2026-11-30"))["expected"] == 27
    assert run(other_token.adherence("2026-11-01", "2026-11-30"))["expected"] == 11
    assert run(same_upstream.adherence("2026-11-01", "2026-11-30"))["expected"] == 3


def test_an_unconfigured_source_does_not_construct_a_client(tmp_path):
    settings = make_settings(tmp_path)
    from health_mcp.store import CacheStore

    with pytest.raises(Exception, match="token"):
        records_module.build(settings, CacheStore(settings.cache_dir))


def test_last_collected_at_covers_every_row_read_not_just_the_capped_slice(tmp_path):
    rows = [
        {
            "panel": "metabolic",
            "analyte": f"marker-{index}",
            "value": 1.0,
            "collected_at": f"2026-{1 + index // 28:02d}-{1 + index % 28:02d}T00:00:00Z",
        }
        for index in range(120)
    ]
    source = records_source(tmp_path, {"labs": paged_labs(rows)})
    out = run(source.get_labs(limit=10))
    assert out["count"] == 10
    assert out["truncated"] is True
    assert out["last_collected_at"] == "2026-05-08T00:00:00Z"


def test_last_collected_at_reads_a_fractional_second_stamp_beside_a_whole_second_one(tmp_path):
    rows = [
        {
            "panel": "metabolic",
            "analyte": "HbA1c",
            "value": 5.2,
            "collected_at": "2026-10-01T08:00:00+02:00",
        },
        {
            "panel": "lipids",
            "analyte": "LDL cholesterol",
            "value": 3.1,
            "collected_at": "2026-10-01T08:00:00.500+02:00",
        },
    ]
    source = records_source(tmp_path, {"labs": rows})
    out = run(source.get_labs())
    assert out["last_collected_at"] == "2026-10-01T08:00:00.500+02:00"


def test_an_unparseable_date_is_dropped_rather_than_bucketed_as_nat(tmp_path):
    routes = {
        "doses": [{"medication_id": 7, "status": "taken", "at": "2026-02-30"}],
        "medications": MEDICATIONS,
        "symptoms": [],
        "notes": [],
        "events": [],
        "appointments": [],
        "vaccinations": [{"vaccine": "example", "at": "not-a-date"}],
    }
    source = local_zone_source(tmp_path, routes)
    out = run(source.get_health_timeline("2026-02-01", "2026-03-01"))
    assert "NaT" not in out["days"]
    assert "" not in out["days"]
    assert out["days"] == {}


def test_a_dose_with_no_usable_day_is_not_reported_as_an_exposure(tmp_path):
    source = local_zone_source(
        tmp_path,
        {
            "doses": [{"medication_id": 7, "status": "taken", "at": "2026-02-30"}],
            "medications": MEDICATIONS,
        },
    )
    rows, truncated = run(source.dose_rows("2026-02-01", "2026-03-01"))
    assert rows == []
    assert truncated is False


def test_metric_points_keep_the_newest_reading_of_a_local_day(tmp_path):
    source = local_zone_source(
        tmp_path,
        {
            "measurements": [
                {"metric": "body_weight", "at": "2026-01-01T06:00:00Z", "value": 80.0},
                {"metric": "body_weight", "at": "2026-01-01T20:00:00Z", "value": 80.4},
                {"metric": "body_weight", "at": "2026-01-02T06:00:00Z", "value": 79.8},
            ]
        },
    )
    rows, truncated = run(source.metric_points("body_weight", "2026-01-01", "2026-01-02"))
    assert truncated is False
    assert rows == [("2026-01-01", 80.4), ("2026-01-02", 79.8)]


def test_two_metrics_over_one_window_are_split_here_not_upstream(tmp_path):
    """The window is read whole, because `/measurements` refuses a `metric` filter."""
    asked: list[dict[str, str]] = []
    rows = [
        {"metric": "body_weight", "at": "2026-01-01T06:00:00Z", "value": 80.0},
        {"metric": "body_fat_pct", "at": "2026-01-01T06:00:00Z", "value": 22.0},
        {"metric": "body_weight", "at": "2026-01-02T06:00:00Z", "value": 79.5},
    ]

    def measurements(request):
        asked.append(dict(request.url.params))
        return rows

    source = local_zone_source(tmp_path, {"measurements": measurements})

    weight = run(source.metric_points("body_weight", "2026-01-01", "2026-01-02"))
    fat = run(source.metric_points("body_fat_pct", "2026-01-01", "2026-01-02"))

    assert weight[0] == [("2026-01-01", 80.0), ("2026-01-02", 79.5)]
    assert fat[0] == [("2026-01-01", 22.0)]
    assert "metric" not in asked[0]
    assert len(asked) == 1


def test_a_filtered_read_spanning_two_pages_keeps_every_row(tmp_path):
    rows = [
        {"metric": "body_weight", "at": "2026-01-01T06:00:00Z", "value": 80.0},
        {"metric": "body_fat_pct", "at": "2026-01-01T06:00:00Z", "value": 22.0},
        {"metric": "body_weight", "at": "2026-01-02T06:00:00Z", "value": 79.5},
        {"metric": "body_weight", "at": "2026-01-03T06:00:00Z", "value": 79.0},
    ]
    source = local_zone_source(tmp_path, {"measurements": paged(rows, 2)})

    points, truncated = run(source.metric_points("body_weight", "2026-01-01", "2026-01-03"))

    assert points == [("2026-01-01", 80.0), ("2026-01-02", 79.5), ("2026-01-03", 79.0)]
    assert truncated is False


def test_an_unknown_query_key_is_refused_like_upstream(tmp_path):
    """The fake rejects what health-info rejects, so a stale filter fails in CI, not live."""
    source = records_source(tmp_path, {"measurements": []})

    with pytest.raises(SiblingValidationError) as refused:
        run(source._client.get("measurements", {"metric": "body_weight"}))

    assert "Unknown query parameter: metric" in str(refused.value)


def test_an_empty_collection_is_cached_because_it_holds_no_window(tmp_path):
    """No window means no sync that could land into it, so an empty answer is the answer."""
    asked: list[dict[str, str]] = []

    def allergies(request):
        asked.append(dict(request.url.params))
        return []

    source = records_source(tmp_path, {"allergies": allergies})

    assert run(source.allergies()) == ([], False)
    assert run(source.allergies()) == ([], False)
    assert len(asked) == 1


def test_an_empty_panel_fetch_is_not_cached_as_truth(tmp_path):
    """A sync that has not landed yet must not pin an empty answer for the window."""
    seen = {"calls": 0}
    panels = [
        {
            "metric": "blood_pressure",
            "at": "2026-01-05T08:00:00Z",
            "components": [{"metric": "systolic_bp", "value": 122}],
        }
    ]

    def measurements(request):
        seen["calls"] += 1
        return panels if seen["calls"] > 1 else []

    source = records_source(tmp_path, {"measurements": measurements})

    first = run(source.blood_pressure_panels("2026-01-05", "2026-01-06"))
    second = run(source.blood_pressure_panels("2026-01-05", "2026-01-06"))

    assert first[0] == []
    assert len(second[0]) == 1
    assert second[0][0]["components"] == [{"metric": "systolic_bp", "value": 122}]
    assert seen["calls"] == 2


def test_a_read_cut_short_is_not_cached_for_the_next_caller(tmp_path):
    """One composite's tight deadline must not become everyone's five-minute answer."""
    seen = {"offset": []}

    def endless(request):
        seen["offset"].append(int(request.url.params.get("offset", 0)))
        return {"items": [{"id": 1}], "count": 1000, "has_more": True}

    source = records_source(tmp_path, {"allergies": endless})

    first, truncated = run(source.allergies())
    assert truncated is True
    assert len(seen["offset"]) == 20

    run(source.allergies())

    assert len(seen["offset"]) == 40


# -- the scheduling grid behind the adherence counts -----------------------------------

MED_SLOT = {
    "medication_id": 7,
    "substance": "example-med",
    "strength": 10.0,
    "unit": "mg",
}


def slot(scheduled_for: str) -> dict:
    return {**MED_SLOT, "date": scheduled_for[:10], "scheduled_for": scheduled_for}


def medicine_routes(slots: list[dict], doses: list[dict], **extra) -> dict:
    return {
        "expected-doses": slots,
        "doses": doses,
        "medications": MEDICATIONS,
        "symptoms": [],
        "adherence": {"expected": 2, "taken": 1, "skipped": 1, "unlogged": 0, "coverage": 1.0},
        **extra,
    }


def test_medicine_logs_answer_each_expected_dose_with_the_dose_that_closed_it(tmp_path):
    """The counts say two doses behind; `slots` says which two, and which are still ahead."""
    source = records_source(
        tmp_path,
        medicine_routes(
            slots=[
                slot("2026-11-01T08:00:00+01:00"),
                slot("2026-11-01T20:00:00+01:00"),
                slot("2026-11-02T08:00:00+01:00"),
                slot("2099-01-01T08:00:00+01:00"),
            ],
            doses=[
                {
                    "medication_id": 7,
                    "status": "taken",
                    "scheduled_for": "2026-11-01T08:00:00+01:00",
                },
                {
                    "medication_id": 7,
                    "status": "skipped",
                    "scheduled_for": "2026-11-01T20:00:00+01:00",
                },
            ],
        ),
    )

    out = run(source.get_medicine_logs("2026-11-01", "2026-11-02"))

    assert [row["status"] for row in out["slots"]] == ["taken", "skipped", "unlogged", "due"]
    assert out["slots"][0] == {
        "scheduled_for": "2026-11-01T08:00:00+01:00",
        "substance": "example-med",
        "strength": 10.0,
        "unit": "mg",
        "status": "taken",
    }
    # The answer keeps every key it had before the join.
    assert out["doses_logged"] == 2
    assert out["by_substance"]["example-med"] == {"logged": 2, "taken": 1, "skipped": 1}
    assert out["adherence"]["coverage"] == 1.0


def test_a_dose_due_later_today_is_not_counted_as_unlogged(tmp_path):
    """A dose whose time has not arrived is due, not owed: the difference is the whole join."""
    today = today_local("Europe/Berlin")
    # Today's local midnight is always at or before now, an hour from now always after it,
    # which keeps this off the clock without pinning a wall time.
    owed = f"{today}T00:00:00+01:00"
    ahead = (pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=1)).isoformat()
    source = records_source(
        tmp_path,
        medicine_routes(slots=[slot(owed), slot(ahead)], doses=[]),
    )

    out = run(source.get_medicine_logs(today, today))

    assert [row["status"] for row in out["slots"]] == ["unlogged", "due"]
    assert out["unlogged_today"] == 1


def test_a_duplicated_dose_row_answers_its_slot_once(tmp_path):
    """health-info can hold two answers for one slot; the first read wins and is counted once."""
    scheduled = "2026-11-01T08:00:00+01:00"
    source = records_source(
        tmp_path,
        medicine_routes(
            slots=[slot(scheduled)],
            doses=[
                {"medication_id": 7, "status": "skipped", "scheduled_for": scheduled},
                {"medication_id": 7, "status": "taken", "scheduled_for": scheduled},
            ],
        ),
    )

    out = run(source.get_medicine_logs("2026-11-01", "2026-11-01"))

    assert [row["status"] for row in out["slots"]] == ["skipped"]


def test_a_service_without_the_schedule_keeps_the_old_answer_and_says_why(tmp_path):
    """A 404 on the route degrades to what this tool answered before it read the grid."""
    source = records_source(
        tmp_path,
        {
            # Named first: the fake matches a path suffix, and `doses` would claim this one.
            "expected-doses": httpx.Response(
                404, json={"error": {"code": "not_found", "message": "no route"}}
            ),
            "doses": [
                {"medication_id": 7, "status": "taken", "at": "2026-11-01T08:00:00Z"},
            ],
            "medications": MEDICATIONS,
            "symptoms": [],
            "adherence": {"expected": 1, "taken": 1, "skipped": 0, "unlogged": 0, "coverage": 1.0},
        },
    )

    out = run(source.get_medicine_logs("2026-11-01", "2026-11-02"))

    assert out["doses_logged"] == 1
    assert out["by_substance"]["example-med"]["taken"] == 1
    assert out["slots"] == []
    assert out["unlogged_today"] == 0
    assert out["slots_unavailable"]["available"] is False
    assert "expected-doses" in out["slots_unavailable"]["error"]


# -- the generic per-day trend --------------------------------------------------------


def test_metric_points_read_waist_as_one_value_per_local_day(tmp_path):
    source = local_zone_source(
        tmp_path,
        {
            "measurements": [
                {"metric": "waist_cm", "value": 81.0, "at": "2026-11-01T08:00:00Z"},
                {"metric": "waist_cm", "value": 80.4, "at": "2026-11-01T20:00:00Z"},
                {"metric": "waist_cm", "value": 80.0, "at": "2026-11-02T08:00:00Z"},
                {"metric": "body_weight", "value": 78.0, "at": "2026-11-02T08:00:00Z"},
            ]
        },
    )

    points, truncated = run(source.metric_points("waist_cm", "2026-11-01", "2026-11-03"))

    assert points == [("2026-11-01", 80.4), ("2026-11-02", 80.0)]
    assert truncated is False


def test_waist_is_a_series_this_source_declares(tmp_path):
    assert "waist_cm" in records_module.SERIES


# -- the reading context health-info stores -------------------------------------------


def _bp_row(**fields) -> dict:
    return {
        "metric": "blood_pressure",
        "at": "2026-11-01T08:00:00Z",
        "components": [
            {"metric": "systolic_bp", "value": 122},
            {"metric": "diastolic_bp", "value": 78},
        ],
        **fields,
    }


def test_blood_pressure_panels_gather_the_flat_context_the_read_endpoint_returns(tmp_path):
    """/measurements renders posture, side and fasted flat on the row, not nested."""
    source = records_source(
        tmp_path,
        {"measurements": [_bp_row(posture="sitting", side="left", fasted=True)]},
    )

    panels, _truncated, _note = run(source.blood_pressure_panels("2026-11-01", "2026-11-02"))

    assert panels[0]["context"] == {"posture": "sitting", "side": "left", "fasted": True}


def test_a_reading_with_no_flat_context_reports_none(tmp_path):
    source = records_source(tmp_path, {"measurements": [_bp_row()]})

    panels, _truncated, _note = run(source.blood_pressure_panels("2026-11-01", "2026-11-02"))

    assert panels[0]["context"] is None


# -- the cache these reads now share --------------------------------------------------


def test_a_repeated_labs_read_asks_upstream_once(tmp_path):
    asked: list[str] = []

    def labs(request):
        asked.append(str(request.url))
        return [{"panel": "lipids", "analyte": "LDL cholesterol", "value": 3.1}]

    source = records_source(tmp_path, {"labs": labs})

    first = run(source.get_labs())
    second = run(source.get_labs())

    assert first == second
    assert len(asked) == 1


def test_a_repeated_timeline_read_asks_upstream_once(tmp_path):
    asked: list[str] = []

    def counted(rows: list[dict]):
        def handler(request):
            asked.append(request.url.path)
            return rows

        return handler

    source = records_source(
        tmp_path,
        {
            "doses": counted(
                [{"medication_id": 7, "status": "taken", "at": "2026-11-02T08:00:00Z"}]
            ),
            "medications": counted(MEDICATIONS),
            "symptoms": counted([{"name": "headache", "onset_at": "2026-11-02T18:00:00Z"}]),
            "notes": counted([{"at": "2026-11-03T09:00:00Z", "body": "slept badly"}]),
            "events": counted([{"kind": "travel", "start": "2026-11-01", "end": "2026-11-03"}]),
            "appointments": counted([{"at": "2026-11-04T10:00:00Z", "reason": "review"}]),
            "vaccinations": counted([{"vaccine": "example", "at": "2026-11-05"}]),
        },
    )

    first = run(source.get_health_timeline("2026-11-01", "2026-11-30"))
    second = run(source.get_health_timeline("2026-11-01", "2026-11-30"))

    assert first == second
    assert len(asked) == 7


def test_a_slot_closes_on_a_dose_that_names_the_same_instant_differently(tmp_path):
    """One instant, two renderings: `/expected-doses` writes `+01:00`, `/doses` writes `Z`."""
    source = records_source(
        tmp_path,
        medicine_routes(
            slots=[slot("2026-11-02T08:00:00+01:00")],
            doses=[
                {
                    "medication_id": 7,
                    "status": "taken",
                    "at": "2026-11-02T07:00:00Z",
                    "scheduled_for": "2026-11-02T07:00:00Z",
                }
            ],
        ),
    )

    out = run(source.get_medicine_logs("2026-11-01", "2026-11-02"))

    assert [row["status"] for row in out["slots"]] == ["taken"]


def test_a_dose_logged_after_the_question_closes_its_slot_on_the_next_call(tmp_path):
    """Only this server's own writes drop the cache, so the dose list is read fresh here."""
    seen = {"calls": 0}

    def doses(request):
        seen["calls"] += 1
        if seen["calls"] == 1:
            return []
        return [
            {
                "medication_id": 7,
                "status": "taken",
                "scheduled_for": "2026-11-02T08:00:00+01:00",
            }
        ]

    source = records_source(
        tmp_path,
        medicine_routes(slots=[slot("2026-11-02T08:00:00+01:00")], doses=doses),
    )

    first = run(source.get_medicine_logs("2026-11-01", "2026-11-02"))
    second = run(source.get_medicine_logs("2026-11-01", "2026-11-02"))

    assert [row["status"] for row in first["slots"]] == ["unlogged"]
    assert [row["status"] for row in second["slots"]] == ["taken"]
    assert seen["calls"] == 2


def test_a_long_window_keeps_the_newest_slots_and_says_it_cut_the_rest(tmp_path):
    """A year of a twice-daily schedule is thousands of rows in one tool answer."""
    slots = [slot(f"2026-11-{day:02d}T08:00:00+01:00") for day in range(1, 32)]
    slots += [slot(f"2026-12-{day:02d}T08:00:00+01:00") for day in range(1, 30)]
    source = records_source(tmp_path, medicine_routes(slots=slots, doses=[]))

    out = run(source.get_medicine_logs("2026-11-01", "2026-12-30"))

    cap = source.settings.default_page_limit
    assert out["slots_total"] == len(slots) == 60
    assert len(out["slots"]) == cap
    assert out["slots"][-1]["scheduled_for"] == "2026-12-29T08:00:00+01:00"
    assert out["truncated"]["slots"] is True


def test_a_dose_naming_only_its_taken_time_still_closes_the_slot(tmp_path):
    """A dose row puts the moment it answers in `at` when it was not authored from the grid."""
    source = records_source(
        tmp_path,
        medicine_routes(
            slots=[slot("2026-11-02T08:00:00+01:00")],
            doses=[{"medication_id": 7, "status": "taken", "at": "2026-11-02T07:00:00Z"}],
        ),
    )

    out = run(source.get_medicine_logs("2026-11-01", "2026-11-02"))

    assert [row["status"] for row in out["slots"]] == ["taken"]


# -- the vocabulary a write has to satisfy --------------------------------------------


def test_vocabulary_forwards_every_block_with_the_version_it_was_published_at(tmp_path):
    published = {
        "contract_version": "1.4",
        "registry_version": 4,
        "enums": {"EVENT_KIND": ["visit", "procedure"], "INJURY_STATUS": ["active", "resolved"]},
        "units": {"display": {"kg": "kg"}, "aliases": {"kilogram": "kg"}},
        "context": {"posture": ["sitting", "standing"], "fasted": ["true", "false"]},
        "anchors": {"energy": ["spent", "fresh"]},
        "write_fields": {
            "measurements.context.side": "SIDE",
            "injuries.side": "BODY_SIDE",
        },
    }
    source = records_source(tmp_path, {"vocabulary": published})

    out = run(source.get_vocabulary())

    for block, value in published.items():
        assert out[block] == value
    assert out["source"] == "records"


def test_a_write_does_not_drop_the_cached_vocabulary(tmp_path):
    """/vocabulary is the registry document, not rows: a POST cannot change it."""
    asked = {"count": 0}

    def vocabulary(_request):
        asked["count"] += 1
        return {"registry_version": 1, "enums": {"EVENT_KIND": ["visit"]}}

    def created(_request):
        return httpx.Response(201, json=records_envelope(item={"id": 7}))

    source = records_source(tmp_path, {"vocabulary": vocabulary, "memory": created})

    first = run(source.get_vocabulary())
    run(source.create_record("memory", {"claim": "synthetic"}))
    second = run(source.get_vocabulary())

    assert first == second
    assert asked["count"] == 1


def test_one_unremovable_cache_file_does_not_stop_the_sweep(tmp_path, monkeypatch):
    """A locked file must not leave every other read stale until the TTL expires."""
    source = records_source(tmp_path, {})
    directory = source.cache.namespace_dir(source.cache_namespace)
    (directory / "first.json").write_text("{}")
    (directory / "second.json").write_text("{}")
    real = Path.unlink

    def stubborn(self: Path, *args: object, **kwargs: object) -> None:
        if self.name == "first.json":
            raise PermissionError("locked by something else")
        real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "unlink", stubborn)

    assert source._invalidate() == 1
    assert (directory / "first.json").exists()
    assert not (directory / "second.json").exists()


def test_a_repeated_vocabulary_read_asks_upstream_once(tmp_path):
    asked: list[str] = []

    def vocabulary(request):
        asked.append(str(request.url))
        return {"enums": {"EVENT_KIND": ["visit"]}}

    source = records_source(tmp_path, {"vocabulary": vocabulary})

    first = run(source.get_vocabulary())
    second = run(source.get_vocabulary())

    assert first == second
    assert len(asked) == 1


def test_vocabulary_names_a_service_that_does_not_serve_it(tmp_path):
    """An older health-info answers 404; the tool says which route is missing."""
    asked: list[str] = []

    def missing(request):
        asked.append(request.url.path)
        return httpx.Response(
            404, json=records_envelope(error={"code": "not_found", "message": "no route"})
        )

    source = records_source(tmp_path, {"vocabulary": missing})

    out = run(source.get_vocabulary())

    assert asked == ["/api/v1/vocabulary"]
    assert "/api/v1/vocabulary" in out["error"]
    assert out["source"] == "records"


def test_vocabulary_lets_a_real_fault_raise_rather_than_calling_it_upstream(tmp_path):
    """A bug in this read is neither health-info answering nor the disk refusing."""

    def bug(_request):
        raise TypeError("a fault in this code, not in health-info")

    source = records_source(tmp_path, {"vocabulary": bug})

    with pytest.raises(TypeError):
        run(source.get_vocabulary())


def test_vocabulary_answers_a_cache_fault_without_blaming_health_info(tmp_path):
    """A cache directory it cannot use is not the source being unavailable."""
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "records").write_text("not a directory")
    source = records_source(tmp_path, {"vocabulary": {"enums": {}}})

    out = run(source.get_vocabulary())

    assert out["cache_fault"] is True
    assert "records" in out["error"]


def test_rows_reads_a_windowed_collection_with_the_window_it_was_given(tmp_path):
    asked: list[httpx.Request] = []

    def symptoms(request):
        asked.append(request)
        return [{"id": 3, "name": "synthetic", "onset_at": "2026-01-02T09:00:00Z"}]

    source = local_zone_source(tmp_path, {"symptoms": symptoms})

    out = run(source.health_info_rows("symptoms", "2026-01-01", "2026-01-05"))

    assert out["window"] == {"start": "2026-01-01", "end": "2026-01-05"}
    assert asked[0].url.params["start"] == "2026-01-01"
    assert asked[0].url.params["end"] == "2026-01-05"
    assert out["ids"] == [3]
    assert out["rows"][0]["name"] == "synthetic"
    assert "ignored_dates" not in out


def test_rows_reads_a_collection_whose_route_takes_no_window_and_says_it_ignored_dates(tmp_path):
    """/programs takes no window: a duplicate is listed, not ranked to one winner."""
    asked: list[httpx.Request] = []

    def programs(request):
        asked.append(request)
        return [
            {"id": 4, "name": "Weight lifting", "started": "2026-01-05"},
            {"id": 9, "name": "Weight lifting", "started": "2026-01-05"},
        ]

    source = local_zone_source(tmp_path, {"programs": programs})

    out = run(source.health_info_rows("programs", "2026-01-01", "2026-01-31"))

    assert "start" not in asked[0].url.params
    assert out["window"] is None
    assert out["ignored_dates"] == {"start_date": "2026-01-01", "end_date": "2026-01-31"}
    assert out["ids"] == [4, 9]
    assert out["count"] == 2


def test_an_empty_window_says_so_rather_than_calling_the_account_empty(tmp_path):
    """A window ends today, so a future row is outside it: an empty read of one proves nothing."""
    source = local_zone_source(
        tmp_path,
        {"appointments": lambda request: [], "medications": lambda request: []},
    )

    windowed = run(source.health_info_rows("appointments", "2026-01-01", "2026-01-05"))
    unwindowed = run(source.health_info_rows("medications"))

    assert windowed["note"] == "this account has no appointments rows in the window"
    assert unwindowed["note"] == "this account has no medications rows"


def test_a_forward_collection_reaches_a_year_ahead_and_the_rest_still_end_today(tmp_path):
    """An appointment is authored before the day, so a window that stopped at today hid it."""
    source = local_zone_source(
        tmp_path,
        {
            "appointments": lambda request: [],
            "events": lambda request: [],
            "doses": lambda request: [],
        },
    )
    today = date.fromisoformat(today_local("Europe/Berlin"))
    past = (today - timedelta(days=29)).isoformat()
    ahead = (today + timedelta(days=365)).isoformat()

    appointment = run(source.health_info_rows("appointments"))
    event = run(source.health_info_rows("events"))
    dose = run(source.health_info_rows("doses"))
    named = run(source.health_info_rows("appointments", end_date="2026-01-05"))
    named_start = run(source.health_info_rows("appointments", start_date="2027-01-05"))
    far_back = (today - timedelta(days=1600)).isoformat()
    clamped = run(source.health_info_rows("appointments", start_date=far_back))
    too_far = run(
        source.health_info_rows("doses", start_date=(today - timedelta(days=2000)).isoformat())
    )
    cap_spent = run(
        source.health_info_rows(
            "appointments", start_date=(today - timedelta(days=1830)).isoformat()
        )
    )
    named_span = run(source.health_info_rows("appointments", "2019-01-01", "2025-12-11"))

    assert appointment["window"] == {"start": past, "end": ahead}
    assert event["window"] == {"start": past, "end": ahead}
    assert dose["window"] == {"start": past, "end": today.isoformat()}
    assert named["window"] == {"start": "2025-12-07", "end": "2026-01-05"}
    assert named_start["window"] == {"start": "2027-01-05", "end": ahead}
    assert clamped["window"] == {
        "start": far_back,
        "end": (today + timedelta(days=229)).isoformat(),
    }
    assert "Date range too large" in too_far["error"]
    assert "Date range too large" in cap_spent["error"]
    assert "Date range too large" in named_span["error"]


def test_a_forward_collection_leads_with_the_nearest_upcoming_row(tmp_path):
    """Dated after today, newest first would bury next week's appointment under next year's."""
    today = date.fromisoformat(today_local("Europe/Berlin"))
    rows = [
        {"id": 4, "at": (today - timedelta(days=3)).isoformat(), "status": "past"},
        {"id": 9, "at": (today + timedelta(days=40)).isoformat(), "status": "far"},
        {"id": 6, "at": (today + timedelta(days=2)).isoformat(), "status": "same-day, later id"},
        {"id": 5, "at": (today + timedelta(days=2)).isoformat(), "status": "same-day, earlier id"},
        {"id": 8, "at": today.isoformat(), "status": "today, the boundary"},
        {"id": 2, "status": "undated"},
    ]
    source = local_zone_source(tmp_path, {"appointments": rows})

    out = run(source.health_info_rows("appointments"))

    assert out["ids"] == [8, 5, 6, 9, 4, 2]
    assert "nearest upcoming" in out["order"]


def test_rows_orders_newest_local_day_first_then_the_id_and_carries_every_id(tmp_path):
    """East of UTC, 23:30Z on the 1st is the 2nd: the day decides first, the id inside it.

    The ids disagree with that order on purpose: 3 is the newest day and the highest id, and
    4 is added after 1 on the same day, so an implementation that sorted by id alone, or by
    nothing, cannot pass.
    """
    rows = [
        {"id": 4, "at": "2026-01-01T23:30:00Z", "name": "same-day, later id"},
        {"id": 3, "at": "2026-01-03T06:00:00Z", "name": "newest day, highest id"},
        {"id": 1, "at": "2026-01-01T23:30:00Z", "name": "same-day, earlier id"},
        {"id": 2, "name": "undated"},
    ]
    source = local_zone_source(tmp_path, {"notes": rows})

    out = run(source.health_info_rows("notes", "2026-01-01", "2026-01-05"))

    assert [row["id"] for row in out["rows"]] == [3, 1, 4, 2]
    assert out["ids"] == [3, 1, 4, 2]
    assert "Europe/Berlin" in out["order"]


def test_rows_refuses_a_sort_key_the_route_does_not_offer(tmp_path):
    asked: list[httpx.Request] = []
    source = local_zone_source(tmp_path, {"notes": lambda request: asked.append(request) or []})

    out = run(source.health_info_rows("notes", sort="severity"))

    assert "does not sort on 'severity'" in out["error"]
    assert "at" in out["sort_keys"]
    assert asked == []


def test_rows_names_the_collections_it_can_read(tmp_path):
    source = local_zone_source(tmp_path, {})

    out = run(source.health_info_rows("visits"))

    assert "visits" in out["error"]
    assert {"programs", "appointments", "memory", "medications"} <= set(out["collections"])


def test_rows_refuses_a_block_the_settings_page_switched_off(tmp_path):
    settings = make_settings(
        tmp_path,
        records_api_url="https://records.test",
        records_api_token="records-token",
    )
    settings._document = settings._document.model_validate({"context": {"disabled": ["memory"]}})
    asked: list[httpx.Request] = []
    source = records_source(
        tmp_path, {"memory": lambda request: asked.append(request) or []}, settings=settings
    )

    out = run(source.health_info_rows("memory"))

    assert out["reason"] == "disabled"
    assert asked == []


def test_an_openapi_document_is_digested_into_the_write_surface(tmp_path):
    """The collection's own POST body: its fields, what is required, and which take a target."""
    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/memory": {
                    "get": {"operationId": "list_memory"},
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/MemoryIn"}
                                }
                            }
                        }
                    },
                },
                "/api/v1/memory/{id}": {"get": {"operationId": "get_memory"}},
                "/api/v1/labs": {"get": {"operationId": "list_labs"}},
            }
        ),
        "components": {
            "schemas": {
                "MemoryIn": {
                    "type": "object",
                    "required": ["subject", "statement"],
                    "properties": {
                        "subject": {"type": "string", "maxLength": 64},
                        "statement": {"type": "string", "maxLength": 280},
                        "importance": {
                            "anyOf": [{"type": "integer"}, {"type": "null"}],
                            "default": 3,
                        },
                        "corrects_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                    },
                }
            }
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    assert out["openapi"] == "3.1.0"
    memory = out["collections"]["memory"]
    assert memory["path"] == "/api/v1/memory"
    assert memory["writable"] is True
    assert memory["methods"] == ["GET", "POST"]
    assert memory["allowed_here"] is False
    assert memory["creation"]["required"] == ["subject", "statement"]
    assert memory["creation"]["accepts_corrects_id"] is True
    assert memory["creation"]["fields"]["statement"] == {"type": "string", "max_length": 280}
    assert memory["creation"]["fields"]["importance"]["type"] == "integer | null"
    assert memory["creation"]["fields"]["importance"]["default"] == 3
    labs = out["collections"]["labs"]
    assert labs["writable"] is False
    assert "creation" not in labs
    # A detail route is not a collection.
    assert "memory/{id}" not in out["collections"]


def test_a_collections_dry_run_is_a_route_rather_than_a_collection(tmp_path):
    """`/memory/validate` sits one level under its collection: it is that POST's dry run."""
    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/memory": {
                    "get": {"operationId": "list_memory"},
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/MemoryIn"}
                                }
                            }
                        }
                    },
                },
                "/api/v1/memory/validate": {"post": {"operationId": "validate_memory"}},
                "/api/v1/labs": {"get": {"operationId": "list_labs"}},
            }
        ),
        "components": {
            "schemas": {
                "MemoryIn": {
                    "type": "object",
                    "required": ["statement"],
                    "properties": {"statement": {"type": "string"}},
                }
            }
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    assert sorted(out["collections"]) == ["labs", "memory"]
    # The route is published beside the collection it belongs to, in the document's own terms.
    assert out["collections"]["memory"]["validate"] == "/api/v1/memory/validate"
    assert "validate" not in out["collections"]
    assert "validate" not in out["collections"]["labs"]


def test_a_route_that_marks_no_collection_is_not_one(tmp_path):
    """A singleton GET beside a collection is not a collection, even though it is a root path."""
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/api/v1/labs": {
                "get": {
                    "operationId": "list_labs",
                    "x-collection": {"name": "labs", "writable": False},
                }
            },
            "/api/v1/summary": {
                "get": {"operationId": "summary"},
                "put": {"operationId": "set_environment"},
            },
            "/api/v1/health": {"get": {"operationId": "health"}},
            "/api/v1/vocabulary": {"get": {"operationId": "vocabulary"}},
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    assert list(out["collections"]) == ["labs"]
    assert out["collections"]["labs"]["methods"] == ["GET"]


def test_two_paths_claiming_one_collection_are_not_arbitrated(tmp_path):
    """Which of the two a write would reach is the document's claim, not a pick for this build."""
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/api/v1/labs": {
                "get": {
                    "operationId": "list_labs",
                    "x-collection": {"name": "labs", "writable": True},
                }
            },
            "/api/v1/lab-results": {
                "get": {
                    "operationId": "list_labs_too",
                    "x-collection": {"name": "labs", "writable": False},
                }
            },
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    assert out["available"] is False
    assert "marks labs on two paths" in out["error"]


def test_the_mark_names_the_collection_and_says_whether_it_takes_a_row(tmp_path):
    """Read from the mark: the path segment and the verbs are not asked."""
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/api/v1/lab-results": {
                "get": {
                    "operationId": "list_labs",
                    "x-collection": {"name": "labs", "writable": True},
                }
            },
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    assert list(out["collections"]) == ["labs"]
    entry = out["collections"]["labs"]
    assert entry["path"] == "/api/v1/lab-results"
    assert entry["writable"] is True


def test_the_proposal_queue_names_the_propose_tool_rather_than_reading_as_off_limits(tmp_path):
    """`allowed_here` is false for the queue, and it cannot be ticked on any settings page.

    health-info routes `POST /api/v1/proposals`, no writes block governs it, and
    `health_info_propose` is the tool that fills it — so the digest has to say which tool a
    writable root belongs to, or the feature's own queue reads as one nothing may write.
    """
    post = {
        "post": {"requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}}}
    }
    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/memory": {**post, "get": {"operationId": "list_memory"}},
                "/api/v1/proposals": {**post, "get": {"operationId": "list_proposals"}},
                "/api/v1/labs": {"get": {"operationId": "list_labs"}},
            }
        ),
    }

    def schema_for(writes):
        settings = make_settings(
            tmp_path, records_api_url="https://records.test", records_api_token="t"
        )
        settings._document = settings._document.model_validate({"writes": {"collections": writes}})
        source = records_source(
            tmp_path,
            {"openapi.json": lambda request: httpx.Response(200, json=document)},
            settings=settings,
        )
        return run(source.health_info_schema())["collections"]

    ticked = schema_for(["memory"])

    assert ticked["proposals"]["writable"] is True
    assert ticked["proposals"]["allowed_here"] is False
    assert ticked["proposals"]["written_by"] == "health_info_propose"
    assert ticked["memory"]["written_by"] == "health_info_create"
    assert "written_by" not in ticked["labs"]

    # No collection ticked means neither write tool is registered, so naming one for the queue
    # would send a caller after a tool this install does not have.
    off = schema_for([])

    assert "written_by" not in off["proposals"]
    assert "written_by" not in off["memory"]


def test_the_schema_is_cached_for_the_one_freshness_window(tmp_path):
    asked = {"count": 0}

    def document(_request):
        asked["count"] += 1
        return httpx.Response(200, json={"openapi": "3.1.0", "paths": {}})

    source = local_zone_source(tmp_path, {"openapi.json": document})

    run(source.health_info_schema())
    run(source.health_info_schema())

    assert asked["count"] == 1


def test_a_schema_that_cannot_be_read_answers_no_shape_at_all(tmp_path):
    """Fail closed: an unread document is an error, never an empty write surface."""
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(503, json={})}
    )

    out = run(source.health_info_schema())

    assert out["available"] is False
    assert "error" in out
    assert "collections" not in out


def test_a_read_failure_keeps_the_cache_keys_a_write_does_not(tmp_path):
    """The two shapes are pinned apart: a read says how old its fallback is, a write cannot."""
    source = local_zone_source(
        tmp_path, {"vocabulary": lambda request: httpx.Response(503, json={})}
    )

    out = run(source.get_vocabulary())

    assert "error" in out
    assert "cache_age_hours" in out
    assert "cache_empty" in out
    assert "outcome" not in out


def test_a_200_that_carries_no_paths_is_still_an_unreadable_schema(tmp_path):
    """Fail closed: a proxy's `{}` must not read as a collection-free write surface."""
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json={"detail": "moved"})}
    )

    out = run(source.health_info_schema())

    assert out["available"] is False
    assert "collections" not in out
    assert "paths" in out["error"]


def test_a_write_does_not_drop_the_cached_schema_or_the_registry_documents(tmp_path):
    """/openapi.json is a document, not rows: a POST cannot change what it says."""
    asked = {"count": 0}

    def document(_request):
        asked["count"] += 1
        return httpx.Response(200, json={"openapi": "3.1.0", "paths": {}})

    def created(_request):
        return httpx.Response(201, json=records_envelope(item={"id": 7}))

    source = local_zone_source(tmp_path, {"openapi.json": document, "memory": created})

    run(source.health_info_schema())
    run(source.create_record("memory", {"claim": "synthetic"}))
    run(source.health_info_schema())

    assert asked["count"] == 1


def test_a_nested_write_object_keeps_its_own_fields_and_required_list(tmp_path):
    """`schedule` answering `{"type": "object"}` is a shape no caller can fill in."""
    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/medications": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/MedicationIn"}
                                }
                            }
                        }
                    }
                }
            }
        ),
        "components": {
            "schemas": {
                "MedicationIn": {
                    "type": "object",
                    "required": ["substance"],
                    "properties": {
                        "substance": {"type": "string"},
                        "schedule": {
                            "anyOf": [
                                {"$ref": "#/components/schemas/ScheduleIn"},
                                {"type": "null"},
                            ]
                        },
                    },
                },
                "ScheduleIn": {
                    "type": "object",
                    "required": ["type"],
                    "properties": {
                        "type": {"type": "string", "enum": ["interval", "weekly", "prn"]},
                        "every_days": {
                            "anyOf": [
                                {"type": "integer", "maximum": 365, "minimum": 1},
                                {"type": "null"},
                            ]
                        },
                        "days_of_week": {
                            "anyOf": [
                                {"type": "array", "items": {"type": "integer"}},
                                {"type": "null"},
                            ]
                        },
                        "times": {
                            "anyOf": [
                                {"type": "array", "items": {"type": "string"}},
                                {"type": "null"},
                            ]
                        },
                        "with_food": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    },
                },
            }
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    schedule = out["collections"]["medications"]["creation"]["fields"]["schedule"]
    assert schedule["type"] == "object | null"
    assert schedule["required"] == ["type"]
    assert schedule["fields"]["type"]["enum"] == ["interval", "weekly", "prn"]
    assert schedule["fields"]["every_days"]["maximum"] == 365
    assert schedule["fields"]["every_days"]["minimum"] == 1


def test_the_schedule_rules_are_read_from_the_published_shapes(tmp_path):
    """The five medicine shapes are health-info's union, not a table beside this build.

    Each shape carries its own discriminator, its own required list and the bounds of its
    own fields, so a shape renamed upstream arrives differently on the next read instead of
    being refused by a copy that went stale.
    """
    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/medications": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/MedicationIn"}
                                }
                            }
                        }
                    }
                }
            }
        ),
        "components": {
            "schemas": {
                "MedicationIn": {
                    "type": "object",
                    "properties": {
                        "schedule": {
                            "anyOf": [
                                {"$ref": "#/components/schemas/Schedule"},
                                {"type": "null"},
                            ]
                        },
                    },
                },
                "Schedule": {
                    "oneOf": [
                        {"$ref": "#/components/schemas/ScheduleDaily"},
                        {"$ref": "#/components/schemas/ScheduleInterval"},
                        {"$ref": "#/components/schemas/ScheduleWeekly"},
                    ],
                    "discriminator": {"propertyName": "type"},
                },
                "ScheduleDaily": {
                    "type": "object",
                    "required": ["type"],
                    "properties": {
                        "type": {"const": "daily"},
                        "times": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "ScheduleInterval": {
                    "type": "object",
                    "required": ["type", "every_days"],
                    "properties": {
                        "type": {"const": "interval"},
                        "every_days": {"type": "integer", "maximum": 365, "minimum": 1},
                        "times": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "ScheduleWeekly": {
                    "type": "object",
                    "required": ["type", "days_of_week"],
                    "properties": {
                        "type": {"const": "weekly"},
                        "days_of_week": {
                            "type": "array",
                            "items": {"type": "integer", "maximum": 7, "minimum": 1},
                            "minItems": 1,
                        },
                        "times": {"type": "array", "items": {"type": "string"}},
                    },
                },
            }
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    schedule = out["collections"]["medications"]["creation"]["fields"]["schedule"]
    rules = schedule["rules"]
    assert schedule["type"] == "object | null"
    assert rules["types"] == ["daily", "interval", "weekly"]
    assert rules["required"] == {
        "daily": [],
        "interval": ["every_days"],
        "weekly": ["days_of_week"],
    }
    # Each shape keeps only its own fields, with the bounds that shape publishes.
    assert list(rules["shapes"]["daily"]) == ["times"]
    assert rules["shapes"]["interval"]["every_days"] == {
        "type": "integer",
        "maximum": 365,
        "minimum": 1,
    }
    # Every rule names a field the published shape carries, so none can go stale silently.
    for kind, needed in rules["required"].items():
        assert set(needed) <= set(rules["shapes"][kind])
    assert rules["optional_on_every_type"] == ["times"]


def test_a_collection_read_loses_no_field_the_document_publishes(tmp_path):
    """A write field that the digest quietly dropped is a field no caller can fill.

    The shape is read one level deep on purpose, so the assertion is that every property of
    the body is still there — not that the answer repeats each one verbatim.
    """
    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/memory": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/MemoryIn"}
                                }
                            }
                        }
                    }
                }
            }
        ),
        "components": {
            "schemas": {
                "MemoryIn": {
                    "type": "object",
                    "required": ["subject"],
                    "properties": {
                        "subject": {"type": "string", "max_length": 64},
                        "statement": {"type": "string", "max_length": 280},
                        "importance": {"type": "integer", "minimum": 1, "maximum": 5},
                        "details": {
                            "type": "object",
                            "properties": {"where": {"type": "string"}},
                        },
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                }
            }
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    memory = out["collections"]["memory"]["creation"]
    published = document["components"]["schemas"]["MemoryIn"]["properties"]
    assert set(memory["fields"]) == set(published)
    assert memory["required"] == ["subject"]
    assert memory["fields"]["details"]["fields"] == {"where": {"type": "string"}}


def test_vocabulary_publishes_the_metric_codes_a_measurement_must_pick_from(tmp_path):
    """The one closed set a write must satisfy that the vocabulary route did not carry."""
    registry = [
        {"code": "body_weight", "unit": "kg", "use": ["log"], "min": 20, "max": 400},
        {"code": "blood_pressure", "unit": None, "use": ["panel"]},
    ]
    source = records_source(tmp_path, {"vocabulary": {"enums": {}}, "metrics": registry})

    out = run(source.get_vocabulary())

    assert out["metrics"]["available"] is True
    assert out["metrics"]["codes"] == registry


@pytest.mark.parametrize("mark", [{"name": "labs"}, {"name": "labs", "writable": "false"}])
def test_a_mark_that_states_no_writable_answer_is_not_writable(tmp_path, mark):
    """A flag this build had to guess at is false, whatever spelling arrived for it."""
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/api/v1/labs": {"get": {"operationId": "list_labs", "x-collection": mark}},
        },
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    assert out["collections"]["labs"]["writable"] is False


def test_vocabulary_adds_no_pairing_of_its_own(tmp_path):
    """The block is that service's: one it does not publish is not invented here."""
    source = records_source(tmp_path, {"vocabulary": {"enums": {"EVENT_KIND": ["visit"]}}})

    out = run(source.get_vocabulary())

    assert out["enums"] == {"EVENT_KIND": ["visit"]}
    assert "write_fields" not in out


def test_vocabulary_says_which_route_a_missing_metric_registry_is_on(tmp_path):
    source = records_source(tmp_path, {"vocabulary": {"enums": {}}})

    out = run(source.get_vocabulary())

    assert out["metrics"] == {"available": False, "route": "/api/v1/metrics"}


def test_every_writable_collection_can_be_read_back():
    """A collection writable with no read path is a row no session can verify."""
    assert set(WRITE_COLLECTIONS) <= set(ROWS)
    assert set(ROWS) - set(WRITE_COLLECTIONS) == {"practitioners"}


def test_every_writable_collection_appears_with_the_body_its_post_takes(tmp_path):
    """Keyed by the last path segment: a renamed or nested route must not drop a collection."""
    paths: dict[str, object] = {}
    schemas: dict[str, object] = {}
    for name in WRITE_COLLECTIONS:
        model = f"{name.title()}In"
        paths[f"/api/v1/{name}"] = {
            "post": {
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"$ref": f"#/components/schemas/{model}"}}
                    }
                }
            }
        }
        paths[f"/api/v1/{name}/{{entry_id}}"] = {"get": {"operationId": f"get_{name}"}}
        schemas[model] = {
            "type": "object",
            "required": ["note"],
            "properties": {"note": {"type": "string"}},
        }
    document = {
        "openapi": "3.1.0",
        "paths": marked(paths),
        "components": {"schemas": schemas},
    }
    source = local_zone_source(
        tmp_path, {"openapi.json": lambda request: httpx.Response(200, json=document)}
    )

    out = run(source.health_info_schema())

    for name in WRITE_COLLECTIONS:
        entry = out["collections"][name]
        assert entry["writable"] is True, name
        assert entry["creation"]["required"] == ["note"], name
        assert "note" in entry["creation"]["fields"], name
