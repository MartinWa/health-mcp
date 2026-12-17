"""The health-info context blocks: one switch each, one `include=`, one shape and one deadline."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from helpers import make_settings, owner, records_envelope, records_source, write_settings

from health_mcp.analysis import memory_head, memory_order
from health_mcp.config import CONTEXT_BLOCKS, load_settings
from health_mcp.server import (
    CONSTRAINT_BLOCKS,
    PROFILE_TEXT_LIMIT,
    compose_checkin,
    compose_profile,
    compose_readiness,
    compose_status,
    create_server,
)
from health_mcp.sibling import SiblingClient
from health_mcp.sources.records import RecordsSource
from health_mcp.store import CacheStore

pytestmark = pytest.mark.django_db

SUMMARY: dict[str, Any] = {
    "summary": {
        "goals": [{"id": 1, "metric": "body_weight", "status": "active"}],
        "constraints": {
            "allergies": [{"substance": "penicillin", "severity": "severe"}],
            "injuries": [{"area": "knee", "limits": [{"kind": "avoid", "pattern": "lunge"}]}],
            "conditions": [{"name": "asthma"}],
        },
        "memory": {"pinned": 1, "open_follow_ups": 1},
        "missing": [],
    }
}
ALLERGY: dict[str, Any] = {
    "id": 3,
    "substance": "penicillin",
    "type": "medication",
    "severity": "severe",
    "criticality": "high",
    "reaction": "rash",
    "note": None,
}
MEMORY: dict[str, Any] = {
    "id": 7,
    "kind": "observation",
    "subject": "left-knee",
    "statement": "flares after lunges",
    "observed_at": "2026-01-02T09:00:00Z",
    "due_at": None,
    "valid_until": None,
    "pinned": True,
    "importance": 1,
    "status": "active",
    "corrects_id": None,
    "tags": ["knee"],
}
# The page health-info serves, in the types its own `EnvironmentOut` publishes: the enums
# are its registry's words and `cooks_for` a count, not free text.
ENVIRONMENT: dict[str, Any] = {
    "state": "present",
    "gym_access": "full",
    "equipment": ["barbell", "rack"],
    "work_pattern": "shift",
    "work_load": "moderate",
    "cooks_for": 2,
    "cooking_facilities": "full",
    "notes": None,
    "country": "DE",
    "region": "Berlin",
    "urban_rural": "urban",
    "tobacco": "never",
    "alcohol_units": "3",
}


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def watched(calls: list[str], path: str, body: Any) -> Any:
    """A route that records that it was read, so a gated block can prove it was not."""

    def handler(request: httpx.Request) -> Any:
        calls.append(path)
        return body

    return handler


def profile_source(tmp_path, calls: list[str], **overrides: Any) -> RecordsSource:
    routes: dict[str, Any] = {
        "summary": watched(calls, "summary", SUMMARY),
        "environment": watched(calls, "environment", {"environment": ENVIRONMENT}),
        "allergies": watched(calls, "allergies", [ALLERGY]),
        "injuries": watched(calls, "injuries", []),
        "conditions": watched(calls, "conditions", []),
        "memory": watched(calls, "memory", [MEMORY]),
    }
    routes.update(overrides)
    return records_source(tmp_path, routes)


def registry_source(tmp_path, settings: Any) -> Any:
    """A real Open Wearables source, with the two reads that need a network stubbed out."""
    from health_mcp import sources as registry

    openwearables = registry.get("openwearables").build(settings, CacheStore(tmp_path / "cache"))
    openwearables.recovery_days = async_return(({}, False))  # type: ignore[method-assign]
    openwearables.sleep_hours_with_truncation = async_return(({}, False))  # type: ignore[method-assign]
    return openwearables


def document(tmp_path, monkeypatch, payload: dict[str, Any]):
    monkeypatch.chdir(tmp_path)
    write_settings(payload)
    return load_settings(owner())


# -- include= ------------------------------------------------------------


def test_context_is_fetched_however_narrow_the_include(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)

    out = run(compose_profile({"records": profile_source(tmp_path, calls)}, settings, ["memory"]))

    assert calls == ["summary", "memory"]
    assert out["context"]["available"] is True
    assert "environment" not in out
    assert out["included"] == ["context", "memory"]


def test_included_names_the_blocks_that_answered(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)

    out = run(compose_profile({"records": profile_source(tmp_path, calls)}, settings))

    assert out["included"] == [
        "context",
        "environment",
        "allergies",
        "injuries",
        "conditions",
        "memory",
    ]


def test_domains_reaches_context_unchanged(tmp_path):
    """The owner's answer to a domain stores no row, so this block is the only readback.

    `/summary` is spread into `context` whole, and a narrowing of that spread would drop the
    one place "asked, and there are none" is distinguishable from "never asked".
    """
    calls: list[str] = []
    domains: list[dict[str, Any]] = [
        {"domain": "injuries", "state": "none", "updated_at": "2026-01-02T09:00:00Z"},
        {"domain": "symptoms", "state": "unknown", "updated_at": None},
    ]
    summary = {"summary": {**SUMMARY["summary"], "domains": domains}}
    settings = make_settings(tmp_path)

    out = run(
        compose_profile(
            {
                "records": profile_source(
                    tmp_path, calls, summary=watched(calls, "summary", summary)
                )
            },
            settings,
        )
    )

    assert out["context"]["domains"] == domains
    assert "domains" not in out, "domains belongs beside the other blocks, not at the top"


def test_an_unknown_include_name_is_refused_with_the_valid_ones(tmp_path):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    calls: list[str] = []
    mcp = create_server(
        make_settings(tmp_path, records_api_url="https://records.test", records_api_token="t"),
        sources={"records": profile_source(tmp_path, calls)},
    )

    async def go() -> None:
        async with Client(mcp) as client:
            await client.call_tool("get_profile", {"include": ["everything"]})

    with pytest.raises(ToolError) as refused:
        run(go())
    assert "constraints" in str(refused.value)


# -- one shape, and `state` inside it ------------------------------------


def test_a_served_constraint_block_leaves_no_second_copy_under_context(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)

    out = run(compose_profile({"records": profile_source(tmp_path, calls)}, settings))

    assert out["allergies"]["rows"][0]["reaction"] == "rash"
    assert "allergies" not in out["context"]["constraints"]
    # The injuries read came back empty, so its `/summary` copy stays rather than vanish.
    assert "injuries" in out["context"]["constraints"]


def test_an_empty_block_says_none_rather_than_nothing(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)

    out = run(compose_profile({"records": profile_source(tmp_path, calls)}, settings))

    assert out["injuries"] == {"available": True, "state": "none", "rows": []}


def test_a_block_the_owner_never_filled_costs_no_request(tmp_path):
    calls: list[str] = []
    summary = {**SUMMARY["summary"], "missing": ["environment"]}
    settings = make_settings(tmp_path)
    source = profile_source(
        tmp_path, calls, summary=watched(calls, "summary", {"summary": summary})
    )

    out = run(compose_profile({"records": source}, settings))

    assert out["environment"] == {"available": False, "reason": "unfilled"}
    assert "environment" not in calls
    assert "environment" not in out["included"]


def test_a_domain_the_owner_switched_off_says_disabled_and_reads_nothing(tmp_path):
    """`enabled` is published per domain, and a switched-off one leaves `missing`."""
    calls: list[str] = []
    summary = {
        **SUMMARY["summary"],
        "domains": [
            {"domain": "memory", "state": "unknown", "enabled": False, "updated_at": None},
        ],
    }
    settings = make_settings(tmp_path)
    source = profile_source(
        tmp_path, calls, summary=watched(calls, "summary", {"summary": summary})
    )

    out = run(compose_profile({"records": source}, settings))

    assert out["memory"] == {"available": False, "reason": "disabled"}
    assert "memory" not in calls
    assert "memory" not in out["included"]


def test_a_switched_off_block_says_disabled_and_reads_nothing(tmp_path, monkeypatch):
    calls: list[str] = []
    settings = document(
        tmp_path,
        monkeypatch,
        {
            "sources": {"records": {"url": "https://records.test"}},
            "context": {"disabled": ["memory"]},
        },
    )

    out = run(compose_profile({"records": profile_source(tmp_path, calls)}, settings))

    assert out["memory"] == {"available": False, "reason": "disabled"}
    assert "memory" not in calls


def test_health_info_switched_off_on_the_sources_page_says_disabled_and_reads_nothing(
    tmp_path, monkeypatch
):
    """A source the document switches off is not built, so its absence must not read as unset."""
    settings = document(
        tmp_path,
        monkeypatch,
        {"sources": {"records": {"url": "https://records.test", "enabled": False}}},
    )

    out = run(compose_profile({}, settings))
    daily = run(compose_checkin({}, "2026-01-05", settings))

    assert out["context"]["reason"] == "disabled"
    assert out["environment"] == {"available": False, "reason": "disabled"}
    assert out["allergies"] == {"available": False, "reason": "disabled"}
    assert daily["subjective"] == {"available": False, "reason": "disabled"}


def test_an_unconfigured_source_says_so_on_every_block(tmp_path):
    out = run(compose_profile({}, make_settings(tmp_path)))

    assert out["context"]["available"] is False
    assert out["context"]["reason"] == "unconfigured"
    assert out["allergies"] == {"available": False, "reason": "unconfigured"}
    assert out["included"] == []


def test_a_failed_summary_stops_every_other_call(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)
    source = profile_source(
        tmp_path, calls, summary=watched(calls, "summary", httpx.Response(503, json={}))
    )

    out = run(compose_profile({"records": source}, settings))

    assert set(calls) == {"summary"}
    assert out["context"]["reason"] == "unavailable"
    assert out["memory"]["reason"] == "unavailable"
    assert out["memory"]["error"] == out["context"]["error"]


def test_a_capped_block_names_its_own_cut_and_not_the_upstream_ceiling(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)
    rows = [{**ALLERGY, "id": index} for index in range(9)]

    source = profile_source(tmp_path, calls, allergies=rows)
    out = run(compose_profile({"records": source}, settings))

    assert len(out["allergies"]["rows"]) == 7
    assert out["allergies"]["capped"] == {"allergies": 7}
    assert "fetch_truncated" not in out["allergies"]


# -- the one deadline ----------------------------------------------------


class AnswerThenHang(httpx.AsyncBaseTransport):
    """`/summary` answers at once; every other route sleeps its whole grant, then times out."""

    def __init__(self) -> None:
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if request.url.path.endswith("/summary"):
            return httpx.Response(200, json={**records_envelope(), **SUMMARY})
        granted = request.extensions.get("timeout") or {}
        await asyncio.sleep(float(granted.get("read") or 0.0))
        raise httpx.ReadTimeout("the source did not answer in time", request=request)


def test_one_deadline_bounds_the_whole_composite(tmp_path):
    """The client keeps its own 25 s clock, so only a shared budget can end this quickly."""
    transport = AnswerThenHang()
    settings = make_settings(
        tmp_path,
        records_api_url="https://records.test",
        records_api_token="t",
        sibling_deadline=0.2,
    )
    source = RecordsSource(
        settings,
        CacheStore(tmp_path / "cache"),
        client=SiblingClient(
            "records",
            "https://records.test",
            "t",
            transport=transport,
            timeout=25.0,
            deadline=25.0,
            backoff=0,
            max_retries=0,
        ),
    )

    started = time.perf_counter()
    out = run(compose_profile({"records": source}, settings))
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0
    assert out["context"]["available"] is True
    assert out["environment"]["reason"] == "unavailable"
    assert out["memory"]["reason"] == "unavailable"


# -- check-ins -----------------------------------------------------------


def test_a_checkin_carries_its_scale_and_leaves_a_null_field_null(tmp_path):
    calls: list[str] = []
    rows = [{"at": "2026-01-05T07:00:00Z", "energy": 3, "mood": None, "soreness": 5}]
    settings = make_settings(tmp_path)
    source = records_source(tmp_path, {"checkins": watched(calls, "checkins", rows)})

    out = run(compose_checkin({"records": source}, "2026-01-05", settings))

    assert out["subjective"]["available"] is True
    assert out["subjective"]["state"] == "present"
    assert out["subjective"]["energy"] == 3
    assert out["subjective"]["mood"] is None
    assert out["subjective"]["scale"] == "1-5"


def test_a_day_without_a_checkin_is_absent_never_zeroed(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)
    source = records_source(tmp_path, {"checkins": watched(calls, "checkins", [])})

    out = run(compose_checkin({"records": source}, "2026-01-05", settings))

    assert out["subjective"]["state"] == "none"
    assert out["subjective"]["soreness"] is None


def test_a_failed_checkin_read_names_the_collection_it_needed(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)
    source = records_source(
        tmp_path, {"checkins": watched(calls, "checkins", httpx.Response(503, json={}))}
    )

    out = run(compose_checkin({"records": source}, "2026-01-05", settings))

    assert out["subjective"]["reason"] == "unavailable"
    assert "records.checkins" in out["missing"]


def test_a_switched_off_checkin_block_reads_nothing(tmp_path, monkeypatch):
    calls: list[str] = []
    settings = document(
        tmp_path,
        monkeypatch,
        {
            "sources": {"records": {"url": "https://records.test"}},
            "context": {"disabled": ["checkins"]},
        },
    )
    source = records_source(tmp_path, {"checkins": watched(calls, "checkins", [])})

    out = run(compose_checkin({"records": source}, "2026-01-05", settings))

    assert out["subjective"]["reason"] == "disabled"
    assert calls == []


def test_a_checkin_after_midnight_utc_is_asked_for_on_the_local_day(tmp_path):
    """23:30 UTC on the 5th is the 6th in Berlin, so the daily tool's `date` follows the zone."""
    calls: list[str] = []
    rows = [{"at": "2026-01-05T23:30:00Z", "energy": 4}]
    settings = make_settings(tmp_path)
    source = records_source(tmp_path, {"checkins": watched(calls, "checkins", rows)})

    before = run(compose_checkin({"records": source}, "2026-01-05", settings))
    after = run(compose_checkin({"records": source}, "2026-01-06", settings))

    assert before["subjective"]["state"] == "none"
    assert before["subjective"]["energy"] is None
    assert after["subjective"]["state"] == "present"
    assert after["subjective"]["energy"] == 4


def test_two_checkins_on_one_day_keep_the_newest_not_the_first(tmp_path):
    calls: list[str] = []
    rows = [
        {"at": "2026-01-05T07:00:00Z", "energy": 1},
        {"at": "2026-01-05T20:00:00Z", "energy": 5},
    ]
    settings = make_settings(tmp_path)
    source = records_source(tmp_path, {"checkins": watched(calls, "checkins", rows)})

    out = run(compose_checkin({"records": source}, "2026-01-05", settings))

    assert out["subjective"]["energy"] == 5


def async_return(value: Any) -> Any:
    async def accessor(*args: Any, **kwargs: Any) -> Any:
        return value

    return accessor


def test_readiness_carries_the_subjective_column_beside_the_measured_one(tmp_path):
    from helpers import all_settings

    calls: list[str] = []
    rows = [
        {"at": "2026-01-05T07:00:00Z", "energy": 2, "soreness": 4},
        {"at": "2026-01-07T07:00:00Z", "energy": 5, "soreness": 1},
    ]
    settings = all_settings(tmp_path)
    sources: dict[str, Any] = {
        "records": records_source(tmp_path, {"checkins": watched(calls, "checkins", rows)}),
        "openwearables": registry_source(tmp_path, settings),
    }

    out = run(compose_readiness(sources, "2026-01-05", "2026-01-07", settings))

    by_day = {day["date"]: day for day in out["days"]}
    assert by_day["2026-01-05"]["subjective"]["soreness"] == 4
    assert by_day["2026-01-06"]["subjective"] is None
    assert by_day["2026-01-05"]["subjective"]["scale"] == "1-5"
    assert out["checkins"]["scale"] == "1-5"


# -- status --------------------------------------------------------------


def test_status_names_a_switched_off_block_at_the_top_level(tmp_path, monkeypatch):
    settings = document(
        tmp_path,
        monkeypatch,
        {
            "sources": {"records": {"url": "https://records.test"}},
            "context": {"disabled": ["memory", "checkins"]},
        },
    )

    out = run(
        compose_status(
            {}, CacheStore(tmp_path / "cache"), settings, 0, {"records": "not configured"}
        )
    )

    assert out["disabled_blocks"] == ["memory", "checkins"]
    # `context` stays the health-info gap block it already was.
    assert out["context"] is None


def test_every_unavailable_block_carries_a_reason(tmp_path, monkeypatch):
    calls: list[str] = []
    settings = document(
        tmp_path,
        monkeypatch,
        {
            "sources": {"records": {"url": "https://records.test"}},
            "context": {"disabled": list(CONTEXT_BLOCKS)},
        },
    )

    out = run(compose_profile({"records": profile_source(tmp_path, calls)}, settings))
    checkin = run(
        compose_checkin({"records": profile_source(tmp_path, [])}, "2026-01-05", settings)
    )

    blocks = {
        key: value for key, value in out.items() if isinstance(value, dict) and "available" in value
    }
    blocks["subjective"] = checkin["subjective"]
    for name, block in blocks.items():
        if not block["available"]:
            assert block.get("reason"), name
    assert calls == ["summary"]


# -- the memory read -----------------------------------------------------


def test_memory_order_is_pinned_then_due_then_newest_with_importance_inside(tmp_path):
    rows = [
        {"id": 1, "observed_at": "2026-01-01", "importance": 1},
        {"id": 2, "observed_at": "2026-03-01", "importance": 3, "pinned": True},
        {
            "id": 3,
            "observed_at": "2026-02-01",
            "importance": 2,
            "kind": "follow_up",
            "due_at": "2026-04-01",
            "status": "active",
        },
        {"id": 4, "observed_at": "2026-05-01", "importance": 5},
        {"id": 5, "observed_at": "2026-01-15", "importance": 2},
    ]

    assert [row["id"] for row in memory_order(rows)] == [2, 3, 4, 5, 1]


def test_memory_order_reads_a_stamp_as_the_instant_it_names_not_as_text():
    """`Z` sorts after `.`, and an offset sorts by wall clock: text order gets both wrong."""
    rows = [
        {"id": 1, "observed_at": "2026-01-02T09:00:00.500Z"},
        {"id": 2, "observed_at": "2026-01-02T09:00:00Z"},
        {"id": 3, "observed_at": "2026-01-02T10:00:00+05:00"},
    ]

    assert [row["id"] for row in memory_order(rows)] == [1, 2, 3]


def test_the_head_keeps_the_order_it_reserved_its_slots_from(tmp_path):
    rows = [
        {"id": 1, "observed_at": "2026-01-01", "pinned": True},
        {"id": 2, "observed_at": "2026-03-01", "pinned": True},
        {
            "id": 3,
            "observed_at": "2026-02-01",
            "kind": "follow_up",
            "due_at": "2026-04-01",
            "status": "active",
        },
    ]

    head = memory_head(rows, 3)

    assert [row["id"] for row in head] == [row["id"] for row in memory_order(rows)]


def test_the_profile_block_reserves_a_slot_for_the_pinned_row_and_the_follow_up(tmp_path):
    rows = [
        {"id": index, "observed_at": f"2026-01-{index:02d}", "importance": 1}
        for index in range(1, 9)
    ]
    rows.append({"id": 9, "observed_at": "2024-01-01", "pinned": True, "importance": 3})
    rows.append(
        {
            "id": 10,
            "observed_at": "2024-01-01",
            "kind": "follow_up",
            "due_at": "2026-09-01",
            "status": "active",
        }
    )

    head = memory_head(rows, 6)

    assert len(head) == 6
    assert head[0]["id"] == 9
    assert head[1]["id"] == 10
    # A reserved row is served once: a duplicate would waste a slot and inflate `count`.
    assert len({row["id"] for row in head}) == len(head)


def test_get_memory_filters_on_the_window_it_read_and_says_what_it_held(tmp_path):
    calls: list[str] = []
    rows = [
        {**MEMORY, "id": 1, "subject": "left-knee", "statement": "flares after lunges"},
        {**MEMORY, "id": 2, "subject": "right-shoulder", "statement": "no overhead press"},
        {**MEMORY, "id": 3, "subject": "sleep", "statement": "knee strap helps", "pinned": False},
    ]
    source = records_source(tmp_path, {"memory": watched(calls, "memory", rows)})

    out = run(source.get_memory(subject="Left Knee"))

    assert [row["id"] for row in out["rows"]] == [1]
    assert out["window_count"] == 3
    assert out["count"] == 1
    assert out["available"] is True

    found = run(source.get_memory(contains="knee"))
    assert [row["id"] for row in found["rows"]] == [1, 3]

    missed = run(source.get_memory(subject="elbow"))
    assert missed["count"] == 0
    assert missed["window_count"] == 3
    assert "match these filters" in missed["note"]


def test_get_memory_caps_below_the_tool_row_ceiling(tmp_path):
    calls: list[str] = []
    rows = [{**MEMORY, "id": index} for index in range(30)]
    source = records_source(tmp_path, {"memory": watched(calls, "memory", rows)})

    out = run(source.get_memory(limit=500))

    assert out["count"] == 25
    assert out["truncated"] is True
    assert out["window_count"] == 30


def test_get_memory_separates_our_cap_from_upstreams_page_ceiling(tmp_path):
    calls: list[str] = []
    rows = [{**MEMORY, "id": index} for index in range(30)]

    def endless(request: httpx.Request) -> dict[str, Any]:
        calls.append("memory")
        offset = int(request.url.params.get("offset", 0))
        page = [rows[(offset + step) % len(rows)] for step in range(5)]
        return {"items": page, "count": 500, "has_more": True}

    source = records_source(tmp_path, {"memory": endless})

    out = run(source.get_memory())

    assert out["count"] == 25
    assert out["truncated"] is True
    assert out["fetch_truncated"] is True
    assert len(calls) > 1


def test_get_memory_shows_importance_and_a_correction_chain(tmp_path):
    calls: list[str] = []
    rows = [{**MEMORY, "id": 4, "importance": 2, "corrects_id": 2, "valid_until": "2026-12-31"}]
    source = records_source(tmp_path, {"memory": watched(calls, "memory", rows)})

    row = run(source.get_memory())["rows"][0]

    assert row["importance"] == 2
    assert row["corrects_id"] == 2
    assert row["valid_until"] == "2026-12-31"
    assert "tags" not in row


def test_a_lookup_that_matches_nothing_is_an_answer_not_an_error(tmp_path):
    calls: list[str] = []
    source = records_source(tmp_path, {"memory": watched(calls, "memory", [])})

    out = run(source.get_memory(subject="elbow"))

    assert out["available"] is True
    assert out["rows"] == []
    assert out["window_count"] == 0
    assert "no memory rows" in out["note"]


def test_get_memory_refuses_a_window_that_ends_before_it_starts(tmp_path):
    """A caller's own argument error is not the source being down, so it never leaves here."""
    calls: list[str] = []
    source = records_source(tmp_path, {"memory": watched(calls, "memory", [])})

    out = run(source.get_memory(start_date="2026-02-01", end_date="2026-01-01"))

    assert "after end_date" in out["error"]
    assert calls == []


def test_get_memory_with_a_subject_that_slugs_to_nothing_matches_no_row(tmp_path):
    calls: list[str] = []
    rows = [
        {**MEMORY, "id": 1, "subject": None},
        {**MEMORY, "id": 2, "subject": "left-knee"},
    ]
    source = records_source(tmp_path, {"memory": watched(calls, "memory", rows)})

    out = run(source.get_memory(subject="---"))

    assert out["count"] == 0
    assert out["window_count"] == 2


def test_get_memory_with_the_block_off_reads_nothing(tmp_path, monkeypatch):
    calls: list[str] = []
    settings = document(
        tmp_path,
        monkeypatch,
        {
            "sources": {"records": {"url": "https://records.test"}},
            "context": {"disabled": ["memory"]},
        },
    )
    source = records_source(
        tmp_path, {"memory": watched(calls, "memory", [MEMORY])}, settings=settings
    )

    out = run(source.get_memory())

    assert out["reason"] == "disabled"
    assert calls == []


def test_get_memory_answers_through_the_server_including_a_refused_window(tmp_path):
    """The tool a caller actually reaches: one lookup and one argument error, both readable."""
    from fastmcp import Client

    calls: list[str] = []
    mcp = create_server(
        make_settings(tmp_path, records_api_url="https://records.test", records_api_token="t"),
        sources={
            "records": records_source(tmp_path, {"memory": watched(calls, "memory", [MEMORY])})
        },
    )

    async def go() -> tuple[Any, Any]:
        async with Client(mcp) as client:
            found = await client.call_tool("get_memory", {"subject": "left-knee"})
            refused = await client.call_tool(
                "get_memory", {"start_date": "2026-02-01", "end_date": "2026-01-01"}
            )
            return found, refused

    found, refused = run(go())

    assert found.data["count"] == 1
    assert "after end_date" in refused.data["error"]


def test_the_memory_tool_is_registered_for_both_roles(tmp_path):
    from health_mcp.tools import names

    listed = names(None, all_sources=True)
    assert "get_memory" in listed
    assert "get_memory" in names(None, agent="health", all_sources=True)
    assert "get_memory" in names(None, agent="health-coach", all_sources=True)


def test_a_checkin_stamp_resolves_to_the_local_day_not_the_utc_one(tmp_path):
    """23:30 UTC on the 5th is the 6th in Berlin, so the column lands there and not before."""
    calls: list[str] = []
    rows = [{"at": "2026-01-05T23:30:00Z", "energy": 4}]
    settings = make_settings(
        tmp_path, ow_api_key="ow-key", ow_user_id="user-1", ow_base_url="https://ow.test"
    )
    records = records_source(tmp_path, {"checkins": watched(calls, "checkins", rows)})
    openwearables = registry_source(tmp_path, settings)

    out = run(
        compose_readiness(
            {"records": records, "openwearables": openwearables},
            "2026-01-05",
            "2026-01-06",
            settings,
        )
    )

    by_day = {day["date"]: day for day in out["days"]}
    assert by_day["2026-01-05"]["subjective"] is None
    assert by_day["2026-01-06"]["subjective"]["energy"] == 4


def test_readiness_says_none_when_every_checkin_it_read_lands_outside_the_window(tmp_path):
    """The read is widened a day either side, so rows in the answer are not rows in the window."""
    calls: list[str] = []
    rows = [{"at": "2026-01-06T07:00:00Z", "energy": 4}]
    settings = make_settings(
        tmp_path, ow_api_key="ow-key", ow_user_id="user-1", ow_base_url="https://ow.test"
    )
    records = records_source(tmp_path, {"checkins": watched(calls, "checkins", rows)})
    openwearables = registry_source(tmp_path, settings)

    out = run(
        compose_readiness(
            {"records": records, "openwearables": openwearables},
            "2026-01-07",
            "2026-01-07",
            settings,
        )
    )

    assert out["checkins"]["state"] == "none"
    assert out["days"][0]["subjective"] is None


def test_the_environment_block_carries_what_the_owner_owns_and_nothing_else(tmp_path):
    calls: list[str] = []
    equipment = [f"item-{index}" for index in range(18)]
    page = {"environment": {**ENVIRONMENT, "equipment": equipment}}
    settings = make_settings(tmp_path)
    source = profile_source(tmp_path, calls, environment=watched(calls, "environment", page))

    out = run(compose_profile({"records": source}, settings, ["environment"]))

    block = out["environment"]
    assert block["gym_access"] == "full"
    assert block["equipment"] == equipment
    assert block["work_pattern"] == "shift"
    assert block["cooks_for"] == 2
    assert block["state"] == "present"
    # The substance and location fields are a privacy call, not an oversight.
    for dropped in ("tobacco", "alcohol_units", "country", "region", "urban_rural"):
        assert dropped not in block


def test_a_page_the_owner_has_not_filled_still_answers_the_block(tmp_path):
    """A page that arrives carrying health-info's own defaults answers a block, not an error.

    Reaching this needs a page the `/summary` `missing` list does not name as unfilled; it
    pins what one looks like when it does arrive.
    """
    unfilled = {
        "environment": {
            "state": "unknown",
            "gym_access": "",
            "equipment": [],
            "work_pattern": "unknown",
            "work_load": "unknown",
            "cooks_for": None,
            "cooking_facilities": "",
            "notes": "",
        }
    }
    calls: list[str] = []
    settings = make_settings(tmp_path)
    source = profile_source(tmp_path, calls, environment=watched(calls, "environment", unfilled))

    out = run(compose_profile({"records": source}, settings, ["environment"]))

    block = out["environment"]
    assert block["available"] is True
    assert block["state"] == "unknown"
    assert block["gym_access"] == ""
    assert block["equipment"] == []
    # `cooks_for` is the one field upstream leaves null: a count nobody gave.
    assert block["cooks_for"] is None


def test_an_environment_the_source_refuses_still_carries_a_reason(tmp_path):
    calls: list[str] = []
    settings = make_settings(tmp_path)
    source = profile_source(
        tmp_path, calls, environment=watched(calls, "environment", httpx.Response(503, json={}))
    )

    out = run(compose_profile({"records": source}, settings, ["context", "environment"]))

    assert out["environment"]["available"] is False
    assert out["environment"]["reason"] == "unavailable"
    assert out["environment"]["error"]
    assert "environment" not in out["included"]


def test_an_environment_page_without_its_block_answers_a_reason_not_seven_nulls(tmp_path):
    """The filled page nests its fields one level down; a page that does not is not served."""
    calls: list[str] = []
    settings = make_settings(tmp_path)
    source = profile_source(tmp_path, calls, environment=watched(calls, "environment", {}))

    out = run(compose_profile({"records": source}, settings, ["context", "environment"]))

    assert out["environment"]["available"] is False
    assert out["environment"]["reason"] == "unavailable"
    assert "gym_access" not in out["environment"]
    assert "environment" not in out["included"]


def test_each_constraint_block_is_switched_on_its_own(tmp_path, monkeypatch):
    calls: list[str] = []
    settings = document(
        tmp_path,
        monkeypatch,
        {
            "sources": {"records": {"url": "https://records.test"}},
            "context": {"disabled": ["allergies"]},
        },
    )
    source = profile_source(
        tmp_path,
        calls,
        injuries=[
            {"id": 1, "area": "knee", "limits": [{"kind": "avoid", "pattern": "lunge"}]},
        ],
    )

    out = run(compose_profile({"records": source}, settings, ["constraints"]))

    assert out["allergies"]["reason"] == "disabled"
    assert out["injuries"]["rows"][0]["limits"][0]["pattern"] == "lunge"
    assert out["conditions"]["state"] == "none"
    assert "allergies" not in calls
    # A switched-off block leaves its `/summary` copy in place, so the state is still told.
    assert out["context"]["constraints"]["allergies"]


def test_the_instructions_name_allergies_and_injury_limits():
    from health_mcp.server import INSTRUCTIONS

    assert "allergies" in INSTRUCTIONS
    assert "injury limits" in INSTRUCTIONS


def maximal(rows: int) -> list[dict[str, Any]]:
    """Rows at the sizes health-info caps them: a 280-character statement, 286-byte injuries."""
    statement = "s" * 280
    return [
        {
            **MEMORY,
            "id": index,
            "subject": "a-subject-of-27-characters-",
            "statement": statement,
            "pinned": index == 0,
        }
        for index in range(rows)
    ]


def test_a_full_profile_stays_under_the_twelve_kilobyte_budget(tmp_path):
    """Every block on, at the row sizes the caps allow: the answer has to stay liftable."""
    import json

    calls: list[str] = []
    settings = make_settings(tmp_path)
    injuries = [
        {"id": index, "area": "knee" * 50, "since": "2026-01-01", "rehab": "x" * 60}
        for index in range(9)
    ]
    source = profile_source(
        tmp_path,
        calls,
        allergies=[{**ALLERGY, "id": index, "note": "n" * 60} for index in range(9)],
        injuries=injuries,
        conditions=[{"id": index, "name": "c" * 80, "note": "n" * 60} for index in range(9)],
        memory=maximal(12),
    )

    out = run(compose_profile({"records": source}, settings))
    size = len(json.dumps(out, default=str).encode())

    assert all(len(out[name]["rows"]) == 7 for name in CONSTRAINT_BLOCKS)
    assert len(out["memory"]["rows"]) == 6
    assert size > 8 * 1024, size
    assert size < 12 * 1024, size


def test_a_long_free_text_field_cannot_take_the_whole_profile_budget(tmp_path):
    """The row caps count rows; a note health-info does not bound is the other axis."""
    calls: list[str] = []
    settings = make_settings(tmp_path)
    source = profile_source(
        tmp_path,
        calls,
        environment={"environment": {**ENVIRONMENT, "notes": "n" * 20000}},
        injuries=[{"id": 1, "area": "knee", "limits": [{"kind": "avoid", "pattern": "p" * 20000}]}],
    )

    out = run(compose_profile({"records": source}, settings))

    assert len(out["environment"]["notes"]) == PROFILE_TEXT_LIMIT
    assert len(out["injuries"]["rows"][0]["limits"][0]["pattern"]) == PROFILE_TEXT_LIMIT


def test_get_memory_filters_on_the_status_a_row_carries(tmp_path):
    """`superseded` rows stay in the list, so a filter is the only way to tell them apart."""
    calls: list[str] = []
    rows = [
        {**MEMORY, "id": 1, "status": "active", "pinned": False},
        {**MEMORY, "id": 2, "status": "superseded", "pinned": False},
        {**MEMORY, "id": 3, "status": "done", "pinned": False},
    ]
    source = records_source(tmp_path, {"memory": watched(calls, "memory", rows)})

    out = run(source.get_memory(status="superseded"))

    assert [row["id"] for row in out["rows"]] == [2]
    assert out["window_count"] == 3
    assert [row["id"] for row in run(source.get_memory(status="ACTIVE"))["rows"]] == [1]

    refused = run(source.get_memory(status="archived"))

    assert "Unknown memory status" in refused["error"]
    assert refused["allowed"] == ["active", "superseded", "done"]
