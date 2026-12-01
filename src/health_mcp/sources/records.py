"""`health-info` source: the authored context this server used to read from files.

Person, environment, goals, programme, conditions, injuries, allergies, regimen,
doses, measurements, symptoms, check-ins, notes, labs and memory live in that
service, behind `/api/v1`. This module reads them and never writes: its method
list is GET only, and `tests/test_sources_readonly.py` fails the build if that
stops being true.

The scheduling grid for expected doses and adherence also lives there now, so
`utils.event_days` and the local grid are gone: one service owns the schedule, and
asking it is cheaper than re-deriving a second answer.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, ClassVar

import pandas as pd

from ..config import Settings
from ..sibling import SiblingClient, SiblingError, page_count, windows
from ..store import CacheStore
from ..utils import to_local_dates, validate_range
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

    @staticmethod
    def _key(path: str, params: dict[str, Any]) -> str:
        clean = {k: v for k, v in params.items() if v is not None}
        digest = hashlib.sha256(
            (path + json.dumps(clean, sort_keys=True, default=str)).encode("utf-8")
        ).hexdigest()[:16]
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

    async def _collect(
        self, path: str, start: str, end: str, *, limit: int | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """Every row in a window, split to the upstream span cap."""
        items: list[dict[str, Any]] = []
        truncated = False
        for lo, hi in windows(start, end):
            page, more = await self._client.pages(
                path, {"start": lo, "end": hi}, page_size=page_count(limit, 200)
            )
            items.extend(page)
            truncated = truncated or more
        return items, truncated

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

    async def person(self) -> dict[str, Any]:
        return await self._get("person")

    async def goals(self) -> list[dict[str, Any]]:
        payload = await self._get("goals")
        items = payload.get("items")
        return [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []

    async def programs(self) -> list[dict[str, Any]]:
        payload = await self._get("programs")
        items = payload.get("items")
        return [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []

    # -- logs -------------------------------------------------------------
    async def adherence(self, start: str, end: str) -> tuple[dict[str, Any], bool]:
        payload = await self._get("adherence", {"start": start, "end": end})
        return payload, False

    async def expected_doses(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("expected-doses", start, end)

    async def doses(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("doses", start, end)

    async def symptoms(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("symptoms", start, end)

    async def checkins(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("checkins", start, end)

    async def notes(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("notes", start, end)

    async def events(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("events", start, end)

    async def appointments(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("appointments", start, end)

    async def vaccinations(self) -> tuple[list[dict[str, Any]], bool]:
        """Not windowed upstream: this collection takes no `start`/`end`."""
        return await self._client.pages("vaccinations", {})

    async def measurements(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        return await self._collect("measurements", start, end)

    async def dose_rows(self, start: str, end: str) -> tuple[list[dict[str, Any]], bool]:
        """Taken doses as one row per local day: the shape the impact analysis reads.

        A dose event is a point in time, so each taken dose becomes its own day row.
        Converting the timestamp here keeps the UTC-to-local rule in one place.
        """
        doses, truncated = await self.doses(start, end)
        rows: list[dict[str, Any]] = []
        for dose in doses:
            if str(dose.get("status") or "") != "taken":
                continue
            stamp = str(dose.get("at") or dose.get("scheduled_for") or "")
            if not stamp:
                continue
            day = str(to_local_dates(pd.Series([stamp]), self.tz).iloc[0])[:10]
            rows.append(
                {
                    "substance": dose.get("substance"),
                    "kind": "medication",
                    "date": day,
                    "end_date": day,
                    "every_days": None,
                }
            )
        return rows, truncated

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
            adherence, _ = await self.adherence(start_date, end_date)
        except Exception as exc:
            return self._error(exc)
        by_substance: dict[str, dict[str, Any]] = {}
        for dose in doses:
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
            "truncated": {"doses": dose_more, "symptoms": symptom_more},
        }

    async def get_labs(
        self,
        analyte: str | None = None,
        limit: PageLimit = None,
    ) -> dict[str, Any]:
        """Lab analytes as recorded, with the report's own reference bounds."""
        try:
            params: dict[str, Any] = {"limit": page_count(limit, 200)}
            payload = await self._client.get("labs", params)
        except Exception as exc:
            return self._error(exc)
        items = payload.get("items")
        rows = [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []
        if analyte:
            wanted = analyte.strip().casefold()
            rows = [row for row in rows if wanted in str(row.get("analyte") or "").casefold()]
        panels: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            panels.setdefault(str(row.get("panel") or "unpanelled"), []).append(row)
        last = max(
            (str(row.get("collected_at") or "") for row in rows),
            default=None,
        )
        return {
            "source": self.NAME,
            "count": len(rows),
            "panels": panels,
            "last_collected_at": last or None,
            "narrative": (
                "Values are returned exactly as recorded, with the report's own reference "
                "bounds. Nothing here is interpreted, graded or compared to a range."
            ),
            "contract_version": payload.get("contract_version"),
            "registry_version": payload.get("registry_version"),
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
        cap = page_count(limit, 100)
        fetched: dict[str, tuple[list[dict[str, Any]], bool]] = {}
        try:
            fetched["doses"] = await self.doses(start_date, end_date)
            fetched["symptoms"] = await self.symptoms(start_date, end_date)
            fetched["notes"] = await self.notes(start_date, end_date)
            fetched["events"] = await self.events(start_date, end_date)
            fetched["appointments"] = await self.appointments(start_date, end_date)
            shots, shots_more = await self.vaccinations()
            fetched["vaccinations"] = (
                [row for row in shots if start_date <= str(row.get("at") or "")[:10] <= end_date],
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
        rows.sort(key=lambda row: str(row.get("at") or ""), reverse=True)
        truncated = len(rows) > cap
        days: dict[str, list[dict[str, Any]]] = {}
        for row in rows[:cap]:
            days.setdefault(str(row.get("date") or str(row.get("at") or "")[:10]), []).append(row)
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
        "checkins": ("energy", "mood", "hunger", "soreness", "sleep_quality", "stress"),
        "notes": ("tags", "body"),
        "events": ("kind", "start", "end", "note"),
    }.get(entity, tuple(row.keys()))
    return {key: row.get(key) for key in keep if row.get(key) is not None}


def build(settings: Settings, cache: CacheStore) -> RecordsSource:
    return RecordsSource(settings, cache)
