"""Shared synthetic fixtures. No real health data belongs in this repo."""

from __future__ import annotations

from typing import Any

import httpx

from health_mcp.client import OpenWearablesClient
from health_mcp.config import Settings
from health_mcp.sibling import SiblingClient
from health_mcp.sources.records import RecordsSource
from health_mcp.store import CacheStore
from health_mcp.strong_client import StrongDataClient


def make_settings(tmp_path: Any, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "cache_dir": str(tmp_path / "cache"),
        "tz": "Europe/Berlin",
        "default_max_points": 200,
        "default_page_limit": 50,
    }
    base.update(overrides)
    return Settings(**base)


def strong_settings(tmp_path: Any, **overrides: Any) -> Settings:
    return make_settings(
        tmp_path,
        strong_api_url="https://strong.test",
        strong_api_token="strong-token",
        **overrides,
    )


def ow_settings(tmp_path: Any, **overrides: Any) -> Settings:
    return make_settings(
        tmp_path,
        ow_api_key="ow-key",
        ow_user_id="user-1",
        ow_base_url="https://ow.test",
        **overrides,
    )


def both_settings(tmp_path: Any, **overrides: Any) -> Settings:
    return make_settings(
        tmp_path,
        ow_api_key="ow-key",
        ow_user_id="user-1",
        ow_base_url="https://ow.test",
        strong_api_url="https://strong.test",
        strong_api_token="strong-token",
        **overrides,
    )


def owner(username: str = "owner") -> Any:
    """The account a test's settings document and source tokens belong to."""
    from django.contrib.auth import get_user_model

    user, _ = get_user_model().objects.get_or_create(
        username=username, defaults={"is_active": True}
    )
    return user


def write_settings(document: dict[str, Any]) -> None:
    """A synthetic settings document, stored where the loader reads it: the owner's row."""
    from health_mcp.config import SettingsDocument, save_settings

    save_settings(owner(), SettingsDocument.model_validate(document))


def envelope(**values: Any) -> dict[str, Any]:
    return {
        "contract_version": "1.0.0",
        "generated_at": "2026-01-01T00:00:00Z",
        **values,
    }


def page(rows: list[dict[str, Any]], *, has_more: bool = False, cursor: str | None = None):
    pagination: dict[str, Any] = {"has_more": has_more}
    if cursor:
        pagination["next_cursor"] = cursor
    return {"data": rows, "pagination": pagination}


def strong_client(handler: Any, **kwargs: Any) -> StrongDataClient:
    defaults: dict[str, Any] = {
        "transport": httpx.MockTransport(handler),
        "backoff": 0,
    }
    defaults.update(kwargs)
    return StrongDataClient("https://strong.test", "strong-token", **defaults)


def ow_client(handler: Any, **kwargs: Any) -> OpenWearablesClient:
    defaults: dict[str, Any] = {
        "transport": httpx.MockTransport(handler),
        "backoff": 0,
    }
    defaults.update(kwargs)
    return OpenWearablesClient("https://ow.test", "ow-key", **defaults)


class FakeSource:
    """Minimal source double for composites, registry and ASGI tests."""

    cache_namespace = "fake"
    SERIES: frozenset[str] = frozenset({"body_weight"})

    def __init__(
        self,
        name: str,
        *,
        overview: dict[str, Any] | None = None,
        daily: dict[str, Any] | None = None,
        sleep_hours: dict[str, float] | None = None,
        sleep_truncated: bool = False,
        volume: dict[str, float] | None = None,
        status: dict[str, Any] | None = None,
        weight_points: list[tuple[str, float]] | None = None,
        series: dict[str, list[tuple[str, float]]] | None = None,
        truncated_metrics: set[str] | None = None,
    ):
        self.NAME = name
        self.cache_namespace = name
        self._overview = overview or {}
        self._daily = daily or {}
        self._sleep_hours = sleep_hours or {}
        self._sleep_truncated = sleep_truncated
        self._volume = volume or {}
        self._status = status or {"ok": True, "source": name}
        self._weight_points = weight_points or []
        self._points = {name: list(points) for name, points in (series or {}).items()}
        if weight_points is not None:
            self._points["body_weight"] = list(weight_points)
        self._truncated = set(truncated_metrics or ())
        self.SERIES = frozenset(self._points) or self.SERIES
        self.refreshed = 0
        self.closed = False

    def tools(self) -> list[Any]:
        return []

    def refresh(self) -> int:
        self.refreshed += 1
        return 1

    async def close(self) -> None:
        self.closed = True

    async def status(self) -> dict[str, Any]:
        return self._status

    async def overview(self, start: str, end: str) -> dict[str, Any]:
        return self._overview

    async def daily(self, day: str) -> dict[str, Any]:
        return self._daily

    async def metric_points(
        self, metric: str, start: str, end: str
    ) -> tuple[list[tuple[str, float]], bool]:
        return list(self._points.get(metric, [])), metric in self._truncated

    async def sleep_hours_by_date(self, start: str, end: str) -> dict[str, Any]:
        return {"hours": self._sleep_hours, "fetch_truncated": self._sleep_truncated}

    async def volume_by_date(self, start: str, end: str) -> dict[str, float]:
        return self._volume


RECORDS_ENVELOPE: dict[str, Any] = {
    "contract_version": "1.0",
    "registry_version": 1,
    "generated_at": "2026-12-01T00:00:00Z",
}


def records_envelope(**values: Any) -> dict[str, Any]:
    """A health-info envelope: contract 1.0 plus the registry version."""
    return {**RECORDS_ENVELOPE, **values}


def all_settings(tmp_path: Any, **overrides: Any) -> Settings:
    """Open Wearables, strong-data and health-info configured."""
    return make_settings(
        tmp_path,
        ow_api_key="ow-key",
        ow_user_id="user-1",
        ow_base_url="https://ow.test",
        strong_api_url="https://strong.test",
        strong_api_token="strong-token",
        records_api_url="https://records.test",
        records_api_token="records-token",
        **overrides,
    )


def records_settings(tmp_path: Any, **overrides: Any) -> Settings:
    return make_settings(
        tmp_path,
        records_api_url="https://records.test",
        records_api_token="records-token",
        **overrides,
    )


def records_client(
    handler: Any, *, base_url: str = "https://records.test", token: str = "records-token"
) -> SiblingClient:
    return SiblingClient(
        "records",
        base_url,
        token,
        transport=httpx.MockTransport(handler),
        backoff=0,
    )


def paged(rows: list[dict[str, Any]], page_size: int):
    """A route that pages like the real collections: limit/offset plus count/has_more.

    A request that names no `limit` gets `page_size`, as the upstream default does.
    """

    def handler(request: httpx.Request) -> dict[str, Any]:
        offset = int(request.url.params.get("offset", 0))
        limit = min(int(request.url.params.get("limit", page_size)), page_size)
        page = rows[offset : offset + limit]
        return {"items": page, "count": len(rows), "has_more": offset + len(page) < len(rows)}

    return handler


def marked(paths: dict[str, Any]) -> dict[str, Any]:
    """`paths` with the `x-collection` mark health-info puts on every collection's list.

    A collection always carries a GET upstream — the mark rides on it — so a fixture that
    declares only the POST gets the list operation it would really have. An item route and a
    dry run carry nothing, as upstream. A fixture that needs an unmarked root beside a
    collection writes its `paths` out instead, which is what the schema tests do.
    """
    for path, operations in paths.items():
        if "{" in path or path.rstrip("/").endswith("/validate"):
            continue
        operations.setdefault("get", {})["x-collection"] = {
            "name": path.rstrip("/").rsplit("/", 1)[-1],
            "writable": "post" in operations,
        }
    return paths


COLLECTION_QUERY = frozenset({"start", "end", "sort", "limit", "offset"})
LAB_QUERY = COLLECTION_QUERY | {"analyte"}


def _declared_query(path: str, registry_route: bool) -> frozenset[str]:
    """The query keys one route takes: `/labs` its analyte, `/metrics` and `/vocabulary` none."""
    if registry_route or path.endswith("/vocabulary"):
        return frozenset()
    return LAB_QUERY if path.endswith("/labs") else COLLECTION_QUERY


def records_source(
    tmp_path: Any,
    routes: dict[str, Any],
    *,
    settings: Settings | None = None,
    base_url: str = "https://records.test",
    token: str = "records-token",
) -> RecordsSource:
    """A RecordsSource whose HTTP layer answers from `routes` (path suffix -> body).

    A route value is either a dict merged into the envelope, a list (become the `items`
    page, or the `metrics` list for the registry route), or a callable taking the request.
    Unknown paths are 404. A query key outside the collection set is a 422, as upstream,
    though the allow-list is per route only where upstream differs: `/labs` takes `analyte`,
    and `/metrics` with `/vocabulary` refuse any query string at all.
    `base_url` and `token` select the upstream the client reads from.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rstrip("/")
        registry_route = path.endswith("/metrics")
        for suffix, body in routes.items():
            if path.endswith(suffix):
                declared = _declared_query(path, registry_route)
                unknown = sorted(set(request.url.params) - declared)
                if unknown:
                    return httpx.Response(
                        422,
                        json=records_envelope(
                            error={
                                "code": "validation_error",
                                "message": "Unknown query parameter: " + ", ".join(unknown),
                                "details": unknown,
                            }
                        ),
                    )
                value = body(request) if callable(body) else body
                if isinstance(value, httpx.Response):
                    return value
                if isinstance(value, list):
                    page = (
                        {"metrics": value, "count": len(value)}
                        if registry_route
                        else {
                            "items": value,
                            "count": len(value),
                            "next": None,
                            "previous": None,
                            "has_more": False,
                        }
                    )
                    return httpx.Response(200, json=records_envelope(**page))
                return httpx.Response(200, json=records_envelope(**dict(value)))
        return httpx.Response(
            404,
            json=records_envelope(error={"code": "not_found", "message": "no route"}),
        )

    resolved = settings or records_settings(tmp_path)
    return RecordsSource(
        resolved,
        CacheStore(tmp_path / "cache"),
        client=records_client(handler, base_url=base_url, token=token),
    )


def omron_settings(tmp_path: Any, **overrides: Any) -> Settings:
    return make_settings(
        tmp_path,
        omron_api_url="https://omron.example.com",
        omron_api_token="omron-token",
        **overrides,
    )


def omron_source(
    tmp_path: Any,
    routes: dict[str, Any],
    *,
    settings: Settings | None = None,
    calls: list[httpx.URL] | None = None,
):
    """An OmronSource answering from `routes` (path suffix -> body), contract 2.0.

    A route value is a dict merged into the envelope, a list (becomes the `items`
    page) or a callable taking the request. `calls` collects every request URL.
    """
    from health_mcp.sources.omron import OmronSource

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url)
        path = request.url.path.rstrip("/")
        for suffix, body in routes.items():
            if path.endswith(suffix):
                value = body(request) if callable(body) else body
                if isinstance(value, httpx.Response):
                    return value
                if isinstance(value, list):
                    return httpx.Response(
                        200,
                        json=omron_envelope(
                            items=value, count=len(value), next=None, previous=None, has_more=False
                        ),
                    )
                return httpx.Response(200, json=omron_envelope(**dict(value)))
        return httpx.Response(
            404,
            json=omron_envelope(error={"code": "not_found", "message": "no route"}),
        )

    resolved = settings or omron_settings(tmp_path)
    return OmronSource(
        resolved,
        CacheStore(tmp_path / "cache"),
        client=SiblingClient(
            "omron",
            "https://omron.example.com",
            "omron-token",
            contract=(2, 0),
            transport=httpx.MockTransport(handler),
            backoff=0,
        ),
    )


OMRON_ENVELOPE: dict[str, Any] = {
    "contract_version": "2.0",
    "generated_at": "2026-12-01T00:00:00Z",
}


def omron_envelope(**values: Any) -> dict[str, Any]:
    return {**OMRON_ENVELOPE, **values}
