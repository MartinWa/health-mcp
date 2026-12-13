"""Shared client for the sibling health apps.

The sibling services share one shape: one SQLite file, a bearer-token API under
`/api/v1`, an envelope carrying `contract_version` and `generated_at` (plus
`registry_version` on `health-info`), and offset paging with
`items`/`count`/`has_more`. All three are wired as sources; this module transports
that shape once so a source module only declares paths and parameters.

Reads issue GET. Two write verbs, and they differ on purpose. `post` appends: it retries
`429` and nothing else, and it exists for the two tools in `sources/records.py` that create
a row and queue a retraction proposal, and for the probe's dry run, which posts the same
body to the route health-info publishes for it and stores nothing. `put` sets one document
and is retried on a read's rule, because repeating it leaves the same state; its only call
site sets a domain's standing answer, which stores no row. Nothing here updates a row or
deletes one: appending is a property of the code, not of the upstream API, which accepts
writes from the same token.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

import httpx

from .config import remember_registry_version

log = logging.getLogger(__name__)

RETRYABLE = frozenset({429, 500, 502, 503, 504})
MAX_PAGE_SIZE = 1000
MAX_TOOL_ROWS = 500

# What health-info accepts of an `Idempotency-Key`: one longer than this is refused upstream with
# a `422` whose `fields` says `{"Idempotency-Key": "too_long"}`. It never slices, so no second
# attempt can collide with a prefix of a longer key. This side refuses it first all the same, so
# a caller reads this build's envelope — the same `422`, `local_validation`, `outcome: refused` —
# without paying a round trip for an answer it already has.
IDEMPOTENCY_KEY_MAX = 64

# What health-info accepts of a proposal's `reason` (`ProposalIn.reason`, `max_length=2000`).
# It refuses a longer one with a `422` rather than slicing it, so this side refuses it first
# for the same reason as the key above.
PROPOSAL_REASON_MAX = 2000


class SiblingError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        fields: dict[str, str] | None = None,
        detail: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.fields = dict(fields or {})
        # The `error` object upstream sent, untouched: `fields` above is this build's reading
        # of it, and a caller that wants `details`, `allowed`, `required` or `unknown` as that
        # service wrote them reads them here.
        self.detail: dict[str, Any] = dict(detail or {})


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


def _names(value: Any) -> list[str]:
    """The field names in one upstream list: its strings, and nothing invented."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _refusal_fields(detail: dict[str, Any]) -> dict[str, str]:
    """Per field, why a row was refused, in health-info's own words wherever it sent them.

    `error.fields` is that service's per-field tell, so a wrong type and an out-of-range value
    stay apart where it sent one, and it wins over anything inferred here. `details` alone names
    every refused field in one breath, so those read `invalid`; `unknown` and `required` beside it
    are the other two words that service emits, and they fill in what it did not answer. The
    vocabulary is its own, never this build's: `missing`, `invalid_value` and the rest of the
    older spellings are gone, because a caller branching on a word upstream never sends is
    branching on nothing. That map is built from a pydantic table, so an unmapped kind can still
    arrive verbatim, `finite_number` for an infinity among them: a word unrecognised here is
    still upstream's answer and is passed on rather than translated. Only strings become keys,
    so a detail that is not a field name cannot answer a field no caller can fix.
    """
    fields = {name: "invalid" for name in _names(detail.get("details"))}
    for name in _names(detail.get("unknown")):
        fields[name] = "unknown"
    for name in _names(detail.get("required")):
        fields[name] = "required"
    sent = detail.get("fields")
    if isinstance(sent, dict):
        for name, tell in sent.items():
            if isinstance(name, str) and isinstance(tell, str):
                fields[name] = tell
    return fields


def parse_major_minor(version: str) -> tuple[int, int]:
    parts = version.split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
    except (IndexError, ValueError) as exc:
        raise ValueError(f"Unparseable contract_version {version!r}") from exc
    return major, minor


class SiblingClient:
    """Client for one sibling app. Owns its connection, never its cache.

    A `registry_version` change is noticed across restarts because the last seen value
    is persisted in the data directory beside the database, not in the cache the sweep empties.
    """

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
        self.credential_fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        self.timeout = timeout
        self.deadline = deadline
        self.max_retries = max_retries
        self.backoff = backoff
        self.contract = contract
        self.contract_version: str | None = None
        self.registry_version: int | None = None
        self.registry_changed: dict[str, int] | None = None
        self.contract_degraded = False
        self.contract_warning: str | None = None
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
            trust_env=False,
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
        if isinstance(registry, int) and not isinstance(registry, bool):
            previous = self.registry_version
            self.registry_version = registry
            if previous != registry:
                # The file holds what an earlier process saw; this one only since it started.
                stored = remember_registry_version(registry)
                reported = previous if previous is not None else stored
                if reported is not None and reported != registry:
                    self.registry_changed = {"previous": reported, "current": registry}
                    log.warning(
                        f"{self.name} registry_version changed; metric codes are append-only",
                        extra={"fields": self.registry_changed},
                    )
        elif registry is not None:
            log.warning(
                f"{self.name} returned a non-integer registry_version; ignoring it",
                extra={"fields": {"registry_version": repr(registry)}},
            )
        try:
            actual = parse_major_minor(version)
        except ValueError as exc:
            raise SiblingError(
                f"{self.name} returned an unparseable contract_version {version!r}"
            ) from exc
        expected = ".".join(str(part) for part in self.contract)
        if actual[0] != self.contract[0]:
            raise SiblingError(
                f"{self.name} contract_version {version} is a different major "
                f"to expected {expected}"
            )
        if actual != self.contract:
            if not self.contract_degraded:
                self.contract_degraded = True
                self.contract_warning = (
                    f"{self.name} contract_version {version} does not match expected {expected}"
                )
                log.warning(self.contract_warning)
        elif self.contract_degraded:
            self.contract_degraded = False
            self.contract_warning = None

    def _error(self, response: httpx.Response, method: str, path: str) -> SiblingError:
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
            return SiblingAuthError(
                f"{self.name} rejected the token", status=status, code=code, detail=detail
            )
        if status == 404:
            return SiblingNotFound(message, status=status, code=code, detail=detail)
        if status in {400, 422}:
            details = detail.get("details")
            names = _names(details)
            described = f"{message}: {', '.join(names)}" if names else message
            return SiblingValidationError(
                f"{described} ({code})" if code else described,
                status=status,
                code=code,
                fields=_refusal_fields(detail),
                detail=detail,
            )
        if status == 405:
            return SiblingError(
                f"{self.name} refused {method.upper()} /api/v1/{path}: that route does not "
                "accept the method",
                status=status,
                code=code,
                detail=detail,
            )
        return SiblingUnavailable(message, status=status, code=code, detail=detail)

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
        envelope: bool = True,
    ) -> dict[str, Any]:
        """Read one route. `envelope=False` is for a route that answers a document.

        `/openapi.json` is the API's own schema: it carries no `contract_version`, so the
        envelope check would refuse the one route that describes every other. Everything
        else — the retry rule, the deadline, the error shape — is the same read.
        """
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
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise SiblingUnavailable(
                        f"{self.name} returned a body that is not JSON from /{path}"
                    ) from exc
                if not isinstance(payload, dict):
                    raise SiblingError(f"Unexpected response envelope from {self.name}")
                if envelope:
                    self.check_envelope(payload)
                return payload
            except httpx.HTTPStatusError as exc:
                error = self._error(exc.response, "GET", path)
                retryable = exc.response.status_code in RETRYABLE and attempt < self.max_retries
                if not retryable:
                    raise error from exc
                attempt += 1
                await self._sleep(attempt, stop)
            except httpx.HTTPError as exc:
                if attempt < self.max_retries:
                    attempt += 1
                    await self._sleep(attempt, stop)
                    continue
                raise SiblingUnavailable(f"{self.name} is unavailable: {exc}") from exc

    async def put(
        self,
        path: str,
        body: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Set one document health-info publishes as `PUT`: its payload and the status.

        This is a set, not an append: the same body again leaves the same state, so a failed
        attempt is retried on a read's rule rather than the create's single attempt. A `429`
        is the one answer retried without changing anything, since it never reached the view.
        """
        loop = asyncio.get_running_loop()
        stop = loop.time() + (self.deadline if deadline is None else deadline)
        attempt = 0
        while True:
            remaining = stop - loop.time()
            if remaining <= 0:
                raise SiblingUnavailable(
                    f"{self.name} exceeded its {self.deadline:g}s deadline calling /{path}"
                )
            try:
                response = await self._client.put(
                    f"/api/v1/{path.lstrip('/')}",
                    json=body,
                    timeout=min(self.timeout, remaining),
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                error = self._error(exc.response, "PUT", path)
                retryable = exc.response.status_code in RETRYABLE and attempt < self.max_retries
                if not retryable:
                    raise error from exc
                attempt += 1
                await self._sleep(attempt, stop)
                continue
            except httpx.HTTPError as exc:
                if attempt < self.max_retries:
                    attempt += 1
                    await self._sleep(attempt, stop)
                    continue
                raise SiblingUnavailable(f"{self.name} is unavailable: {exc}") from exc
            try:
                payload = response.json()
            except ValueError as exc:
                raise SiblingError(
                    f"{self.name} returned a body that is not JSON from /{path}"
                ) from exc
            if not isinstance(payload, dict):
                raise SiblingError(f"Unexpected response envelope from {self.name}")
            self.check_envelope(payload)
            return payload, response.status_code

    async def post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        deadline: float | None = None,
        idempotency_key: str | None = None,
        dry_run: bool = False,
    ) -> tuple[dict[str, Any], str | None, int]:
        """Create one row, returning its payload, the `Location` the API set, and the status.

        `dry_run` posts the same body to a route that runs the create's checks and stores
        nothing, which is health-info's `/validate`. Only the tell of a lost answer differs:
        a write may be there, and a dry run cannot.

        Only `429` is retried, and the same key travels with every attempt, so a retry can
        never append a row the first attempt already wrote. A caller that sends no key gets
        one row per attempt and no protection: a connection error or a `5xx` is reported
        rather than retried, because a write whose first attempt committed and whose answer
        was lost would otherwise become a second row. With a key, a repeat answers the row
        that attempt already wrote and writes nothing, which a `200` where a create would be
        `201` is the caller's only visible sign of.
        """
        loop = asyncio.get_running_loop()
        stop = loop.time() + (self.deadline if deadline is None else deadline)
        attempt = 0
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        while True:
            remaining = stop - loop.time()
            if remaining <= 0:
                raise SiblingUnavailable(
                    f"{self.name} exceeded its {self.deadline:g}s deadline calling /{path}"
                )
            try:
                response = await self._client.post(
                    f"/api/v1/{path.lstrip('/')}",
                    json=body,
                    headers=headers,
                    timeout=min(self.timeout, remaining),
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                error = self._error(exc.response, "POST", path)
                if exc.response.status_code != 429 or attempt >= self.max_retries:
                    raise error from exc
                attempt += 1
                await self._sleep(attempt, stop)
                continue
            except httpx.HTTPError as exc:
                if dry_run:
                    raise SiblingUnavailable(
                        f"{self.name} did not answer the dry run to /{path}: {exc}; nothing "
                        "was written"
                    ) from exc
                raise SiblingUnavailable(
                    f"{self.name} did not confirm the write to /{path}: {exc}; it may or may "
                    "not have been stored"
                ) from exc
            try:
                payload = response.json()
            except ValueError as exc:
                raise SiblingError(
                    f"{self.name} returned a body that is not JSON from /{path}"
                ) from exc
            if not isinstance(payload, dict):
                raise SiblingError(f"Unexpected response envelope from {self.name}")
            self.check_envelope(payload)
            return payload, response.headers.get("location"), response.status_code

    async def pages(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        page_size: int = 200,
        max_pages: int = 20,
        deadline: float | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read a collection to exhaustion or to the cap.

        Returns `(items, truncated)`. A page that fails raises, so a caller sees the
        error rather than a short list, and so does a deadline that expires before the
        first page: an unread collection is never an empty one. `truncated` is true when
        the cap, the total deadline or an unusable `has_more` left a started read
        unfinished. `deadline` is a composite's remaining budget for this one read, so
        several reads share one clock.
        """
        items: list[dict[str, Any]] = []
        offset = 0
        size = max(1, min(page_size, MAX_PAGE_SIZE))
        loop = asyncio.get_running_loop()
        stop = loop.time() + (self.deadline if deadline is None else deadline)
        for _ in range(max_pages):
            remaining = stop - loop.time()
            if remaining <= 0:
                if not items:
                    raise SiblingUnavailable(
                        f"{self.name} exceeded its {self.deadline:g}s deadline calling /{path}"
                    )
                return items, True
            payload = await self.get(
                path,
                {**(params or {}), "limit": size, "offset": offset},
                deadline=remaining,
            )
            page = payload.get("items")
            if not isinstance(page, list):
                raise SiblingError(f"{self.name} returned no items list at /{path}")
            items.extend(item for item in page if isinstance(item, dict))
            count = payload.get("count")
            has_more = payload.get("has_more")
            if not isinstance(has_more, bool):
                if isinstance(count, int):
                    has_more = offset + len(page) < count
                else:
                    has_more = len(page) == size
            if not has_more or not page:
                return items, False
            offset += len(page)
        return items, True


def page_count(limit: int | None, default: int) -> int:
    """Clamp a tool-facing limit to the documented row ceiling."""
    return max(1, min(int(default if limit is None else limit), MAX_TOOL_ROWS))
