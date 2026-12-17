"""Writes into health-info: one retry rule, one refusal rule, one dry run that writes nothing."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from typing import Any

import httpx
import pytest
from helpers import make_settings, marked, owner, records_envelope, records_source, write_settings

from health_mcp.config import WRITE_COLLECTIONS, load_settings
from health_mcp.server import (
    create_server,
    health_info_create_tool,
    health_info_propose_tool,
    set_domain_state_tool,
)
from health_mcp.sibling import (
    IDEMPOTENCY_KEY_MAX,
    MAX_TOOL_ROWS,
    PROPOSAL_REASON_MAX,
    SiblingClient,
)
from health_mcp.sources.records import MEMORY_LIMIT, ROWS, RecordsSource, _write_surface
from health_mcp.store import CacheStore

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


def registered_tool(settings, source, name="health_info_create"):
    """One write tool as a client sees it: its parameters and its description."""

    async def go():
        mcp = create_server(settings, sources={"records": source})
        return next(tool for tool in await mcp.list_tools() if tool.name == name)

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

    payload, location, status = run(go())
    assert seen == [{"claim": "synthetic"}]
    assert payload["item"] == {"id": 4}
    assert location == "x"
    assert status == 201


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
    # The row never left this side, so it cannot be anywhere whatever the fault was.
    assert out["outcome"] == "refused"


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
    assert "health_info_propose" not in names
    assert "set_domain_state" not in names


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

    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/appointments": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/AppointmentIn"}
                                }
                            }
                        }
                    }
                }
            }
        ),
        "components": {
            "schemas": {
                "AppointmentIn": {
                    "type": "object",
                    "properties": {"at": {"type": "string"}},
                }
            }
        },
    }
    source = source_with(tmp_path, {"openapi.json": document, "appointments": handler})

    out = run(
        source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})
    )

    assert "appointments takes no corrects_id" in out["error"]
    assert "memory" in out["error"]
    assert sent == []


def test_an_unreadable_write_schema_refuses_without_claiming_it_checked(tmp_path):
    """Nothing was consulted, so the sentence must not say the schema declares no such field."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=ROW)

    source = source_with(tmp_path, {"appointments": handler})

    out = run(
        source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})
    )

    assert "takes no corrects_id" not in out["error"]
    assert "could not be read to check" in out["error"]
    assert "memory" in out["error"]
    assert out["outcome"] == "refused"
    assert sent == []


def test_a_collection_the_document_does_not_mark_is_not_claimed_undeclared(tmp_path):
    """A document that marks some collections has not said the others declare no field."""
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/api/v1/labs": {
                "get": {
                    "operationId": "list_labs",
                    "x-collection": {"name": "labs", "writable": False},
                }
            },
        },
    }
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=ROW)

    source = source_with(tmp_path, {"openapi.json": document, "appointments": handler})

    out = run(
        source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})
    )

    assert "takes no corrects_id" not in out["error"]
    assert "cannot vouch for it" in out["error"]
    assert out["outcome"] == "refused"
    assert sent == []


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"detail": "upstream timeout"},
        {"paths": []},
        {"paths": {}},
        {"paths": None},
        # Paths, but none marks a collection: still unread, so still refused as unread.
        {"paths": {"/api/v1/health": {"get": {"operationId": "health"}}}},
    ],
)
def test_a_200_that_is_not_an_openapi_document_refuses_without_claiming_it_checked(
    tmp_path, answer
):
    """A proxy answer, a `paths` that is not an object and an empty one read no surface at all."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=ROW)

    source = source_with(tmp_path, {"openapi.json": answer, "appointments": handler})

    out = run(
        source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})
    )

    assert "takes no corrects_id" not in out["error"]
    assert "which is memory" not in out["error"]
    assert "could not be read to check" in out["error"]
    assert "cannot vouch for it" in out["error"]
    assert out["status"] == 422
    assert out["code"] == "local_validation"
    assert out["outcome"] == "refused"
    assert out["created"] is None
    assert sent == []


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"paths": []},
        {"paths": {}},
        # Paths, but none of them marks a collection: the surface is still unread, not empty.
        {"paths": {"/api/v1/health": {"get": {"operationId": "health"}}}},
    ],
)
def test_a_document_with_no_readable_paths_is_not_probed_as_if_it_were_one(tmp_path, answer):
    """A probe and a schema read answer every unread shape the same way: nothing was read."""
    source = source_with(tmp_path, {"openapi.json": answer})

    probe = run(source.create_record("medications", {"__probe__": True}))
    schema = run(source.health_info_schema())

    assert probe["outcome"] == "refused"
    assert probe["created"] is None
    assert probe["status"] == 422
    assert probe["code"] == "local_validation"
    assert "write surface cannot be read" in probe["error"]
    assert schema["available"] is False
    assert schema["reason"] == "unavailable"
    assert "write surface cannot be read" in schema["error"]


def test_the_registered_description_sends_a_caller_to_the_schema_for_corrects_id(
    tmp_path, monkeypatch
):
    """The description is what an agent reads: assert what a client is handed, not the source.

    It names no collection as refusing the field: that list is health-info's document, and a
    copy here goes stale the day one of them gains it, contradicting the write this side then
    allows.
    """
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"memory": {"item": {"id": 1}}})
    tool = registered_tool(settings, source)

    assert tool.description is not None
    assert "corrects_id" in tool.description
    assert "accepts_corrects_id" in tool.description
    assert "health_info_schema" in tool.description
    assert "declare no such field" not in tool.description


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


def test_a_successful_write_says_created_rather_than_leaving_it_to_the_keys(tmp_path):
    """`outcome` is the one key a loop can branch on, success included."""
    source = source_with(tmp_path, {"memory": {"item": {"id": 4}}})

    out = run(source.create_record("memory", {"claim": "synthetic"}))

    assert out["outcome"] == "created"
    assert out["created"] == {"id": 4}


def test_a_lab_row_is_written_now_that_health_info_takes_one(tmp_path, monkeypatch):
    """`labs` was readable and unanswered until that service published a POST for it."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json={"contract_version": "1.0", "item": {"id": 4}})

    settings = writing_settings(tmp_path, monkeypatch, writes={"collections": ["labs"]})
    source = source_with(tmp_path, {"labs": handler})
    tool = health_info_create_tool({"records": source}, settings)

    out = run(
        tool({"panel": "synthetic", "analyte": "synthetic", "collected_at": "2026-01-01"}, "labs")
    )

    assert out["outcome"] == "created"
    assert out["created"] == {"id": 4}
    assert sent == ["/api/v1/labs"]


def test_every_refusal_answers_outcome_and_a_null_created(tmp_path, monkeypatch):
    """Five refusals swallowed in one loop is why the shape has to be the same one."""
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(
        tmp_path,
        {
            "memory": lambda request: httpx.Response(
                422,
                json={
                    "contract_version": "1.0",
                    "error": {
                        "code": "validation_error",
                        "message": "Some fields are invalid.",
                        "details": ["claim"],
                    },
                },
            )
        },
    )
    tool = health_info_create_tool({"records": source}, settings)

    answers = [
        run(health_info_create_tool({}, settings)({"statement": "synthetic"}, "memory")),
        run(tool({"substance": "synthetic"}, "visits")),
        run(tool({"statement": "synthetic"}, "notes")),
        run(tool({"statement": "synthetic", "pinned": True}, "memory")),
        run(tool({"cliam": "typo"}, "memory")),
        run(source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})),
    ]

    assert [answer["outcome"] for answer in answers] == ["refused"] * len(answers)
    assert all(answer["created"] is None for answer in answers)
    assert all("error" in answer for answer in answers)


def test_a_local_refusal_is_a_422_whose_code_says_it_never_left_this_side(tmp_path):
    source = source_with(tmp_path, {"appointments": {"item": {"id": 1}}})

    out = run(
        source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})
    )

    assert out["status"] == 422
    assert out["code"] == "local_validation"
    assert out["outcome"] == "refused"


def test_a_refusal_says_per_field_whether_it_is_required_unknown_or_invalid(tmp_path):
    """One sentence for humans, one map for code: the split health-info already sends."""
    error = {
        "code": "validation_error",
        "message": "Some fields are invalid.",
        "details": ["claim", "__probe__"],
        "required": ["statement"],
        "unknown": ["__probe__"],
    }
    source = source_with(
        tmp_path,
        {
            "memory": lambda request: httpx.Response(
                422, json={"contract_version": "1.0", "error": error}
            )
        },
    )

    out = run(source.create_record("memory", {"cliam": "typo"}))

    assert out["fields"] == {
        "claim": "invalid",
        "__probe__": "unknown",
        "statement": "required",
    }
    assert "Some fields are invalid" in out["error"]


def test_the_services_own_tell_wins_so_a_wrong_type_is_not_an_out_of_range(tmp_path):
    """`error.fields` is upstream's answer; re-deriving it would flatten the two together."""
    error = {
        "code": "validation_error",
        "message": "Some fields are invalid.",
        "details": ["unit", "value"],
        "fields": {"unit": "range", "value": "type"},
    }
    source = source_with(
        tmp_path,
        {
            "measurements": lambda request: httpx.Response(
                422, json={"contract_version": "1.0", "error": error}
            )
        },
    )

    out = run(source.create_record("measurements", {"metric": "weight", "value": "eighty"}))

    assert out["fields"] == {"unit": "range", "value": "type"}


def test_a_word_health_info_sent_reaches_the_caller_unchanged(tmp_path):
    """The map is that service's vocabulary: a caller branches on its words, not on ours."""
    error = {
        "code": "validation_error",
        "message": "Some fields are invalid.",
        "details": ["Idempotency-Key", "schedule"],
        "fields": {
            "Idempotency-Key": "too_long",
            "schedule": "member",
            "schedule.interval.every_days": "required",
        },
    }
    source = source_with(
        tmp_path,
        {
            "medications": lambda request: httpx.Response(
                422, json={"contract_version": "1.0", "error": error}
            )
        },
    )

    out = run(source.create_record("medications", {"substance": "synthetic"}))

    assert out["fields"] == {
        "Idempotency-Key": "too_long",
        "schedule": "member",
        "schedule.interval.every_days": "required",
    }


def test_no_word_this_build_used_to_invent_survives_where_upstream_sent_its_own(tmp_path):
    """`missing` and `invalid_value` were ours: upstream sends neither, so neither may answer."""
    error = {
        "code": "validation_error",
        "message": "Some fields are invalid.",
        "details": ["substance"],
        "fields": {"Idempotency-Key": "too_long", "schedule": "member"},
    }
    source = source_with(
        tmp_path,
        {
            "medications": lambda request: httpx.Response(
                422, json={"contract_version": "1.0", "error": error}
            )
        },
    )

    out = run(source.create_record("medications", {"substance": "synthetic"}))

    assert out["fields"] == {
        "substance": "invalid",
        "Idempotency-Key": "too_long",
        "schedule": "member",
    }
    assert "invalid_value" not in str(out)
    assert "missing" not in str(out)


APPOINTMENTS_IN = {
    "openapi": "3.1.0",
    "paths": marked(
        {
            "/api/v1/appointments": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/AppointmentIn"}
                            }
                        }
                    }
                }
            }
        }
    ),
    "components": {
        "schemas": {
            "AppointmentIn": {
                "type": "object",
                "properties": {
                    "at": {"type": "string"},
                    "corrects_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                },
            }
        }
    },
}


def test_a_corrects_id_the_document_declares_is_written_even_if_the_set_lags(tmp_path):
    """The literal set is this build's cache; the write schema is the authority."""
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"openapi.json": APPOINTMENTS_IN, "appointments": handler})

    out = run(
        source.create_record("appointments", {"at": "2026-01-05T09:00:00Z", "corrects_id": 3})
    )

    assert out["outcome"] == "created"
    assert len(sent) == 1


def test_a_probe_answers_whether_that_collection_takes_corrects_id(tmp_path, monkeypatch):
    """The answer a caller is sent to, rather than a list of five that goes stale."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["appointments"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": APPOINTMENTS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)({"__probe__": True}, "appointments")
    )

    assert out["accepts_corrects_id"] is True


MEDICATIONS_IN = {
    "openapi": "3.1.0",
    "paths": marked(
        {
            "/api/v1/medications": {
                "get": {"operationId": "list_medications"},
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/MedicationIn"}
                            }
                        }
                    }
                },
            },
            "/api/v1/measurements": {
                "get": {"operationId": "list_measurements"},
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/MeasurementIn"}
                            }
                        }
                    }
                },
            },
        }
    ),
    "components": {
        "schemas": {
            "MedicationIn": {
                "type": "object",
                "required": ["substance"],
                "properties": {
                    "substance": {"type": "string", "maxLength": 320},
                    "strength": {"anyOf": [{"type": "number"}, {"type": "null"}]},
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
                    {"$ref": "#/components/schemas/ScheduleCycle"},
                    {"$ref": "#/components/schemas/SchedulePrn"},
                ],
                "discriminator": {"propertyName": "type"},
            },
            "ScheduleDaily": {
                "type": "object",
                "required": ["type"],
                "properties": {
                    "type": {"const": "daily"},
                    "times": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ]
                    },
                    "with_food": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
            },
            "ScheduleInterval": {
                "type": "object",
                "required": ["type", "every_days"],
                "properties": {
                    "type": {"const": "interval"},
                    "every_days": {"type": "integer", "maximum": 365, "minimum": 1},
                    "times": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ]
                    },
                    "with_food": {"anyOf": [{"type": "string"}, {"type": "null"}]},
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
                    "times": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ]
                    },
                    "with_food": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
            },
            "ScheduleCycle": {
                "type": "object",
                "required": ["type", "on_days", "off_days"],
                "properties": {
                    "type": {"const": "cycle"},
                    "on_days": {"type": "integer", "maximum": 365, "minimum": 1},
                    "off_days": {"type": "integer", "maximum": 365, "minimum": 0},
                    "times": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ]
                    },
                    "with_food": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
            },
            "SchedulePrn": {
                "type": "object",
                "required": ["type", "max_per_day"],
                "properties": {
                    "type": {"const": "prn"},
                    "max_per_day": {"type": "integer", "maximum": 24, "minimum": 1},
                    "times": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ]
                    },
                    "with_food": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
            },
            "MeasurementIn": {
                "type": "object",
                "required": ["metric", "value"],
                "properties": {
                    "metric": {"type": "string"},
                    "value": {"type": "number"},
                    "components": {
                        "type": "object",
                        "additionalProperties": {"type": "number"},
                    },
                },
            },
        }
    },
}

# The same document with the dry run health-info publishes beside a collection's POST: the probe
# sends a row only where the document names the route, so the two documents answer differently.
MEDICATIONS_VALIDATE = "/api/v1/medications/validate"
MEASUREMENTS_VALIDATE = "/api/v1/measurements/validate"
MEDICATIONS_IN_WITH_VALIDATE = {
    **MEDICATIONS_IN,
    "paths": marked(
        {
            **MEDICATIONS_IN["paths"],
            MEDICATIONS_VALIDATE: {"post": {"operationId": "validate_medication"}},
            MEASUREMENTS_VALIDATE: {"post": {"operationId": "validate_measurement"}},
        }
    ),
}
VALIDATED_ROW = {
    "contract_version": "1.0",
    "generated_at": "2026-12-01T00:00:00Z",
    "registry_version": 1,
    "item": {"id": 91, "substance": "synthetic"},
    "warnings": ["synthetic warning"],
}


def validate_source(tmp_path, answer, *, sent, writes):
    """A source whose document publishes the dry run, with the collection's own POST recorded.

    `sent` collects every dry run as `(method, path, body, key)` and `writes` every call to the
    collection's own POST, so an answer can prove that nothing was written and that the row
    travelled to the dry run alone. `answer` is a response, or a callable taking the request.
    """

    def dry(request: httpx.Request) -> httpx.Response:
        sent.append(
            (
                request.method,
                request.url.path,
                request.content,
                request.headers.get("Idempotency-Key"),
            )
        )
        return answer(request) if callable(answer) else answer

    def write(request: httpx.Request) -> httpx.Response:
        writes.append((request.method, request.url.path))
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    return source_with(
        tmp_path,
        {
            "openapi.json": MEDICATIONS_IN_WITH_VALIDATE,
            MEDICATIONS_VALIDATE: dry,
            MEASUREMENTS_VALIDATE: dry,
            "medications": write,
            "measurements": write,
        },
    )


def test_a_probe_with_a_row_asks_health_infos_own_dry_run(tmp_path, monkeypatch):
    """A row the local check blesses goes to the service that would refuse it, and says so."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    sent: list[tuple[str, str, bytes, str | None]] = []
    writes: list[tuple[str, str]] = []
    source = validate_source(
        tmp_path, httpx.Response(200, json=VALIDATED_ROW), sent=sent, writes=writes
    )

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic"},
            "medications",
            idempotency_key="probe-attempt-1",
        )
    )

    assert [(method, path) for method, path, _body, _key in sent] == [
        ("POST", MEDICATIONS_VALIDATE)
    ]
    assert sent[0][3] == "probe-attempt-1"
    assert writes == []
    assert out["outcome"] == "probed"
    assert out["created"] is None
    assert out["dry_run"] == "health-info"
    assert out["accepted"] is True
    assert out["warnings"] == ["synthetic warning"]
    assert out["would_create"]["id"] == 91
    assert out["checked"] is True
    assert "wrote nothing" in out["check"]


def test_the_probe_marker_never_reaches_the_wire(tmp_path, monkeypatch):
    """`__probe__` is this server's marker: the row that travels is the row alone."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    sent: list[tuple[str, str, bytes, str | None]] = []
    writes: list[tuple[str, str]] = []
    source = validate_source(
        tmp_path, httpx.Response(200, json=VALIDATED_ROW), sent=sent, writes=writes
    )

    run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic"}, "medications"
        )
    )

    assert len(sent) == 1
    assert b"__probe__" not in sent[0][2]
    assert json.loads(sent[0][2]) == {"substance": "synthetic"}


def test_a_dry_run_refusal_is_the_upstream_error_untouched(tmp_path, monkeypatch):
    """The dry run's own `422` is carried as that service wrote it, and nothing is written."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    refused = {
        "contract_version": "1.0",
        "generated_at": "2026-12-01T00:00:00Z",
        "registry_version": 1,
        "error": {
            "code": "validation_error",
            "message": "a schedule this service refuses",
            "details": ["schedule.on_days"],
            "allowed": None,
            "required": ["substance"],
            "unknown": ["medication_id"],
            "fields": {"schedule.on_days": "required"},
        },
    }
    sent: list[tuple[str, str, bytes, str | None]] = []
    writes: list[tuple[str, str]] = []
    source = validate_source(tmp_path, httpx.Response(422, json=refused), sent=sent, writes=writes)

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic"}, "medications"
        )
    )

    # One call, and it is the dry run: no row was posted to the collection itself.
    assert [path for _method, path, _body, _key in sent] == [MEDICATIONS_VALIDATE]
    assert writes == []
    assert out["outcome"] == "refused"
    assert out["created"] is None
    assert out["dry_run"] == "health-info"
    assert out["accepted"] is False
    assert out["status"] == 422
    assert out["code"] == "validation_error"
    assert out["message"] == "a schedule this service refuses"
    assert out["details"] == ["schedule.on_days"]
    assert out["required"] == ["substance"]
    assert out["unknown"] == ["medication_id"]
    # `fields` is the one key this side builds, and upstream's own tells win inside it; the raw
    # lists above are untouched beside it, so a caller can read either.
    assert out["fields"] == {
        "schedule.on_days": "required",
        "substance": "required",
        "medication_id": "unknown",
    }


def test_a_dry_run_that_cannot_be_completed_claims_no_write(tmp_path, monkeypatch):
    """A `5xx` from the dry run is not a row anywhere: the answer says nothing was written."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    sent: list[tuple[str, str, bytes, str | None]] = []
    writes: list[tuple[str, str]] = []
    outage = httpx.Response(
        503, json={"error": {"code": "unavailable", "message": "synthetic outage"}}
    )
    source = validate_source(tmp_path, outage, sent=sent, writes=writes)

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic"}, "medications"
        )
    )

    assert writes == []
    assert out["outcome"] == "refused"
    assert out["created"] is None
    assert out["dry_run"] == "health-info"
    assert out["accepted"] is False
    assert out["status"] == 503


def test_a_probe_asks_the_dry_run_route_the_document_publishes(tmp_path):
    """A mark name that differs from its path segment still asks the route that is published."""
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/api/v1/lab-results": {
                "get": {
                    "operationId": "list_labs",
                    "x-collection": {"name": "labs", "writable": True},
                },
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/LabIn"}}
                        }
                    }
                },
            },
            "/api/v1/lab-results/validate": {"post": {"operationId": "validate_lab"}},
        },
        "components": {
            "schemas": {"LabIn": {"type": "object", "properties": {"panel": {"type": "string"}}}}
        },
    }
    source = source_with(
        tmp_path, {"openapi.json": document, "lab-results/validate": VALIDATED_ROW}
    )

    out = run(source.create_record("labs", {"__probe__": True, "panel": "liver"}))

    assert out["dry_run"] == "health-info"
    assert out["accepted"] is True


def test_a_dry_run_asks_about_the_row_a_create_would_send(tmp_path, monkeypatch):
    """A `measurements` row travels with its metric code resolved, exactly as a write sends it."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["measurements"]}})
    settings = load_settings(owner())
    sent: list[tuple[str, str, bytes, str | None]] = []
    writes: list[tuple[str, str]] = []
    source = validate_source(
        tmp_path, httpx.Response(200, json=VALIDATED_ROW), sent=sent, writes=writes
    )

    run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "metric": "WEIGHT", "value": 80}, "measurements"
        )
    )

    assert [path for _method, path, _body, _key in sent] == [MEASUREMENTS_VALIDATE]
    assert json.loads(sent[0][2]) == {"metric": "body_weight", "value": 80}


def test_a_probe_of_the_marker_alone_asks_for_nothing(tmp_path, monkeypatch):
    """The shape alone is a local answer: with the route published, it is still not called."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    sent: list[tuple[str, str, bytes, str | None]] = []
    writes: list[tuple[str, str]] = []
    source = validate_source(
        tmp_path, httpx.Response(200, json=VALIDATED_ROW), sent=sent, writes=writes
    )

    out = run(
        health_info_create_tool({"records": source}, settings)({"__probe__": True}, "medications")
    )

    assert out["outcome"] == "probed"
    assert out["checked"] is False
    assert "dry_run" not in out
    assert "accepted" not in out
    assert sent == []
    assert writes == []


def test_a_probe_answers_the_shape_without_sending_a_row(tmp_path, monkeypatch):
    """`__probe__` used to be forwarded, so it could only prove one field wrong."""
    sent: list[str] = []
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications", "measurements"]}})
    settings = load_settings(owner())

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = records_source(
        tmp_path,
        {"openapi.json": MEDICATIONS_IN, "medications": handler, "metrics": REGISTRY},
        settings=make_settings(tmp_path),
    )
    tool = health_info_create_tool({"records": source}, settings)

    out = run(tool({"__probe__": True}, "medications"))

    assert out["outcome"] == "probed"
    assert out["created"] is None
    assert out["required"] == ["substance"]
    assert out["accepts_corrects_id"] is False
    assert out["fields"]["schedule"]["type"] == "object | null"
    rules = out["fields"]["schedule"]["rules"]
    assert rules["types"] == ["daily", "interval", "weekly", "cycle", "prn"]
    assert rules["required"] == {
        "interval": ["every_days"],
        "weekly": ["days_of_week"],
        "cycle": ["on_days", "off_days"],
        "prn": ["max_per_day"],
        "daily": [],
    }
    assert rules["shapes"]["interval"]["every_days"]["maximum"] == 365
    assert rules["shapes"]["cycle"]["off_days"]["minimum"] == 0
    assert rules["shapes"]["prn"]["max_per_day"]["maximum"] == 24
    assert rules["optional_on_every_type"] == ["times", "with_food"]
    # The probe's own block is the same rules, so one source answers both.
    assert out["rules"] == {"schedule": rules}
    assert out["checked"] is False
    assert sent == []


def test_a_probe_of_a_schedule_type_names_the_fields_that_type_needs(tmp_path, monkeypatch):
    """A probe that blessed a type and named no required field was the false green itself."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {
                "__probe__": True,
                "substance": "synthetic",
                "schedule": {"type": "cycle", "on_days": 28, "off_days": 7},
            },
            "medications",
        )
    )

    assert out["outcome"] == "probed"
    schedule = out["fields"]["schedule"]["rules"]
    assert schedule["types"] == ["daily", "interval", "weekly", "cycle", "prn"]
    assert schedule["required"]["cycle"] == ["on_days", "off_days"]
    assert schedule["shapes"]["cycle"]["on_days"]["minimum"] == 1
    assert schedule["shapes"]["cycle"]["off_days"]["minimum"] == 0


def test_a_probe_of_a_daily_schedule_still_answers_the_shape(tmp_path, monkeypatch):
    """`daily` asks for nothing, so a probe carrying one is answered rather than refused."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic", "schedule": {"type": "daily"}},
            "medications",
        )
    )

    assert out["outcome"] == "probed"
    assert out["created"] is None
    assert out["rules"]["schedule"]["required"]["daily"] == []


def test_a_probe_refuses_a_schedule_type_health_info_does_not_publish(tmp_path, monkeypatch):
    """A probe answered `probed` for any schedule at all: the false green, one layer up."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request.method)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN, "medications": handler})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic", "schedule": {"type": "hourly"}},
            "medications",
        )
    )

    assert out["outcome"] == "refused"
    assert out["status"] == 422
    assert out["code"] == "local_validation"
    assert out["created"] is None
    assert out["fields"] == {"schedule.type": "member"}
    assert "daily, interval, weekly, cycle, prn" in out["error"]
    assert posted == []


def test_a_probe_refuses_a_cycle_that_names_no_on_days(tmp_path, monkeypatch):
    """The rules say a cycle needs `on_days`: a probe must not answer as if it did not."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic", "schedule": {"type": "cycle"}},
            "medications",
        )
    )

    assert out["outcome"] == "refused"
    assert out["status"] == 422
    assert out["fields"] == {
        "schedule.on_days": "required",
        "schedule.off_days": "required",
    }
    assert "on_days" in out["error"]


def test_a_probe_checks_the_whole_row_and_names_every_field_at_once(tmp_path, monkeypatch):
    """A dry run is worth a call only if the bad row is refused before it exists."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request.method)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN, "medications": handler})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {
                "__probe__": True,
                "strength": "synthetic",
                "medication_id": 3,
                "schedule": {"type": "interval", "every_days": 400},
            },
            "medications",
        )
    )

    assert out["outcome"] == "refused"
    assert out["status"] == 422
    assert out["code"] == "local_validation"
    assert out["created"] is None
    assert out["fields"] == {
        "substance": "required",
        "strength": "type",
        "medication_id": "unknown",
        "schedule.every_days": "range",
    }
    assert posted == []


def test_a_probe_of_a_row_the_shape_accepts_says_the_check_is_local(tmp_path, monkeypatch):
    """A green local check is not health-info's blessing, and the answer says so."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {
                "__probe__": True,
                "substance": "synthetic",
                "schedule": {"type": "interval", "every_days": 3},
            },
            "medications",
        )
    )

    assert out["outcome"] == "probed"
    assert out["checked"] is True
    assert "can still be refused upstream" in out["check"]
    # The document publishes no dry run, so the answer says which check this was.
    assert out["dry_run"] == "local"
    assert "accepted" not in out


def test_a_probe_refuses_a_measurement_metric_health_info_does_not_list(tmp_path, monkeypatch):
    """A dry run that answered yes for a row a real write refuses here is worse than none."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["measurements"]}})
    settings = load_settings(owner())
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request.method)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN, "measurements": handler})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "metric": "bogus", "value": 80}, "measurements"
        )
    )

    assert out["outcome"] == "refused"
    assert out["code"] == "local_validation"
    assert "bogus" in out["error"]
    assert posted == []


@pytest.mark.parametrize(
    ("schedule", "field", "code"),
    [
        ({"type": "weekly", "days_of_week": [9]}, "schedule.days_of_week", "range"),
        ({"type": "weekly", "days_of_week": []}, "schedule.days_of_week", "too_short"),
    ],
)
def test_a_probe_checks_an_array_entry_and_its_length(tmp_path, monkeypatch, schedule, field, code):
    """A weekday outside 1..7 and an empty weekday list are both refused upstream."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic", "schedule": schedule}, "medications"
        )
    )

    assert out["outcome"] == "refused"
    assert out["fields"] == {field: code}


def test_a_probe_refuses_a_string_past_the_length_the_document_publishes(tmp_path, monkeypatch):
    """OpenAPI spells a ceiling `maxLength`, and a bound dropped on the way in refuses nothing."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "s" * 400}, "medications"
        )
    )

    assert out["outcome"] == "refused"
    assert out["fields"] == {"substance": "too_long"}


def test_a_probe_refuses_a_boolean_where_the_shape_names_a_number(tmp_path, monkeypatch):
    """Python reads `true` as a number; JSON does not, and health-info would refuse it."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["medications"]}})
    settings = load_settings(owner())
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "substance": "synthetic", "strength": True}, "medications"
        )
    )

    assert out["outcome"] == "refused"
    assert out["fields"] == {"strength": "type"}


def test_a_probe_refuses_an_undeclared_type_on_a_plain_nested_object(tmp_path, monkeypatch):
    """A union uses `type` to pick a branch; a plain object is not excused an unknown key."""
    monkeypatch.chdir(tmp_path)
    write_settings({"writes": {"collections": ["notes"]}})
    settings = load_settings(owner())
    document = {
        "openapi": "3.1.0",
        "paths": marked(
            {
                "/api/v1/notes": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/NoteIn"}
                                }
                            }
                        }
                    }
                }
            }
        ),
        "components": {
            "schemas": {
                "NoteIn": {
                    "type": "object",
                    "required": ["text"],
                    "properties": {
                        "text": {"type": "string"},
                        "meta": {
                            "type": "object",
                            "properties": {"mood": {"type": "string"}},
                        },
                    },
                }
            }
        },
    }
    source = source_with(tmp_path, {"openapi.json": document})

    out = run(
        health_info_create_tool({"records": source}, settings)(
            {"__probe__": True, "text": "synthetic", "meta": {"mood": "flat", "type": "weekly"}},
            "notes",
        )
    )

    assert out["outcome"] == "refused"
    assert out["fields"] == {"meta.type": "unknown"}


def test_a_probe_flag_that_is_false_is_forwarded_rather_than_answered(tmp_path):
    """`__probe__: false` is a field like any other: truthiness once answered it as a probe."""
    posted: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request.content)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"memory": handler})

    out = run(source.create_record("memory", {"__probe__": False, "claim": "synthetic"}))

    assert out["outcome"] == "created"
    assert len(posted) == 1


def test_a_probe_of_measurements_names_the_metric_code_it_needs(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"openapi.json": MEDICATIONS_IN})

    out = run(
        health_info_create_tool({"records": source}, settings)({"__probe__": True}, "measurements")
    )

    assert out["outcome"] == "probed"
    assert "metric code" in out["metric"]
    assert out["fields"]["components"]["additionalProperties"] == {"type": "number"}


def test_a_registry_outage_refuses_the_row_rather_than_answering_unanswered(tmp_path):
    """Nothing was POSTed, so the row cannot be there however the registry read failed."""
    source = source_with(
        tmp_path,
        {
            "metrics": lambda request: httpx.Response(
                503, json={"error": {"code": "unavailable", "message": "registry down"}}
            ),
            "measurements": lambda request: httpx.Response(500),
        },
    )

    out = run(source.create_record("measurements", {"metric": "weight", "value": 80.0}))

    assert out["outcome"] == "refused"
    assert out["created"] is None
    assert "metric registry could not be read" in out["error"]


def test_a_written_medication_can_be_read_back_with_the_fields_it_carries(tmp_path):
    """The write path's other half: a row you cannot read is a row you cannot verify."""
    row = {
        "id": 12,
        "substance": "synthetic",
        "strength": 5.0,
        "unit": "mg",
        "route": "oral",
        "schedule": {"type": "weekly", "days_of_week": [1, 4]},
        "started": "2026-01-01",
        "stopped": None,
        "verification_status": "unverified",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json=ROW, headers={"location": "x"})
        return httpx.Response(200, json=records_envelope(items=[row], count=1))

    source = records_source(
        tmp_path,
        {"medications": handler, "metrics": REGISTRY},
        settings=make_settings(tmp_path),
    )

    written = run(source.create_record("medications", {"substance": "synthetic"}))
    read = run(source.health_info_rows("medications"))

    assert written["outcome"] == "created"
    assert read["ids"] == [12]
    for field in ("strength", "unit", "route", "schedule", "started", "stopped"):
        assert read["rows"][0][field] == row[field]
    assert read["rows"][0]["verification_status"] == "unverified"


def test_the_write_tool_publishes_the_collection_set_in_its_own_schema(tmp_path, monkeypatch):
    """A closed set in a description is a set a caller still guesses at."""
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"health": {"status": "ok"}})

    tool = registered_tool(settings, source)

    assert tool.parameters["properties"]["collection"]["enum"] == list(WRITE_COLLECTIONS)
    assert "enum" not in tool.parameters["properties"]["fields"]


def test_the_row_and_memory_reads_publish_the_ceiling_they_apply(tmp_path):
    """A clamp the schema does not state is a limit a caller discovers by being cut."""
    source = records_source(
        tmp_path,
        {},
        settings=make_settings(
            tmp_path, records_api_url="https://records.test", records_api_token="t"
        ),
    )

    async def go():
        mcp = create_server(source.settings, sources={"records": source})
        return {tool.name: tool for tool in await mcp.list_tools()}

    def bounds(property_schema):
        return next(item for item in property_schema["anyOf"] if item["type"] == "integer")

    tools = run(go())
    rows = bounds(tools["health_info_rows"].parameters["properties"]["limit"])
    memory = bounds(tools["get_memory"].parameters["properties"]["limit"])

    assert (rows["minimum"], rows["maximum"]) == (1, MAX_TOOL_ROWS)
    assert (memory["minimum"], memory["maximum"]) == (1, MEMORY_LIMIT)


def test_a_key_reaches_the_request_and_an_absent_key_sends_no_header(tmp_path):
    """One attempt, one key: the header is the only thing that makes a retry safe."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("idempotency-key"))
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"memory": handler})

    run(source.create_record("memory", {"claim": "synthetic"}, "attempt-1"))
    run(source.create_record("memory", {"claim": "synthetic"}))

    assert seen == ["attempt-1", None]


def test_a_429_retry_reuses_the_key_rather_than_minting_one(tmp_path):
    """A new key per attempt would protect nothing: the retry is the attempt it repeats."""
    keys: list[str | None] = []

    def throttled(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("idempotency-key"))
        if len(keys) == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"memory": throttled})

    out = run(source.create_record("memory", {"claim": "synthetic"}, "attempt-1"))

    assert keys == ["attempt-1", "attempt-1"]
    assert out["outcome"] == "created"
    assert "replayed" not in out


def test_a_replay_of_the_same_key_is_created_and_says_it_replayed(tmp_path):
    """health-info answers 200 with the row the attempt already wrote, and stores nothing."""
    posts: list[bytes] = []
    row = {"id": 9, "subject": "synthetic", "statement": "synthetic"}

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request.content)
        return httpx.Response(
            200, json={"contract_version": "1.0", "item": row}, headers={"location": "/x/9"}
        )

    source = source_with(tmp_path, {"memory": handler})

    out = run(source.create_record("memory", {"claim": "synthetic"}, "attempt-1"))

    assert out["outcome"] == "created"
    assert out["replayed"] is True
    assert out["created"] == row
    assert len(posts) == 1


def test_a_200_without_a_key_carries_no_replayed(tmp_path):
    """Only a key can make a `200` a replay: keyless, it says nothing about a second attempt."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=ROW, headers={"location": "/x/9"})

    source = source_with(tmp_path, {"memory": handler})

    out = run(source.create_record("memory", {"claim": "synthetic"}))

    assert out["outcome"] == "created"
    assert "replayed" not in out


def test_a_5xx_on_the_post_may_have_stored_the_row_and_says_so(tmp_path):
    """The row may be there with its answer lost, so the answer is `unanswered`, not refused."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "unavailable", "message": "boom"}})

    source = source_with(tmp_path, {"memory": handler})

    out = run(source.create_record("memory", {"claim": "synthetic"}, "attempt-1"))

    assert out["outcome"] == "unanswered"
    assert out["created"] is None
    assert out["status"] == 503


def test_a_deadline_that_passes_before_the_row_can_be_answered_is_unanswered(tmp_path):
    """The client's own clock, not the transport's: no status, so the row may be there."""
    client = post_client(tmp_path, lambda request: httpx.Response(201, json=ROW), deadline=0.0)
    source = RecordsSource(make_settings(tmp_path), CacheStore(tmp_path / "cache"), client=client)

    out = run(source.create_record("memory", {"claim": "synthetic"}, "attempt-1"))

    assert out["outcome"] == "unanswered"
    assert out["created"] is None
    assert "status" not in out


def test_a_key_that_is_empty_or_too_long_is_refused_before_anything_is_sent(tmp_path, monkeypatch):
    """A key a caller thinks is protecting them must never be silently dropped or truncated."""
    settings = writing_settings(tmp_path, monkeypatch)
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"memory": handler})
    tool = health_info_create_tool({"records": source}, settings)

    for key in ("   ", "k" * (IDEMPOTENCY_KEY_MAX + 1)):
        out = run(tool({"claim": "synthetic"}, "memory", idempotency_key=key))
        assert out["status"] == 422
        assert out["code"] == "local_validation"
        assert out["outcome"] == "refused"
        assert out["created"] is None
        assert "idempotency_key" in out["error"]
    assert sent == []


def test_the_tool_publishes_the_key_and_its_ceiling_to_a_client(tmp_path, monkeypatch):
    """A parameter a client cannot see is one a caller cannot send.

    The ceiling is in the description rather than a `maxLength`: the adapter would enforce
    one before the body ran, and the refusal that answers `outcome` could never be reached.
    """
    settings = writing_settings(tmp_path, monkeypatch)
    source = source_with(tmp_path, {"health": {"status": "ok"}})
    tool = registered_tool(settings, source)

    key = tool.parameters["properties"]["idempotency_key"]
    string = next(item for item in key["anyOf"] if item["type"] == "string")
    assert "maxLength" not in string
    assert str(IDEMPOTENCY_KEY_MAX) in key["description"]
    assert "idempotency_key" not in tool.parameters.get("required", [])


def test_a_long_key_is_refused_by_the_registered_tool_rather_than_by_the_adapter(
    tmp_path, monkeypatch
):
    """A client branching on `outcome` must reach the refusal, not an adapter error."""
    settings = writing_settings(tmp_path, monkeypatch)
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=ROW)

    source = source_with(tmp_path, {"memory": handler})

    async def go():
        from fastmcp import Client

        async with Client(create_server(settings, sources={"records": source})) as client:
            return await client.call_tool(
                "health_info_create",
                {
                    "fields": {"claim": "synthetic"},
                    "collection": "memory",
                    "idempotency_key": "k" * (IDEMPOTENCY_KEY_MAX + 1),
                },
            )

    out = run(go()).data

    assert out["status"] == 422
    assert out["code"] == "local_validation"
    assert out["outcome"] == "refused"
    assert out["created"] is None
    assert "idempotency_key" in out["error"]
    assert sent == []


def test_a_correction_carries_its_key_like_any_other_write(tmp_path):
    """The key names the attempt, not the row: a correction must never read as a duplicate."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("idempotency-key"))
        return httpx.Response(201, json=ROW, headers={"location": "x"})

    source = source_with(tmp_path, {"memory": handler})

    out = run(source.create_record("memory", {"statement": "corrected", "corrects_id": 2}, "fix-1"))

    assert out["outcome"] == "created"
    assert seen == ["fix-1"]


PROPOSAL = {
    "contract_version": "1.0",
    "item": {"id": 12, "collection": "memory", "row_id": 4, "status": "pending"},
    "warnings": [],
}


def proposal_tool(tmp_path, monkeypatch, routes):
    """The proposal closure itself: the adapter is what `registered_tool` inspects."""
    settings = writing_settings(tmp_path, monkeypatch)
    return settings, health_info_propose_tool({"records": source_with(tmp_path, routes)}, settings)


def test_a_proposal_is_one_ask_naming_one_row_and_answers_what_was_queued(tmp_path, monkeypatch):
    """The body is the target and the reason, and nothing else leaves this side."""
    import json

    seen: list[tuple[str, dict[str, object], str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("idempotency-key")
        seen.append((request.url.path, json.loads(request.content), key))
        return httpx.Response(201, json=PROPOSAL, headers={"location": "/api/v1/proposals/12"})

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    # Writable and not ticked: a proposal asks about a row that already exists, so the
    # settings allow list does not govern it. Asking about "memory" here would pass either
    # way and leave that asymmetry to prose.
    assert "notes" in WRITE_COLLECTIONS
    assert "notes" not in settings.write_collections()

    out = run(tool("notes", 4, "a duplicate of row 3"))

    assert seen == [
        (
            "/api/v1/proposals",
            {"collection": "notes", "row_id": 4, "reason": "a duplicate of row 3"},
            None,
        )
    ]
    assert out["outcome"] == "created"
    assert out["collection"] == "proposals"
    assert out["location"] == "/api/v1/proposals/12"
    assert out["created"] == PROPOSAL["item"]
    assert out["contract_version"] == "1.0"
    # No key: a repeat ask is answered by row, so the retry is safe without one.
    assert "replayed" not in out


def test_a_flat_answer_puts_the_proposal_under_created(tmp_path, monkeypatch):
    """health-info renders the row with the envelope beside it, and no `item` wrapper."""
    flat = {
        "id": 12,
        "collection": "memory",
        "row_id": 4,
        "reason": "a duplicate",
        "status": "pending",
        "decided_at": None,
        "warnings": [],
        "contract_version": "1.0",
        "generated_at": "2026-01-05T00:00:00Z",
    }

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json=flat, headers={"location": "/api/v1/proposals/12"})

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    out = run(tool("memory", 4, "a duplicate"))

    assert out["created"] == flat
    assert out["created"]["id"] == 12
    assert out["outcome"] == "created"


def test_a_second_ask_for_an_open_proposal_says_it_replayed(tmp_path, monkeypatch):
    """health-info answers `200` for a row that already has one open, keyed or not."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=PROPOSAL, headers={"location": "/api/v1/proposals/12"})

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    out = run(tool("memory", 4, "a duplicate of row 3"))

    assert out["outcome"] == "created"
    assert out["replayed"] is True
    assert out["created"] == PROPOSAL["item"]


def test_an_unknown_collection_is_refused_before_anything_is_sent(tmp_path, monkeypatch):
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=PROPOSAL)

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    out = run(tool("visits", 4, "synthetic"))

    assert "visits" in out["error"]
    assert out["allowed"] == list(WRITE_COLLECTIONS)
    assert out["outcome"] == "refused"
    assert out["created"] is None
    assert sent == []


def test_a_collection_that_is_readable_and_not_proposable_names_its_real_cause(
    tmp_path, monkeypatch
):
    """`health_info_rows` reads it and the proposal route does not take it.

    A collection readable here and refused as unknown there contradicts the read the
    caller made a moment ago, so the refusal names the real cause instead.
    """
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=PROPOSAL)

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    assert "practitioners" in ROWS
    assert "practitioners" not in WRITE_COLLECTIONS

    out = run(tool("practitioners", 4, "a duplicate import"))

    assert "practitioners" in out["error"]
    assert "Unknown collection" not in out["error"]
    assert "no retraction proposal" in out["error"]
    assert out["allowed"] == list(WRITE_COLLECTIONS)
    assert out["outcome"] == "refused"
    assert out["created"] is None
    assert sent == []


def test_a_proposal_with_no_reason_is_refused_because_the_owner_decides_on_the_words(
    tmp_path, monkeypatch
):
    """An empty ask queues a row the owner cannot judge, so it never leaves this side."""
    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": {"item": {"id": 1}}})

    out = run(tool("memory", 4, "   "))

    assert out["status"] == 422
    assert out["code"] == "local_validation"
    assert out["outcome"] == "refused"
    assert "reason" in out["error"]


def test_a_proposal_is_refused_when_the_document_allows_no_writes(tmp_path, monkeypatch):
    """An empty list means `apply_tools` never registers this tool, which is not a guarantee.

    The closure is reachable by any caller holding it, so it asks the same document that
    would have withheld it, exactly as `health_info_create` does.
    """
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=PROPOSAL)

    settings = writing_settings(tmp_path, monkeypatch, writes={"collections": []})
    tool = health_info_propose_tool(
        {"records": source_with(tmp_path, {"proposals": handler})}, settings
    )

    assert settings.writes_enabled() is False

    out = run(tool("memory", 4, "a duplicate"))

    assert out["outcome"] == "refused"
    assert out["status"] == 422
    assert out["code"] == "local_validation"
    assert "writes are switched off" in out["error"]
    assert out["created"] is None
    assert sent == []


def test_a_proposal_naming_a_row_id_below_one_is_refused_here(tmp_path, monkeypatch):
    """health-info bounds `row_id` at 1, so a zero is the same answer one round trip later."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=PROPOSAL)

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    out = run(tool("memory", 0, "a duplicate"))

    assert out["outcome"] == "refused"
    assert out["status"] == 422
    assert "row_id" in out["error"]
    assert out["created"] is None
    assert sent == []


def test_a_reason_past_the_ceiling_is_refused_here_rather_than_shortened(tmp_path, monkeypatch):
    """The tool's own schema promises 2000, so the local refusal has to keep that promise."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(201, json=PROPOSAL)

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    out = run(tool("memory", 4, "x" * (PROPOSAL_REASON_MAX + 1)))

    assert out["outcome"] == "refused"
    assert out["status"] == 422
    assert str(PROPOSAL_REASON_MAX) in out["error"]
    assert out["created"] is None
    assert sent == []


def test_a_row_this_account_does_not_own_is_refused_with_the_status_upstream_gave(
    tmp_path, monkeypatch
):
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "contract_version": "1.0",
                "error": {
                    "code": "validation_error",
                    "message": "Some fields are invalid.",
                    "details": ["row_id"],
                },
            },
        )

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    out = run(tool("memory", 999, "a duplicate"))

    assert out["outcome"] == "refused"
    assert out["status"] == 422
    assert out["created"] is None


def test_a_proposal_that_may_have_queued_says_unanswered(tmp_path, monkeypatch):
    """A `5xx` is not a refusal: the ask may be in the queue with its answer lost."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "unavailable", "message": "boom"}})

    settings, tool = proposal_tool(tmp_path, monkeypatch, {"proposals": handler})

    out = run(tool("memory", 4, "a duplicate"))

    assert out["outcome"] == "unanswered"
    assert out["status"] == 503
    assert out["created"] is None


def test_the_proposal_tool_refuses_when_health_info_is_not_configured(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)

    out = run(health_info_propose_tool({}, settings)("memory", 4, "a duplicate"))

    assert out["outcome"] == "refused"
    assert out["missing"] == ["records"]
    assert out["created"] is None


def test_the_proposal_tool_publishes_the_collections_and_takes_no_key(tmp_path, monkeypatch):
    """The enum is health-info's own set, and a retry already needs no key."""
    settings = writing_settings(tmp_path, monkeypatch)
    tool = registered_tool(
        settings,
        source_with(tmp_path, {"proposals": {"item": {"id": 1}}}),
        "health_info_propose",
    )

    assert tool.parameters["properties"]["collection"]["enum"] == list(WRITE_COLLECTIONS)
    assert "idempotency_key" not in tool.parameters["properties"]
    assert "deletes nothing" in (tool.description or "")
    assert "corrects_id" in (tool.description or "")


# The one write field this build reads as a shape of its own: health-info publishes the
# medicine schedule as a discriminated union, so it arrives as a `oneOf` of five shapes with
# `rules` beside them and no `properties` map of its own.
FREE_FORM_EXEMPT: frozenset[tuple[str, str]] = frozenset({("medications", "schedule")})


def free_form_write_fields(document: dict[str, Any], allowed: set[str]) -> list[str]:
    """Every published write field that is an object with no declared shape, by name."""
    loose: list[str] = []
    for collection, entry in sorted(_write_surface(document, allowed).items()):
        fields = (entry.get("creation") or {}).get("fields") or {}
        for field, shape in sorted(fields.items()):
            if "object" not in str(shape.get("type") or "").split(" | "):
                continue
            if "fields" in shape or "additionalProperties" in shape:
                continue
            if (collection, field) in FREE_FORM_EXEMPT:
                continue
            loose.append(f"{collection}.{field}")
    return loose


def test_no_published_write_field_is_a_free_form_object():
    """An untyped blob is a field nobody can fill in and nothing can refuse.

    Declare the shape in health-info's write schema, or name the field in
    FREE_FORM_EXEMPT with the reason it is a blob. `medications.schedule` is the one
    exception: the union of five shapes, read from `rules` rather than from `properties`,
    and `measurements.components` needs none — a typed map declares its values.
    """
    loose = free_form_write_fields(MEDICATIONS_IN, set(WRITE_COLLECTIONS))

    assert loose == [], (
        f"health-info publishes {', '.join(loose)} as a free-form object: declare the shape "
        "in its write schema, or add the field to FREE_FORM_EXEMPT with the reason"
    )


def test_the_guard_names_the_collection_and_the_field_it_refuses():
    """A blob dropped into a published shape is caught here, not by a caller's 422."""
    document = copy.deepcopy(MEDICATIONS_IN)
    document["components"]["schemas"]["MedicationIn"]["properties"]["metadata"] = {"type": "object"}

    assert free_form_write_fields(document, set(WRITE_COLLECTIONS)) == ["medications.metadata"]


def test_the_schedule_exception_is_named_rather_than_passed_over(monkeypatch):
    """The union declares no properties, so the exemption is what keeps the guard honest."""
    monkeypatch.setattr(sys.modules[__name__], "FREE_FORM_EXEMPT", frozenset())
    schedule = MEDICATIONS_IN["components"]["schemas"]["MedicationIn"]["properties"]["schedule"]

    assert "properties" not in schedule["anyOf"][0]
    published = _write_surface(MEDICATIONS_IN, set(WRITE_COLLECTIONS))
    assert published["medications"]["creation"]["fields"]["schedule"]["type"] == "object | null"
    assert free_form_write_fields(MEDICATIONS_IN, set(WRITE_COLLECTIONS)) == [
        "medications.schedule"
    ]


def state_tool(tmp_path, settings, handler):
    source = RecordsSource(
        settings, CacheStore(tmp_path / "cache"), client=post_client(tmp_path, handler)
    )
    return set_domain_state_tool({"records": source}, settings)


def test_a_recorded_domain_state_is_sent_as_one_put_and_names_what_it_set(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(
            200, json=records_envelope(state={"domain": "injuries", "state": "none"})
        )

    out = run(state_tool(tmp_path, settings, handler)("injuries", "none"))

    assert seen == [("PUT", "/api/v1/state/injuries", {"state": "none"})]
    assert out["outcome"] == "stored"
    assert out["domain"] == "injuries"
    assert out["state"] == "none"


def test_a_domain_that_cannot_be_empty_answers_with_upstreams_own_list(tmp_path, monkeypatch):
    settings = writing_settings(tmp_path, monkeypatch)
    allowed = ["conditions", "injuries"]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json=records_envelope(
                error={
                    "code": "invalid_state",
                    "message": "This domain cannot be answered with a state.",
                    "details": ["domain"],
                    "allowed": allowed,
                }
            ),
        )

    out = run(state_tool(tmp_path, settings, handler)("environment", "none"))

    assert out["outcome"] == "refused"
    assert out["code"] == "invalid_state"
    assert out["allowed"] == allowed


def test_a_domain_cannot_choose_the_route_it_is_sent_to(tmp_path, monkeypatch):
    """`..` survives quoting, and httpx would drop the segment back to `/api/v1`."""
    settings = writing_settings(tmp_path, monkeypatch)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json=records_envelope(state={"domain": "..", "state": "none"}))

    run(state_tool(tmp_path, settings, handler)("..", "none"))

    assert seen == ["/api/v1/state/%2E%2E"]


def test_a_lost_state_answer_still_drops_the_readback(tmp_path):
    """The standing answer may have landed with its answer lost, so the cache goes anyway."""
    reads = {"count": 0}

    def adherence(_: httpx.Request) -> dict[str, object]:
        reads["count"] += 1
        return {"taken": reads["count"]}

    def timing_out(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    source = records_source(tmp_path, {"adherence": adherence, "state/injuries": timing_out})

    assert run(source.adherence("2026-01-01", "2026-01-02"))["taken"] == 1
    out = run(source.set_domain_state("injuries", "none"))
    assert out["outcome"] == "unanswered"
    assert run(source.adherence("2026-01-01", "2026-01-02"))["taken"] == 2
