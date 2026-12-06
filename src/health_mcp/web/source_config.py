"""The `SourceConfig` rows: the one place a source's token exists, one row per account.

Everything else about a source stays in the settings document, which keeps its url, its
ids and the enabled switch; a token lives here as `MultiFernet` ciphertext, and nowhere
else, so there is one home per value. A row is owned by an account, so two accounts can
configure the same source name without either reading the other's token.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction

from health_mcp.web.models import SourceConfig

SourceName = str

FIELDS = frozenset({"token"})


def get_source_config(user: Any, name: SourceName) -> SourceConfig | None:
    """That account's row for one source, or `None` when nothing is stored for it."""
    return SourceConfig.objects.filter(user=user, name=name).first()


def get_all_source_configs(user: Any) -> dict[SourceName, SourceConfig]:
    """That account's stored rows, by source name."""
    return {config.name: config for config in SourceConfig.objects.filter(user=user)}


def set_source_config(user: Any, name: SourceName, **kwargs: Any) -> SourceConfig:
    """Store the given fields for one source and account; a `token` of `None` clears it.

    Only `FIELDS` are written, and anything else is refused rather than ignored: the url,
    the ids and the enabled switch belong to the settings document, so accepting one here
    would be a second home that could disagree with what /sources shows.
    """
    unknown = sorted(set(kwargs) - FIELDS)
    if unknown:
        writable = ", ".join(sorted(FIELDS))
        raise ValueError(f"SourceConfig has no {', '.join(unknown)}; writable: {writable}")
    with transaction.atomic():
        config, _ = SourceConfig.objects.get_or_create(user=user, name=name)
        for key, value in kwargs.items():
            setattr(config, key, value)
        config.save()
        return config
