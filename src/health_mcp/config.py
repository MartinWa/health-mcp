"""Typed configuration: the environment, a `_FILE` per secret, then the database.

A field that is not a source field takes the first of `NAME`, `.env`, `NAME_FILE`. Every
layer strips the value and treats a blank one as unset.

A source field comes from the settings document for its url and its user and owner ids,
and its token from its own `SourceConfig` row, which holds that and nothing else. The
environment and `.env` are not read for a source field at all, and `read_setting` is not
consulted for one either, so a token's `NAME_FILE` companion is never read: a source is
configured on the sources page (/sources) and nowhere else. A stored token this process
cannot decrypt costs that source its token and nothing else, and the plan says so.

The document is a row (`web.SettingsRow`) holding validated JSON, written by /sources and
in the admin, and an older version's `data/settings.json` is imported once and removed. A
token lives encrypted in `web.SourceConfig`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from dotenv import dotenv_values
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import priority

if TYPE_CHECKING:
    from health_mcp.web.models import SettingsRow

log = logging.getLogger(__name__)

_DIGEST = re.compile(r"^[0-9a-fA-F]{64}$")
FILE_VERSION = 1
DEFAULT_DATA_DIR = "data"
DATA_DIR_VARIABLE = "HEALTH_MCP_DATA_DIR"
DATABASE_VARIABLE = "HEALTH_MCP_DB"
# `HEALTH_MCP_SETTINGS` survives only as the path of a file an older version wrote.
LEGACY_SETTINGS_VARIABLE = "HEALTH_MCP_SETTINGS"
LEGACY_SETTINGS_FILE = "data/settings.json"
# The account a run with no request serves: stdio and the command line have no caller.
DEFAULT_USER_VARIABLE = "HEALTH_MCP_USER"
SECRET_KEY_MIN_LENGTH = 32
# The `timezone_source` of a zone health-info keeps for the account: it is the day the
# server uses when neither the settings document nor the deployment's `TZ` names one.
ACCOUNT_ZONE_SOURCE = "health-info account"
ENCRYPTION_KEYS_VARIABLE = "HEALTH_MCP_ENCRYPTION_KEYS"
GENERATE_ENCRYPTION_KEY = (
    'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
)
SECRET_KEY_PLACEHOLDERS = frozenset(
    {
        "replace-with-a-long-random-value",
        "changeme",
        "django-insecure-local-development-only",
        "dev-only-insecure-key-0000000000000000",
    }
)
# Every path `web/urls.py` serves, as written there: `asgi.Gateway` sends `MCP_PATH` and
# everything under it to FastMCP, so a page shadowed here is a page the owner cannot open,
# including the ones that would let them change the setting back.
RESERVED_PATHS: tuple[str, ...] = (
    "/healthz",
    "/static",
    "/accounts",
    "/settings",
    "/sources",
    "/tokens",
    "/admin",
)

# health-info's writable collections. A document that lists one of them may write it.
WRITE_COLLECTIONS: tuple[str, ...] = (
    "goals",
    "programs",
    "events",
    "conditions",
    "injuries",
    "allergies",
    "medications",
    "vaccinations",
    "doses",
    "measurements",
    "symptoms",
    "checkins",
    "notes",
    "appointments",
    "memory",
)
# The health-info context blocks the settings page can switch off. A read cannot lose data,
# so this is a deny list: a document with no `context` key serves every block.
CONTEXT_BLOCKS: tuple[str, ...] = (
    "allergies",
    "conditions",
    "injuries",
    "checkins",
    "environment",
    "memory",
)
# What a document that said `enabled: true` and listed nothing allowed, back when the
# switch was a switch: the set that build defaulted to. Read only by the migration below.
LEGACY_WRITE_COLLECTIONS: tuple[str, ...] = (
    "memory",
    "measurements",
    "checkins",
    "symptoms",
    "doses",
    "events",
)

# The Settings field per key, so a document's `sources.omron.url` lands in `omron_api_url`
# and every consumer keeps its signature. The `token` entries describe what a
# `SourceConfig` row supplies, not what the document holds: a token is never in it.
SOURCE_FIELDS: dict[str, dict[str, str]] = {
    "omron": {
        "url": "omron_api_url",
        "token": "omron_api_token",
    },
    "openwearables": {
        "url": "ow_base_url",
        "token": "ow_api_key",
        "user_id": "ow_user_id",
    },
    "strong": {
        "url": "strong_api_url",
        "token": "strong_api_token",
        "owner_id": "strong_owner_id",
    },
    "records": {
        "url": "records_api_url",
        "token": "records_api_token",
    },
}
# Display only: the product name each source is known by, and the address of its project.
# The internal names are the keys of `SOURCE_FIELDS` everywhere else — form fields, the
# plan, the logs and the document.
SOURCE_DISPLAY: dict[str, tuple[str, str]] = {
    "omron": ("omron-data", "https://github.com/MartinWa/omron-data"),
    "openwearables": ("Open Wearables", "https://openwearables.io"),
    "strong": ("strong-data", "https://github.com/MartinWa/strong-data"),
    "records": ("health-info", "https://github.com/MartinWa/health-info"),
}
SECRET_FIELDS = frozenset(
    {"omron_api_token", "ow_api_key", "strong_api_token", "records_api_token"}
)


_ENV_FILE = ".env"
_dotenv_cache: dict[Path, tuple[int, int, dict[str, str]]] = {}


def read_setting(name: str) -> str | None:
    """`NAME`, then `.env`, then `NAME_FILE`: stripped, blank is unset."""
    env_file = _dotenv()
    value = os.environ.get(name, "").strip() or env_file.get(name, "").strip()
    if value:
        return value
    path = os.environ.get(f"{name}_FILE", "").strip() or env_file.get(f"{name}_FILE", "").strip()
    if not path:
        return None
    try:
        content = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return content or None


def _dotenv() -> dict[str, str]:
    """The same `.env` pydantic reads, cached per path and mtime.

    `Settings` asks for thirteen of these values per render, and a rewritten file
    must be seen without a restart, so the stamp is part of the key: a different
    directory or a newer file parses again.
    """
    try:
        path = Path(_ENV_FILE).resolve(strict=True)
        status = path.stat()
    except OSError:
        return {}
    stamp = (status.st_mtime_ns, status.st_size)
    cached = _dotenv_cache.get(path)
    if cached is not None and cached[:2] == stamp:
        return cached[2]
    values = {key: value for key, value in dotenv_values(path).items() if value is not None}
    _dotenv_cache[path] = (stamp[0], stamp[1], values)
    return values


def data_dir() -> Path:
    """Where the database, the registry marker and the cache live: `HEALTH_MCP_DATA_DIR`."""
    return Path(read_setting(DATA_DIR_VARIABLE) or DEFAULT_DATA_DIR)


def database_path() -> Path:
    """The SQLite file: `HEALTH_MCP_DB`, else `db.sqlite3` inside the data directory."""
    explicit = read_setting(DATABASE_VARIABLE)
    return Path(explicit) if explicit else data_dir() / "db.sqlite3"


def ensure_database_dir() -> Path:
    """Create the directory the SQLite file goes in, and answer its path.

    SQLite cannot create the file in a directory that does not exist, and `migrate` is the
    first thing a fresh checkout runs, so the settings module calls this before Django
    opens a connection.
    """
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def trusted_proxy() -> str | None:
    """The proxy address whose `X-Forwarded-Proto` is believed. `*` buys nothing."""
    value = read_setting("HEALTH_MCP_TRUSTED_PROXY")
    return value if value and value != "*" else None


def secret_key() -> str:
    """The session signing key, refused when absent or still a placeholder.

    A page reaches the credentials of the account that signs in, so a key a deployment
    forgot to set must fail at startup rather than sign nothing.
    """
    value = read_setting("HEALTH_MCP_SECRET_KEY")
    if value is None:
        raise RuntimeError(
            "HTTP mode requires HEALTH_MCP_SECRET_KEY (or HEALTH_MCP_SECRET_KEY_FILE); "
            'generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    if value in SECRET_KEY_PLACEHOLDERS or len(value) < SECRET_KEY_MIN_LENGTH:
        raise RuntimeError(
            "HEALTH_MCP_SECRET_KEY is a placeholder or shorter than "
            f"{SECRET_KEY_MIN_LENGTH} characters; generate a real one"
        )
    return value


def encryption_keys() -> tuple[str, ...]:
    """The Fernet keys for the stored source tokens: the first encrypts, the rest only open.

    Deliberately not derived from `secret_key`: a leaked session key must not decrypt a
    token, so the two rotate independently and a retired key is moved down the list
    rather than replaced while values still need it.
    """
    value = read_setting(ENCRYPTION_KEYS_VARIABLE)
    if value is None:
        raise RuntimeError(
            f"Source tokens require {ENCRYPTION_KEYS_VARIABLE} "
            f"(or {ENCRYPTION_KEYS_VARIABLE}_FILE), a comma-separated list of Fernet keys; "
            f"generate one with: {GENERATE_ENCRYPTION_KEY}"
        )
    keys = tuple(key.strip() for key in value.split(",") if key.strip())
    if not keys:
        raise RuntimeError(
            f"{ENCRYPTION_KEYS_VARIABLE} names no key; generate one with: {GENERATE_ENCRYPTION_KEY}"
        )
    for key in keys:
        try:
            Fernet(key)
        except ValueError:
            raise RuntimeError(
                f"{ENCRYPTION_KEYS_VARIABLE} holds a value that is not a Fernet key; "
                f"generate one with: {GENERATE_ENCRYPTION_KEY}"
            ) from None
    return keys


def registry_path() -> Path:
    """The last `registry_version` health-info reported, in the data directory.

    Not in the cache: `CacheStore.sweep` drops anything older than a month, so a value
    written once and then left alone would delete itself and go quiet again.
    """
    return data_dir() / "registry.json"


def remember_registry_version(version: int) -> int | None:
    """Record the version this run saw, and answer the one it replaced."""
    previous = _read_registry_version()
    if previous == version:
        return previous
    try:
        target = registry_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"registry_version": version}) + "\n", encoding="utf-8")
    except OSError:
        return previous
    return previous


def _read_registry_version() -> int | None:
    try:
        value = json.loads(registry_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = value.get("registry_version") if isinstance(value, dict) else None
    return version if isinstance(version, int) and not isinstance(version, bool) else None


class SourceEntry(BaseModel):
    """One source's entry. An unknown key is refused, never silently ignored.

    No token: a source's token is encrypted in the database, not in this file.
    """

    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    user_id: str | None = None
    owner_id: str | None = None
    enabled: bool = True

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        """`"  "` is no credential: the document layer strips as env and `_FILE` do."""
        return value.strip() or None if isinstance(value, str) else value


class CategoriesBlock(BaseModel):
    """The categories this account does not serve. `metrics` is the name it had."""

    model_config = ConfigDict(extra="forbid")

    disabled: list[str] = Field(default_factory=list)

    @field_validator("disabled")
    @classmethod
    def _known_codes(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(priority.require(name) for name in value))


class WritesBlock(BaseModel):
    """The collections `health_info_create` may fill: the list is the switch, so none is off."""

    model_config = ConfigDict(extra="forbid")

    collections: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _retired_enabled(cls, data: Any) -> Any:
        """`enabled` was the master switch; a document that had it off allowed no collection.

        Dropped rather than honoured, because two ways to say "off" can disagree: an install
        that switched writes off must not start writing because a list sits beside it. A
        document that had it on keeps the list it was writing, or the defaults that build
        supplied when it named none.
        """
        if not isinstance(data, dict) or "enabled" not in data:
            return data
        kept = {key: value for key, value in data.items() if key != "enabled"}
        if not data["enabled"]:
            return {**kept, "collections": []}
        if "collections" in kept:
            return kept
        return {**kept, "collections": list(LEGACY_WRITE_COLLECTIONS)}

    @field_validator("collections")
    @classmethod
    def _known_collections(cls, value: list[str]) -> list[str]:
        unknown = [name for name in value if name not in WRITE_COLLECTIONS]
        if unknown:
            valid = ", ".join(WRITE_COLLECTIONS)
            raise ValueError(f"Unknown collection(s) {unknown}; valid collections: {valid}")
        return list(dict.fromkeys(value))


class ContextBlock(BaseModel):
    """The health-info blocks this account does not serve: the list is the deny list."""

    model_config = ConfigDict(extra="forbid")

    disabled: list[str] = Field(default_factory=list)

    @field_validator("disabled")
    @classmethod
    def _known_blocks(cls, value: list[str]) -> list[str]:
        unknown = [name for name in value if name not in CONTEXT_BLOCKS]
        if unknown:
            valid = ", ".join(CONTEXT_BLOCKS)
            raise ValueError(f"Unknown context block(s) {unknown}; valid blocks: {valid}")
        return list(dict.fromkeys(value))


_retired_ttl_logged = False


def _drop_retired_ttl(raw: Any) -> Any:
    """Drop a `sources.<name>.cache_ttl_hours` that an older document still carries.

    Cache freshness is one fixed policy now, so the key means nothing; `SourceEntry`
    forbids unknown keys, so a stored document written by an older build would otherwise
    fail to load at all.
    """
    global _retired_ttl_logged
    if not isinstance(raw, dict) or not isinstance(raw.get("sources"), dict):
        return raw
    sources: dict[str, Any] = {}
    dropped: list[str] = []
    for name, entry in raw["sources"].items():
        if isinstance(entry, dict) and "cache_ttl_hours" in entry:
            entry = {key: value for key, value in entry.items() if key != "cache_ttl_hours"}
            dropped.append(name)
        sources[name] = entry
    if dropped and not _retired_ttl_logged:
        _retired_ttl_logged = True
        log.warning(
            "the settings document still carries cache_ttl_hours for %s; cache freshness is "
            "fixed now, so the key was dropped and the next save drops it for good",
            ", ".join(sorted(dropped)),
        )
    return {**raw, "sources": sources}


class SettingsDocument(BaseModel):
    """The settings document: the JSON `web.SettingsRow` holds, as the pages write it."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    version: int = FILE_VERSION
    sources: dict[str, SourceEntry] = Field(default_factory=dict)
    categories: CategoriesBlock = Field(
        default_factory=CategoriesBlock,
        validation_alias=AliasChoices("categories", "metrics"),
    )
    priority: dict[str, list[str]] = Field(default_factory=dict)
    writes: WritesBlock = Field(default_factory=WritesBlock)
    context: ContextBlock = Field(default_factory=ContextBlock)
    # The account's own day. Blank names none here, so the server takes health-info's zone
    # for the account and only falls back to the deployment's `TZ` when that read fails.
    tz: str | None = None

    @field_validator("tz")
    @classmethod
    def _valid_zone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        name = value.strip()
        if not name:
            return None
        try:
            ZoneInfo(name)
        except Exception as exc:
            raise ValueError(
                f"Unknown timezone {name!r}; use an IANA name such as Europe/Berlin"
            ) from exc
        return name

    @field_validator("version")
    @classmethod
    def _known_version(cls, value: int) -> int:
        if value != FILE_VERSION:
            raise ValueError(
                f"Unsupported settings version {value}; this build writes version {FILE_VERSION}"
            )
        return value

    @field_validator("sources")
    @classmethod
    def _known_sources(cls, value: dict[str, SourceEntry]) -> dict[str, SourceEntry]:
        unknown = sorted(set(value) - set(SOURCE_FIELDS))
        if unknown:
            valid = ", ".join(SOURCE_FIELDS)
            raise ValueError(f"Unknown source(s) {unknown}; valid sources: {valid}")
        for name, entry in value.items():
            allowed = set(SOURCE_FIELDS[name]) | {"enabled"}
            stray = sorted(set(entry.model_dump(exclude_none=True)) - allowed)
            if stray:
                raise ValueError(
                    f"sources.{name} sets {stray}, which this source does not have; "
                    f"valid keys: {', '.join(sorted(allowed))}"
                )
        return value

    @model_validator(mode="before")
    @classmethod
    def _retired_source_keys(cls, data: Any) -> Any:
        return _drop_retired_ttl(data)

    @model_validator(mode="before")
    @classmethod
    def _default_priority(cls, data: Any) -> Any:
        """An absent priority block is every code in its default order, minus what is off.

        The runtime already falls back to `priority.ORDER`, and the page is the only
        editor, so a document that names no order must still show the one in effect.
        """
        if not isinstance(data, dict) or data.get("priority"):
            return data
        off = {
            name
            for name, entry in (data.get("sources") or {}).items()
            if isinstance(entry, dict) and entry.get("enabled") is False
        }
        return {
            **data,
            "priority": {
                code: [source for source in order if source not in off]
                for code, order in priority.ORDER.items()
            },
        }

    @model_validator(mode="after")
    def _priority_names(self) -> SettingsDocument:
        resolved: dict[str, list[str]] = {}
        for name, order in self.priority.items():
            code = priority.require(name)
            for source in order:
                if source not in SOURCE_FIELDS:
                    valid = ", ".join(SOURCE_FIELDS)
                    raise ValueError(
                        f"priority.{name} names unknown source {source!r}; valid sources: {valid}"
                    )
                entry = self.sources.get(source)
                if entry is not None and not entry.enabled:
                    raise ValueError(
                        f"priority.{name} names {source!r}, which the document disables"
                    )
            resolved[code] = list(dict.fromkeys(order))
        self.priority = resolved
        return self

    @model_validator(mode="after")
    def _writes_blind(self) -> SettingsDocument:
        """A block the agent may write but never read back is refused, naming both keys."""
        blind = [name for name in self.context.disabled if name in self.writes.collections]
        if blind:
            raise ValueError(
                f"context.disabled switches off {', '.join(blind)}, which writes.collections "
                "still allows: the agent could write what it cannot read back"
            )
        return self


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    ow_api_key: SecretStr | None = None
    ow_user_id: str | None = None
    ow_base_url: str | None = None

    strong_api_url: str | None = None
    strong_api_token: SecretStr | None = None
    strong_owner_id: str | None = None

    records_api_url: str | None = None
    records_api_token: SecretStr | None = None

    omron_api_url: str | None = None
    omron_api_token: SecretStr | None = None

    cache_dir: str = "data/cache"

    tz: str = "UTC"

    mcp_transport: Literal["stdio", "http"] = "stdio"
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8000
    mcp_path: str = "/mcp"
    mcp_bearer_token: SecretStr | None = None
    mcp_bearer_tokens: str | None = None

    default_max_points: int = 200
    default_page_limit: int = 50
    sibling_deadline: float = 25.0
    log_level: str = "INFO"

    # The stored document as written, for the switches that have no field of their own.
    _document: SettingsDocument = PrivateAttr(default_factory=SettingsDocument)
    # Sources whose stored token exists but this key ring cannot open.
    _unreadable_tokens: frozenset[str] = PrivateAttr(default=frozenset())
    # Where `tz` came from, and what the environment would have said instead.
    _tz_source: str = PrivateAttr(default="default")
    _environment_tz: str | None = PrivateAttr(default=None)

    @model_validator(mode="before")
    @classmethod
    def _blank_is_unset(cls, data: Any) -> Any:
        """A blank variable is unset and a value is stripped, as `read_setting` does.

        Without this, `NAME=""` in a `.env` reaches pydantic as an empty string and a
        numeric field fails to parse, while `  value  ` keeps its spaces.
        """
        if not isinstance(data, dict):
            return data
        return {
            key: value.strip() if isinstance(value, str) else value
            for key, value in data.items()
            if not (isinstance(value, str) and not value.strip())
        }

    @field_validator("tz")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception as exc:
            raise ValueError(f"Invalid timezone {value!r}") from exc
        return value

    @field_validator("mcp_path")
    @classmethod
    def _valid_path(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("MCP_PATH must start with '/'")
        trimmed = value.rstrip("/")
        if trimmed == "" or any(
            trimmed == path or trimmed.startswith(f"{path}/") for path in RESERVED_PATHS
        ):
            raise ValueError(f"MCP_PATH must not be {value}")
        return value

    def source_token_unreadable(self, name: str) -> bool:
        """Whether a token is stored for `name` and this key ring cannot open it."""
        return name in self._unreadable_tokens

    def timezone_note(self) -> dict[str, Any]:
        """The day this account's tools use, where it came from, and the deployment's own.

        The two can differ, which is why both are worth naming: the document is per account
        and is the more specific statement, so it wins, while `TZ` stays the deployment's
        default for everything outside that account's server.
        """
        note: dict[str, Any] = {"timezone": self.tz, "timezone_source": self._tz_source}
        if self._environment_tz is not None and self._environment_tz != self.tz:
            note["environment_timezone"] = self._environment_tz
            note["timezone_note"] = (
                "the settings document sets this account's day; TZ is the deployment default"
                if self._tz_source == "settings document"
                else (
                    "health-info's zone for this account is the day, over the deployment's "
                    "TZ: set the zone on the settings page to override it"
                )
            )
        return note

    def timezone_configured(self) -> bool:
        """Whether this account named its own day on the settings page.

        A `TZ` in the environment does not count: it is the deployment's default, and
        health-info's zone for the account is the more specific statement of the two.
        """
        return self._tz_source == "settings document"

    def adopt_account_timezone(self, zone: str | None) -> bool:
        """health-info's own zone for this account is the day, unless the page named one.

        That service already draws this account's expected-dose grid in that zone, so one
        boundary answers both. A stored zone always wins, and the deployment's `TZ` is
        recorded beside the answer rather than replaced silently; a name this process cannot
        place is left alone rather than raising in every later calendar conversion.
        """
        if self.timezone_configured() or not zone:
            return False
        try:
            ZoneInfo(zone)
        except Exception:
            return False
        self.tz = zone
        self._tz_source = ACCOUNT_ZONE_SOURCE
        return True

    def source_enabled(self, name: str) -> bool:
        """A source the document switches off is not built, whatever its credentials."""
        entry = self._document.sources.get(name)
        return entry is None or entry.enabled

    def disabled_categories(self) -> list[str]:
        return list(self._document.categories.disabled)

    def priority_order(self, code: str) -> tuple[str, ...]:
        return tuple(self._document.priority.get(code) or priority.ORDER.get(code) or ())

    def writes_enabled(self) -> bool:
        return bool(self._document.writes.collections)

    def write_collections(self) -> tuple[str, ...]:
        return tuple(self._document.writes.collections)

    def disabled_blocks(self) -> list[str]:
        return list(self._document.context.disabled)

    def context_enabled(self, block: str) -> bool:
        """Whether a context block is served: health-info switched on, and the block on."""
        return self.source_enabled("records") and block not in self._document.context.disabled

    def bearer_tokens(self) -> dict[str, tuple[str, str | None]]:
        """Map consumer name -> (sha256(token) hex, the account it serves or `None`).

        `name:digest` serves the one account this installation has, and
        `name:digest:username` names it, which is the only form that reads correctly once
        there is more than one account. Empty means fail closed in HTTP mode.
        """
        raw = (self.mcp_bearer_tokens or "").strip()
        if not raw:
            token = self.mcp_bearer_token.get_secret_value() if self.mcp_bearer_token else ""
            return {"default": (hash_token(token), None)} if token else {}
        tokens: dict[str, tuple[str, str | None]] = {}
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = [part.strip() for part in entry.split(":")]
            named = len(parts) == 3
            if len(parts) not in (2, 3) or not parts[0] or not _DIGEST.match(parts[1]):
                raise ValueError(
                    "MCP_BEARER_TOKENS entries must be name:sha256(token) or "
                    "name:sha256(token):username pairs with a 64-character hex digest"
                )
            name, digest = parts[0], parts[1].lower()
            if named and not parts[2]:
                raise ValueError(
                    f"MCP_BEARER_TOKENS entry {name!r} names no account after the digest; "
                    "write it as name:sha256(token) or name:sha256(token):username"
                )
            if name in tokens:
                raise ValueError(f"MCP_BEARER_TOKENS names {name!r} twice; one entry per consumer")
            if any(digest == known for known, _ in tokens.values()):
                raise ValueError(
                    f"MCP_BEARER_TOKENS gives two names the same digest ({name!r} is the "
                    "second); a token identifies one consumer"
                )
            tokens[name] = (digest, parts[2] if named else None)
        if not tokens:
            raise ValueError("MCP_BEARER_TOKENS is set but contains no entries")
        return tokens

    def bearer_digests(self) -> dict[str, str]:
        """Map consumer name -> sha256(token) hex, for the verifier that names the caller."""
        return {name: digest for name, (digest, _) in self.bearer_tokens().items()}


def read_settings(user: Any) -> SettingsDocument:
    """That account's stored document, taking in an older version's file exactly once."""
    row = _row(user)
    if row is not None:
        return SettingsDocument.model_validate(row.document)
    legacy = _legacy_path()
    if legacy is None:
        return SettingsDocument()
    if not _single_account():
        # The file belonged to a single-owner installation. Importing it into whichever
        # account read first would give one account another one's configuration, so a
        # multi-account install ignores it and every account starts from its own default.
        return SettingsDocument()
    return _import_legacy(legacy, user)


def save_settings(user: Any, document: SettingsDocument) -> None:
    """Store the document for that account: its JSON is what `SettingsDocument` validated."""
    from health_mcp.web.models import SettingsRow

    SettingsRow.objects.update_or_create(
        user=user, defaults={"document": document.model_dump(mode="json")}
    )


def _row(user: Any) -> SettingsRow | None:
    from health_mcp.web.models import SettingsRow

    return SettingsRow.objects.filter(user=user).first()


def _single_account() -> bool:
    """Whether this installation has exactly one active account, the legacy file's owner."""
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(is_active=True).count() == 1


def _legacy_path() -> Path | None:
    chosen = read_setting(LEGACY_SETTINGS_VARIABLE)
    path = Path(chosen) if chosen else Path(LEGACY_SETTINGS_FILE)
    return path if path.is_file() else None


def _import_legacy(path: Path, user: Any) -> SettingsDocument:
    """Take an older version's file into that account's row, then remove it once it agrees.

    The document is logged before anything else touches it, so a file this removes can be
    rebuilt from the log. A malformed file, or a save that does not read back equal, is
    left where it is: it holds the owner's priority orders and writes block, so a boot
    must neither hide nor destroy them. A token in it is dropped, because a token lives
    in `SourceConfig` now.
    """
    try:
        raw = _without_tokens(json.loads(path.read_text(encoding="utf-8")))
        document = SettingsDocument.model_validate(raw)
    except (OSError, ValueError) as exc:
        log.error("%s could not be imported and is left in place: %s", path, exc)
        return SettingsDocument()
    log.warning(
        "importing %s into the database, then removing it; the document is %s",
        path,
        document.model_dump(mode="json"),
    )
    save_settings(user, document)
    stored = _row(user)
    if stored is None or SettingsDocument.model_validate(stored.document) != document:
        log.error(
            "%s did not read back equal from the database and is left in place, so nothing "
            "it holds is lost",
            path,
        )
        return document
    try:
        path.unlink()
    except OSError as exc:
        log.warning("%s was imported into the database but could not be removed: %s", path, exc)
    else:
        log.info("imported %s into the database and removed it", path)
    return document


def _without_tokens(raw: Any) -> Any:
    """Drop a `sources.<name>.token` the old file carried, naming a source that held one."""
    if not isinstance(raw, dict) or not isinstance(raw.get("sources"), dict):
        return raw
    sources: dict[str, Any] = raw["sources"]
    if not any(isinstance(entry, dict) and "token" in entry for entry in sources.values()):
        return raw
    stale = sorted(
        name
        for name, entry in sources.items()
        if isinstance(entry, dict)
        and isinstance(entry.get("token"), str)
        and entry["token"].strip()
    )
    if stale:
        log.warning(
            "the settings file held a token for %s; tokens are not imported and must be "
            "entered again on /sources",
            ", ".join(stale),
        )
    return {
        **raw,
        "sources": {
            name: (
                {key: value for key, value in entry.items() if key != "token"}
                if isinstance(entry, dict)
                else entry
            )
            for name, entry in sources.items()
        },
    }


def blank_source_fields() -> dict[str, Any]:
    """Every source field with nothing supplied: `None`, or the field's own default.

    A source is configured on the sources page alone, so these are the values a
    `Settings` must be given explicitly for the environment and `.env` to reach nothing.
    """
    blanks: dict[str, Any] = {}
    for fields in SOURCE_FIELDS.values():
        for field in fields.values():
            default = Settings.model_fields[field].get_default(call_default_factory=True)
            blanks[field] = default
    return blanks


def load_settings(user: Any) -> Settings:
    """The one loader for one account: its document, then its source rows, over a blank source.

    A source field comes from that account's `SourceConfig` row when it holds a value, then
    from its document; nothing else supplies one, so the environment cannot configure a
    source at all — not its url, not its token. `read_setting` is not consulted for a source
    field, so a token's `_FILE` companion is never read either. Every other field uses the
    environment first, except `tz`: the account's own zone is the more specific statement,
    so a document that names one wins and `TZ` is only the default it falls back to. Where
    neither names one, `adopt_account_timezone` takes health-info's zone once the server can
    read it, which is why `tz` and `_tz_source` are readable before that happens.
    """
    document = read_settings(user)
    overrides = _environment_overrides()

    from_row: set[str] = set()
    unreadable: set[str] = set()
    for name, row in _source_config_rows(user).items():
        token_field = SOURCE_FIELDS.get(name, {}).get("token")
        if token_field is None or not row.has_token:
            continue
        try:
            token = row.token
        except InvalidToken:
            unreadable.add(name)
            log.warning(
                "the stored token for %s cannot be decrypted with this key ring, so that "
                "source runs without one; enter the token again on /sources",
                name,
            )
            continue
        if token:
            overrides[token_field] = SecretStr(token)
            from_row.add(token_field)

    for name, fields in SOURCE_FIELDS.items():
        entry = document.sources.get(name)
        if entry is None:
            continue
        for key, field in fields.items():
            value = getattr(entry, key, None)
            if value is not None and field not in from_row:
                overrides[field] = _typed(field, value)

    settings = Settings(**overrides)
    settings._document = document
    settings._unreadable_tokens = frozenset(unreadable)
    # `.env` names `TZ` without passing through `overrides`, and the deployment's own zone is
    # the same statement however it arrives.
    settings._environment_tz = overrides.get("tz")
    if settings._environment_tz is None and "tz" in settings.model_fields_set:
        settings._environment_tz = settings.tz
    if document.tz:
        settings.tz = document.tz
        settings._tz_source = "settings document"
    elif settings._environment_tz is not None:
        settings._tz_source = "environment"
    return settings


def process_settings() -> Settings:
    """Account-independent settings: the environment alone, over a blank source.

    HTTP mode builds one server per account, and what the process itself needs — the log
    level, the listen address, the MCP path, the cache root and the bearer digests — comes
    from the environment. Reading it through an account's document would make the process
    depend on one account existing, or on a choice between several.
    """
    return Settings(**_environment_overrides())


def _environment_overrides() -> dict[str, Any]:
    """Every non-source field the environment names, over a blank source."""
    base = Settings(**blank_source_fields())
    overrides: dict[str, Any] = blank_source_fields()
    source_field_names = set(overrides)
    for field_name in Settings.model_fields:
        if field_name.startswith("_") or field_name in source_field_names:
            continue
        explicit = read_setting(field_name.upper())
        if explicit is not None:
            overrides[field_name] = _typed(field_name, explicit)
        elif _owned_by_env(base, field_name):
            continue
    return overrides


def _source_config_rows(user: Any) -> dict[str, Any]:
    """That account's `SourceConfig` rows. Django is always set up, so no file fallback."""
    from django.db import DatabaseError

    from health_mcp.web.source_config import get_all_source_configs

    try:
        return get_all_source_configs(user)
    except DatabaseError as exc:
        log.error(
            "source configurations could not be read from the database, so no source "
            "token is available to this process: %s",
            exc,
        )
        return {}


def default_user() -> Any:
    """The account a run with no request serves, or a refusal naming what to set.

    `HEALTH_MCP_USER` names it. One active account needs no variable, more than one needs a
    choice rather than a guess, and none is an installation whose first account has not been
    created yet.
    """
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ImproperlyConfigured

    accounts = get_user_model().objects.filter(is_active=True).order_by("pk")
    chosen = read_setting(DEFAULT_USER_VARIABLE)
    if chosen:
        user = accounts.filter(username=chosen).first()
        if user is None:
            raise ImproperlyConfigured(
                f"{DEFAULT_USER_VARIABLE} names {chosen!r}, which is not an active account"
            )
        return user
    first_two = list(accounts[:2])
    if not first_two:
        raise ImproperlyConfigured(
            "No account exists yet; create one with: python manage.py createsuperuser"
        )
    if len(first_two) > 1:
        raise ImproperlyConfigured(
            f"More than one account exists, so {DEFAULT_USER_VARIABLE} must name the one "
            "this run serves"
        )
    return first_two[0]


def _typed(field: str, value: Any) -> Any:
    return SecretStr(value) if field in SECRET_FIELDS else value


def _owned_by_env(base: Settings, field: str) -> bool:
    """A non-blank value from `.env`, which pydantic reads but `os.environ` does not hold."""
    if field not in base.model_fields_set:
        return False
    value = getattr(base, field)
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    return bool(str(value).strip())


def hash_token(token: str) -> str:
    """`sha256` of a bearer token: the form `MCP_BEARER_TOKENS` stores."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
