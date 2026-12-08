"""Writes into health-info: one retry rule, one refusal rule, one call site."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from helpers import make_settings, owner, records_envelope, records_source, write_settings

from health_mcp.config import WRITE_COLLECTIONS, load_settings
from health_mcp.server import create_server, health_info_create_tool
from health_mcp.sibling import SiblingClient

pytestmark = pytest.mark.django_db

REGISTRY = [
    {"code": "body_weight", "unit": "kg", "use": ["log"]},
    {"code": "blood_pressure", "unit": None, "use": ["panel"]},
    {"code": "waist_cm", "unit": "cm", "use": ["log"]},
    {"code": "workout_sessions", "unit": None, "use": ["goal"]},
    {"code": "mood", "unit": None, "use": ["log"]},
]
ROW = {"contract_version": "1.0", "item": {"id": 4}, "warnings": []}


def run(coro):
    return asyncio.run(coro)


def source_with(tmp_path, routes, *, settings=None):
    return records_source(
        tmp_path, {"metrics": REGISTRY, **routes}, settings=settings or make_settings(tmp_path)
    )


def writing_settings(tmp_path, monkeypatch, **extra):
    monkeypatch.chdir(tmp_path)
    document = {
        "writes": {"collections": ["memory", "measurements"]},
        **extra,
    }
    write_settings(document)
    return load_settings(owner())


def registered_tool(settings, source):
    """The one write tool as a client sees it: its parameters and its description."""

    async def go():
        mcp = create_server(settings, sources={"records": source})
        return next(tool for tool in await mcp.list_tools() if tool.name == "health_info_create")

    return run(go())


def post_client(tmp_path, handler, **kwargs):
    return SiblingClient(
        "records",
        "https://records.test",
        "token",
        transport=httpx.MockTransport(handler),
        backoff=0,
        **kwargs,
    )


def test_a_create_sends_the_row_as_json_and_answers_what_was_stored(tmp_path):
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        import json

        seen.append(json.loads(request.content))
        return httpx.Response(
            201, json={"contract_version": "1.0", "item": {"id": 4}}, headers={"location": "x"}
        )

    client = post_client(tmp_path, handler)

    async def go():
        try:
            return await client.post("memory", {"claim": "synthetic"})
        finally:
            await client.aclose()

    payload, location = run(go())
    assert seen == [{"claim": "synthetic"}]
    assert payload["item"] == {"id": 4}
    assert location == "x"


def test_a_500_from_a_write_is_not_retried_but_a_429_is(tmp_path):
    calls: list[int] = []

    def failing(_: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500, json={"error": {"message": "boom"}})

    client = post_client(tmp_path, failing)

    async def go():
        try:
            return await client.post("memory", {})
        finally:
            await client.aclose()

    with pytest.raises(Exception, match="boom"):
        run(go())
    assert len(calls) == 1

    calls.clear()

    def throttled(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(201, json={"contract_version": "1.0", "item": {"id": 1}})

    client = post_client(tmp_path, throttled)

    async def go():
        try:
            return await client.post("memory", {})
        finally:
            await client.aclose()

    assert run(go())[0]["item"] == {"id": 1}
    assert len(calls) == 2


def test_a_422_names_the_fields_and_is_not_a_traceback(tmp_path):
    source = source_with(
        tmp_path,
        {
            "memory": lambda request: httpx.Response(
                422,
                json={
                    "error": {
                        "code": "validation_error",
                        "message": "that row does not validate",
                        "details": ["claim"],
                    }
                },
            )
        },
    )
    out = run(source.create_record("memory", {"cliam": "typo"}))
    assert "does not validate" in out["error"]
    assert "claim" in out["error"]
    assert "validation_error" in out["error"]
    assert out["source"] == "records"


def test_a_unit_mismatch_keeps_its_own_code_in_the_answer(tmp_path):
    source = source_with(
        tmp_path,
        {
            "measurements": lambda request: httpx.Response(
                422,
                json={
                    "error": {
                        "code": "unit_mismatch",
                        "message": "that unit is not the metric's",
                        "details": ["unit"],
                    }
                },
            )
        },
    )
    out = run(source.create_record("measurements", {"metric": "weight", "value": 80.0}))
    assert "unit_mismatch" in out["error"]
    assert ": unit" in out["error"]


def test_a_500_from_the_write_is_answered_once_and_not_retried(tmp_path):
    posts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(500, json={"error": {"code": "boom", "message": "boom"}})

    source = source_with(tmp_path, {"memory": handler})
    out = run(source.create_record("memory", {"claim": "synthetic"}))
    assert "boom" in out["error"]
    assert len(posts) == 1


def test_a_persistent_429_is_retried_bounded_and_resends_the_same_body(tmp_path):
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(429, json={"error": {"code": "throttled", "message": "slow down"}})

    source = source_with(tmp_path, {"memory": handler})
    out = run(source.create_record("memory", {"claim": "synthetic"}))
    assert "slow down" in out["error"]
    assert len(bodies) == 3
    assert len(set(bodies)) == 1
    # Throttled before the view: nothing was stored, so re-sending cannot duplicate the row.
    assert out["outcome"] == "refused"
    assert out["status"] == 429


def test_a_connection_error_on_a_write_is_not_retried(tmp_path):
    attempts = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        raise httpx.ConnectError("connection refused")

    source = source_with(tmp_path, {"memory": handler})
    out = run(source.create_record("memory", {"claim": "synthetic"}))
    assert "may or may not have been stored" in out["error"]
    assert attempts["count"] == 1


def test_a_panel_only_metric_refuses_a_plain_value_row(tmp_path):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(201, json={"contract_version": "1.0", "item": {"id": 2}})

    source = source_with(tmp_path, {"measurements": handler})
    out = run(source.create_record("measurements", {"metric": "bp", "value": 120}))
    assert "not log" in out["error"]
    assert "panel" in out["error"]
    assert sent == []


def test_a_weight_alias_is_written_as_its_registry_code(tmp_path):
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"contract_version": "1.0", "item": {"id": 1}})

    source = source_with(tmp_path, {"measurements": handler})
    out = run(source.create_record("measurements", {"metric": "weight", "value": 80.0}))
    assert "error" not in out
    assert sent == [{"metric": "body_weight", "value": 80.0}]


def test_a_blood_pressure_panel_passes_through_with_its_components(tmp_path):
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"contract_version": "1.0", "item": {"id": 2}})

    source = source_with(tmp_path, {"measurements": handler})
    row = {
        "metric": "bp",
        "components": {"systolic": 120, "diastolic": 78},
        "pulse": 60,
    }
    out = run(source.create_record("measurements", row))
    assert "error" not in out
    assert sent[0]["metric"] == "blood_pressure"
    assert sent[0]["components"] == {"systolic": 120, "diastolic": 78}


def test_a_goal_only_code_is_refused_before_anything_is_sent(tmp_path):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(201, json={"contract_version": "1.0", "item": {"id": 3}})

    source = source_with(tmp_path, {"measurements": handler})
    out = run(source.create_record("measurements", {"metric": "sessions", "value": 3}))
    assert "not log" in out["error"]
    assert sent == []


def test_a_metric_code_the_registry_does_not_list_is_refused_locally(tmp_path):
    source = source_with(tmp_path, {"measurements": lambda request: httpx.Response(500)})
    out = run(source.create_record("measurements", {"metric": "body_fat_pct", "value": 22.0}))
    assert "does not list the metric" in out["error"]
    assert "body_fat_pct" in out["error"]


def test_a_missing_metrics_route_is_named_and_only_measurements_is_refused(tmp_path):
    source = records_source(tmp_path, {"memory": {"item": {"id": 1}}})
    refused = run(source.create_record("measurements", {"metric": "weight", "value": 80.0}))
    assert "does not serve /api/v1/metrics" in refused["error"]
    assert "error" not in run(source.create_record("memory", {"claim": "synthetic"}))


def test_a_registry_entry_this_build_does_not_know_is_reported_not_refused(tmp_path):
    source = source_with(tmp_path, {"health": {"status": "ok", "registry_version": 1}})
    out = run(source.status())
    assert out["metric_registry"]["available"] is True
    assert out["metric_registry"]["codes"] == len(REGISTRY)
    assert out["metric_registry"]["unknown_to_this_build"] == ["mood"]


def test_a_registry_version_change_is_reported_and_survives_a_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first = source_with(tmp_path, {"health": {"status": "ok", "registry_version": 1}})
    assert "registry_changed" not in run(first.status())

    unchanged = source_with(tmp_path, {"health": {"status": "ok", "registry_version": 1}})
    assert "registry_changed" not in run(unchanged.status())

    second = source_with(tmp_path, {"health": {"status": "ok", "registry_version": 2}})
    out = run(second.status())
    assert out["registry_changed"] == {"previous": 1, "current": 2}


def test_an_append_only_upstream_metric_can_be_written(tmp_path):
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"contract_version": "1.0", "item": {"id": 9}})

    source = source_with(tmp_path, {"measurements": handler})
    out = run(source.create_record("measurements", {"metric": "mood", "value": 4}))
    assert "error" not in out
    assert sent == [{"metric": "mood", "value": 4}]


def test_a_create_drops_the_records_cache_so_the_next_read_sees_it(tmp_path):
    reads = {"count": 0}

    def goals(_: httpx.Request) -> list[dict[str, object]]:
        reads["count"] += 1
        return [{"id": reads["count"], "metric": "body_weight", "status": "active"}]

    source = records_source(tmp_path, {"goals": goals, "memory": {"item": {"id": 1}}})

    assert run(source.goals())[0][0]["id"] == 1
    run(source.create_record("memory", {"claim": "synthetic"}))
    assert run(source.goals())[0][0]["id"] == 2


def test_a_lost_write_answer_still_drops_the_cache(tmp_path):
    reads = {"count": 0}

    def adherence(_: httpx.Request) -> dict[str, object]:
        reads["count"] += 1
        return {"taken": reads["count"]}

    def timing_out(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    source = records_source(tmp_path, {"adherence": adherence, "memory": timing_out})

    assert run(source.adherence("2026-01-01", "2026-01-02"))["taken"] == 1
    out = run(source.create_record("memory", {"claim": "synthetic"}))
    assert "may or may not have been stored" in out["error"]
    assert run(source.adherence("2026-01-01", "2026-01-02"))["taken"] == 2


def test_a_cache_that_cannot_be_dropped_does_not_change_the_write_answer(tmp_path, monkeypatch):
    source = records_source(tmp_path, {"memory": {"item": {"id": 7}}})
    called = {"count": 0}

    def broken(_namespace: str):
        called["count"] += 1
        raise PermissionError("the cache directory is not writable")

    monkeypatch.setattr(source.cache, "namespace_dir", broken)
    out = run(source.create_record("memory", {"claim": "synthetic"}))
    assert called["count"] == 1
    assert out["created"] == {"id": 7}


def test_a_registry_read_error_answers_the_tool_instead_of_raising(tmp_path, monkeypatch):
    source = source_with(tmp_path, {"measurements": lambda request: httpx.Response(201, json=ROW)})

    def unreadable(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("the cache file is unreadable")

    monkeypatch.setattr(source.cache, "read_json", unreadable)
    out = run(source.create_record("measurements", {"metric": "weight", "value": 80.0}))
    assert out["error"] == "the cache file is unreadable"
    assert out["source"] == "records"


def test_metric_points_are_cached_until_the_cache_is_dropped(tmp_path):
    calls = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            200,
            json=records_envelope(
                items=[{"metric": "body_weight", "at": "2026-01-01T06:00:00Z", "value": 80.4}],
                count=1,
                has_more=False,
            ),
        )

    source = records_source(tmp_path, {"measurements": handler})
    rows, truncated = run(source.metric_points("body_weight", "2026-01-01", "2026-01-02"))
    assert rows == [("2026-01-01", 80.4)]
    assert truncated is False
    assert calls["count"] == 1

    again, again_truncated = run(source.metric_points("body_weight", "2026-01-01", "2026-01-02"))
    assert again == rows
    assert again_truncated is False
    assert calls["count"] == 1

    source.refresh()
    run(source.metric_points("body_weight", "2026-01-01", "2026-01-02"))
    assert calls["count"] == 2


def test_the_tool_is_absent_when_writes_are_off(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = make_settings(
        tmp_path, records_api_url="https://records.test", records_api_token="t"
    )
    mcp = create_server(settings)
    names = {tool.name for tool in run(mcp.list_tools())}
    assert "health_info_create" not in names


def test_the_tool_is_registered_and_refuses_an_unknown_collection_by_name(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"memory": {"item": {"id": 1}}})
    tool = health_info_create_tool({"records": source}, settings)

    out = run(tool({"claim": "synthetic"}, "notes"))
    assert "notes" in out["error"]
    assert "memory" in out["allowed"]


def test_a_collection_the_document_does_not_list_is_refused(tmp_path, monkeypatch):
    """The list is the switch: nothing is writable that the settings page does not tick."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["measurements"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"memory": {"item": {"id": 1}}})
    tool = health_info_create_tool({"records": source}, settings)

    assert settings.write_collections() == ("measurements",)
    out = run(tool({"claim": "synthetic"}, "memory"))
    assert "memory" in out["error"]
    assert out["allowed"] == ["measurements"]


def test_there_is_no_default_collection(tmp_path, monkeypatch):
    """Naming the collection is the caller's job: the client sees no default to fall into.

    `memory` is the one collection reserved for the agent's own conclusions, and a default
    would put a row there that was meant for another collection, with no way back.
    """
    settings = writing_settings(tmp_path, monkeypatch)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = records_source(
        tmp_path,
        {"metrics": REGISTRY, "memory": handler},
        settings=make_settings(tmp_path),
    )
    tool = registered_tool(settings, source)

    assert tool.parameters["required"] == ["fields", "collection"]
    assert "default" not in tool.parameters["properties"]["collection"]
    assert seen == []

    out = run(tool.run({"fields": {"subject": "synthetic"}, "collection": "memory"}))

    assert out.structured_content["collection"] == "memory"
    assert seen == ["/api/v1/memory"]


def test_pinned_is_the_owners_gesture_and_is_refused(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = records_source(
        tmp_path, {"metrics": REGISTRY, "memory": handler}, settings=make_settings(tmp_path)
    )
    tool = health_info_create_tool({"records": source}, settings)

    out = run(tool({"statement": "synthetic", "pinned": True}, "memory"))

    assert "pinned" in out["error"]
    assert sent == []


def test_a_correction_forwards_corrects_id_and_lets_upstream_set_the_kind(tmp_path, monkeypatch):
    """`kind: correction` is health-info's decision, so the tool forwards the target only."""
    settings = writing_settings(tmp_path, monkeypatch)
    written: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        written.append(json.loads(request.content))
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = records_source(
        tmp_path,
        {"metrics": REGISTRY, "memory": handler},
        settings=make_settings(tmp_path),
    )
    tool = health_info_create_tool({"records": source}, settings)

    out = run(tool({"statement": "corrected", "corrects_id": 2}, "memory"))

    assert written == [{"statement": "corrected", "corrects_id": 2}]
    assert "kind" not in written[0]
    assert out["collection"] == "memory"


def test_a_locked_target_is_an_error_and_not_a_worked_around_row(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "contract_version": "1.0",
                "error": {
                    "code": "locked",
                    "message": "the corrected row is locked",
                    "details": ["corrects_id"],
                },
            },
        )

    source = records_source(
        tmp_path,
        {"metrics": REGISTRY, "memory": handler},
        settings=make_settings(tmp_path),
    )
    tool = health_info_create_tool({"records": source}, settings)

    out = run(tool({"statement": "synthetic", "corrects_id": 2}, "memory"))

    assert "locked" in out["error"]
    # The 422 is reported, not worked around with a second, un-corrected row.
    assert "location" not in out


@pytest.mark.parametrize("collection", ["memory", "measurements"])
def test_the_registered_tool_is_listed_when_writes_are_on(tmp_path, monkeypatch, collection):
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"health": {"status": "ok"}})
    tool = health_info_create_tool({"records": source}, settings)
    assert collection in settings.write_collections()
    assert tool.__name__ == "health_info_create"


def test_the_docstring_no_longer_claims_a_prohibition_the_page_contradicts(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"memory": {"item": {"id": 1}}})
    tool = health_info_create_tool({"records": source}, settings)

    assert tool.__doc__
    assert "clinical intent is never authored" not in tool.__doc__


def test_a_refused_write_names_the_status_and_the_code_and_no_cache_age(tmp_path):
    """A refusal is a write's answer, not a read's: nothing was cached, so no age is reported."""
    source = source_with(
        tmp_path,
        {
            "memory": lambda request: httpx.Response(
                422,
                json={
                    "contract_version": "1.0",
                    "error": {
                        "code": "validation_error",
                        "message": "that row does not validate",
                        "details": ["claim"],
                    },
                },
            )
        },
    )

    out = run(source.create_record("memory", {"cliam": "typo"}))

    assert out["status"] == 422
    assert out["code"] == "validation_error"
    assert out["outcome"] == "refused"
    assert "cache_age_hours" not in out
    assert "cache_empty" not in out


def test_a_write_whose_service_never_answered_says_the_row_may_be_there(tmp_path):
    """No status is not a refusal: the row may have committed with its answer lost."""

    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    source = source_with(tmp_path, {"memory": handler})

    out = run(source.create_record("memory", {"claim": "synthetic"}))

    assert out["outcome"] == "unanswered"
    assert "status" not in out
    assert "cache_age_hours" not in out


def test_a_corrects_id_on_a_collection_that_refuses_it_is_named_before_anything_is_sent(
    tmp_path,
):
    """health-info's five non-correcting schemas forbid the field: say so, not a bare 422."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=ROW)

    source = source_with(tmp_path, {"appointments": handler})

    out = run(
        source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})
    )

    assert "appointments takes no corrects_id" in out["error"]
    assert "memory" in out["error"]
    assert sent == []


def test_the_registered_description_names_corrects_id_and_the_collections_that_refuse_it(
    tmp_path, monkeypatch
):
    """The description is what an agent reads: assert what a client is handed, not the source.

    The tool surface hid the only route to fixing a wrong row without a duplicate, so the
    wording is part of the contract here rather than an implementation detail.
    """
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"memory": {"item": {"id": 1}}})
    tool = registered_tool(settings, source)

    assert tool.description is not None
    assert "corrects_id" in tool.description
    for refused in ("events", "symptoms", "check-ins", "notes", "appointments"):
        assert refused in tool.description


def test_the_three_transcribed_collections_are_writable_once_ticked(tmp_path, monkeypatch):
    """Medications, vaccinations and allergies are POST routes upstream, so they are choices."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications", "vaccinations", "allergies"]}})
    settings = load_settings(owner())

    assert sorted(settings.write_collections()) == ["allergies", "medications", "vaccinations"]


def test_an_unknown_collection_lists_every_collection_health_info_takes(tmp_path, monkeypatch):
    """The answer names the whole surface, not just the subset this install ticks."""
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"memory": {"item": {"id": 1}}})
    tool = health_info_create_tool({"records": source}, settings)

    out = run(tool({"substance": "synthetic"}, "visits"))

    assert "visits" in out["error"]
    assert out["allowed"] == list(WRITE_COLLECTIONS)
    assert out["enabled"] == ["memory", "measurements"]
