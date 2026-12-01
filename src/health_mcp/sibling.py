"""Shared client for the sibling health apps.

`strong-data`, `omron-data` and `health-info` are the same shape of service: one
SQLite file, a bearer-token read API under `/api/v1`, an envelope carrying
`contract_version` and `generated_at` (plus `registry_version` on `health-info`),
and offset paging with `items`/`count`/`has_more`. This module transports that
shape once so a source module only declares paths and parameters.

Nothing here writes: every method issues GET. That is a property of the code, not
of the upstream API — `health-info` accepts writes from the same token.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import date, timedelta
from typing import Any

import httpx

from .utils import MAX_RANGE_DAYS, parse_date

log = logging.getLogger(__name__)

RETRYABLE = frozenset({429, 500, 502, 503, 504})
MAX_PAGE_SIZE = 1000


class SiblingError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


class SiblingAuthError(SiblingError):
    """The token is missing, invalid, revoked, expired or deactivated."""


class SiblingNotFound(SiblingError):
    """The record does not exist, or it belongs to another owner."""


class SiblingValidationError(SiblingError):
    """The API rejected a parameter, a window or a metric code."""


class SiblingUnavailable(SiblingError):
    """The API could not be reached, or the call exceeded its total deadline."""


def _param(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value)
    return str(value)


def _clean(params: dict[str, Any] | None) -> dict[str, str]:
    return {key: _param(value) for key, value in (params or {}).items() if value is not None}


def parse_major_minor(version: str) -> tuple[int, int]:
    parts = version.split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
    except (IndexError, ValueError) as exc:
        raise ValueError(f"Unparseable contract_version {version!r}") from exc
    return major, minor


def windows(start: str, end: str) -> list[tuple[str, str]]:
    """Split a range into upstream-sized windows, inclusive at both ends.

    All three APIs cap a window at 1830 days. Splitting here means a model asking
    for "everything" gets an answer that says so, instead of an upstream 422.
    """
    first, last = parse_date(start), parse_date(end)
    if first > last:
        raise ValueError(f"start_date {start} is after end_date {end}")
    out: list[tuple[str, str]] = []
    cursor = first
    while cursor <= last:
        stop = min(cursor + timedelta(days=MAX_RANGE_DAYS - 1), last)
        out.append((cursor.isoformat(), stop.isoformat()))
        cursor = stop + timedelta(days=1)
    return out


class SiblingClient:
    """Read client for one sibling app. Owns its connection, never its cache."""

    def __init__(
        self,
        name: str,
        base_url: str,
        token: str,
        *,
        contract: tuple[int, int] = (1, 0),
        timeout: float = 15.0,
        deadline: float = 25.0,
        max_retries: int = 2,
        backoff: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not token:
            raise SiblingAuthError(f"{name} token is not configured")
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.deadline = deadline
        self.max_retries = max_retries
        self.backoff = backoff
        self.contract = contract
        self.contract_version: str | None = None
        self.registry_version: int | None = None
        self.contract_degraded = False
        self.contract_warning: str | None = None
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        if not self._client.is_closed:
            await self._client.aclose()

    def check_envelope(self, payload: dict[str, Any]) -> None:
        version = payload.get("contract_version")
        if not isinstance(version, str) or not version:
            raise SiblingError(f"Unexpected response envelope from {self.name}")
        self.contract_version = version
        registry = payload.get("registry_version")
        if isinstance(registry, int):
            previous = self.registry_version
            self.registry_version = registry
            if previous is not None and registry != previous:
                log.warning(
                    f"{self.name} registry_version changed; metric codes are append-only",
                    extra={"fields": {"previous": previous, "current": registry}},
                )
        elif registry is not None:
            log.warning(
                f"{self.name} returned a non-integer registry_version; ignoring it",
                extra={"fields": {"registry_version": repr(registry)}},
            )
        try:
            actual = parse_major_minor(version)
        except ValueError:
            actual = (0, 0)
        if actual != self.contract and not self.contract_degraded:
            expected = ".".join(str(part) for part in self.contract)
            self.contract_degraded = True
            self.contract_warning = (
                f"{self.name} contract_version {version} does not match expected {expected}"
            )
            log.warning(self.contract_warning)

    def _error(self, response: httpx.Response, path: str) -> SiblingError:
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body, dict) else None
        detail = error if isinstance(error, dict) else {}
        message = detail.get("message") or f"{self.name} returned {response.status_code}"
        code = detail.get("code")
        status = response.status_code
        if status in {401, 403}:
            return SiblingAuthError(f"{self.name} rejected the token", status=status, code=code)
        if status == 404:
            return SiblingNotFound(message, status=status, code=code)
        if status in {400, 422}:
            return SiblingValidationError(message, status=status, code=code)
        if status == 405:
            return SiblingError(
                f"{self.name} refused a non-GET request at /{path}; this client is read-only",
                status=status,
                code=code,
            )
        return SiblingUnavailable(message, status=status, code=code)

    async def _sleep(self, attempt: int, stop: float) -> None:
        loop = asyncio.get_running_loop()
        delay = min(self.backoff * 2 ** (attempt - 1), max(0.0, stop - loop.time()))
        if delay > 0:
            await asyncio.sleep(delay)

    async def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        stop = loop.time() + (self.deadline if deadline is None else deadline)
        attempt = 0
        query = _clean(params)
        while True:
            remaining = stop - loop.time()
            if remaining <= 0:
                raise SiblingUnavailable(
                    f"{self.name} exceeded its {self.deadline:g}s deadline calling /{path}"
                )
            try:
                response = await self._client.get(
                    f"/api/v1/{path.lstrip('/')}",
                    params=query,
                    timeout=min(self.timeout, remaining),
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise SiblingError(f"Unexpected response envelope from {self.name}")
                self.check_envelope(payload)
                return payload
            except httpx.HTTPStatusError as exc:
                error = self._error(exc.response, path)
                retryable = exc.response.status_code in RETRYABLE and attempt < self.max_retries
                if not retryable:
                    raise error from exc
                attempt += 1
                await self._sleep(attempt, stop)
            except (httpx.ConnectError, httpx.ReadError, httpx.TimeoutException) as exc:
                if attempt < self.max_retries:
                    attempt += 1
                    await self._sleep(attempt, stop)
                    continue
                raise SiblingUnavailable(f"{self.name} is unavailable: {exc}") from exc

    async def pages(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        page_size: int = 200,
        max_pages: int = 20,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read a collection to exhaustion or to the cap.

        Returns `(items, truncated)`. A page that fails keeps what was already read
        and raises nothing, so a long range still answers with `truncated: true`.
        """
        items: list[dict[str, Any]] = []
        offset = 0
        size = max(1, min(page_size, MAX_PAGE_SIZE))
        for _ in range(max_pages):
            payload = await self.get(path, {**(params or {}), "limit": size, "offset": offset})
            page = payload.get("items")
            if not isinstance(page, list):
                raise SiblingError(f"{self.name} returned no items list at /{path}")
            items.extend(item for item in page if isinstance(item, dict))
            count = payload.get("count")
            has_more = payload.get("has_more")
            if not isinstance(has_more, bool):
                has_more = isinstance(count, int) and offset + len(page) < count
            if not has_more or not page:
                return items, False
            offset += len(page)
        return items, True


def page_count(limit: int | None, default: int) -> int:
    """Clamp a tool-facing limit to what the upstream accepts."""
    if limit is None:
        return default
    return max(1, min(int(limit), MAX_PAGE_SIZE))


def split_days(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1


def pages_needed(start: str, end: str) -> int:
    days = split_days(start, end)
    return max(1, math.ceil(days / MAX_RANGE_DAYS))
