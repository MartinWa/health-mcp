"""`omron-data` source: OMRON connect blood pressure and body composition.

The sibling's read API at `/api/v1` stores one row per reading, and a blood
pressure measurement is a panel: a `blood_pressure` row whose `value` is null
plus `systolic_bp`, `diastolic_bp` (and sometimes `pulse`) children. A panel and
its components are one reading, so this module asks for
`level=panel&include=components` in a single call and counts panels only.

Its `Z` timestamps came from a wall-clock CSV import, so they are absolute only
relative to the installation's zone: every window here is built from local
calendar dates, and every answer is grouped on the local day.

Reads are GET everywhere, except the one post in `sources/records.py`; the writes
are health-info's create and nothing here writes. `tests/test_sources_readonly.py`
holds that line.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from datetime import time as clock
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from .. import analysis as A
from ..config import Settings
from ..sibling import MAX_PAGE_SIZE, SiblingClient, SiblingError
from ..store import CacheStore
from ..utils import MAX_RANGE_DAYS, tzinfo, validate_range
from .base import AGENTS_ALL, DateStr, MaxPoints, SeriesFlag

NAME = "omron"
CACHE_NAMESPACE = "omron"

CLAMP_NOTE = (
    "the upstream caps a request at 1830 days of elapsed time and this window crosses a clock "
    "change, so the request stops at window_clamped.until instead of the last instant of the "
    "final local day"
)

EXPOSURE: dict[str, frozenset[str]] = {
    "get_blood_pressure": AGENTS_ALL,
    "get_body_composition": AGENTS_ALL,
    # Omron supplies body weight, so an omron-only install registers the merged trend.
    "get_weight_trend": AGENTS_ALL,
}

SERIES: frozenset[str] = frozenset({"blood_pressure", "body_fat_pct", "body_weight"})

# The two metric codes the composites resolve out of the body panel it already fetched.
RESOLVED_METRICS: frozenset[str] = frozenset({"body_fat_pct", "body_weight"})

# The nine body readings this server reports. The registry is read at call time,
# so a code that upstream retires drops out instead of reading as empty.
BODY_METRICS = frozenset(
    {
        "body_weight",
        "bmi",
        "body_fat_pct",
        "skeletal_muscle_pct",
        "body_water_pct",
        "visceral_fat",
        "resting_metabolism",
        "impedance",
        "body_temperature",
    }
)
SKIPPED_METRICS: dict[str, str] = {
    "fat_mass": (
        "the export's 'Fettfri massa (kg)' column holds fat mass, not fat-free mass; "
        "subtract it from body_weight for fat-free mass"
    ),
    "average_weight_reported": (
        "the export's 'Genomsnittlig vikt (kg)' column can hold an average weight or a "
        "weight change, so it is not an absolute weight"
    ),
    "average_fat_mass": "the export's average fat-mass column carries the fat_mass ambiguity",
}


def configured(settings: Settings) -> bool:
    return bool(settings.source_enabled(NAME)) and bool(
        settings.omron_api_url and settings.omron_api_token
    )


def skip_reason(settings: Settings) -> str:
    if not settings.source_enabled(NAME):
        return "turned off on the sources page"
    return "the URL and the token must both be entered on the sources page"


class OmronSource:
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
            settings.omron_api_url or "",
            settings.omron_api_token.get_secret_value() if settings.omron_api_token else "",
            contract=(2, 0),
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

    def _error(self, exc: BaseException) -> dict[str, Any]:
        age = self.cache.namespace_age_hours(self.cache_namespace)
        return {
            "error": str(exc),
            "source": self.NAME,
            "cache_age_hours": age,
            "cache_empty": age is None,
        }

    def _key(self, path: str, params: dict[str, Any]) -> str:
        """Scoped to the upstream and the credential: a window alone does not identify an owner."""
        clean = {key: value for key, value in params.items() if value is not None}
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
                "payload": payload,
            },
        )
        return payload

    def _window(self, start_date: str, end_date: str) -> tuple[dict[str, str], bool]:
        """`since`/`until` as instants in the installation zone, covering both local days.

        Upstream compares instants and includes `until`, so the last local day ends at
        its own last instant rather than at UTC midnight, which would drop or add hours.
        Its cap is on elapsed time, not on calendar days, so a maximal window that
        crosses a clock change is an hour over and gets trimmed to the cap.
        """
        start, end = validate_range(start_date, end_date)
        zone: ZoneInfo = tzinfo(self.tz)
        since = datetime.combine(start, clock.min, tzinfo=zone)
        until = datetime.combine(end + timedelta(days=1), clock.min, tzinfo=zone) - timedelta(
            microseconds=1
        )
        cap = since.astimezone(UTC) + timedelta(days=MAX_RANGE_DAYS) - timedelta(microseconds=1)
        clamped = until.astimezone(UTC) > cap
        if clamped:
            until = cap.astimezone(zone)
        return {"since": since.isoformat(), "until": until.isoformat()}, clamped

    async def metrics(self) -> dict[str, dict[str, Any]]:
        """The upstream metric registry: code to `unit` and `kind`."""
        payload = await self._get("metrics")
        registry: dict[str, dict[str, Any]] = {}
        for item in payload.get("items") or []:
            if isinstance(item, dict) and item.get("code"):
                registry[str(item["code"])] = {
                    "unit": item.get("unit"),
                    "kind": item.get("kind"),
                }
        return registry

    async def metric_points(
        self, metric: str, start: str, end: str
    ) -> tuple[list[tuple[str, float]], bool]:
        """One value per local day for a metric code: the newest reading wins its day."""
        window, _ = self._window(start, end)
        params = {**window, "metric": metric, "level": "panel"}
        key = self._key("measurements", params)
        cached = self.cache.read_json(self.cache_namespace, key)
        if cached is not None and isinstance(cached.get("payload"), dict):
            stored = cached["payload"]
            days = stored.get("rows")
            more = stored.get("truncated")
            if isinstance(days, list) and isinstance(more, bool):
                return [(str(day), float(value)) for day, value in days], more
        rows, truncated = await self._client.pages(
            "measurements",
            params,
            page_size=MAX_PAGE_SIZE,
        )
        points = A.day_points(rows, self.tz)
        if not points:
            return points, truncated
        self.cache.write_json(
            self.cache_namespace,
            key,
            {
                "fetched_at": time.time(),
                "contract_version": self._client.contract_version,
                "payload": {
                    "rows": [[day, value] for day, value in points],
                    "truncated": truncated,
                },
            },
        )
        return points, truncated

    async def status(self) -> dict[str, Any]:
        """Probe a read the token must authorise: `/healthz` answers 200 after a revocation."""
        started = time.perf_counter()
        out: dict[str, Any] = {
            "source": self.NAME,
            "base_url": self._client.base_url,
            "cache_age_hours": self.cache.namespace_age_hours(self.cache_namespace),
            "contract_degraded": self._client.contract_degraded,
        }
        try:
            registry_payload = await self._client.get("metrics")
        except Exception as exc:
            out.update(
                ok=False, error=str(exc), latency_ms=round((time.perf_counter() - started) * 1000)
            )
            return out
        codes = [item for item in registry_payload.get("items") or [] if isinstance(item, dict)]
        out.update(
            ok=True,
            latency_ms=round((time.perf_counter() - started) * 1000),
            contract_version=registry_payload.get("contract_version"),
            metric_codes=len(codes),
            contract_warning=self._client.contract_warning,
        )
        return out

    # -- tools ------------------------------------------------------------
    async def blood_pressure_panels(
        self, start_date: str, end_date: str
    ) -> tuple[list[dict[str, Any]], bool, dict[str, Any] | None]:
        """The raw panels in a window, components attached, as the composite reads them.

        Returns the panels, whether the fetch hit the page ceiling, and the clamp note when
        the upstream cut the window short.
        """
        window, clamped = self._window(start_date, end_date)
        params = {
            **window,
            "metric": "blood_pressure",
            "level": "panel",
            "include": "components",
        }
        key = self._key("panels", params)
        cached = self.cache.read_json(self.cache_namespace, key)
        if cached is not None and isinstance(cached.get("payload"), dict):
            stored = cached["payload"]
            panels, more = stored.get("panels"), stored.get("truncated")
            if isinstance(panels, list) and isinstance(more, bool):
                return (
                    [panel for panel in panels if isinstance(panel, dict)],
                    more,
                    self._clamp(clamped, window),
                )
        panels, truncated = await self._client.pages(
            "measurements",
            params,
            page_size=MAX_PAGE_SIZE,
        )
        if panels:
            self.cache.write_json(
                self.cache_namespace,
                key,
                {
                    "fetched_at": time.time(),
                    "contract_version": self._client.contract_version,
                    "payload": {"panels": panels, "truncated": truncated},
                },
            )
        return panels, truncated, self._clamp(clamped, window)

    @staticmethod
    def _clamp(clamped: bool, window: Mapping[str, str]) -> dict[str, Any] | None:
        """The clamp note a windowed read reports, or None when nothing was cut."""
        return {"until": window["until"]} if clamped else None

    async def get_blood_pressure(self, start_date: DateStr, end_date: DateStr) -> dict[str, Any]:
        """Blood-pressure readings in a window: averages, range, AHA bands, morning vs evening."""
        try:
            panels, truncated, clamped = await self.blood_pressure_panels(start_date, end_date)
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            return self._error(exc)
        out = A.blood_pressure(panels, self.tz, start_date, end_date)
        if clamped is not None:
            out["window_clamped"] = clamped
            out["warning"] = CLAMP_NOTE
        out["source"] = self.NAME
        out["sources_used"] = [self.NAME]
        out["fetch_truncated"] = truncated
        out["contract_version"] = self._client.contract_version
        return out

    async def get_body_composition(
        self,
        start_date: DateStr,
        end_date: DateStr,
        include_series: SeriesFlag = False,
        max_points: MaxPoints = None,
    ) -> dict[str, Any]:
        """Body weight, BMI, fat, muscle, water, visceral fat, metabolism, impedance, temp."""
        try:
            window, clamped = self._window(start_date, end_date)
        except ValueError as exc:
            return {"error": str(exc)}
        try:
            registry = await self.metrics()
            rows, truncated = await self._client.pages(
                "measurements", {**window, "level": "panel"}, page_size=MAX_PAGE_SIZE
            )
        except Exception as exc:
            return self._error(exc)
        codes = BODY_METRICS & set(registry)
        readings = [row for row in rows if str(row.get("metric") or "") in codes]
        if not truncated:
            for code in RESOLVED_METRICS & codes:
                self._warm_metric(code, readings, window)
        out = A.body_composition(
            readings,
            {code: registry[code]["unit"] for code in codes},
            self.tz,
            include_series=include_series,
            max_points=max_points or self.settings.default_max_points,
        )
        if clamped:
            out["window_clamped"] = {"until": window["until"]}
            out["warning"] = CLAMP_NOTE
        out["source"] = self.NAME
        out["sources_used"] = [self.NAME]
        out["skipped_metrics"] = SKIPPED_METRICS
        out["period"] = {"start": start_date, "end": end_date}
        out["fetch_truncated"] = truncated
        out["contract_version"] = self._client.contract_version
        return out

    def _warm_metric(
        self, code: str, readings: list[dict[str, Any]], window: Mapping[str, str]
    ) -> None:
        """Cache one metric's daily points from a panel fetch already in hand.

        The composites resolve body weight and body fat through `metric_points`, so
        without this the panel read is followed by the same rows again, per metric.
        """
        points = A.day_points([row for row in readings if str(row.get("metric")) == code], self.tz)
        if not points:
            return
        self.cache.write_json(
            self.cache_namespace,
            self._key("measurements", {**window, "metric": code, "level": "panel"}),
            {
                "fetched_at": time.time(),
                "contract_version": self._client.contract_version,
                "payload": {"rows": [[day, value] for day, value in points], "truncated": False},
            },
        )

    def tools(self) -> list[Any]:
        return [self.get_blood_pressure, self.get_body_composition]


def build(settings: Settings, cache: CacheStore) -> OmronSource:
    return OmronSource(settings, cache)
