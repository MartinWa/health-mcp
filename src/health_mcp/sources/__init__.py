"""The registry: one spec per source module, and the enabled subset for a run."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from ..config import Settings
from ..store import CacheStore
from . import omron, openwearables, records, strong
from .base import Source

log = logging.getLogger(__name__)

AGENTS = ("health", "health-coach")


@dataclass(frozen=True)
class SourceSpec:
    name: str
    exposure: Mapping[str, frozenset[str]]
    configured: Callable[[Settings], bool]
    build: Callable[[Settings, CacheStore], Source]
    skip_reason: Callable[[Settings], str]


MODULES: tuple[SourceSpec, ...] = (
    SourceSpec(
        openwearables.NAME,
        openwearables.EXPOSURE,
        openwearables.configured,
        openwearables.build,
        openwearables.skip_reason,
    ),
    SourceSpec(strong.NAME, strong.EXPOSURE, strong.configured, strong.build, strong.skip_reason),
    SourceSpec(
        records.NAME, records.EXPOSURE, records.configured, records.build, records.skip_reason
    ),
    SourceSpec(omron.NAME, omron.EXPOSURE, omron.configured, omron.build, omron.skip_reason),
)

NAMES: tuple[str, ...] = tuple(spec.name for spec in MODULES)


@dataclass(frozen=True)
class Plan:
    """What this deployment will serve, and why everything else is missing."""

    enabled: tuple[SourceSpec, ...] = ()
    skipped: Mapping[str, str] = field(default_factory=dict)

    @property
    def names(self) -> list[str]:
        return [spec.name for spec in self.enabled]


def get(name: str) -> SourceSpec:
    for spec in MODULES:
        if spec.name == name:
            return spec
    valid = ", ".join(NAMES)
    raise ValueError(f"Unknown source {name!r}; valid sources: {valid}")


def exposure() -> dict[str, frozenset[str]]:
    merged: dict[str, frozenset[str]] = {}
    for spec in MODULES:
        merged.update(spec.exposure)
    return merged


def plan_sources(settings: Settings) -> Plan:
    enabled: list[SourceSpec] = []
    skipped: dict[str, str] = {}
    for spec in MODULES:
        if spec.configured(settings):
            enabled.append(spec)
            continue
        skipped[spec.name] = spec.skip_reason(settings)
    return Plan(tuple(enabled), skipped)


def configured_modules(settings: Settings) -> list[SourceSpec]:
    return list(plan_sources(settings).enabled)


def ttls(settings: Settings) -> dict[str, int]:
    return {
        "openwearables": settings.cache_ttl_hours,
        "strong": settings.strong_cache_ttl_hours,
        "records": settings.records_cache_ttl_hours,
        "omron": settings.omron_cache_ttl_hours,
    }


def build_sources(
    settings: Settings, cache: CacheStore, *, plan: Plan | None = None
) -> dict[str, Source]:
    plan = plan or plan_sources(settings)
    log_sources(plan)
    return {spec.name: spec.build(settings, cache) for spec in plan.enabled}


def log_sources(plan: Plan) -> None:
    """One startup line naming what is live, so a missing file is not invisible."""
    log.info(
        "sources",
        extra={
            "fields": {
                "enabled": plan.names,
                "skipped": dict(plan.skipped),
            }
        },
    )
    if not plan.enabled:
        log.warning("no source is configured; set one up on /settings or in .env")
