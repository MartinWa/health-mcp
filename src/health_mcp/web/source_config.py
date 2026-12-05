"""The `SourceConfig` rows: the one place a source's token exists.

Everything else about a source stays in the settings document, which keeps a URL, an
owner and the enabled switch; a token lives here as `MultiFernet` ciphertext.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction

from health_mcp.web.models import SourceConfig

SourceName = str

FIELDS = frozenset({"url", "owner_id", "user_id", "token"})


def get_source_config(name: SourceName) -> SourceConfig | None:
    """The row for one source, or `None` when nothing is stored for it."""
    return SourceConfig.objects.filter(name=name).first()


def get_all_source_configs() -> dict[SourceName, SourceConfig]:
    """Every stored row, by source name."""
    return {config.name: config for config in SourceConfig.objects.all()}


def set_source_config(name: SourceName, **kwargs: Any) -> SourceConfig:
    """Store the given fields for one source; a `token` of `None` clears the token.

    Only `FIELDS` are written, and anything else is refused rather than ignored: the
    enabled switch belongs to the settings document, so accepting it here would be a silent
    no-op against a column nothing reads.
    """
    unknown = sorted(set(kwargs) - FIELDS)
    if unknown:
        writable = ", ".join(sorted(FIELDS))
        raise ValueError(f"SourceConfig has no {', '.join(unknown)}; writable: {writable}")
    with transaction.atomic():
        config, _ = SourceConfig.objects.get_or_create(name=name)
        for key, value in kwargs.items():
            setattr(config, key, value)
        config.save()
        return config
