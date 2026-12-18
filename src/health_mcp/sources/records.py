"""`health-info` source: the authored context this server used to read from files.

Person, environment, goals, programme, conditions, injuries, allergies, regimen,
doses, measurements, symptoms, check-ins, notes, labs and memory live in that
service, behind `/api/v1`. This module reads them, and creates one row per call
when the settings document enables writes: it never updates a row and never deletes, and
the one document it sets is a domain's standing answer, which stores no row —
`tests/test_sources_readonly.py` fails the build if that scope widens.

The scheduling grid for expected doses and adherence lives there too, so this
module asks that service instead of re-deriving a second answer.

A probe writes nothing: it sends the row a caller means to write to that collection's own
`/validate`, which runs a create's checks and rolls them back, so the verdict is that
service's rather than this module's reading of its document.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Sequence
from datetime import timedelta
from typing import Annotated, Any, ClassVar
from urllib.parse import quote

import pandas as pd
from pydantic import Field

from .. import analysis as A
from .. import priority
from ..config import CONTEXT_BLOCKS, WRITE_COLLECTIONS, Settings
from ..sibling import (
    MAX_PAGE_SIZE,
    SiblingClient,
    SiblingError,
    SiblingNotFound,
    SiblingValidationError,
    page_count,
)
from ..store import CacheStore
from ..utils import (
    DEFAULT_WINDOW_DAYS,
    MAX_RANGE_DAYS,
    local_day_str,
    parse_date,
    to_local_dates,
    today_local,
    validate_range,
)
from .base import AGENTS_ALL, DateOrNone, DateStr, PageLimit

NAME = "records"
CACHE_NAMESPACE = "records"

EXPOSURE: dict[str, frozenset[str]] = {
    "get_medicine_logs": frozenset({"health-coach"}),
    "get_labs": frozenset({"health-coach"}),
    "get_health_timeline": AGENTS_ALL,
    "get_memory": AGENTS_ALL,
    # The enums a write must satisfy, so a caller can check a value before posting one.
    "get_vocabulary": AGENTS_ALL,
    # The other two halves of a write: what the rows already are, and what the service
    # publishes as its own write schema.
    "health_info_rows": AGENTS_ALL,
    "health_info_schema": AGENTS_ALL,
    # The merged blood-pressure, weight-trend and generic trend tools draw on this source's
    # SERIES, so records alone registers them.
    "get_blood_pressure": AGENTS_ALL,
    "get_weight_trend": AGENTS_ALL,
    "get_measurement_trend": AGENTS_ALL,
}

# Logged measurements, which is what the composites resolve against omron-data: a blood
# pressure row carries its components, so this source can own a day's reading outright.
# `waist_cm` is here because health-info is the only source that stores it, and the generic
# trend tool is registered off this set. `pulse` is logged here as a reading of its own; a
# cuff's pulse is a component of a blood-pressure panel and is not this metric.
SERIES: frozenset[str] = frozenset(
    {"blood_pressure", "body_fat_pct", "body_weight", "pulse", "waist_cm"}
)

# Not `MAX_TOOL_ROWS`: 25 rows at the 280-character statement ceiling is already ~13 KB.
MEMORY_LIMIT = A.MEMORY_ROWS

# The bound this read publishes, which is the one it applies: 25 rows by default, and no
# more than that however large a limit a caller sends.
MemoryLimit = Annotated[
    int | None,
    Field(
        description=f"Max rows to return; a memory read keeps at most {MEMORY_LIMIT}",
        ge=1,
        le=MEMORY_LIMIT,
    ),
]

# Both services cap a named span at MAX_RANGE_DAYS, so a decade of one test is a refusal
# rather than a loop; the description says so where the caller reads it.
LabWindowDate = Annotated[
    str | None,
    Field(
        description=(
            "Date as YYYY-MM-DD; start_date and end_date must span at most "
            f"{MAX_RANGE_DAYS} days inclusive"
        ),
        pattern=r"^\d{4}-\d{2}-\d{2}$",
    ),
]

# How deep the published write schema is walked: a field, and an object field's own fields.
# `medications.schedule` is the one that needs the second level, and nothing reaches a third.
SCHEMA_DEPTH = 2

# health-info's `MEMORY_STATUS`: a superseded row stays in the list, so a filter is the only
# way to tell it from a live one without reading every statement.
MEMORY_STATUS: tuple[str, ...] = ("active", "superseded", "done")

# What health-info records about how a reading was taken; `METRIC_CONTEXT_VALUES` upstream.
CONTEXT_FIELDS: tuple[str, ...] = ("posture", "side", "fasted")

# The values that can date a row, in the order the collections carry them: a dose has `at`,
# a memory row `observed_at`, a programme `started`, and everything else `created_at`.
STAMP_FIELDS: tuple[str, ...] = (
    "at",
    "date",
    "start",
    "scheduled_for",
    "observed_at",
    "started",
    "collected_at",
    "created_at",
)

# The collections whose write schema carried `corrects_id` when this build was written. A cache
# rather than the rule: `_require_correctable` asks the document about any collection missing
# here, so one that gains the field upstream is written without this list changing.
CORRECTING_COLLECTIONS: frozenset[str] = frozenset(
    {
        "goals",
        "programs",
        "conditions",
        "injuries",
        "allergies",
        "medications",
        "vaccinations",
        "doses",
        "measurements",
        "memory",
    }
)

# The queue a retraction ask lands in: the one POST root no tick list governs, reached by
# `health_info_propose` rather than `health_info_create`. It is therefore not in
# WRITE_COLLECTIONS, and `allowed_here` alone would read as nothing writing there at all.
PROPOSAL_COLLECTION = "proposals"

# The child route a collection publishes beside its own POST for a dry run: the create's body,
# its key, its checks and its refusals, inside a transaction it rolls back. The segment is the
# only thing named here; the path is read from the document, so an upstream that publishes none
# keeps the probe's check local instead of being sent a route that does not exist.
DRY_RUN_SEGMENT = "validate"
# What a probe answers a supplied row with: the service's own verdict, or this side's reading of
# the document when that service publishes no such route.
DRY_RUN_SERVICE = "health-info"
DRY_RUN_LOCAL = "local"
# The parts of health-info's own `error` object that this side does not derive. `code` and
# `fields` come through every refusal; these travel untouched beside them, so a caller reads
# what that service said rather than a summary of it.
REFUSAL_DETAIL_KEYS: tuple[str, ...] = ("message", "details", "allowed", "required", "unknown")

# What a `measurements` row must carry, said once: the probe answers it instead of a field
# list alone, and the local refusal before a POST is the same sentence.
MEASUREMENT_METRIC_NOTE = (
    "measurements requires a metric code: one of get_vocabulary's `metrics`, with `value` in "
    "that metric's own unit or `components` for a panel such as blood_pressure"
)


def _local_refusal(message: str, fields: dict[str, str] | None = None) -> SiblingValidationError:
    """A row this side will not send, as a `422` whose code says the refusal is ours.

    `fields` says per field why, in health-info's own words, so a refusal raised here reads like
    one that service sent: a caller's loop over `fields` does not branch on who answered.
    """
    return SiblingValidationError(message, status=422, code="local_validation", fields=fields)


JSON_TYPES: dict[str, Any] = {
    "integer": int,
    "number": (int, float),
    "string": str,
    "boolean": bool,
    "array": list,
    "object": dict,
}

# OpenAPI states a length bound in camelCase and this module carries it in snake_case, so a
# document written either way brings the bound it published rather than dropping it.
BOUNDS: dict[str, str] = {
    "maxLength": "max_length",
    "minLength": "min_length",
    "minItems": "min_items",
    "maxItems": "max_items",
}
BOUND_NAMES = frozenset(("enum", "maximum", "minimum", *BOUNDS.values()))


def _typed(value: Any, kind: str) -> bool:
    """Whether a JSON value is that type; `true` is no number, whatever Python says."""
    expected = JSON_TYPES.get(kind)
    if expected is None:
        return True
    if kind in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, expected)


def _value_problem(spec: dict[str, Any], value: Any) -> str | None:
    """One value against one published field, in health-info's own per-field words."""
    kinds = [kind for kind in str(spec.get("type") or "").split(" | ") if kind]
    if value is None:
        return None if not kinds or "null" in kinds else "type"
    allowed = [kind for kind in kinds if kind != "null"]
    if allowed and not any(_typed(value, kind) for kind in allowed):
        return "type"
    closed = spec.get("enum")
    if isinstance(closed, list) and value not in closed:
        return "member"
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    low, high = spec.get("minimum"), spec.get("maximum")
    if number and isinstance(low, (int, float)) and value < low:
        return "range"
    if number and isinstance(high, (int, float)) and value > high:
        return "range"
    if isinstance(value, str):
        if isinstance(spec.get("max_length"), int) and len(value) > spec["max_length"]:
            return "too_long"
        if isinstance(spec.get("min_length"), int) and len(value) < spec["min_length"]:
            return "too_short"
    if isinstance(value, list):
        if isinstance(spec.get("min_items"), int) and len(value) < spec["min_items"]:
            return "too_short"
        if isinstance(spec.get("max_items"), int) and len(value) > spec["max_items"]:
            return "too_long"
        items = spec.get("items")
        if isinstance(items, dict):
            for entry in value:
                problem = _value_problem(items, entry)
                if problem is not None:
                    return problem
    return None


def _nested_problems(name: str, spec: dict[str, Any], value: Any) -> dict[str, str]:
    """A nested shape's own fields, checked against the branch its `type` names.

    The branch is the one health-info publishes under that discriminator, so an unknown
    type, a field the shape requires and a value its own bounds refuse are all named here.
    """
    if not isinstance(value, dict):
        return {}
    rules = spec.get("rules")
    union = isinstance(rules, dict)
    if union:
        kind = str(value.get("type"))
        shapes = rules.get("shapes")
        fields = shapes.get(kind) if isinstance(shapes, dict) else None
        if not isinstance(fields, dict):
            return {f"{name}.type": "member"}
        needed = (rules.get("required") or {}).get(kind) or []
    else:
        fields = spec.get("fields")
        if not isinstance(fields, dict):
            return {}
        needed = spec.get("required") or []
    problems: dict[str, str] = {}
    for inner in needed:
        if inner not in value:
            problems[f"{name}.{inner}"] = "required"
    for inner, inner_spec in fields.items():
        if inner in value and isinstance(inner_spec, dict):
            problem = _value_problem(inner_spec, value[inner])
            if problem is not None:
                problems[f"{name}.{inner}"] = problem
    for inner in value:
        # Only a union uses `type` as a discriminator; on a plain object it is a field like
        # any other, so one the shape does not declare is the unknown key it is.
        if inner not in fields and not (union and inner == "type"):
            problems[f"{name}.{inner}"] = "unknown"
    return problems


def _row_problems(creation: dict[str, Any], fields: dict[str, Any]) -> dict[str, str]:
    """Per field, why the published write schema would refuse this row.

    Only what that document states is checked: a required field left out, a key it does not
    declare, a value outside a closed set or a bound, and the cross-field rules of a nested
    shape. Everything it leaves open is that service's to answer, so a row this side blesses
    can still be refused upstream — which is why the tool says the check is local.
    """
    shapes = creation.get("fields")
    shapes = shapes if isinstance(shapes, dict) else {}
    problems: dict[str, str] = {}
    for name in creation.get("required") or []:
        if str(name) not in fields:
            problems[str(name)] = "required"
    for name, spec in shapes.items():
        if name not in fields or not isinstance(spec, dict):
            continue
        if (problem := _value_problem(spec, fields[name])) is not None:
            problems[str(name)] = problem
            continue
        problems.update(_nested_problems(str(name), spec, fields[name]))
    for name in fields:
        if name != "__probe__" and name not in shapes:
            problems[str(name)] = "unknown"
    return problems


def _row_refusal(
    collection: str, problems: dict[str, str], creation: dict[str, Any]
) -> SiblingValidationError:
    """One refusal naming every field that would be, in health-info's own words."""
    said = "; ".join(f"{name} is {code}" for name, code in sorted(problems.items()))
    message = f"health-info's published write schema would refuse this {collection} row: {said}"
    for name, code in problems.items():
        field, _, inner = name.partition(".")
        rules = (creation.get("rules") or {}).get(field)
        if inner == "type" and code == "member" and isinstance(rules, dict):
            kinds = ", ".join(str(kind) for kind in rules.get("types") or [])
            message += f"; the {field} types it accepts are {kinds}"
    return _local_refusal(message, fields=problems)


# The collections a row can be read from, each with what its route accepts. Hand-written
# because health-info publishes no param schema per collection, and because the two facts a
# caller needs — whether the route is windowed, and which sort keys it takes — are otherwise
# only discoverable by paying a 422. The tuple is that route's own `sort_query` keys.
ROWS: dict[str, tuple[bool, tuple[str, ...]]] = {
    "goals": (
        False,
        (
            "baseline_on",
            "by",
            "created_at",
            "direction",
            "id",
            "metric",
            "priority",
            "review_at",
            "status",
            "target",
            "updated_at",
        ),
    ),
    "programs": (
        False,
        ("created_at", "ended", "id", "name", "phase", "started", "updated_at"),
    ),
    "conditions": (
        False,
        ("created_at", "id", "name", "severity", "since", "status", "updated_at"),
    ),
    "injuries": (False, ("area", "created_at", "id", "since", "status", "updated_at")),
    "allergies": (False, ("created_at", "id", "severity", "substance")),
    "medications": (False, ("created_at", "id", "kind", "started", "stopped", "substance")),
    "vaccinations": (False, ("at", "created_at", "id", "vaccine")),
    "labs": (False, ("analyte", "collected_at", "created_at", "id", "panel")),
    "practitioners": (False, ("created_at", "id", "name")),
    "doses": (True, ("at", "created_at", "id", "scheduled_for", "status", "updated_at")),
    "measurements": (True, ("at", "created_at", "id", "metric", "value")),
    "events": (True, ("created_at", "end", "id", "kind", "start", "updated_at")),
    "symptoms": (
        True,
        ("created_at", "id", "name", "onset_at", "resolved_at", "severity", "updated_at"),
    ),
    "checkins": (True, ("at", "created_at", "id")),
    "notes": (True, ("at", "created_at", "id")),
    "appointments": (True, ("at", "created_at", "id", "status")),
    "memory": (
        True,
        ("created_at", "due_at", "id", "importance", "kind", "observed_at", "status"),
    ),
}

# The collections people author ahead of the day. A default window that stopped at today
# would hide the very row the question was about, so these reach forward instead.
FORWARD_REACH: frozenset[str] = frozenset({"appointments", "events"})

# Authored in panels, so a few a year: a 30-day default would answer empty after one quiet
# month. A named date is a real window, and an undated read still returns everything.
WINDOW_ON_DEMAND: frozenset[str] = frozenset({"labs"})

# How far ahead an undated read of those reaches. A year is the longest anyone books, and
# both collections are sparse: the extra span fetches no extra page.
FORWARD_WINDOW_DAYS = 365


def configured(settings: Settings) -> bool:
    return bool(settings.source_enabled(NAME)) and bool(
        settings.records_api_url and settings.records_api_token
    )


def skip_reason(settings: Settings) -> str:
    if not settings.source_enabled(NAME):
        return "turned off on the sources page"
    return "the URL and the token must both be entered on the sources page"


class RecordsSource:
    NAME: ClassVar[str] = NAME
    cache_namespace: ClassVar[str] = CACHE_NAMESPACE
    SERIES: ClassVar[frozenset[str]] = SERIES

    def __init__(
        self,
        settings: Settings,
        cache: CacheStore,
        client: SiblingClient | None = None,
    ):
        self.settings = settings
        self.cache = cache
        self._client = client or SiblingClient(
            NAME,
            settings.records_api_url or "",
            settings.records_api_token.get_secret_value() if settings.records_api_token else "",
            deadline=settings.sibling_deadline,
        )
        self._owns_client = client is None

    @property
    def tz(self) -> str:
        """The day this source buckets in, read per call: a zone adopted after it was built."""
        return self.settings.tz

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def refresh(self) -> int:
        return self.cache.refresh(self.cache_namespace)

    def _invalidate(self) -> int:
        """Drop every cached read a create could have changed, but keep what it cannot.

        Append-only upstream, and `/metrics` and `/vocabulary` are the registry document
        itself rather than rows: a write must not make either be re-read.
        """
        keep = {
            f"{self._key('metrics', {})}.json",
            f"{self._key('vocabulary', {})}.json",
            f"{self._key('openapi.json', {})}.json",
        }
        removed = 0
        for path in self.cache.namespace_dir(self.cache_namespace).iterdir():
            if path.is_file() and path.name not in keep:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    # One file this cannot remove must not leave every other read stale.
                    continue
                removed += 1
        self.cache.swept.pop(self.cache_namespace, None)
        return removed

    def _error(self, exc: BaseException) -> dict[str, Any]:
        """A read's failure: the message, the source, and the age of what a cache can serve."""
        age = self.cache.namespace_age_hours(self.cache_namespace)
        return {
            "error": str(exc),
            "source": self.NAME,
            "cache_age_hours": age,
            "cache_empty": age is None,
        }

    def _write_error(self, exc: BaseException, *, sent: bool = True) -> dict[str, Any]:
        """A write's failure: what upstream answered with, and whether the row can be there.

        A write touches no cache, so an age here would describe a file it never read: the
        cache keys belong to the read shape above and stay out of this one. `status` and
        `code` are whatever answered, write or the registry read before it. `outcome` is the
        one to branch on: every `4xx` is a refusal — including a `429` past its retries,
        since a throttled request is rejected before it reaches the view, so nothing was
        stored and re-sending cannot duplicate it — and so is anything raised before the row
        was sent, whatever status it carries, because the row cannot be anywhere. No status
        at all, or a `5xx` on the POST, is the case where it may have committed with its
        answer lost.

        `unanswered` is not a verdict on the row, so what follows it decides whether the
        surface stays append-only. A read-back says what landed; it cannot make a re-send
        safe. Without a key a retry is a new row, so the only safe retry of an unanswered
        attempt is one carrying the same `idempotency_key` the first attempt sent — with no
        key, health-info has nothing to recognise the attempt by, and this side mints none on
        the caller's behalf, because a key nobody sent would protect an attempt nobody named.

        `created` is null on every refusal, so a caller reads `outcome` rather than inferring
        success from which keys are present, and `fields` is upstream's own per-field tell
        wherever it sent one.
        """
        answer: dict[str, Any] = {"error": str(exc), "source": self.NAME}
        status = exc.status if isinstance(exc, SiblingError) else None
        if status is not None:
            answer["status"] = status
        code = exc.code if isinstance(exc, SiblingError) else None
        if code is not None:
            answer["code"] = code
        if isinstance(exc, SiblingError) and exc.fields:
            answer["fields"] = dict(exc.fields)
        if isinstance(exc, SiblingError):
            # health-info's own list of what a refused domain may be instead, where it sent
            # one: `allowed` is its registry, not a set this build keeps.
            allowed = exc.detail.get("allowed")
            if isinstance(allowed, list) and allowed:
                answer["allowed"] = [item for item in allowed if isinstance(item, str)]
        refused = not sent or (status is not None and 400 <= status < 500)
        answer["outcome"] = "refused" if refused else "unanswered"
        answer["created"] = None
        return answer

    def _key(self, path: str, params: dict[str, Any]) -> str:
        """A cache file name scoped to the upstream and the credential that answered.

        Two deployments sharing a cache directory would otherwise read each other's
        payloads: the path and the window alone do not identify the account.
        """
        clean = {k: v for k, v in params.items() if v is not None}
        material = "\x00".join(
            (
                self._client.base_url,
                self._client.credential_fingerprint,
                path,
                json.dumps(clean, sort_keys=True, default=str),
            )
        )
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
        slug = path.replace("/", "-")[:48] or "payload"
        return f"{slug}-{digest}"

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        key = self._key(path, params)
        cached = self.cache.read_json(self.cache_namespace, key)
        if cached is not None and isinstance(cached.get("payload"), dict):
            try:
                self._client.check_envelope(cached["payload"])
            except SiblingError:
                pass
            else:
                return cached["payload"]
        payload = await self._client.get(path, params, deadline=deadline)
        self.cache.write_json(
            self.cache_namespace,
            key,
            {
                "fetched_at": time.time(),
                "contract_version": payload.get("contract_version"),
                "registry_version": payload.get("registry_version"),
                "payload": payload,
            },
        )
        return payload

    async def _document(self, path: str) -> dict[str, Any]:
        """A route that answers the API's own document, cached like every other read.

        `/openapi.json` carries no `contract_version`, so the envelope check is what must
        not run here; the document is served without a token and with `Cache-Control:
        public, max-age=300`, which is the same five minutes this cache holds.
        """
        key = self._key(path, {})
        cached = self.cache.read_json(self.cache_namespace, key)
        if cached is not None and isinstance(cached.get("payload"), dict):
            return cached["payload"]
        payload = await self._client.get(path, envelope=False)
        self.cache.write_json(
            self.cache_namespace,
            key,
            {"fetched_at": time.time(), "payload": payload},
        )
        return payload

    async def _collect(
        self,
        path: str,
        start: str,
        end: str,
        *,
        deadline: float | None = None,
        refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Every row in a window, through the same five-minute cache as the rest.

        An empty window is cached: a log collection holds what was authored, so empty
        stays empty until someone writes.
        """
        return await self._collection(
            path,
            {"start": start, "end": end},
            deadline=deadline,
            cache_empty=True,
            refresh=refresh,
        )

    async def _collection(
        self,
        path: str,
        params: dict[str, Any],
        *,
        deadline: float | None = None,
        cache_empty: bool = True,
        refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        """A collection read through the same five-minute cache every other read uses.

        `get_profile` asks for these blocks on every turn, so an uncached read would be five
        requests a minute for an answer that has not changed. A create drops the namespace.
        A read cut short is not cached: one composite's tight deadline must not become the
        next caller's five-minute answer. An empty read is cached by default: a constraint
        block holds no window, and a check-in or memory row arrives by authoring, so empty
        stays empty until someone writes. The measurement readers pass `cache_empty=False`,
        because their window is filled by a sync and an empty answer may be that sync not
        having landed yet. `refresh` skips the read side and still writes: only this server's
        own writes drop the cache, so an answer about what is owed must not come from a file
        an entry authored in health-info's UI has not reached.
        """
        key = self._key(path, params)
        cached = None if refresh else self.cache.read_json(self.cache_namespace, key)
        if cached is not None and isinstance(cached.get("payload"), dict):
            stored = cached["payload"]
            items, more = stored.get("items"), stored.get("truncated")
            if isinstance(items, list) and isinstance(more, bool):
                return [row for row in items if isinstance(row, dict)], more
        rows, truncated = await self._client.pages(
            path, params, page_size=MAX_PAGE_SIZE, deadline=deadline
        )
        if (rows or cache_empty) and not truncated:
            # A window file holds every metric's rows, not one metric's points; the store
            # caps a namespace at MAX_FILES (500) and sweeps at 30-day retention.
            self.cache.write_json(
                self.cache_namespace,
                key,
                {
                    "fetched_at": time.time(),
                    "contract_version": self._client.contract_version,
                    "registry_version": self._client.registry_version,
                    "payload": {"items": rows, "truncated": truncated},
                },
            )
        return rows, truncated

    async def status(self) -> dict[str, Any]:
        started = time.perf_counter()
        out: dict[str, Any] = {
            "source": self.NAME,
            "base_url": self._client.base_url,
            "cache_age_hours": self.cache.namespace_age_hours(self.cache_namespace),
            "contract_degraded": self._client.contract_degraded,
        }
        try:
            health = await self._client.get("health")
        except Exception as exc:
            out.update(
                ok=False, error=str(exc), latency_ms=round((time.perf_counter() - started) * 1000)
            )
            return out
        seen = health.get("registry_version")
        out.update(
            ok=True,
            latency_ms=round((time.perf_counter() - started) * 1000),
            contract_version=health.get("contract_version"),
            registry_version=seen,
            app_version=health.get("version"),
            contract_warning=self._client.contract_warning,
        )
        changed = self._client.registry_changed
        if isinstance(seen, int) and changed is not None:
            # Once per change: the client already recorded the new value beside the settings.
            out["registry_changed"] = changed
            self._client.registry_changed = None
        try:
            registry = await self.metrics()
        except SiblingNotFound:
            out["metric_registry"] = {"available": False, "route": "/api/v1/metrics"}
        except SiblingError as exc:
            out["metric_registry"] = {"available": False, "error": str(exc)}
        else:
            unknown = sorted(set(registry) - set(priority.CODES))
            out["metric_registry"] = {
                "available": True,
                "codes": len(registry),
                "unknown_to_this_build": unknown,
            }
        return out

    # -- context ----------------------------------------------------------
    async def summary(self, *, deadline: float | None = None) -> dict[str, Any]:
        """The one-call context bundle: person, goals, programme, constraints, gaps."""
        return await self._get("summary", deadline=deadline)

    async def environment(self, *, deadline: float | None = None) -> dict[str, Any]:
        """The one environment page: gym access, equipment, work and cooking facilities.

        `/summary` carries two of its fields, and the state arrives only here, so the call
        is made whenever the domain is not already known to be unasked.
        """
        return await self._get("environment", deadline=deadline)

    async def allergies(
        self, *, deadline: float | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """The full allergy rows: `/summary` keeps four fields of them and drops `reaction`."""
        return await self._collection("allergies", {}, deadline=deadline)

    async def injuries(self, *, deadline: float | None = None) -> tuple[list[dict[str, Any]], bool]:
        """The full injury rows: their `limits[]` is the one machine-actionable prohibition."""
        return await self._collection("injuries", {}, deadline=deadline)

    async def conditions(
        self, *, deadline: float | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        return await self._collection("conditions", {}, deadline=deadline)

    async def memory(
        self, start: str | None, end: str | None, *, deadline: float | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """What the owner already concluded, windowed on `observed_at` upstream.

        No `start` is what keeps a pinned row observed years ago inside the answer.
        """
        return await self._collection("memory", {"start": start, "end": end}, deadline=deadline)

    async def goals(self) -> tuple[list[dict[str, Any]], bool]:
        """Every goal, inactive ones included: upstream pages this list and sorts by id."""
        return await self._client.pages("goals", {})

    async def programs(self) -> tuple[list[dict[str, Any]], bool]:
        """Every training block; `/summary` carries the current one without its workout types."""
        return await self._client.pages("programs", {})

    # -- logs -------------------------------------------------------------
    async def adherence(self, start: str, end: str) -> dict[str, Any]:
        return await self._get("adherence", {"start": start, "end": end})

    async def medications(self) -> tuple[dict[int, str], bool]:
        """Medication id to substance: a dose row names its course by id only."""
        rows, truncated = await self._collection("medications", {})
        names: dict[int, str] = {}
        for row in rows:
            identifier = row.get("id")
            substance = row.get("substance")
            if isinstance(identifier, int) and isinstance(substance, str) and substance.strip():
                names[identifier] = substance
        return names, truncated

    async def doses(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("doses", start, end)

    async def expected_doses(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        """health-info's own scheduling grid: one row per dose it expects in the window.

        Read fresh and never cached empty: the grid is authored in health-info's own UI, so
        both a stale file and an empty one would report a dose that is not owed.
        """
        return await self._collection(
            "expected-doses", {"start": start, "end": end}, cache_empty=False, refresh=True
        )

    async def symptoms(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("symptoms", start, end)

    async def checkins(
        self, start: str, end: str, *, deadline: float | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """How each day felt, 1-5 per field, plus the note: `/summary` carries none of it.

        A local day either side is read too, because upstream filters this window on its own
        clock: a check-in at 23:30 UTC belongs to the next day east of it, and one at 02:00
        to the day before west of it. Callers keep their own local day and drop the rest.
        """
        window = {
            "start": (parse_date(start) - timedelta(days=1)).isoformat(),
            "end": (parse_date(end) + timedelta(days=1)).isoformat(),
        }
        return await self._collection("checkins", window, deadline=deadline)

    async def notes(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("notes", start, end)

    async def events(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("events", start, end)

    async def appointments(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("appointments", start, end)

    async def vaccinations(self) -> tuple[list[dict[str, Any]], bool]:
        """Not windowed upstream: this collection takes no `start`/`end`."""
        return await self._collection("vaccinations", {})

    async def metric_registry(self) -> list[dict[str, Any]]:
        """health-info's metric registry rows, as that service publishes them."""
        payload = await self._get("metrics")
        return [item for item in payload.get("metrics") or [] if isinstance(item, dict)]

    async def metrics(self) -> dict[str, dict[str, Any]]:
        """health-info's metric registry: code to its unit and the `use` it accepts."""
        registry: dict[str, dict[str, Any]] = {}
        for item in await self.metric_registry():
            if item.get("code"):
                use = item.get("use")
                registry[str(item["code"])] = {
                    "unit": item.get("unit"),
                    "use": tuple(use) if isinstance(use, list) else (),
                }
        return registry

    async def create_record(
        self,
        collection: str,
        fields: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Write one row into health-info. A refusal names what is wrong, never a traceback.

        Every answer carries `outcome`: `created` with the row it stored, `refused` when
        nothing was stored, `unanswered` when the row may be there with its answer lost, and
        `probed` for a `__probe__` call, which writes nothing. `created` is null on every one
        but the first, so a caller reads one key instead of inferring success from the rest.

        `idempotency_key` names one attempt, and health-info answers the row that attempt
        already wrote instead of appending a second. That replay is still `created` — the row
        is there — with `replayed: true` beside it, so "did it land" never needs a second key.
        A `200` without a key proves nothing about a replay and answers no `replayed` key.

        A `__probe__` in `fields` is answered here rather than forwarded: that service knows no
        such field, so posting one only proved the field was not the one that failed. A probe
        that carries a row sends that row — and only that row — to the collection's own dry
        run, which is where `accepted` comes from.
        """
        if fields.get("__probe__") is True:
            try:
                return await self._probe(collection, fields, idempotency_key)
            except Exception as exc:
                return self._write_error(exc, sent=False)
        try:
            body = dict(fields)
            if "corrects_id" in body:
                await self._require_correctable(collection)
            if collection == "measurements":
                body = await self._measurement_body(body)
        except Exception as exc:
            return self._write_error(exc, sent=False)
        try:
            payload, location, status = await self._client.post(
                collection, body, idempotency_key=idempotency_key
            )
        except Exception as exc:
            answer: dict[str, Any] = self._write_error(exc)
        else:
            answer = {
                "outcome": "created",
                "collection": collection,
                "location": location,
                "created": payload.get("item") or payload,
                "warnings": payload.get("warnings"),
                "contract_version": payload.get("contract_version"),
            }
            if status == 200 and idempotency_key:
                # A key this owner already used: `created` above is the row that first attempt
                # wrote, and this one stored nothing. Keyless, a `200` says nothing of the sort.
                answer["replayed"] = True
        # After an attempted write, not a locally refused row: it may have committed even
        # when the answer was an error, and a cache failure changes nothing.
        try:
            self._invalidate()
        except Exception:
            pass
        return answer

    async def create_proposal(self, collection: str, row_id: int, reason: str) -> dict[str, Any]:
        """Ask health-info's owner to retract one row. Nothing is deleted here.

        The answer is `create_record`'s shape, with `collection` naming `proposals` because
        that is the row this stored. A `200` is health-info saying this account already has an
        open proposal for that row and nothing was written, which is its answer to any repeat
        ask rather than to a repeated key, so it is the one answer carrying `replayed` — and a
        retry after an `unanswered` attempt needs no key to be safe, because a lost ask that
        landed is found by row.

        No cache is invalidated: no cached read holds a proposal.
        """
        body = {"collection": collection, "row_id": row_id, "reason": reason}
        try:
            payload, location, status = await self._client.post("proposals", body)
        except Exception as exc:
            return self._write_error(exc)
        answer: dict[str, Any] = {
            "outcome": "created",
            "collection": "proposals",
            "location": location,
            "created": payload.get("item") or payload,
            "warnings": payload.get("warnings"),
            "contract_version": payload.get("contract_version"),
        }
        if status == 200:
            answer["replayed"] = True
        return answer

    async def set_domain_state(self, domain: str, state: str) -> dict[str, Any]:
        """Record that one domain was never asked about, or has none. No row is written.

        health-info refuses a domain it cannot answer this way with `invalid_state` beside the
        domains it can, and both travel unchanged: that set is its own registry, and a copy
        here would be a second list to keep in step with it.

        The readback is `/summary`, which is cached, so a standing answer left there as
        `unknown` would outlive the write that changed it.
        """
        try:
            # Encoded, dot segments included, so a domain cannot pick a different route;
            # which names are eligible stays health-info's own answer.
            payload, status = await self._client.put(
                f"state/{quote(domain, safe='').replace('.', '%2E')}", {"state": state}
            )
        except Exception as exc:
            return self._write_error(exc)
        finally:
            # After an attempted write, not a locally refused one: it may have committed
            # even when the answer was an error, and a cache failure changes nothing.
            try:
                self._invalidate()
            except Exception:
                pass
        stored = payload.get("state")
        stored = stored if isinstance(stored, dict) else {}
        answer: dict[str, Any] = {
            "outcome": "stored",
            "domain": stored.get("domain") or domain,
            "state": stored.get("state"),
            "status": status,
            "contract_version": payload.get("contract_version"),
        }
        return answer

    async def _probe(
        self,
        collection: str,
        fields: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """What one collection accepts, and what it would say about one row.

        The field list is health-info's own write schema, and a field it publishes as a
        discriminated union is answered with that union's `rules` beside it: the shapes it
        accepts, what each one requires, and the bounds of its own fields.

        `fields` is the probe call's own body apart from `__probe__`, and only a row is ever
        sent upstream, never the marker. A row is checked here first — the shape, and then the
        checks a write runs before sending — so a row this side would refuse costs no round
        trip. One it lets through goes to that collection's own dry run where the document
        publishes one: `dry_run` says whose verdict the answer carries and `accepted` is that
        verdict, which stays absent where the check stayed local. `created` is null on every
        one of them, because nothing was written either way.
        """
        document = await self._document("openapi.json")
        try:
            collections = _write_surface(document, set(self.settings.write_collections()))
        except SiblingError as exc:
            # A document no shape can be read from is this build declining to answer, not the
            # source being unwell, so it answers the one envelope every refusal uses.
            raise _local_refusal(f"{collection} could not be probed: {exc}") from exc
        entry = collections.get(collection) or {}
        creation = entry.get("creation") or {}
        supplied = {
            str(name): value for name, value in (fields or {}).items() if name != "__probe__"
        }
        problems = _row_problems(creation, supplied) if creation and supplied else {}
        if problems:
            raise _row_refusal(collection, problems, creation)
        body = dict(supplied)
        if body:
            # The checks a real write runs besides the shape, so a probe cannot answer green
            # for a row this side would refuse before sending it. The body is what a create
            # would send, so the dry run is asked about the same row.
            if "corrects_id" in body:
                await self._require_correctable(collection)
            if collection == "measurements":
                body = await self._measurement_body(body)
        answer: dict[str, Any] = {
            "outcome": "probed",
            "collection": collection,
            "source": self.NAME,
            "created": None,
            "readable": collection in ROWS,
            "writable": bool(entry.get("writable")),
            "allowed_here": bool(entry.get("allowed_here")),
            "required": creation.get("required"),
            "fields": creation.get("fields"),
            "accepts_corrects_id": bool(creation.get("accepts_corrects_id")),
            "rules": creation.get("rules"),
            "checked": bool(creation and supplied),
        }
        if creation and supplied:
            answer["check"] = (
                "checked against the shape health-info publishes, not by that service: a row "
                "this one lets through can still be refused upstream"
            )
        elif not creation:
            answer["check"] = (
                f"{collection} publishes no write shape, so nothing about a row was checked"
            )
        if collection == "measurements":
            answer["metric"] = MEASUREMENT_METRIC_NOTE
        route = entry.get("validate") if supplied else None
        if route is None:
            if supplied:
                answer["dry_run"] = DRY_RUN_LOCAL
            return answer
        # The route is the document's own: its last segment is the root the client prefixes, so
        # a collection whose mark name differs from that segment still asks what is published.
        root = str(entry.get("path") or "")
        segment = str(route)[len(root) :].lstrip("/")
        answer.update(
            await self._dry_run(f"{root.rsplit('/', 1)[-1]}/{segment}", body, idempotency_key)
        )
        return answer

    async def _dry_run(
        self,
        route: str,
        body: dict[str, Any],
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        """One row through health-info's own dry run: the create's checks, and no write.

        The route is the one that service publishes beside the collection's POST, so the answer
        is a create's without the row: the same schema, registry, unit and context rules, the
        same warnings, the same refusals, inside a transaction it rolls back. `accepted` is
        that verdict and `would_create` the row a create would have stored; `created` stays
        null, because nothing was stored.
        """
        try:
            payload, _location, _status = await self._client.post(
                route, body, idempotency_key=idempotency_key, dry_run=True
            )
        except SiblingError as exc:
            # Nothing was sent to be written, so every failure here is that service's verdict
            # about the row and never an unanswered write: `sent=False` is what says so. The
            # parts of its own `error` object this side does not derive travel untouched.
            answer: dict[str, Any] = self._write_error(exc, sent=False)
            answer["dry_run"] = DRY_RUN_SERVICE
            answer["accepted"] = False
            for key in REFUSAL_DETAIL_KEYS:
                value = exc.detail.get(key)
                if value is not None:
                    answer[key] = value
            return answer
        return {
            "dry_run": DRY_RUN_SERVICE,
            "accepted": True,
            "warnings": payload.get("warnings"),
            "would_create": payload.get("item") or payload,
            "check": (
                "health-info ran this row through its own create checks and wrote nothing: "
                "`accepted` is its verdict and `would_create` the row a write would have stored"
            ),
        }

    async def _require_correctable(self, collection: str) -> None:
        """Refuse `corrects_id` only where that collection's write schema declares none.

        `CORRECTING_COLLECTIONS` is this build's cached answer, so a collection on it costs no
        read. For one it does not list, the document decides: a collection that gained the
        field upstream is written rather than refused by a list that went stale. A document
        that cannot be read — an error, or a `200` whose body carries no `paths`, carries
        something else there, carries an empty `paths`, or marks no collection — still
        refuses, because a field that
        may not exist should not be sent, but it says only what it checked — that this build
        cannot vouch for the field — rather than claiming a schema it never saw.
        """
        listed = ", ".join(sorted(CORRECTING_COLLECTIONS))
        if collection in CORRECTING_COLLECTIONS:
            return
        try:
            document = await self._document("openapi.json")
            collections = _write_surface(document, set(self.settings.write_collections()))
        except Exception as exc:
            raise _local_refusal(
                f"corrects_id on {collection} was not sent: this build knows only {listed} to "
                f"declare the field, and health-info's write schema could not be read to check "
                f"it ({exc}), so this build cannot vouch for it"
            ) from exc
        entry = collections.get(collection)
        if entry is None:
            raise _local_refusal(
                f"corrects_id on {collection} was not sent: health-info's document marks no "
                f"{collection} collection, so its write schema was not read to check the field, "
                f"and this build cannot vouch for it"
            )
        if bool((entry.get("creation") or {}).get("accepts_corrects_id")):
            return
        raise _local_refusal(
            f"{collection} takes no corrects_id: health-info supersedes a row only where its "
            f"write schema declares that field, which is {listed}"
        )

    async def _measurement_body(self, body: dict[str, Any]) -> dict[str, Any]:
        """The row with its metric code resolved, or a refusal raised rather than sent."""
        raw = str(body.get("metric") or "").strip()
        if not raw:
            raise _local_refusal(MEASUREMENT_METRIC_NOTE)
        code = priority.normalise(raw) or raw.casefold()
        try:
            registry = await self.metrics()
        except SiblingNotFound as exc:
            raise SiblingNotFound(
                "health-info does not serve /api/v1/metrics, so a measurements code cannot be "
                "checked against its registry; the other collections still accept writes",
                status=exc.status,
                code=exc.code,
            ) from exc
        except SiblingError as exc:
            raise SiblingError(
                f"the health-info metric registry could not be read: {exc}",
                status=exc.status,
                code=exc.code,
            ) from exc
        entry = registry.get(code)
        if entry is None:
            listed = ", ".join(sorted(registry)) or "none"
            raise _local_refusal(
                f"health-info does not list the metric {code!r}; it lists {listed}"
            )
        use = entry.get("use") or ()
        needed = "panel" if "components" in body else "log"
        if needed not in use:
            accepts = ", ".join(use) or "no use"
            raise _local_refusal(
                f"{code} accepts {accepts} upstream, not {needed}, so it cannot be written to "
                "measurements"
            )
        return {**body, "metric": code}

    async def metric_points(
        self, metric: str, start: str, end: str
    ) -> tuple[list[tuple[str, float]], bool]:
        """One value per local day for a metric code, as the resolver reads it.

        `/measurements` takes no metric filter, so the window is read whole and filtered
        here. One window is one cached read, however many metrics ask for it.
        """
        rows, truncated = await self._collection(
            "measurements", {"start": start, "end": end}, cache_empty=False
        )
        return A.day_points(
            [row for row in rows if row.get("metric") == metric], self.tz
        ), truncated

    async def blood_pressure_panels(
        self, start: str, end: str
    ) -> tuple[list[dict[str, Any]], bool, dict[str, Any] | None]:
        """Blood-pressure panels with their components, as the merged answer reads them.

        health-info stores a reading as a `blood_pressure` row whose `value` is null and
        whose systolic, diastolic and pulse children are its components, which is the shape
        `analysis.blood_pressure` already reads. The third value is the window clamp, which
        this service never applies. The context a reading was taken in is gathered into one
        `context` object here, because `/measurements` renders those fields flat and reading
        only a nested object would report every reading as carrying none.
        """
        rows, truncated = await self._collection(
            "measurements", {"start": start, "end": end}, cache_empty=False
        )
        panels = [
            {**row, "context": _measurement_context(row)}
            for row in rows
            if row.get("metric") == "blood_pressure"
        ]
        return panels, truncated, None

    async def dose_rows(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        """Taken doses as one row per local day: the shape the impact analysis reads.

        A dose event is a point in time, so each taken dose becomes its own day row.
        The stamps resolve through `local_days`, the same rule the timeline groups on,
        so a dose late in the UTC evening is the next local day in both tools.
        """
        doses, truncated = await self.doses(start, end)
        taken: list[tuple[dict[str, Any], str]] = []
        for dose in doses:
            stamp = str(dose.get("at") or dose.get("scheduled_for") or "")
            if str(dose.get("status") or "") != "taken" or not stamp:
                continue
            taken.append((dose, stamp))
        names: dict[int, str] = {}
        names_truncated = False
        if taken:
            names, names_truncated = await self.medications()
        days = local_days([{"at": stamp} for _dose, stamp in taken], self.tz)
        rows: list[dict[str, Any]] = [
            {
                "substance": _substance(dose, names),
                "kind": "medication",
                "date": day,
                "end_date": day,
                "every_days": None,
            }
            for (dose, _stamp), day in zip(taken, days, strict=True)
            if day
        ]
        return rows, truncated or names_truncated

    # -- tools ------------------------------------------------------------
    async def get_medicine_logs(self, start_date: DateStr, end_date: DateStr) -> dict[str, Any]:
        """Logged doses and symptoms in a window, per substance and per day.

        `slots` is health-info's own scheduling grid joined with the doses it holds, so the
        answer names the dose that is missing rather than only counting it: `unlogged` is a
        dose that was expected and never answered, `due` one whose time has not arrived.
        The dose list and the grid are read fresh, because a dose is logged in health-info's
        own UI and only this server's writes drop the cache. `slots` keeps the newest
        `default_page_limit` of them and `truncated.slots` says it did — a long window holds
        thousands — while `unlogged_today` counts the whole window. A schedule read that
        fails leaves every old key in place and says so in `slots_unavailable`.
        """
        try:
            validate_range(start_date, end_date)
        except ValueError as exc:
            return {"error": str(exc)}
        try:
            doses, dose_more = await self._collect("doses", start_date, end_date, refresh=True)
            symptoms, symptom_more = await self.symptoms(start_date, end_date)
            names: dict[int, str] = {}
            names_more = False
            if doses:
                names, names_more = await self.medications()
            adherence = await self.adherence(start_date, end_date)
        except Exception as exc:
            return self._error(exc)
        slots: list[dict[str, Any]] = []
        slot_more = False
        slot_error: str | None = None
        try:
            slots, slot_more = await self.expected_doses(start_date, end_date)
        except SiblingNotFound:
            slot_error = "health-info does not serve /api/v1/expected-doses"
        except Exception as exc:
            slot_error = str(exc)
        slot_rows, unlogged_today = _slot_answers(slots, doses, self.tz)
        cap = page_count(None, self.settings.default_page_limit)
        slots_total = len(slot_rows)
        by_substance: dict[str, dict[str, Any]] = {}
        for dose in _named(doses, names):
            name = str(dose.get("substance") or "unknown")
            entry = by_substance.setdefault(name, {"logged": 0, "taken": 0, "skipped": 0})
            entry["logged"] += 1
            status = str(dose.get("status") or "")
            if status in {"taken", "skipped"}:
                entry[status] += 1
        answer: dict[str, Any] = {
            "period": {"start": start_date, "end": end_date},
            "source": self.NAME,
            "doses_logged": len(doses),
            "by_substance": by_substance,
            "adherence": {
                key: adherence.get(key)
                for key in ("expected", "taken", "skipped", "unlogged", "coverage")
            },
            "slots": slot_rows[-cap:],
            "slots_total": slots_total,
            "unlogged_today": unlogged_today,
            "symptoms": [
                {
                    "name": row.get("name"),
                    "severity": row.get("severity"),
                    "interference": row.get("interference"),
                    "onset_at": row.get("onset_at"),
                    "resolved_at": row.get("resolved_at"),
                    "body_area": row.get("body_area"),
                }
                for row in symptoms
            ],
            "truncated": {
                "doses": dose_more,
                "symptoms": symptom_more,
                "medications": names_more,
                "expected_doses": slot_more,
                "slots": slots_total > cap,
            },
        }
        if slot_error is not None:
            answer["slots_unavailable"] = {"available": False, "error": slot_error}
        return answer

    async def get_labs(
        self,
        analyte: str | None = None,
        start_date: LabWindowDate = None,
        end_date: LabWindowDate = None,
        limit: PageLimit = None,
    ) -> dict[str, Any]:
        """Lab analytes as recorded, with the report's own reference bounds.

        `panel` is the category a row belongs to ("lipids", "metabolic"), not one draw,
        so rows of every historical draw in the same category come back together.
        Whole groups are returned up to `limit`; a group larger than `limit` on its own
        is cut to `limit` and named in `partial_panels`, and the groups that do not fit
        at all are named in `panels_omitted` rather than reported as analytes that were
        never measured.

        `analyte` is the route's own filter, sent trimmed: it matches without case and
        answers a code's whole family, so `alat`, `P-ALAT` and `S-ALAT` return the same
        rows. What an unfamiliar spelling covers — one that service's table does not list,
        folded to its family — is that service's reading of the codes this account stored,
        so this build neither widens that nor narrows it.

        `start_date`/`end_date` window the read on `collected_at`: a start with no end ends
        today, an end with no start covers the 30 days before it, and the two must span at
        most 1830 days inclusive — both services cap there, so a wider span is a refusal
        rather than a paged loop. An undated read returns everything.

        `analytes` answers "what tests do I have?" from the full read, before the row cap:
        one entry per `analyte_family`, newest first by `collected_at` then the higher
        numeric id — 0 when the row carries none, and a `collected_at` that does not parse
        ranks last but still counts in `count` — holding that row's value or value_text,
        its qualifier, unit, reference bounds and `analyte_code`, with `count` the rows
        this read fetched for the family. A row whose dict carries no
        `analyte_family` — an older health-info — stays in `panels` but out of `analytes`.
        The block is bounded by the distinct families in the rows rather than capped: tens
        of entries, roughly 6 KB at the known families, so it needs no cap — revisit at
        hundreds. `count` counts what this read fetched, not the account: upstream paging
        stops after 20 pages of 1000, and `fetch_truncated` says when that cap bit, which
        is when an `analytes` count is incomplete; `truncated` also fires when the panel
        cap bit.

        A row carries `value` or `value_text`, never both — upstream enforces exactly
        one — and a censor mark only ever belongs to a number, never to a text value: a
        censored print is always `value` with its mark in `qualifier` beside it (quote
        them together, `>90` never the bare `90`, and compare it to nothing), while
        upstream serves a text result with no mark.
        """
        cap = page_count(limit, self.settings.default_page_limit)
        wanted = (analyte or "").strip()
        params: dict[str, Any] = {"analyte": wanted} if wanted else {}
        if start_date or end_date:
            try:
                today = parse_date(today_local(self.tz))
                end = parse_date(end_date) if end_date is not None else today
                start = (
                    parse_date(start_date)
                    if start_date is not None
                    else end - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
                )
                validate_range(start.isoformat(), end.isoformat())
            except ValueError as exc:
                return {"error": str(exc)}
            params["start"] = start.isoformat()
            params["end"] = end.isoformat()
        try:
            rows, more = await self._collection("labs", params)
        except Exception as exc:
            return self._error(exc)
        collected = pd.to_datetime(
            pd.Series(
                [str(row.get("collected_at") or "") for row in rows],
                dtype="string",
            ),
            format="ISO8601",
            utc=True,
            errors="coerce",
        )
        last: str | None = None
        newest: Any = None
        for row, instant in zip(rows, collected, strict=True):
            if pd.isna(instant) or (newest is not None and instant <= newest):
                continue
            newest = instant
            last = str(row.get("collected_at") or "") or None
        by_family: dict[str, list[tuple[float, int, dict[str, Any]]]] = {}
        for row, instant in zip(rows, collected, strict=True):
            family = row.get("analyte_family")
            if not family:
                continue
            stamp = instant.timestamp() if not pd.isna(instant) else float("-inf")
            by_family.setdefault(str(family), []).append((stamp, _identifier(row), row))
        ranked: list[tuple[tuple[float, int], dict[str, Any]]] = []
        for family, members in by_family.items():
            members.sort(key=lambda member: (member[0], member[1]), reverse=True)
            top = members[0][2]
            ranked.append(
                (
                    (members[0][0], members[0][1]),
                    {
                        "family": family,
                        "newest": top.get("collected_at"),
                        "value": top.get("value"),
                        "value_text": top.get("value_text"),
                        "qualifier": top.get("qualifier"),
                        "unit": top.get("unit"),
                        "ref_low": top.get("ref_low"),
                        "ref_high": top.get("ref_high"),
                        "count": len(members),
                        "code": top.get("analyte_code"),
                    },
                )
            )
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(str(row.get("panel") or "unpanelled"), []).append(row)
        panels: dict[str, list[dict[str, Any]]] = {}
        omitted: list[str] = []
        partial: list[str] = []
        kept = 0
        for name, members in grouped.items():
            room = cap - kept
            if len(members) <= room:
                panels[name] = members
                kept += len(members)
            elif not panels and room > 0:
                panels[name] = members[:room]
                kept = cap
                partial.append(name)
            else:
                omitted.append(name)
        return {
            "source": self.NAME,
            "count": kept,
            "panels": panels,
            "panels_omitted": omitted,
            "partial_panels": partial,
            "analytes": [entry for _key, entry in ranked],
            "last_collected_at": last,
            "truncated": more or bool(omitted) or bool(partial),
            "fetch_truncated": more,
            "narrative": (
                "Values are returned exactly as recorded, with the report's own reference "
                "bounds. Nothing here is interpreted, graded or compared to a range. A row "
                "carries value or value_text, never both (upstream enforces exactly one), "
                "and a censor mark only ever belongs to a number, never to a text value: a "
                "censored print is always value with its mark in qualifier beside it, "
                "quoted together (>90, never the bare 90) and compared to nothing, while "
                "upstream serves a text result with no mark."
            ),
            "contract_version": self._client.contract_version,
            "registry_version": self._client.registry_version,
        }

    async def get_health_timeline(
        self,
        start_date: DateStr,
        end_date: DateStr,
        limit: PageLimit = None,
    ) -> dict[str, Any]:
        """Every log entity in a window, merged on the local day it happened."""
        try:
            validate_range(start_date, end_date)
        except ValueError as exc:
            return {"error": str(exc)}
        cap = page_count(limit, self.settings.default_page_limit)
        fetched: dict[str, tuple[list[dict[str, Any]], bool]] = {}
        try:
            doses, doses_more = await self.doses(start_date, end_date)
            names: dict[int, str] = {}
            names_more = False
            if doses:
                names, names_more = await self.medications()
            fetched["doses"] = (_named(doses, names), doses_more or names_more)
            fetched["symptoms"] = await self.symptoms(start_date, end_date)
            fetched["notes"] = await self.notes(start_date, end_date)
            fetched["events"] = await self.events(start_date, end_date)
            fetched["appointments"] = await self.appointments(start_date, end_date)
            shots, shots_more = await self.vaccinations()
            fetched["vaccinations"] = (
                [
                    shot
                    for shot, day in zip(shots, local_days(shots, self.tz), strict=True)
                    if start_date <= day <= end_date
                ],
                shots_more,
            )
        except Exception as exc:
            return self._error(exc)
        rows: list[dict[str, Any]] = []
        for entity, (items, _more) in fetched.items():
            for item in items:
                rows.append(
                    {
                        "entity": entity,
                        "at": item.get("at")
                        or item.get("onset_at")
                        or item.get("start")
                        or item.get("date"),
                        "date": item.get("date"),
                        "label": _label(entity, item),
                        "detail": _detail(entity, item),
                    }
                )
        rows = _newest_first(rows, self.tz)
        truncated = len(rows) > cap
        shown = rows[:cap]
        days: dict[str, list[dict[str, Any]]] = {}
        for row, day in zip(shown, local_days(shown, self.tz), strict=True):
            if day:
                days.setdefault(day, []).append(row)
        return {
            "period": {"start": start_date, "end": end_date},
            "source": self.NAME,
            "counts": {entity: len(items) for entity, (items, _more) in fetched.items()},
            "days": days,
            "truncated": truncated,
            "fetch_truncated": {entity: more for entity, (_items, more) in fetched.items() if more}
            or None,
        }

    async def get_memory(
        self,
        subject: str | None = None,
        contains: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        pinned: bool | None = None,
        start_date: DateOrNone = None,
        end_date: DateOrNone = None,
        limit: MemoryLimit = None,
    ) -> dict[str, Any]:
        """What was already concluded here: pinned first, then open follow-ups, then newest.

        A domain the owner switched off in health-info still serves its rows: that switch
        decides whether the domain is a gap in `get_profile`, not what is stored here.

        The lookup, not a search index: `/memory` has no field filters upstream, so
        `subject`, `contains`, `kind`, `status` and `pinned` filter the rows this read
        fetched. `subject` matches health-info's normalised slug, `contains` is a
        case-insensitive substring of the subject or the statement, and `status` is that
        service's own `active`/`superseded`/`done`. `window_count` is what the window held
        before filtering, so "no rows at all" and "nothing matched" never look alike.
        `fetch_truncated` means upstream had more pages; `truncated` means this read kept
        fewer rows than it matched.
        """
        if settings_disabled(self.settings):
            return {
                "available": False,
                "reason": "disabled",
                "note": "the memory block is switched off on the settings page",
            }
        if status is not None and status.strip().casefold() not in MEMORY_STATUS:
            return {
                "error": f"Unknown memory status {status!r}",
                "allowed": list(MEMORY_STATUS),
            }
        try:
            start = parse_date(start_date) if start_date is not None else None
            end = parse_date(end_date) if end_date is not None else parse_date(today_local(self.tz))
        except ValueError as exc:
            return {"error": str(exc)}
        if start is not None and start > end:
            return {"error": f"start_date {start_date} is after end_date {end.isoformat()}"}
        cap = MEMORY_LIMIT if limit is None else max(1, min(int(limit), MEMORY_LIMIT))
        try:
            rows, more = await self.memory(start_date, end.isoformat())
        except Exception as exc:
            return {**self._error(exc), "available": False, "reason": "unavailable"}
        matched = [
            row for row in rows if _memory_matches(row, subject, contains, kind, status, pinned)
        ]
        shown = A.memory_order(matched)[:cap]
        answer: dict[str, Any] = {
            "available": True,
            "source": self.NAME,
            "rows": shown,
            "count": len(shown),
            "window_count": len(rows),
            "truncated": len(matched) > cap,
            "fetch_truncated": more,
            "window": {"start": start_date, "end": end.isoformat()},
            "order": (
                "pinned first, then open follow_ups by due_at, then newest; "
                "importance ranks inside each group"
            ),
        }
        if not shown:
            answer["note"] = (
                "this account has no memory rows in the window"
                if not rows
                else "none of the rows in the window match these filters"
            )
        return answer

    async def get_vocabulary(self) -> dict[str, Any]:
        """The closed value sets health-info publishes, in that service's own words.

        `enums` is keyed by registry tuple, never by the field that accepts one, so that
        service publishes the pairing beside it: `write_fields` names the tuple each
        enum-typed field a write can send is checked against. Both are forwarded as that
        service published them, so a field its write schema does not accept — a memory row's
        `status` among them — is absent by design, and a field it starts checking arrives
        without this build changing. `units` is `{display,
        aliases}` rather than which unit a metric is stored in, which is `/api/v1/metrics`.
        `context` holds the `posture`, `side` and `fasted` a measurement can record, and
        `fasted` is a boolean in a body though a string here. `anchors` labels each check-in
        field's low and high end rather than listing codes to send. `metrics` is the code list
        a `measurements` row must pick from — the code, its unit and the `use` this service
        allows it — which is the one closed set that service publishes elsewhere. Each
        upstream block is forwarded whole, with the `contract_version` and
        `registry_version` it was published at.
        """
        try:
            payload = await self._get("vocabulary")
        except SiblingNotFound:
            # Not a per-row read, so a 404 here means this health-info predates the route.
            return self._error(SiblingNotFound("health-info does not serve /api/v1/vocabulary"))
        except (SiblingError, OSError) as exc:
            answer = self._error(exc)
            if not isinstance(exc, SiblingError):
                # An unusable cache directory is not health-info being unavailable.
                answer["cache_fault"] = True
            return answer
        answer: dict[str, Any] = {**payload, "source": self.NAME}
        try:
            codes = await self.metric_registry()
        except SiblingNotFound:
            answer["metrics"] = {"available": False, "route": "/api/v1/metrics"}
        except (SiblingError, OSError) as exc:
            answer["metrics"] = {"available": False, "error": str(exc)}
        else:
            answer["metrics"] = {"available": True, "codes": codes}
        return answer

    async def health_info_rows(
        self,
        collection: str,
        start_date: DateOrNone = None,
        end_date: DateOrNone = None,
        sort: str | None = None,
        limit: PageLimit = None,
    ) -> dict[str, Any]:
        """One collection as far as this read went, ordered by local day, each id in hand.

        Newest day first, except that the nearest upcoming day leads for `appointments` and
        `events`, whose window reaches a year ahead: "what is next" is that collection's first
        row. The dispatch is the
        `ROWS` table in this module rather than a guess: a collection
        whose route takes no window is read without one however the dates are filled, and a
        sort key that route does not offer is refused by name instead of dropped. Nothing
        here picks a winner among the rows, which is the point — a second programme row
        shows up as a second id, where a tool that ranks rows to one cannot say so.

        What was left out is stated rather than implied: `window` is the window that was
        read, 30 days ending today when the caller gave no dates — and ending a year ahead
        for `appointments` and `events`, whose rows are authored before the day — and a route
        that takes no window reads all it has. `labs` is window on demand: an undated read
        returns everything with `window` null and no `ignored_dates`, and a named date makes
        the shared rules apply — a start with no end ends today, an end with no start covers
        the 30 days before it. `truncated` means this read kept fewer rows
        than it fetched, and `fetch_truncated` means upstream had more pages than the cap
        allowed.
        """
        spec = ROWS.get(collection)
        if spec is None:
            return {
                "error": f"health-info has no collection named {collection!r}",
                "collections": sorted(ROWS),
            }
        if collection in CONTEXT_BLOCKS and not self.settings.context_enabled(collection):
            return {
                "available": False,
                "reason": "disabled",
                "note": f"the {collection} block is switched off on the settings page",
            }
        windowed, keys = spec
        windowed = windowed or (collection in WINDOW_ON_DEMAND and bool(start_date or end_date))
        today = today_local(self.tz)
        params: dict[str, Any] = {}
        window: dict[str, str] | None = None
        if windowed:
            try:
                today_date = parse_date(today)
                named_end = parse_date(end_date) if end_date is not None else None
                # The start anchors to today, so a forward collection keeps its 30 past days;
                # a named end still anchors it, as it always did.
                start = (
                    parse_date(start_date)
                    if start_date is not None
                    else (named_end or today_date) - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
                )
                # Only an unanswered end reaches forward: a caller who named one meant it. The
                # shared cap then bounds the days reached forward, never a span the caller named
                # and never the end before today — a start too far back stays a refusal.
                end = named_end or today_date
                if collection in FORWARD_REACH and named_end is None:
                    end = min(
                        today_date + timedelta(days=FORWARD_WINDOW_DAYS),
                        max(today_date, start + timedelta(days=MAX_RANGE_DAYS - 1)),
                    )
                validate_range(start.isoformat(), end.isoformat())
            except ValueError as exc:
                return {"error": str(exc)}
            window = {"start": start.isoformat(), "end": end.isoformat()}
            params.update(window)
        if sort is not None:
            key = sort.lstrip("-")
            if key not in keys:
                return {
                    "error": f"{collection} does not sort on {key!r}",
                    "sort_keys": list(keys),
                }
            params["sort"] = sort
        cap = page_count(limit, self.settings.default_page_limit)
        try:
            # A measurements window is filled by a sync rather than by authoring, so an empty
            # one may be that sync not having landed yet; every other collection here is
            # authored, and empty stays empty until someone writes.
            rows, more = await self._collection(
                collection, params, cache_empty=collection != "measurements"
            )
        except Exception as exc:
            return {**self._error(exc), "available": False, "reason": "unavailable"}
        days = local_days([{"at": _stamp(row)} for row in rows], self.tz)
        by_day = _by_local_day(rows, days)
        if collection in FORWARD_REACH:
            by_day = _upcoming_first(by_day, today)
        ordered = [row for row, _day in by_day]
        shown = ordered[:cap]
        order = (
            f"the nearest upcoming local day in {self.tz} first, then the past newest first, "
            "id ascending inside a day; a row with no readable stamp keeps its upstream "
            "place at the end"
            if collection in FORWARD_REACH
            else f"newest local day in {self.tz} first, then id ascending; a row with no "
            "readable stamp keeps its upstream place at the end"
        )
        answer: dict[str, Any] = {
            "available": True,
            "source": self.NAME,
            "collection": collection,
            "rows": shown,
            "count": len(shown),
            "ids": [_identifier(row) for row in shown],
            "window": window,
            "sorted_by": sort or "the route's own default",
            "order": order,
            "truncated": len(ordered) > cap,
            "fetch_truncated": more,
        }
        if not windowed and (start_date is not None or end_date is not None):
            answer["ignored_dates"] = {"start_date": start_date, "end_date": end_date}
        if not shown:
            # An empty window is not an empty account: a row dated after `end` is outside it.
            answer["note"] = (
                f"this account has no {collection} rows in the window"
                if windowed
                else f"this account has no {collection} rows"
            )
        return answer

    async def health_info_schema(self) -> dict[str, Any]:
        """Every collection health-info marks, and the body its POST route accepts.

        Read from `/api/v1/openapi.json`, which that service serves without a token and
        pins with its own tests, and cached for the one freshness window. `fields` is the
        write schema's own property list: the JSON type, the bounds it carries, and whether
        the field can be left out. A closed set that lives in that service's registry rather
        than in the schema is not here — `get_vocabulary`'s `write_fields` is the pairing for
        those. Nothing is guessed: when the document cannot be read this answers an error and
        no `collections` at all, so a caller cannot mistake an unread shape for a free-form
        one.
        """
        try:
            document = await self._document("openapi.json")
            collections = _write_surface(document, set(self.settings.write_collections()))
        except Exception as exc:
            return {**self._error(exc), "available": False, "reason": "unavailable"}
        return {
            "available": True,
            "source": self.NAME,
            "openapi": document.get("openapi"),
            "collections": collections,
            "note": (
                "`allowed_here` is this install's writes block; a collection it does not tick "
                "is refused by health_info_create however writable upstream is. That is not "
                "the same as nothing writing there: `written_by` names the tool that posts to "
                "a writable root, and it is health_info_propose for proposals, which no tick "
                "list governs. Enum values are not in this document: read get_vocabulary's "
                "write_fields for those. Neither tool exists while no collection is ticked, "
                "so `written_by` is absent for every root then."
            ),
        }

    def tools(self) -> list[Any]:
        return [
            self.get_medicine_logs,
            self.get_labs,
            self.get_health_timeline,
            self.get_memory,
            self.get_vocabulary,
            self.health_info_rows,
            self.health_info_schema,
        ]


def settings_disabled(settings: Settings) -> bool:
    """Whether the settings page switches the memory block off, so a memory read is refused."""
    return not settings.context_enabled("memory")


def _identifier(row: dict[str, Any]) -> int:
    """A row's id as a number, or 0 where it carries none: only used for ordering and naming."""
    try:
        return int(row.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _stamp(row: dict[str, Any]) -> str:
    """The one value that dates a row, in the order health-info's collections carry them."""
    for key in STAMP_FIELDS:
        value = row.get(key)
        if value:
            return str(value)
    return ""


def _by_local_day(rows: list[dict[str, Any]], days: list[str]) -> list[tuple[dict[str, Any], str]]:
    """Newest local day first, and the id ascending inside that day.

    Two sorts on purpose: the day has to descend while the id climbs, and one comparison
    cannot do both. A row whose stamp does not parse has no day, so it sorts after every
    dated row and keeps the order upstream gave it.
    """
    by_id = sorted(zip(rows, days, strict=True), key=lambda pair: _identifier(pair[0]))
    return sorted(by_id, key=lambda pair: pair[1], reverse=True)


def _upcoming_first(
    keyed: list[tuple[dict[str, Any], str]], today: str
) -> list[tuple[dict[str, Any], str]]:
    """The nearest day from today onwards first, then the past newest first, id ascending.

    A collection authored ahead of the day answers "what is next" from its first row, which
    newest first cannot do once the window reaches into the future. A row with no readable
    day has no place in that split, so it stays where `_by_local_day` left it, at the end.
    """
    ahead = sorted(
        (pair for pair in keyed if pair[1] and pair[1] >= today),
        key=lambda pair: (pair[1], _identifier(pair[0])),
    )
    behind = [pair for pair in keyed if not (pair[1] and pair[1] >= today)]
    return [*ahead, *behind]


def _resolve(spec: Any, document: dict[str, Any]) -> dict[str, Any]:
    """The schema a `$ref` names, inside this one document, or the schema itself."""
    if not isinstance(spec, dict):
        return {}
    ref = spec.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return spec
    node: Any = document
    for part in ref[2:].split("/"):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def _field_shape(spec: dict[str, Any], document: dict[str, Any], depth: int = 1) -> dict[str, Any]:
    """One property as a write needs it: its type, its bounds, and what it nests.

    pydantic renders `int | None` as an `anyOf` of the type and `null`, so the branch that
    names a type is the one to read; a closed set is either on the schema or inside a branch.
    An object field keeps one level of its own `properties`, because `schedule` answering
    `{"type": "object"}` is a shape no caller can fill in. A union of shapes chosen by `type`
    reads as `object`, and its own per-type rules ride along beside it.
    """
    schema = _resolve(spec, document)
    branches = [branch for branch in schema.get("anyOf") or [] if isinstance(branch, dict)]
    branches = [_resolve(branch, document) for branch in branches] or [schema]
    types = [
        "object" if branch.get("oneOf") else str(branch["type"])
        for branch in branches
        if branch.get("type") or branch.get("oneOf")
    ]
    out: dict[str, Any] = {"type": " | ".join(types) or "any"}
    for source in [schema, *branches]:
        for key, bound in source.items():
            name = BOUNDS.get(key, key)
            if name in BOUND_NAMES and name not in out:
                out[name] = bound
    if "default" in schema:
        out["default"] = schema["default"]
    for source in [schema, *branches]:
        if isinstance(source.get("items"), dict):
            out["items"] = _field_shape(source["items"], document, depth + 1)
            break
    objects = [
        source
        for source in [schema, *branches]
        if isinstance(source.get("properties"), dict) or "additionalProperties" in source
    ]
    if objects and depth < SCHEMA_DEPTH:
        nested = objects[0]
        properties = nested.get("properties")
        if isinstance(properties, dict):
            out["fields"] = {
                str(name): _field_shape(item, document, depth + 1)
                for name, item in properties.items()
            }
        if nested.get("required"):
            out["required"] = [str(name) for name in nested["required"]]
        if "additionalProperties" in nested:
            out["additionalProperties"] = nested["additionalProperties"]
    return out


def _literal(spec: Any) -> str | None:
    """The one value a discriminator property allows, if it allows exactly one."""
    if not isinstance(spec, dict):
        return None
    const = spec.get("const")
    if isinstance(const, str):
        return const
    closed = spec.get("enum")
    if isinstance(closed, list) and len(closed) == 1 and isinstance(closed[0], str):
        return closed[0]
    return None


def _shapes(spec: Any, document: dict[str, Any]) -> list[dict[str, Any]]:
    """The typed shapes a field is one of, each resolved against this one document.

    pydantic renders `Schedule | None` as an `anyOf` of the discriminator and `null`, so the
    `oneOf` inside that branch is the one to read; a field that is one object answers itself.
    """
    schema = _resolve(spec, document)
    candidates = [schema]
    branches = schema.get("anyOf")
    if isinstance(branches, list):
        candidates.extend(_resolve(branch, document) for branch in branches)
    for candidate in candidates:
        inner = candidate.get("oneOf") if isinstance(candidate, dict) else None
        if isinstance(inner, list):
            return [branch for branch in (_resolve(item, document) for item in inner) if branch]
    return candidates


def _union_shapes(spec: Any, document: dict[str, Any]) -> dict[str, Any] | None:
    """Each shape a field allows, by its `type`, with what that shape requires and takes.

    health-info models the five medicine schedule shapes behind one discriminator, so the
    fields of each arrive here with its own bounds. A field that is no such union answers
    None and gets no `rules` key.
    """
    shapes: dict[str, Any] = {}
    for shape in _shapes(spec, document):
        properties = shape.get("properties")
        if not isinstance(properties, dict):
            continue
        kind = _literal(properties.get("type"))
        if kind is None:
            continue
        shapes[kind] = {
            "required": [str(name) for name in shape.get("required") or [] if str(name) != "type"],
            "fields": {
                str(name): _field_shape(item, document)
                for name, item in properties.items()
                if name != "type"
            },
        }
    return shapes if len(shapes) > 1 else None


def _shape_rules(spec: Any, document: dict[str, Any]) -> dict[str, Any] | None:
    """One nested field's rules, read from the shapes health-info publishes.

    Nothing is transcribed: a shape added or changed upstream arrives with the next read of
    the document, and the fields it names are the ones that service's own schema carries.
    """
    shapes = _union_shapes(spec, document)
    if shapes is None:
        return None
    needed = {name for shape in shapes.values() for name in shape["required"]}
    shared = None
    for shape in shapes.values():
        names = set(shape["fields"])
        shared = names if shared is None else shared & names
    return {
        "types": list(shapes),
        "required": {kind: shape["required"] for kind, shape in shapes.items()},
        "shapes": {kind: shape["fields"] for kind, shape in shapes.items()},
        "optional_on_every_type": sorted((shared or set()) - needed),
    }


def _creation(operation: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    """The POST body of one route: the fields it takes and the ones it insists on.

    Every step tolerates a body that is not the shape OpenAPI describes, because a document
    this build only reads must never fail the tool it answers. A field published as a
    discriminated union — `medications.schedule` today — says so under its own `rules`, and
    under `rules` on the collection beside its fields.
    """
    body = operation.get("requestBody")
    content = body.get("content") if isinstance(body, dict) else None
    media = content.get("application/json") if isinstance(content, dict) else None
    schema = _resolve(media.get("schema") if isinstance(media, dict) else {}, document)
    required = [str(name) for name in schema.get("required") or []]
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    fields = {str(name): _field_shape(spec, document) for name, spec in properties.items()}
    rules: dict[str, Any] = {}
    for name, spec in properties.items():
        derived = _shape_rules(spec, document)
        if derived is not None:
            rules[str(name)] = derived
            fields[str(name)]["rules"] = derived
    answer: dict[str, Any] = {
        "required": required,
        "fields": fields,
        "accepts_corrects_id": "corrects_id" in fields,
    }
    if rules:
        answer["rules"] = rules
    return answer


def _write_surface(document: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    """The collections one document marks, or the error that says it names none.

    A `200` carrying a proxy's answer, a `paths` that is not an object and an empty
    `{"paths": {}}` are three documents no write surface can be read from. Each of them used to
    fall through to an answer about whether a collection declares `corrects_id`, which is a
    claim about a schema that was never read. One guard here is the guard at all three call
    sites.
    """
    paths = document.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise SiblingError(
            "health-info answered a document with no paths, so its write surface cannot be read"
        )
    collections = _collections(document, allowed)
    if not collections:
        raise SiblingError(
            "health-info's document marks no collection with `x-collection` on a list "
            "operation, so its write surface cannot be read (a copy cached before the marks "
            "may be what answered)"
        )
    return collections


def _collections(document: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    """Every collection the document marks, with what each one accepts.

    A collection is what health-info marks with `x-collection` on its list operation: the name
    it calls itself and whether a POST on the same path writes it. Read rather than inferred
    from a path's shape, so a singleton, a dry run and `/health` are not reported as
    collections that accept a row.
    """
    collections: dict[str, Any] = {}
    paths = document.get("paths")
    if not isinstance(paths, dict):
        return collections
    for path, operations in paths.items():
        if not isinstance(operations, dict):
            continue
        operation = operations.get("get")
        mark = operation.get("x-collection") if isinstance(operation, dict) else None
        if not isinstance(mark, dict):
            continue
        name = str(mark.get("name") or "")
        if not name:
            continue
        if name in collections:
            raise SiblingError(
                f"health-info's document marks {name} on two paths, so which one it writes "
                "cannot be read"
            )
        root = path.rstrip("/")
        methods = sorted(verb.upper() for verb in operations if not verb.startswith("x-"))
        entry: dict[str, Any] = {
            "path": path,
            "methods": methods,
            "writable": mark.get("writable") is True,
            "allowed_here": name in allowed,
        }
        tool = _written_by(name, methods)
        if tool is not None and allowed:
            entry["written_by"] = tool
        post = operations.get("post")
        if isinstance(post, dict):
            entry["creation"] = _creation(post, document)
        dry_run = _dry_run_route(paths, root)
        if dry_run is not None:
            entry["validate"] = dry_run
        collections[name] = entry
    return collections


def _dry_run_route(paths: dict[str, Any], root: str) -> str | None:
    """The dry run this collection publishes, as the document writes it, or None.

    Read rather than assumed: the document names its own paths, so the route is that
    collection's root plus `validate` where the document publishes one, and a service that
    publishes none — an older health-info — answers nothing here.
    """
    for path, operations in paths.items():
        if not isinstance(operations, dict) or "{" in path:
            continue
        candidate = path.rstrip("/")
        if candidate != f"{root}/{DRY_RUN_SEGMENT}":
            continue
        methods = {str(verb).upper() for verb in operations if not str(verb).startswith("x-")}
        if "POST" in methods:
            return candidate
    return None


def _written_by(name: str, methods: Sequence[str]) -> str | None:
    """The tool that posts to this root, or None when neither of them does.

    `allowed_here` answers one question — would `health_info_create` accept this — and a
    readable no is not the same as "nothing here writes": `proposals` is a POST root no tick
    list governs, and `health_info_propose` is the tool that fills it. `_collections` drops
    the name again when no collection is ticked, because then neither tool is registered and
    naming one would send a caller after a tool this install does not have.
    """
    if "POST" not in methods:
        return None
    if name == PROPOSAL_COLLECTION:
        return "health_info_propose"
    return "health_info_create" if name in WRITE_COLLECTIONS else None


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().casefold()).strip("-")


def _measurement_context(row: dict[str, Any]) -> dict[str, Any] | None:
    """The context a reading was taken in, or None when the row states none.

    `/measurements` returns `posture`, `side` and `fasted` flat on the row; the nested
    `context` object belongs to the write schema. A row that already carries one is left
    alone, so a payload that nests them is not read as contextless either.
    """
    stored = row.get("context")
    if isinstance(stored, dict) and stored:
        return stored
    kept = {name: row.get(name) for name in CONTEXT_FIELDS if row.get(name) is not None}
    return kept or None


def _instant(value: Any) -> Any:
    """The moment a stamp names, or NaT.

    The two endpoints render the same instant differently — `/expected-doses` writes the
    installation offset, `/doses` writes `Z` — so comparing the stamps as text joins
    nothing, and every taken dose would read as owed.
    """
    return pd.to_datetime(str(value or ""), format="ISO8601", utc=True, errors="coerce")


def _dose_key(row: dict[str, Any]) -> tuple[str, str]:
    """A medication and the instant it was expected at, canonicalised to UTC text.

    `at` is the fallback because a dose row names the moment it answers in either field
    depending on how it was authored.
    """
    instant = _instant(row.get("scheduled_for") or row.get("at"))
    stamp = "" if pd.isna(instant) else str(instant.tz_convert("UTC").isoformat())
    return str(row.get("medication_id")), stamp


def _slot_answers(
    slots: Sequence[dict[str, Any]], doses: Sequence[dict[str, Any]], tz: str
) -> tuple[list[dict[str, Any]], int]:
    """One row per expected dose, oldest first, and how many of today's were never answered.

    A slot is answered by a taken or skipped dose carrying the same `medication_id` at the
    same instant; the first such dose read wins, so a duplicated answer is not counted twice.
    A slot whose instant has not arrived is `due`, which is not the same answer as
    `unlogged` and is the difference this join exists for. A stamp that cannot be parsed
    names no slot, so it closes none.
    """
    answered: dict[tuple[str, str], str] = {}
    for dose in doses:
        status = str(dose.get("status") or "")
        key = _dose_key(dose)
        if status in {"taken", "skipped"} and key[1]:
            answered.setdefault(key, status)
    now = pd.Timestamp.now(tz="UTC")
    today = today_local(tz)
    days = local_days([{"at": str(slot.get("scheduled_for") or "")} for slot in slots], tz)
    stamped: list[tuple[str, dict[str, Any]]] = []
    unlogged_today = 0
    for slot, day in zip(slots, days, strict=True):
        scheduled = str(slot.get("scheduled_for") or "")
        instant = _instant(scheduled)
        status = answered.get(_dose_key(slot))
        if status is None:
            status = "due" if pd.notna(instant) and instant > now else "unlogged"
        stamped.append(
            (
                "" if pd.isna(instant) else str(instant),
                {
                    "scheduled_for": scheduled,
                    "substance": slot.get("substance"),
                    "strength": slot.get("strength"),
                    "unit": slot.get("unit"),
                    "status": status,
                },
            )
        )
        if status == "unlogged" and day == today:
            unlogged_today += 1
    # Oldest first, so the caller can keep the newest ones and know which they kept.
    stamped.sort(key=lambda item: item[0])
    return [row for _instant_text, row in stamped], unlogged_today


def _memory_matches(
    row: dict[str, Any],
    subject: str | None,
    contains: str | None,
    kind: str | None,
    status: str | None,
    pinned: bool | None,
) -> bool:
    """Whether one row answers the lookup: equality on its fields, text by search."""
    if subject is not None:
        wanted = _slug(subject)
        # A subject with nothing to slug names no row, rather than every row with no subject.
        if not wanted or _slug(str(row.get("subject") or "")) != wanted:
            return False
    if kind is not None and str(row.get("kind") or "").casefold() != kind.strip().casefold():
        return False
    if status is not None:
        # A row health-info does not stamp reads as `active`, which is its own model default.
        stored = str(row.get("status") or "active").strip().casefold()
        if stored != status.strip().casefold():
            return False
    if pinned is not None and bool(row.get("pinned")) is not pinned:
        return False
    if contains is not None:
        wanted = contains.strip().casefold()
        text = f"{row.get('subject') or ''} {row.get('statement') or ''}".casefold()
        return wanted in text
    return True


def _substance(row: dict[str, Any], names: dict[int, str]) -> str | None:
    """The substance of the course a row references, or None when it is not known."""
    identifier: Any = row.get("medication_id")
    return names.get(identifier)


def _named(doses: list[dict[str, Any]], names: dict[int, str]) -> list[dict[str, Any]]:
    """Dose rows carrying the substance of the medication course they reference."""
    return [{**dose, "substance": _substance(dose, names)} for dose in doses]


def _newest_first(rows: list[dict[str, Any]], tz: str) -> list[dict[str, Any]]:
    """Newest local day first, then newest instant inside that day.

    Sorting on the instant alone puts a date-only value at UTC midnight, so west
    of UTC an event dated tomorrow loses to a dose taken late tonight. A row
    whose day or stamp cannot be parsed keeps its place at the end.
    """
    days = local_days(rows, tz)
    stamps = pd.to_datetime(
        pd.Series([str(row.get("at") or row.get("date") or "") for row in rows], dtype="string"),
        format="ISO8601",
        utc=True,
        errors="coerce",
    )
    dated: list[tuple[str, Any, int, dict[str, Any]]] = []
    undated: list[dict[str, Any]] = []
    for index, (row, day, stamp) in enumerate(zip(rows, days, stamps, strict=True)):
        if not day:
            undated.append(row)
        else:
            dated.append((day, stamp, index, row))
    dated.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [row for _day, _stamp, _index, row in dated] + undated


def local_days(rows: list[dict[str, Any]], tz: str) -> list[str]:
    """The installation-local calendar day each row happened on.

    A date-only value is already a local date; a timestamp is converted to `tz`
    before truncation, so a dose late in the UTC evening lands on the next day.
    A missing or unparseable stamp maps to `""`, which callers drop.
    """
    stamps = pd.Series(
        [str(row.get("date") or row.get("at") or "") for row in rows], dtype="string"
    )
    return [local_day_str(day) for day in to_local_dates(stamps, tz)]


def _label(entity: str, row: dict[str, Any]) -> str:
    for key in ("name", "substance", "vaccine", "reason", "kind", "notes"):
        value = row.get(key)
        if value:
            return str(value)
    return entity


def _detail(entity: str, row: dict[str, Any]) -> dict[str, Any]:
    keep = {
        "doses": ("status", "substance", "dose", "scheduled_for", "reason"),
        "symptoms": ("severity", "interference", "body_area", "trigger"),
        "notes": ("tags", "body"),
        "events": ("kind", "start", "end", "note"),
    }.get(entity, tuple(row.keys()))
    return {key: row.get(key) for key in keep if row.get(key) is not None}


def build(settings: Settings, cache: CacheStore) -> RecordsSource:
    return RecordsSource(settings, cache)
