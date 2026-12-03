"""`health-info` source: the authored context this server used to read from files.

Person, environment, goals, programme, conditions, injuries, allergies, regimen,
doses, measurements, symptoms, check-ins, notes, labs and memory live in that
service, behind `/api/v1`. This module reads them and never writes: its method
list is GET only, and `tests/test_sources_readonly.py` fails the build if that
stops being true.

The scheduling grid for expected doses and adherence lives there too, so this
module asks that service instead of re-deriving a second answer.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, ClassVar

import pandas as pd

from ..config import Settings
from ..sibling import MAX_PAGE_SIZE, SiblingClient, SiblingError, page_count
from ..store import CacheStore
from ..utils import local_day_str, to_local_dates, validate_range
from .base import AGENTS_ALL, DateStr, PageLimit

NAME = "records"
CACHE_NAMESPACE = "records"

EXPOSURE: dict[str, frozenset[str]] = {
    "get_medicine_logs": frozenset({"health-coach"}),
    "get_labs": frozenset({"health-coach"}),
    "get_health_timeline": AGENTS_ALL,
}


def configured(settings: Settings) -> bool:
    return bool(settings.records_api_url and settings.records_api_token)


def skip_reason(settings: Settings) -> str:
    return "RECORDS_API_URL and RECORDS_API_TOKEN must both be set"


class RecordsSource:
    NAME: ClassVar[str] = NAME
    cache_namespace: ClassVar[str] = CACHE_NAMESPACE

    def __init__(
        self,
        settings: Settings,
        cache: CacheStore,
        client: SiblingClient | None = None,
    ):
        self.settings = settings
        self.cache = cache
        self.tz = settings.tz
        self._client = client or SiblingClient(
            NAME,
            settings.records_api_url or "",
            settings.records_api_token.get_secret_value() if settings.records_api_token else "",
            deadline=settings.sibling_deadline,
        )
        self._owns_client = client is None

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def refresh(self) -> int:
        return self.cache.refresh(self.cache_namespace)

    def _error(self, exc: BaseException) -> dict[str, Any]:
        age = self.cache.namespace_age_hours(self.cache_namespace)
        return {
            "error": str(exc),
            "source": self.NAME,
            "cache_age_hours": age,
            "cache_empty": age is None,
        }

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

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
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
        payload = await self._client.get(path, params)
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

    async def _collect(self, path: str, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        """Every row in a window, read at the upstream maximum page size."""
        return await self._client.pages(path, {"start": start, "end": end}, page_size=MAX_PAGE_SIZE)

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
        out.update(
            ok=True,
            latency_ms=round((time.perf_counter() - started) * 1000),
            contract_version=health.get("contract_version"),
            registry_version=health.get("registry_version"),
            app_version=health.get("version"),
            contract_warning=self._client.contract_warning,
        )
        return out

    # -- context ----------------------------------------------------------
    async def summary(self) -> dict[str, Any]:
        """The one-call context bundle: person, goals, programme, constraints, gaps."""
        return await self._get("summary")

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
        rows, truncated = await self._client.pages("medications", {})
        names: dict[int, str] = {}
        for row in rows:
            identifier = row.get("id")
            substance = row.get("substance")
            if isinstance(identifier, int) and isinstance(substance, str) and substance.strip():
                names[identifier] = substance
        return names, truncated

    async def doses(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("doses", start, end)

    async def symptoms(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("symptoms", start, end)

    async def notes(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("notes", start, end)

    async def events(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("events", start, end)

    async def appointments(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("appointments", start, end)

    async def vaccinations(self) -> tuple[list[dict[str, Any]], bool]:
        """Not windowed upstream: this collection takes no `start`/`end`."""
        return await self._client.pages("vaccinations", {})

    async def dose_rows(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        """Taken doses as one row per local day: the shape the impact analysis reads.

        A dose event is a point in time, so each taken dose becomes its own day row.
        The stamps resolve through `_local_days`, the same rule the timeline groups on,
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
        days = _local_days([{"at": stamp} for _dose, stamp in taken], self.tz)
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
        """Logged doses and symptoms in a window, per substance and per day."""
        try:
            validate_range(start_date, end_date)
        except ValueError as exc:
            return {"error": str(exc)}
        try:
            doses, dose_more = await self.doses(start_date, end_date)
            symptoms, symptom_more = await self.symptoms(start_date, end_date)
            names: dict[int, str] = {}
            names_more = False
            if doses:
                names, names_more = await self.medications()
            adherence = await self.adherence(start_date, end_date)
        except Exception as exc:
            return self._error(exc)
        by_substance: dict[str, dict[str, Any]] = {}
        for dose in _named(doses, names):
            name = str(dose.get("substance") or "unknown")
            entry = by_substance.setdefault(name, {"logged": 0, "taken": 0, "skipped": 0})
            entry["logged"] += 1
            status = str(dose.get("status") or "")
            if status in {"taken", "skipped"}:
                entry[status] += 1
        return {
            "period": {"start": start_date, "end": end_date},
            "source": self.NAME,
            "doses_logged": len(doses),
            "by_substance": by_substance,
            "adherence": {
                key: adherence.get(key)
                for key in ("expected", "taken", "skipped", "unlogged", "coverage")
            },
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
            },
        }

    async def get_labs(
        self,
        analyte: str | None = None,
        limit: PageLimit = None,
    ) -> dict[str, Any]:
        """Lab analytes as recorded, with the report's own reference bounds."""
        cap = page_count(limit, self.settings.default_page_limit)
        try:
            rows, more = await self._client.pages("labs", {}, page_size=MAX_PAGE_SIZE)
        except Exception as exc:
            return self._error(exc)
        if analyte:
            wanted = analyte.strip().casefold()
            rows = [row for row in rows if wanted in str(row.get("analyte") or "").casefold()]
        truncated = more or len(rows) > cap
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
        rows = rows[:cap]
        panels: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            panels.setdefault(str(row.get("panel") or "unpanelled"), []).append(row)
        return {
            "source": self.NAME,
            "count": len(rows),
            "panels": panels,
            "last_collected_at": last,
            "truncated": truncated,
            "narrative": (
                "Values are returned exactly as recorded, with the report's own reference "
                "bounds. Nothing here is interpreted, graded or compared to a range."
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
                    for shot, day in zip(shots, _local_days(shots, self.tz), strict=True)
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
        for row, day in zip(shown, _local_days(shown, self.tz), strict=True):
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

    def tools(self) -> list[Any]:
        return [self.get_medicine_logs, self.get_labs, self.get_health_timeline]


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
    days = _local_days(rows, tz)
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


def _local_days(rows: list[dict[str, Any]], tz: str) -> list[str]:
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
