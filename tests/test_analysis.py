from __future__ import annotations

import pandas as pd
from helpers import envelope

from health_mcp import analysis as A


def test_sleep_training_correlation_lag_one_uses_the_next_night():
    volume = {"2026-01-01": 100.0, "2026-01-03": 300.0, "2026-01-05": 500.0}
    sleep = {"2026-01-02": 7.0, "2026-01-04": 8.0, "2026-01-06": 9.0}
    out = A.sleep_training_corr(sleep, volume, 1, {"start": "2026-01-01", "end": "2026-01-06"})
    assert out["n"] == 3
    assert out["lag_days"] == 1
    assert out["r"] == 1.0
    assert out["definition"] == "lifting volume on D vs sleep on D+1"
    assert out["period"] == {"start": "2026-01-01", "end": "2026-01-06"}
    assert "positive" in out["interpretation"]


def test_sleep_training_correlation_requires_three_overlapping_days():
    out = A.sleep_training_corr({"2026-01-02": 7.0}, {"2026-01-01": 100.0}, 1)
    assert out["n"] == 1
    assert "error" in out


def test_sleep_training_correlation_handles_zero_variance():
    volume = {"2026-01-01": 100.0, "2026-01-02": 100.0, "2026-01-03": 100.0}
    sleep = {"2026-01-02": 7.0, "2026-01-03": 8.0, "2026-01-04": 9.0}
    out = A.sleep_training_corr(sleep, volume, 1)
    assert "error" in out


def test_consistency_reports_days_and_percentages():
    out = A.consistency(10, {"weight": 5, "sleep": 8})
    assert out == {
        "days": 10,
        "weight_days": 5,
        "weight_pct": 50.0,
        "sleep_days": 8,
        "sleep_pct": 80.0,
    }


def test_strong_summary_marks_an_empty_period():
    out = A.strong_summary(envelope(sessions=0, sets=0, volume_kg=0.0, volume_t=0.0, hours=0.0))
    assert out["sessions"] == 0
    assert out["note"] == "no data in this period"


def test_strong_series_caps_points_without_losing_first_and_last():
    items = [
        {"bucket_start": f"2026-01-{day:02d}", "value": float(day), "groups": None}
        for day in range(1, 31)
    ]
    out = A.strong_series(envelope(bucket="day", group_by=None, count=30, items=items), 10)
    assert out["total_points"] == 30
    assert out["truncated"] is True
    assert len(out["points"]) == 10
    assert out["points"][0]["bucket_start"] == "2026-01-01"


def test_strong_breakdown_computes_share_of_volume():
    payload = envelope(
        count=2,
        items=[
            {"key": "legs", "sessions": 1, "sets": 2, "volume_kg": 300.0},
            {"key": "chest", "sessions": 1, "sets": 2, "volume_kg": 100.0},
        ],
    )
    out = A.strong_breakdown(payload, "muscle")
    assert out["items"][0]["share_pct"] == 75.0
    assert out["items"][1]["share_pct"] == 25.0


def test_workload_includes_an_intersecting_midweek_bucket_and_flags_it_incomplete():
    series = {
        "items": [
            {"bucket_start": "2026-10-05", "value": 100.0},
            {"bucket_start": "2026-10-12", "value": 100.0},
            {"bucket_start": "2026-10-19", "value": 100.0},
            {"bucket_start": "2026-10-26", "value": 100.0},
            {"bucket_start": "2026-11-02", "value": 140.0},
        ]
    }
    out = A.workload(series, "2026-11-03", "2026-11-05")
    assert [row["week_start"] for row in out["weeks"]] == ["2026-11-02"]
    row = out["weeks"][0]
    assert row["complete"] is False
    assert row["flag"] == "incomplete"
    assert row["baseline_4w"] == 100.0
    assert row["acwr"] == 1.4


def test_workload_keeps_full_week_flags_for_a_complete_monday_to_sunday_range():
    series = {
        "items": [
            {"bucket_start": "2026-10-05", "value": 100.0},
            {"bucket_start": "2026-10-12", "value": 100.0},
            {"bucket_start": "2026-10-19", "value": 100.0},
            {"bucket_start": "2026-10-26", "value": 100.0},
            {"bucket_start": "2026-11-02", "value": 140.0},
        ]
    }
    out = A.workload(series, "2026-11-02", "2026-11-08")
    assert out["weeks"][0]["complete"] is True
    assert out["weeks"][0]["flag"] == "spike"


def test_medicine_impact_exposure_follows_the_covered_days():
    doses = [
        {
            "date": "2026-11-20",
            "kind": "medication",
            "substance": "example-med",
            "end_date": "2026-11-23",
            "every_days": 1,
        }
    ]
    series = {
        "sleep_hours": {
            "2026-11-20": 7.0,
            "2026-11-21": 7.5,
            "2026-11-22": 8.0,
            "2026-11-23": 6.5,
            "2026-11-24": 8.5,
            "2026-11-25": 9.0,
            "2026-11-26": 7.2,
        }
    }
    out = A.medicine_impact(doses, series, "2026-11-20", "2026-11-26")
    entry = out["subjects"][0]
    assert entry["days_with"] == 4
    assert entry["metrics"]["sleep_hours"]["n_with"] == 4
    assert entry["metrics"]["sleep_hours"]["n_without"] == 3


def test_weight_stats_collapses_repeated_samples_per_day():
    df = pd.DataFrame(
        {
            "date": ["2026-11-01", "2026-11-01", "2026-11-02", "2026-11-02", "2026-11-02"],
            "_local_date": pd.to_datetime(
                ["2026-11-01", "2026-11-01", "2026-11-02", "2026-11-02", "2026-11-02"]
            ),
            "weight_kg": [80.0, 80.4, 80.4, 80.8, 80.6],
        }
    )
    out = A.weight_stats(df)
    assert out["points"] == 2
    assert out["samples"] == 5
    assert out["samples_collapsed"] == 3
    assert out["dates"] == ["2026-11-01", "2026-11-02"]
    assert out["values"] == [80.4, 80.6]


def test_activity_stats_reports_minutes_distance_and_floors():
    df = pd.DataFrame(
        {
            "date": ["2026-11-01", "2026-11-02"],
            "_local_date": pd.to_datetime(["2026-11-01", "2026-11-02"]),
            "steps": [10000, 5000],
            "active_minutes": [40, 20],
            "sedentary_minutes": [600, 700],
            "distance_meters": [8000.0, 4000.0],
            "floors_climbed": [10, 4],
        }
    )
    out = A.activity_stats(df)
    assert out["total_active_minutes"] == 60.0
    assert out["avg_active_minutes"] == 30.0
    assert out["total_distance_km"] == 12.0
    assert out["avg_distance_km"] == 6.0
    assert out["total_floors"] == 14.0
    assert out["avg_sedentary_minutes"] == 650.0


def test_body_summary_states_that_static_fields_carry_no_date():
    out = A.body_summary(
        {"slow_changing": {"weight_kg": 80.0, "height_cm": 180}, "latest": {}, "source": {}}
    )
    assert out["static"]["weight_kg"] == 80.0
    assert out["static_measured_at"] is None
    assert "get_weight_trend" in out["static_dating"]


def test_muscle_breakdown_flags_summed_sessions():
    payload = {
        "items": [
            {"key": "legs", "sessions": 11, "sets": 40, "volume_kg": 800.0},
            {"key": "core", "sessions": 22, "sets": 10, "volume_kg": 200.0},
        ]
    }
    out = A.strong_breakdown(payload, "muscle")
    assert out["sessions_are_summed_per_exercise"] is True
    assert "compare groups by volume_kg" in out["note"]
    assert A.strong_breakdown(payload, "exercise").get("sessions_are_summed_per_exercise") is None


def test_weekly_volume_marks_weeks_clipped_by_the_requested_range():
    weekly = {
        "items": [
            {"bucket_start": "2026-10-26", "value": 100.0},
            {"bucket_start": "2026-11-02", "value": 200.0},
        ]
    }
    summary = {"volume_kg": 300.0, "sessions": 2, "sets": 10, "hours": 2}
    out = A.strong_summary(summary, weekly, start_date="2026-10-28", end_date="2026-11-05")
    rows = out["weekly_volume"]
    assert [row["partial"] for row in rows] == [True, True]
    assert "partial marks a week clipped" in out["weekly_partial_note"]
    full = A.strong_summary(summary, weekly, start_date="2026-10-26", end_date="2026-11-08")
    assert [row["partial"] for row in full["weekly_volume"]] == [False, False]
    assert "weekly_partial_note" not in full


def test_duplicate_workouts_from_two_devices_collapse():
    df = pd.DataFrame(
        {
            "start_time": [
                "2026-10-20T16:30:21+02:00",
                "2026-10-20T16:30:21+02:00",
                "2026-10-22T14:00:00+02:00",
                "2026-10-23T14:00:30+02:00",
            ],
            "duration_seconds": [3645, 3645, 3000, 2400],
            "type": ["strength_training", "strength_training", "walking", "walking"],
        }
    )
    deduped, collapsed = A.dedupe_workouts(df)
    assert collapsed == 1
    assert len(deduped) == 3
    stats = A.workout_stats(df, "Europe/Berlin")
    assert stats["count"] == 3
    assert stats["duplicates_collapsed"] == 1
    assert stats["by_type"] == {"walking": 2, "strength_training": 1}


def _panel(day: str, systolic: float, context: dict | None) -> dict:
    panel = {
        "at": f"{day}T08:00:00Z",
        "components": [
            {"metric": "systolic_bp", "value": systolic},
            {"metric": "diastolic_bp", "value": 78},
        ],
    }
    if context is not None:
        panel["context"] = context
    return panel


def test_a_window_with_two_postures_reports_the_mix_not_one_of_them():
    panels = [
        _panel("2026-01-01", 122.0, {"posture": "sitting"}),
        _panel("2026-01-01", 130.0, {"posture": "standing"}),
        _panel("2026-01-02", 124.0, {"posture": "sitting"}),
    ]

    out = A.blood_pressure(panels, "UTC", "2026-01-01", "2026-01-02")

    assert out["context"]["postures"] == {"sitting": 2, "standing": 1}
    assert out["context"]["without_context"] == 0
    assert out["context"]["mixed_posture_days"] == ["2026-01-01"]
    # Nothing is filtered or averaged by posture: the readings stay as recorded.
    assert out["readings"] == 3
    assert out["first"]["context"] == {"posture": "sitting"}


def test_a_window_with_no_context_says_so_rather_than_reading_as_comparable():
    out = A.blood_pressure([_panel("2026-01-01", 122.0, None)], "UTC", "2026-01-01", "2026-01-01")

    assert out["context"] == {"postures": {}, "without_context": 1, "mixed_posture_days": []}
    assert "context" not in out["first"]
