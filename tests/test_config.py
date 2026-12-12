from __future__ import annotations

import hashlib
from typing import Any

import pytest
from django.urls import get_resolver

from health_mcp.config import Settings, data_dir, database_path, hash_token, read_setting


def test_settings_construct_without_any_source_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_BEARER_TOKENS", raising=False)
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    settings = Settings(_env_file=None, cache_dir=str(tmp_path))
    assert settings.ow_api_key is None
    assert settings.strong_api_url is None
    assert settings.bearer_digests() == {}
    assert settings.records_api_url is None


def test_mcp_path_must_be_a_path_and_not_healthz(tmp_path):
    with pytest.raises(ValueError, match="must start"):
        Settings(_env_file=None, mcp_path="mcp", cache_dir=str(tmp_path))
    for reserved in (
        "/",
        "/healthz",
        "/settings",
        "/settings/sub",
        "/accounts/login/",
        "/accounts/logout/",
        "/static/app.css",
    ):
        with pytest.raises(ValueError, match=reserved):
            Settings(_env_file=None, mcp_path=reserved, cache_dir=str(tmp_path))


def _served_paths() -> list[str]:
    """Every path Django serves, read from the real URL table rather than a copy of it."""

    def walk(patterns: Any, prefix: str) -> list[str]:
        served: list[str] = []
        for entry in patterns:
            route = prefix + str(entry.pattern)
            served.append(route)
            nested = getattr(entry, "url_patterns", None)
            if nested:
                served.extend(walk(nested, route))
        return served

    routes = walk(get_resolver().url_patterns, "")
    return sorted({"/" + route.split("<")[0].split("(")[0].rstrip("/") for route in routes})


def test_every_django_route_is_refused_as_mcp_path(tmp_path):
    """A route added later fails here, instead of shadowing a page that can unset it."""
    routes = _served_paths()
    assert {"/", "/admin", "/tokens", "/accounts/login"} <= set(routes)
    for route in routes:
        with pytest.raises(ValueError, match="must not be"):
            Settings(_env_file=None, mcp_path=route, cache_dir=str(tmp_path))
        if route != "/":
            with pytest.raises(ValueError, match="must not be"):
                Settings(_env_file=None, mcp_path=f"{route}/page", cache_dir=str(tmp_path))


def test_invalid_timezone_fails_at_startup(tmp_path):
    with pytest.raises(ValueError):
        Settings(_env_file=None, tz="Mars/Olympus", cache_dir=str(tmp_path))


def test_single_bearer_token_alias_is_hashed(tmp_path):
    settings = Settings(_env_file=None, mcp_bearer_token="user-token", cache_dir=str(tmp_path))
    digests = settings.bearer_digests()
    assert digests == {"default": hashlib.sha256(b"user-token").hexdigest()}


def test_bearer_token_map_parses_one_entry_per_consumer(tmp_path):
    first = hash_token("pi-token")
    second = hash_token("zeroclaw-token")
    settings = Settings(
        _env_file=None,
        mcp_bearer_tokens=f"pi:{first}, zeroclaw:{second}",
        cache_dir=str(tmp_path),
    )
    assert settings.bearer_digests() == {"pi": first, "zeroclaw": second}


def test_bearer_token_map_rejects_malformed_entries(tmp_path):
    digest = hash_token("x")
    for raw in (
        "pi:nothex",
        "pisecret",
        ":" + digest,
        "pi:" + "a" * 63,
        f"pi:{digest}:",
        f"pi:{digest}:one:two",
    ):
        settings = Settings(_env_file=None, mcp_bearer_tokens=raw, cache_dir=str(tmp_path))
        with pytest.raises(ValueError):
            settings.bearer_digests()


def test_a_bearer_entry_can_name_the_account_it_serves(tmp_path):
    digest = hash_token("pi-token")
    settings = Settings(
        _env_file=None, mcp_bearer_tokens=f"pi:{digest}:synthetic-account", cache_dir=str(tmp_path)
    )

    assert settings.bearer_tokens() == {"pi": (digest, "synthetic-account")}
    assert settings.bearer_digests() == {"pi": digest}


def test_token_map_takes_precedence_over_single_token(tmp_path):
    digest = hash_token("map-token")
    settings = Settings(
        _env_file=None,
        mcp_bearer_tokens=f"a:{digest}",
        mcp_bearer_token="other",
        cache_dir=str(tmp_path),
    )
    assert settings.bearer_digests() == {"a": digest}


def test_a_value_from_dotenv_is_honoured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HEALTH_MCP_SECRET_KEY", raising=False)
    (tmp_path / ".env").write_text("HEALTH_MCP_SECRET_KEY=synthetic-key\n", encoding="utf-8")

    assert read_setting("HEALTH_MCP_SECRET_KEY") == "synthetic-key"


def test_a_real_environment_variable_wins_over_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("HEALTH_MCP_TRUSTED_PROXY=127.0.0.1\n", encoding="utf-8")
    monkeypatch.setenv("HEALTH_MCP_TRUSTED_PROXY", "127.0.0.2")

    assert read_setting("HEALTH_MCP_TRUSTED_PROXY") == "127.0.0.2"


def test_a_blank_dotenv_value_falls_through_to_its_file_companion(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HEALTH_MCP_SECRET_KEY", raising=False)
    (tmp_path / ".env").write_text("HEALTH_MCP_SECRET_KEY=\n", encoding="utf-8")
    key = tmp_path / "secret-key"
    key.write_text("synthetic-key-from-file\n", encoding="utf-8")
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY_FILE", str(key))

    assert read_setting("HEALTH_MCP_SECRET_KEY") == "synthetic-key-from-file"


def test_the_data_directory_comes_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HEALTH_MCP_DATA_DIR", raising=False)
    target = tmp_path / "elsewhere"
    (tmp_path / ".env").write_text(f"HEALTH_MCP_DATA_DIR={target}\n", encoding="utf-8")

    assert data_dir() == target
    assert database_path() == target / "db.sqlite3"


def test_the_database_path_can_be_named_directly(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_MCP_DB", str(tmp_path / "chosen.sqlite3"))

    assert database_path() == tmp_path / "chosen.sqlite3"


def test_a_file_companion_in_dotenv_is_honoured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HEALTH_MCP_SECRET_KEY", raising=False)
    monkeypatch.delenv("HEALTH_MCP_SECRET_KEY_FILE", raising=False)
    key = tmp_path / "secret-key"
    key.write_text("synthetic-key-from-dotenv-file\n", encoding="utf-8")
    (tmp_path / ".env").write_text(f"HEALTH_MCP_SECRET_KEY_FILE={key}\n", encoding="utf-8")

    assert read_setting("HEALTH_MCP_SECRET_KEY") == "synthetic-key-from-dotenv-file"


def test_a_bearer_name_cannot_be_given_twice(tmp_path):
    digest = hashlib.sha256(b"synthetic-one").hexdigest()
    settings = Settings(
        _env_file=None, mcp_bearer_tokens=f"pi:{digest},pi:{digest}", cache_dir=str(tmp_path)
    )
    with pytest.raises(ValueError, match="twice"):
        settings.bearer_digests()


def test_one_digest_cannot_name_two_consumers(tmp_path):
    digest = hashlib.sha256(b"synthetic-one").hexdigest()
    settings = Settings(
        _env_file=None, mcp_bearer_tokens=f"pi:{digest},zeroclaw:{digest}", cache_dir=str(tmp_path)
    )
    with pytest.raises(ValueError, match="same digest"):
        settings.bearer_digests()


def test_a_legitimate_mcp_path_is_still_accepted(tmp_path):
    settings = Settings(_env_file=None, mcp_path="/mcp", cache_dir=str(tmp_path))
    assert settings.mcp_path == "/mcp"


def test_an_unknown_context_block_is_refused_by_name():
    from health_mcp.config import CONTEXT_BLOCKS, SettingsDocument

    with pytest.raises(ValueError) as refused:
        SettingsDocument.model_validate({"context": {"disabled": ["moods"]}})
    assert "moods" in str(refused.value)
    assert CONTEXT_BLOCKS[0] in str(refused.value)


def test_a_document_without_a_context_key_serves_every_block(tmp_path):
    from health_mcp.config import CONTEXT_BLOCKS, SettingsDocument

    settings = Settings(_env_file=None, cache_dir=str(tmp_path))
    settings._document = SettingsDocument.model_validate({})

    assert settings.disabled_blocks() == []
    assert all(settings.context_enabled(block) for block in CONTEXT_BLOCKS)


def test_a_block_that_is_both_writable_and_switched_off_is_refused():
    from health_mcp.config import SettingsDocument

    with pytest.raises(ValueError) as refused:
        SettingsDocument.model_validate(
            {
                "writes": {"collections": ["memory"]},
                "context": {"disabled": ["memory"]},
            }
        )
    message = str(refused.value)
    assert "writes.collections" in message
    assert "context.disabled" in message
    assert "memory" in message


def test_a_switched_off_source_serves_no_context_block(tmp_path):
    from health_mcp.config import SettingsDocument

    settings = Settings(_env_file=None, cache_dir=str(tmp_path))
    settings._document = SettingsDocument.model_validate(
        {"sources": {"records": {"url": "https://records.test", "enabled": False}}}
    )

    assert settings.context_enabled("memory") is False
    assert settings.disabled_blocks() == []


def test_a_document_zone_must_be_an_iana_name():
    from health_mcp.config import SettingsDocument

    assert SettingsDocument().tz is None
    assert SettingsDocument(tz="Europe/Berlin").tz == "Europe/Berlin"
    with pytest.raises(ValueError, match="Unknown timezone"):
        SettingsDocument(tz="Mars/Olympus")


@pytest.mark.django_db
def test_a_stored_zone_is_the_accounts_day_and_tz_is_only_the_fallback(tmp_path, monkeypatch):
    """One account's day is the more specific statement, so the document wins over TZ."""
    from helpers import owner, write_settings

    from health_mcp.config import load_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TZ", "UTC")
    owner()
    write_settings({"tz": "Pacific/Auckland"})

    settings = load_settings(owner())

    assert settings.tz == "Pacific/Auckland"
    assert settings.timezone_note() == {
        "timezone": "Pacific/Auckland",
        "timezone_source": "settings document",
        "environment_timezone": "UTC",
        "timezone_note": "the settings document sets this account's day; TZ is the deployment "
        "default",
    }


@pytest.mark.django_db
def test_a_document_without_a_zone_keeps_the_deployments(tmp_path, monkeypatch):
    from helpers import owner, write_settings

    from health_mcp.config import load_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TZ", "Europe/Lisbon")
    owner()
    write_settings({"writes": {"collections": []}})

    settings = load_settings(owner())

    assert settings.tz == "Europe/Lisbon"
    assert settings.timezone_note() == {
        "timezone": "Europe/Lisbon",
        "timezone_source": "environment",
    }


@pytest.mark.django_db
def test_a_tz_in_the_env_file_is_read_like_an_exported_one(tmp_path, monkeypatch):
    """The deployment's zone is the same statement written to a file as exported."""
    from helpers import owner, write_settings

    from health_mcp.config import load_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TZ", raising=False)
    (tmp_path / ".env").write_text("TZ=America/Bogota\n", encoding="utf-8")
    owner()
    write_settings({"writes": {"collections": []}})

    settings = load_settings(owner())

    assert settings.tz == "America/Bogota"
    assert settings.timezone_note() == {
        "timezone": "America/Bogota",
        "timezone_source": "environment",
    }


def test_an_unnamed_zone_becomes_health_infos_own_for_the_account(tmp_path, monkeypatch):
    """Nothing named a day, so the one health-info already draws the dose grid in is it."""
    monkeypatch.setenv("TZ", "Europe/Lisbon")
    settings = Settings(_env_file=None, cache_dir=str(tmp_path))
    settings._environment_tz = "Europe/Lisbon"

    assert settings.timezone_configured() is False
    assert settings.adopt_account_timezone("Pacific/Auckland") is True

    assert settings.tz == "Pacific/Auckland"
    assert settings.timezone_note() == {
        "timezone": "Pacific/Auckland",
        "timezone_source": "health-info account",
        "environment_timezone": "Europe/Lisbon",
        "timezone_note": "health-info's zone for this account is the day, over the deployment's "
        "TZ: set the zone on the settings page to override it",
    }


def test_a_named_zone_is_never_replaced_by_health_infos(tmp_path, monkeypatch):
    """An explicit setting always wins, which is why the read is skipped entirely."""
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, cache_dir=str(tmp_path), tz="Pacific/Auckland")
    settings._tz_source = "settings document"

    assert settings.timezone_configured() is True
    assert settings.adopt_account_timezone("Europe/Berlin") is False
    assert settings.tz == "Pacific/Auckland"
    assert settings.timezone_note()["timezone_source"] == "settings document"


@pytest.mark.parametrize("zone", [None, "", "Mars/Olympus"])
def test_a_zone_this_process_cannot_place_is_left_alone(tmp_path, zone):
    """A name no ZoneInfo holds would raise in every later calendar conversion."""
    settings = Settings(_env_file=None, cache_dir=str(tmp_path))

    assert settings.adopt_account_timezone(zone) is False
    assert settings.tz == "UTC"
    assert settings.timezone_note() == {"timezone": "UTC", "timezone_source": "default"}
