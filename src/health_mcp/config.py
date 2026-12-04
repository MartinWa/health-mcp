"""Typed configuration: the environment, a `_FILE` per secret, then the settings file.

Precedence, highest first: an environment variable, `.env`, its `_FILE` companion,
then `data/settings.json` — the file the settings page writes. All three layers
strip the value and treat a blank one as unset, so a field the environment
controls is read-only on the page rather than silently overruled.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from pydantic import (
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

_DIGEST = re.compile(r"^[0-9a-fA-F]{64}$")
DEFAULT_SETTINGS_FILE = "data/settings.json"
FILE_VERSION = 1
FILE_MODE = 0o600
SECRET_KEY_MIN_LENGTH = 32
SECRET_KEY_PLACEHOLDERS = frozenset(
    {
        "replace-with-a-long-random-value",
        "changeme",
        "django-insecure-local-development-only",
        "dev-only-insecure-key-0000000000000000",
    }
)

# health-info's writable collections, and the subset a save enables by default.
WRITE_COLLECTIONS: tuple[str, ...] = (
    "goals",
    "programs",
    "events",
    "conditions",
    "injuries",
    "doses",
    "measurements",
    "symptoms",
    "checkins",
    "notes",
    "appointments",
    "memory",
)
DEFAULT_WRITE_COLLECTIONS: tuple[str, ...] = (
    "memory",
    "measurements",
    "checkins",
    "symptoms",
    "doses",
    "events",
)

# Settings field per file key, so a file's `sources.omron.url` lands in `omron_api_url`
# and every consumer keeps its signature.
SOURCE_FIELDS: dict[str, dict[str, str]] = {
    "omron": {
        "url": "omron_api_url",
        "token": "omron_api_token",
        "cache_ttl_hours": "omron_cache_ttl_hours",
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
        "cache_ttl_hours": "strong_cache_ttl_hours",
    },
    "records": {
        "url": "records_api_url",
        "token": "records_api_token",
        "cache_ttl_hours": "records_cache_ttl_hours",
    },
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


def settings_path() -> Path:
    return Path(read_setting("HEALTH_MCP_SETTINGS") or DEFAULT_SETTINGS_FILE)


def trusted_proxy() -> str | None:
    """The proxy address whose `X-Forwarded-Proto` is believed. `*` buys nothing."""
    value = read_setting("HEALTH_MCP_TRUSTED_PROXY")
    return value if value and value != "*" else None


def secret_key() -> str:
    """The session signing key, refused when absent or still a placeholder.

    The settings page grants access to every credential in the file, so a key a
    deployment forgot to set must fail at startup rather than sign nothing.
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


def registry_path() -> Path:
    """The last `registry_version` health-info reported, beside the settings file.

    Not in the cache: `CacheStore.sweep` drops anything older than a month, so a value
    written once and then left alone would delete itself and go quiet again.
    """
    return settings_path().with_name("registry.json")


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
    """One source's entry. An unknown key is refused, never silently ignored."""

    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    token: str | None = None
    user_id: str | None = None
    owner_id: str | None = None
    enabled: bool = True
    cache_ttl_hours: int | None = Field(default=None, ge=1)

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        """`"  "` is no credential: the file layer strips as env and `_FILE` do."""
        return value.strip() or None if isinstance(value, str) else value


class MetricsBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disabled: list[str] = Field(default_factory=list)

    @field_validator("disabled")
    @classmethod
    def _known_codes(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(priority.require(name) for name in value))


class WritesBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    collections: list[str] = Field(default_factory=lambda: list(DEFAULT_WRITE_COLLECTIONS))

    @field_validator("collections")
    @classmethod
    def _known_collections(cls, value: list[str]) -> list[str]:
        unknown = [name for name in value if name not in WRITE_COLLECTIONS]
        if unknown:
            valid = ", ".join(WRITE_COLLECTIONS)
            raise ValueError(f"Unknown collection(s) {unknown}; valid collections: {valid}")
        return list(dict.fromkeys(value))


class SettingsFile(BaseModel):
    """`data/settings.json`, as the settings page writes it."""

    model_config = ConfigDict(extra="forbid")

    version: int = FILE_VERSION
    sources: dict[str, SourceEntry] = Field(default_factory=dict)
    metrics: MetricsBlock = Field(default_factory=MetricsBlock)
    priority: dict[str, list[str]] = Field(default_factory=dict)
    writes: WritesBlock = Field(default_factory=WritesBlock)

    @field_validator("version")
    @classmethod
    def _known_version(cls, value: int) -> int:
        if value != FILE_VERSION:
            raise ValueError(
                f"Unsupported settings file version {value}; "
                f"this build writes version {FILE_VERSION}"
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

    @model_validator(mode="after")
    def _priority_names(self) -> SettingsFile:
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
                    raise ValueError(f"priority.{name} names {source!r}, which the file disables")
            resolved[code] = list(dict.fromkeys(order))
        self.priority = resolved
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
    strong_cache_ttl_hours: int = 6
    strong_owner_id: str | None = None

    records_api_url: str | None = None
    records_api_token: SecretStr | None = None
    records_cache_ttl_hours: int = 1

    omron_api_url: str | None = None
    omron_api_token: SecretStr | None = None
    omron_cache_ttl_hours: int = 24

    cache_dir: str = "data/cache"
    cache_ttl_hours: int = 24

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

    # The settings file as written, for the switches that have no field of their own.
    _file: SettingsFile = PrivateAttr(default_factory=SettingsFile)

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
        if (
            trimmed in ("", "/healthz", "/settings", "/static/app.css")
            or trimmed.startswith("/settings/")
            or trimmed.startswith("/accounts/")
        ):
            raise ValueError(f"MCP_PATH must not be {value}")
        return value

    def source_enabled(self, name: str) -> bool:
        """A source the file switched off is not built, whatever its credentials."""
        entry = self._file.sources.get(name)
        return entry is None or entry.enabled

    def disabled_metrics(self) -> list[str]:
        return list(self._file.metrics.disabled)

    def priority_order(self, code: str) -> tuple[str, ...]:
        return tuple(self._file.priority.get(code) or priority.ORDER.get(code) or ())

    def writes_enabled(self) -> bool:
        return self._file.writes.enabled

    def write_collections(self) -> tuple[str, ...]:
        # memory is the write boundary the tool exists for, so it is never switched off.
        return tuple(dict.fromkeys((*self._file.writes.collections, "memory")))

    def bearer_digests(self) -> dict[str, str]:
        """Map consumer name -> sha256(token) hex. Empty means fail closed in HTTP mode."""
        raw = (self.mcp_bearer_tokens or "").strip()
        if not raw:
            token = self.mcp_bearer_token.get_secret_value() if self.mcp_bearer_token else ""
            return {"default": hash_token(token)} if token else {}
        digests: dict[str, str] = {}
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            name, sep, digest = entry.partition(":")
            name, digest = name.strip(), digest.strip()
            if not sep or not name or not _DIGEST.match(digest):
                raise ValueError(
                    "MCP_BEARER_TOKENS entries must be name:sha256(token) pairs "
                    "with a 64-character hex digest"
                )
            digests[name] = digest.lower()
        if not digests:
            raise ValueError("MCP_BEARER_TOKENS is set but contains no entries")
        return digests


def environment_owned(field: str) -> bool:
    """True when the environment (or `.env`) sets this field to something non-blank."""
    return read_setting(field.upper()) is not None or _owned_by_env(Settings(), field)


def read_settings_file(path: Path | None = None) -> SettingsFile:
    """The file, or an empty document when there is none yet."""
    target = path or settings_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return SettingsFile()
    return SettingsFile.model_validate_json(text)


def save_settings_file(document: SettingsFile, path: Path | None = None) -> Path:
    return write_private_json(document, path or settings_path())


def write_private_json(document: BaseModel, target: Path) -> Path:
    """Write the whole document once: temp file, fsync, replace, mode 0600."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.stem}-", suffix=".json"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(document.model_dump(mode="json"), indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, FILE_MODE)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def load_settings(path: Path | None = None) -> Settings:
    """The one loader: the file first, the environment applied over it.

    A field the environment owns is not taken from the file at all, so the running
    service and the page cannot disagree about who owns a value.
    """
    base = Settings()
    document = read_settings_file(path)
    overrides = _file_overrides(document, base)
    settings = Settings(**overrides) if overrides else base
    settings._file = document
    return settings


def _file_overrides(document: SettingsFile, base: Settings) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, fields in SOURCE_FIELDS.items():
        entry = document.sources.get(name)
        for key, field in fields.items():
            explicit = read_setting(field.upper())
            if explicit is not None:
                values[field] = _typed(field, explicit)
                continue
            if _owned_by_env(base, field):
                continue
            value = getattr(entry, key, None) if entry is not None else None
            if value is not None:
                values[field] = _typed(field, value)
    return values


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
