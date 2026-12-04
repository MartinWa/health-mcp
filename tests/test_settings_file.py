"""The settings file: round trip, precedence over it, and refusal by name."""

from __future__ import annotations

import json
import os
import stat

import pytest
from helpers import write_file

from health_mcp.config import (
    FILE_VERSION,
    Settings,
    SettingsFile,
    environment_owned,
    load_settings,
    read_settings_file,
    save_settings_file,
    settings_path,
)


def test_a_document_round_trips_through_the_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    document = SettingsFile.model_validate(
        {
            "sources": {
                "omron": {
                    "url": "https://omron.example.com",
                    "token": "synthetic-token",
                    "cache_ttl_hours": 12,
                }
            },
            "metrics": {"disabled": ["waist"]},
            "priority": {"weight": ["openwearables", "omron"]},
            "writes": {"enabled": True, "collections": ["memory", "measurements"]},
        }
    )
    path = save_settings_file(document, tmp_path / "settings.json")

    assert read_settings_file(path) == document
    settings = load_settings(path)
    assert settings.omron_api_url == "https://omron.example.com"
    assert settings.omron_api_token.get_secret_value() == "synthetic-token"
    assert settings.omron_cache_ttl_hours == 12
    assert settings.disabled_metrics() == ["waist_cm"]
    assert settings.priority_order("body_weight") == ("openwearables", "omron")
    assert settings.writes_enabled() is True
    assert settings.write_collections() == ("memory", "measurements")


def test_the_file_is_readable_by_its_owner_only_on_posix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = save_settings_file(SettingsFile(), tmp_path / "settings.json")
    if os.name != "posix":
        pytest.skip("Windows chmod is close to a no-op, so the mode reads 0o666 there")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_save_replaces_the_file_and_leaves_no_temporary_behind(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "settings.json"
    save_settings_file(SettingsFile.model_validate({"version": 1}), path)
    save_settings_file(
        SettingsFile.model_validate({"sources": {"omron": {"url": "https://omron.example.com"}}}),
        path,
    )
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["sources"]["omron"]["url"] == "https://omron.example.com"
    assert list(tmp_path.glob(".settings-*")) == []


def test_a_missing_file_is_an_empty_document(tmp_path):
    assert read_settings_file(tmp_path / "absent.json") == SettingsFile()


def test_the_environment_beats_the_file_field_by_field(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMRON_API_URL", "https://env.example.com")
    document = write_file(
        tmp_path,
        {
            "sources": {
                "omron": {"url": "https://file.example.com", "token": "file-token"},
            }
        },
    )

    settings = load_settings(document)

    assert settings.omron_api_url == "https://env.example.com"
    assert settings.omron_api_token.get_secret_value() == "file-token"
    assert environment_owned("omron_api_url") is True
    assert environment_owned("omron_api_token") is False


def test_a_blank_environment_variable_falls_through_to_the_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMRON_API_URL", "   ")
    document = write_file(tmp_path, {"sources": {"omron": {"url": "https://file.example.com"}}})

    assert load_settings(document).omron_api_url == "https://file.example.com"


def test_a_secret_file_beats_the_document(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    token_file = tmp_path / "omron-token"
    token_file.write_text("synthetic-from-file\n", encoding="utf-8")
    monkeypatch.setenv("OMRON_API_TOKEN_FILE", str(token_file))
    document = write_file(
        tmp_path,
        {"sources": {"omron": {"url": "https://omron.example.com", "token": "inline"}}},
    )

    settings = load_settings(document)

    assert settings.omron_api_token.get_secret_value() == "synthetic-from-file"
    assert environment_owned("omron_api_token") is True


def test_an_unknown_source_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="hevy"):
        SettingsFile.model_validate({"sources": {"hevy": {"url": "https://hevy.example.com"}}})


def test_an_unknown_metric_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="waistline"):
        SettingsFile.model_validate({"metrics": {"disabled": ["waistline"]}})


def test_an_unknown_collection_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="bloods"):
        SettingsFile.model_validate({"writes": {"collections": ["bloods"]}})


def test_a_priority_list_naming_an_unknown_source_is_refused(tmp_path):
    with pytest.raises(ValueError, match="hevy"):
        SettingsFile.model_validate({"priority": {"weight": ["hevy"]}})


def test_a_priority_list_naming_a_disabled_source_is_refused(tmp_path):
    with pytest.raises(ValueError, match="omron"):
        SettingsFile.model_validate(
            {"sources": {"omron": {"enabled": False}}, "priority": {"weight": ["omron"]}}
        )


def test_the_settings_path_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "custom.json"))
    assert settings_path() == tmp_path / "custom.json"


def test_sources_is_no_longer_a_setting():
    assert "sources" not in Settings.model_fields


def test_a_blank_environment_variable_for_a_number_is_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMRON_CACHE_TTL_HOURS", "")
    assert load_settings().omron_cache_ttl_hours == 24


def test_an_environment_value_is_stripped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMRON_API_URL", "  https://omron.example.com  ")
    assert load_settings().omron_api_url == "https://omron.example.com"


def test_an_unknown_key_in_a_source_entry_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="cache_ttl_hours"):
        SettingsFile.model_validate(
            {"sources": {"openwearables": {"url": "https://ow.test", "cache_ttl_hours": 4}}}
        )


def test_a_typo_in_a_top_level_key_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="source"):
        SettingsFile.model_validate({"source": {"omron": {"url": "https://omron.example.com"}}})


def test_a_typo_inside_the_metrics_block_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="disabeld"):
        SettingsFile.model_validate({"metrics": {"disabeld": ["waist_cm"]}})


def test_a_typo_inside_the_writes_block_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="enabeld"):
        SettingsFile.model_validate({"writes": {"enabeld": True}})


def test_a_version_this_build_does_not_write_is_refused_naming_both(tmp_path):
    with pytest.raises(ValueError, match=f"version 99; this build writes version {FILE_VERSION}"):
        SettingsFile.model_validate({"version": 99})


def test_a_whitespace_value_in_the_file_is_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    document = write_file(
        tmp_path,
        {"sources": {"omron": {"url": "  https://omron.example.com  ", "token": "   "}}},
    )

    settings = load_settings(document)

    assert settings.omron_api_token is None
    assert settings.omron_api_url == "https://omron.example.com"


def test_the_settings_path_itself_can_come_from_a_file(tmp_path, monkeypatch):
    monkeypatch.delenv("HEALTH_MCP_SETTINGS", raising=False)
    chosen = tmp_path / "elsewhere.json"
    pointer = tmp_path / "settings-path"
    pointer.write_text(f"{chosen}\n", encoding="utf-8")
    monkeypatch.setenv("HEALTH_MCP_SETTINGS_FILE", str(pointer))

    assert settings_path() == chosen


def test_a_secret_file_works_when_no_settings_file_exists(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OMRON_API_TOKEN", raising=False)
    token_file = tmp_path / "omron-token"
    token_file.write_text("synthetic-only-from-file\n", encoding="utf-8")
    monkeypatch.setenv("OMRON_API_URL", "https://omron.example.com")
    monkeypatch.setenv("OMRON_API_TOKEN_FILE", str(token_file))

    settings = load_settings(tmp_path / "absent.json")

    assert settings.omron_api_token is not None
    assert settings.omron_api_token.get_secret_value() == "synthetic-only-from-file"


def test_a_non_positive_cache_ttl_is_refused():
    for bad in (0, -1):
        with pytest.raises(ValueError):
            SettingsFile.model_validate({"sources": {"omron": {"cache_ttl_hours": bad}}})


def test_duplicate_priority_entries_are_deduplicated():
    document = SettingsFile.model_validate({"priority": {"weight": ["omron", "omron", "records"]}})
    assert document.priority["body_weight"] == ["omron", "records"]
