from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from health_mcp.utils import (
    event_days,
    filter_range,
    local_instants,
    parse_date,
    to_local_dates,
    truncate_series,
    validate_range,
)


def test_parse_date_is_strict():
    assert parse_date("2026-01-31") == date(2026, 1, 31)
    for bad in ("2026-1-31", "31-01-2026", "2026/01/31", "not a date", ""):
        with pytest.raises(ValueError):
            parse_date(bad)


def test_validate_range_rejects_reversed_and_too_long():
    with pytest.raises(ValueError, match="after end_date"):
        validate_range("2026-02-01", "2026-01-01")
    with pytest.raises(ValueError, match="too large") as excinfo:
        validate_range("2019-01-01", "2026-01-02")
    assert "spans 2559 days" in str(excinfo.value)
    assert "max 1830" in str(excinfo.value)


def test_date_only_values_are_not_shifted_by_tz():
    values = pd.Series(["2026-01-01", "2026-01-02"])
    local = to_local_dates(values, "Europe/Berlin")
    assert [str(value)[:10] for value in local] == ["2026-01-01", "2026-01-02"]


def test_utc_timestamp_is_truncated_after_tz_conversion():
    # 23:30 UTC on Jan 30 is 00:30 local on Jan 31 (D13).
    local = to_local_dates(pd.Series(["2026-01-30T23:30:00Z"]), "Europe/Berlin")
    assert str(local.iloc[0])[:10] == "2026-01-31"


def test_a_timestamp_beside_a_date_only_value_does_not_shift_the_date():
    """One timestamp in a column must not turn the whole column into UTC instants."""
    values = pd.Series(["2026-01-30", "2026-01-30T23:30:00Z"])
    west = to_local_dates(values, "America/New_York")
    assert [str(value)[:10] for value in west] == ["2026-01-30", "2026-01-30"]
    east = to_local_dates(values, "Europe/Berlin")
    assert [str(value)[:10] for value in east] == ["2026-01-30", "2026-01-31"]


def test_to_local_dates_maps_an_unparseable_value_to_nat():
    local = to_local_dates(pd.Series(["2026-01-30", "", "not-a-date"]), "UTC")
    assert str(local.iloc[0])[:10] == "2026-01-30"
    assert pd.isna(local.iloc[1]) and pd.isna(local.iloc[2])


def test_a_fractional_second_stamp_beside_a_whole_second_one_keeps_its_day():
    """One format for the whole column: a fractional stamp must not blank the batch."""
    values = pd.Series(
        [
            "2026-01-30T23:30:00Z",
            "2026-01-30T23:30:00.500Z",
            "2026-01-31T23:59:59.250Z",
        ]
    )
    local = to_local_dates(values, "Europe/Berlin")
    assert not local.isna().any()
    assert [str(value)[:10] for value in local] == ["2026-01-31", "2026-01-31", "2026-02-01"]


def test_filter_range_keeps_a_record_after_midnight_on_the_end_date():
    frame = pd.DataFrame(
        {
            "recorded_at": [
                "2026-01-30T14:00:00Z",
                "2026-01-31T14:00:00Z",
                "2026-02-01T00:00:00Z",
            ],
            "value": [1, 2, 3],
        }
    )
    filtered = filter_range(frame, "recorded_at", "2026-01-01", "2026-01-31")
    assert filtered["value"].tolist() == [1, 2]


def test_filter_range_uses_local_date_for_late_utc_records():
    frame = pd.DataFrame(
        {"recorded_at": ["2026-01-30T23:30:00Z"], "value": [7]},
    )
    tz = "Europe/Berlin"  # any zone east of UTC: 23:30Z is 00:30 the next day
    late = filter_range(frame, "recorded_at", "2026-01-31", "2026-01-31", tz)
    assert late["value"].tolist() == [7]
    assert filter_range(frame, "recorded_at", "2026-01-30", "2026-01-30", tz).empty


def test_filter_range_returns_empty_frame_with_same_columns():
    frame = pd.DataFrame({"date": ["2026-01-01"], "value": [1]})
    out = filter_range(frame, "date", "2026-06-01", "2026-06-02")
    assert out.empty
    assert list(out.columns)[:2] == ["date", "value"]


def test_truncate_series_evenly_downsamples():
    dates = [f"2026-01-{day:02d}" for day in range(1, 31)]
    values = list(range(30))
    capped_dates, capped_values, total, truncated = truncate_series(dates, values, 10)
    assert total == 30
    assert truncated is True
    assert len(capped_dates) == len(capped_values) == 10
    assert capped_dates[0] == "2026-01-01"
    assert capped_dates[-1] == "2026-01-28"


def test_truncate_series_respects_hard_cap():
    dates = [str(index) for index in range(5000)]
    values = list(range(5000))
    capped_dates, _, total, truncated = truncate_series(dates, values, 99999)
    assert total == 5000
    assert truncated is True
    assert len(capped_dates) == 1000


def test_event_days_covers_a_daily_range_clipped_to_the_query():
    days = event_days("2026-01-01", "2026-01-10", 1, "2026-01-05", "2026-01-07")
    assert days == ["2026-01-05", "2026-01-06", "2026-01-07"]
    assert event_days("2026-01-01", "2026-01-10", None, "2025-12-01", "2026-01-02") == [
        "2026-01-01",
        "2026-01-02",
    ]


def test_event_days_keeps_the_grid_anchored_to_the_row_start():
    days = event_days("2026-01-01", "2026-01-29", 7, "2026-01-05", "2026-01-29")
    assert days == ["2026-01-08", "2026-01-15", "2026-01-22", "2026-01-29"]


def test_event_days_is_empty_outside_the_query_and_for_a_bad_date():
    assert event_days("2026-01-01", None, None, "2026-02-01", "2026-02-28") == []
    assert event_days("2025-01-01", "2025-01-02", None, "2026-02-01", "2026-02-28") == []
    assert event_days("not-a-date", None, None, "2026-01-01", "2026-02-28") == []


def test_event_days_treats_a_missing_end_as_a_single_day():
    assert event_days("2026-01-01", None, None, "2026-01-01", "2026-12-31") == ["2026-01-01"]
    assert event_days("2026-01-01", "2025-12-31", None, "2026-01-01", "2026-12-31") == [
        "2026-01-01"
    ]


def test_event_days_with_a_step_and_no_end_is_ongoing():
    assert event_days("2026-01-01", None, 7, "2026-01-01", "2026-01-31") == [
        "2026-01-01",
        "2026-01-08",
        "2026-01-15",
        "2026-01-22",
        "2026-01-29",
    ]
    assert event_days("2026-01-01", None, 1, "2026-01-30", "2026-02-01") == [
        "2026-01-30",
        "2026-01-31",
        "2026-02-01",
    ]
    assert event_days("2026-01-01", "", 14, "2026-03-01", "2026-03-31") == [
        "2026-03-12",
        "2026-03-26",
    ]
    assert event_days("2026-01-01", None, 7, "2025-12-01", "2025-12-31") == []


def test_an_empty_column_returns_an_empty_datetime_series():
    out = to_local_dates(pd.Series([], dtype="string"), "UTC")
    assert len(out) == 0
    assert str(out.dtype) == "datetime64[ns]"


def test_an_all_missing_column_is_nat_rather_than_an_error():
    local = to_local_dates(pd.Series([None, None]), "UTC")
    assert len(local) == 2
    assert local.isna().all()


def test_a_dst_change_west_of_utc_is_still_a_calendar_day():
    # 04:30Z and 05:30Z on the US spring-forward day are 23:30 and 00:30 local.
    values = pd.Series(["2026-03-08T04:30:00Z", "2026-03-08T05:30:00Z"])
    assert [str(value)[:10] for value in to_local_dates(values, "America/New_York")] == [
        "2026-03-07",
        "2026-03-08",
    ]


def test_a_bare_date_pair_is_the_whole_local_day():
    start, end = local_instants("2026-09-01", "2026-09-01", "Europe/Berlin")
    assert start == "2026-09-01T00:00:00+02:00"
    assert end == "2026-09-01T23:59:59.999999+02:00"


def test_a_range_of_bare_dates_covers_both_local_days_and_keeps_the_offset():
    start, end = local_instants("2026-01-30", "2026-02-01", "Europe/Berlin")
    assert start == "2026-01-30T00:00:00+01:00"
    assert end == "2026-02-01T23:59:59.999999+01:00"


def test_an_instant_passes_through_untouched():
    assert local_instants("2026-09-01T07:00:00Z", "2026-09-01T09:00:00+02:00", "Europe/Berlin") == (
        "2026-09-01T07:00:00Z",
        "2026-09-01T09:00:00+02:00",
    )


def test_a_bare_start_beside_an_instant_still_means_local_midnight():
    start, end = local_instants("2026-09-01", "2026-09-02T06:00:00Z", "Europe/Berlin")
    assert start == "2026-09-01T00:00:00+02:00"
    assert end == "2026-09-02T06:00:00Z"


def test_a_backwards_bare_range_is_refused():
    with pytest.raises(ValueError, match="after"):
        local_instants("2026-09-02", "2026-09-01", "Europe/Berlin")
