"""The settings row: round trip, the one-time import of the old file, and refusal by name."""

from __future__ import annotations

import json
import logging

import pytest
from django.db import DatabaseError, IntegrityError, transaction
from helpers import owner, write_settings

from health_mcp import priority
from health_mcp.config import (
    FILE_VERSION,
    Settings,
    SettingsDocument,
    load_settings,
    read_settings,
    save_settings,
)
from health_mcp.sources import UNREADABLE_SKIP_REASON, plan_sources
from health_mcp.web.models import SettingsRow
from health_mcp.web.source_config import get_source_config, set_source_config

pytestmark = pytest.mark.django_db


def test_a_document_round_trips_through_the_row():
    document = SettingsDocument.model_validate(
        {
            "sources": {"omron": {"url": "https://omron.example.com"}},
            "metrics": {"disabled": ["waist"]},
            "priority": {"weight": ["openwearables", "omron"]},
            "writes": {"enabled": True, "collections": ["memory", "measurements"]},
        }
    )

    save_settings(owner(), document)

    assert read_settings(owner()) == document
    settings = load_settings(owner())
    assert settings.omron_api_url == "https://omron.example.com"
    assert settings.disabled_categories() == ["waist_cm"]
    assert settings.priority_order("body_weight") == ("openwearables", "omron")
    assert settings.writes_enabled() is True
    assert settings.write_collections() == ("memory", "measurements")


def test_a_missing_row_is_the_default_document():
    assert read_settings(owner()) == SettingsDocument()


def test_a_missing_row_allows_no_write():
    """The collection list is the switch, so a fresh document writes nothing."""
    assert SettingsDocument().writes.collections == []


def test_a_retired_writes_switch_off_leaves_no_collection_writable():
    """`enabled` was the master switch: an install that had writes off must stay off."""
    document = SettingsDocument.model_validate(
        {"writes": {"enabled": False, "collections": ["memory", "notes"]}}
    )

    assert document.writes.collections == []


def test_a_retired_writes_switch_on_keeps_the_collections_it_allowed():
    document = SettingsDocument.model_validate(
        {"writes": {"enabled": True, "collections": ["notes"]}}
    )

    assert document.writes.collections == ["notes"]


def test_a_retired_writes_switch_on_with_no_list_keeps_the_old_defaults():
    """`{"enabled": true}` alone used to mean the six boxes that build offered."""
    document = SettingsDocument.model_validate({"writes": {"enabled": True}})

    assert document.writes.collections == [
        "memory",
        "measurements",
        "checkins",
        "symptoms",
        "doses",
        "events",
    ]


def test_a_missing_row_serves_the_default_priority_orders():
    """The old file carried all three orders explicitly: an absent row serves the same."""
    document = read_settings(owner())

    assert document.priority == {code: list(order) for code, order in priority.ORDER.items()}
    settings = load_settings(owner())
    for code, order in priority.ORDER.items():
        assert settings.priority_order(code) == order


def test_a_document_that_switches_a_source_off_never_defaults_to_it():
    """Defaults naming a source the same document disables would be refused by the validator."""
    document = SettingsDocument.model_validate({"sources": {"omron": {"enabled": False}}})

    assert document.priority["body_weight"] == ["openwearables", "records"]
    assert all("omron" not in order for order in document.priority.values())


def test_a_save_replaces_that_accounts_row():
    save_settings(owner(), SettingsDocument.model_validate({"version": 1}))
    save_settings(
        owner(),
        SettingsDocument.model_validate(
            {"sources": {"omron": {"url": "https://omron.example.com"}}}
        ),
    )

    assert SettingsRow.objects.count() == 1
    assert read_settings(owner()).sources["omron"].url == "https://omron.example.com"


def test_the_table_cannot_hold_a_second_document_for_one_account():
    SettingsRow.objects.create(user=owner(), document={"version": 1})

    with pytest.raises(IntegrityError), transaction.atomic():
        SettingsRow.objects.create(user=owner(), document={"version": 1, "writes": {}})

    assert SettingsRow.objects.count() == 1


def test_a_document_that_still_says_metrics_is_read_and_stored_as_categories():
    document = SettingsDocument.model_validate({"version": 1, "metrics": {"disabled": ["weight"]}})
    assert document.categories.disabled == ["body_weight"]

    save_settings(owner(), document)

    stored = SettingsRow.objects.get(user=owner()).document
    assert stored["categories"] == {"disabled": ["body_weight"]}
    assert "metrics" not in stored


def test_a_source_field_comes_from_the_document_and_never_the_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMRON_API_URL", "https://from-environment.example.com")
    write_settings({"sources": {"omron": {"url": "https://document.example.com"}}})

    assert load_settings(owner()).omron_api_url == "https://document.example.com"


def test_no_environment_variable_reaches_any_source_field(tmp_path, monkeypatch):
    """The settings page is the only place a source is configured."""
    monkeypatch.chdir(tmp_path)
    for name in (
        "OMRON_API_URL",
        "OMRON_API_TOKEN",
        "STRONG_API_URL",
        "STRONG_API_TOKEN",
        "OW_API_KEY",
        "OW_USER_ID",
        "OW_BASE_URL",
        "RECORDS_API_URL",
        "RECORDS_API_TOKEN",
    ):
        monkeypatch.setenv(name, "https://from-environment.example.com")
    monkeypatch.setenv("OMRON_CACHE_TTL_HOURS", "99")
    monkeypatch.setenv("STRONG_CACHE_TTL_HOURS", "99")

    settings = load_settings(owner())

    assert settings.omron_api_url is None
    assert settings.omron_api_token is None
    assert settings.strong_api_url is None
    assert settings.strong_api_token is None
    assert not hasattr(settings, "omron_cache_ttl_hours")
    assert not hasattr(settings, "strong_cache_ttl_hours")
    assert not hasattr(settings, "cache_ttl_hours")
    assert settings.ow_api_key is None
    assert settings.ow_user_id is None
    assert settings.ow_base_url is None
    assert settings.records_api_url is None
    assert settings.records_api_token is None


def test_a_token_file_companion_is_not_read_for_a_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    secret = tmp_path / "omron-token"
    secret.write_text("synthetic-token-from-file\n", encoding="utf-8")
    monkeypatch.setenv("OMRON_API_TOKEN_FILE", str(secret))

    assert load_settings(owner()).omron_api_token is None


def test_an_unknown_source_is_refused_by_name():
    with pytest.raises(ValueError, match="hevy"):
        SettingsDocument.model_validate({"sources": {"hevy": {"url": "https://hevy.example.com"}}})


def test_an_unknown_metric_is_refused_by_name():
    with pytest.raises(ValueError, match="waistline"):
        SettingsDocument.model_validate({"categories": {"disabled": ["waistline"]}})


def test_an_unknown_collection_is_refused_by_name():
    with pytest.raises(ValueError, match="bloods"):
        SettingsDocument.model_validate({"writes": {"collections": ["bloods"]}})


def test_a_priority_list_naming_an_unknown_source_is_refused():
    with pytest.raises(ValueError, match="hevy"):
        SettingsDocument.model_validate({"priority": {"weight": ["hevy"]}})


def test_a_priority_list_naming_a_disabled_source_is_refused():
    with pytest.raises(ValueError, match="omron"):
        SettingsDocument.model_validate(
            {"sources": {"omron": {"enabled": False}}, "priority": {"weight": ["omron"]}}
        )


def test_sources_is_no_longer_a_setting():
    assert "sources" not in Settings.model_fields


def test_a_document_value_is_stripped_and_blank_is_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_settings({"sources": {"omron": {"url": "  https://omron.example.com  "}}})

    assert load_settings(owner()).omron_api_url == "https://omron.example.com"


def test_an_unknown_key_in_a_source_entry_is_refused_by_name():
    with pytest.raises(ValueError, match="cache_ttl_minutes"):
        SettingsDocument.model_validate(
            {"sources": {"openwearables": {"url": "https://ow.test", "cache_ttl_minutes": 4}}}
        )


def test_a_document_still_carrying_a_cache_ttl_loads_with_the_key_dropped():
    """A row written by an older build holds it under omron, strong and records."""
    document = SettingsDocument.model_validate(
        {
            "version": 1,
            "sources": {
                "omron": {"url": "https://omron.example.com", "cache_ttl_hours": None},
                "openwearables": {"url": "https://ow.test", "user_id": "synthetic-user"},
                "strong": {"url": "https://strong.test", "enabled": False, "cache_ttl_hours": 6},
                "records": {"url": "https://records.test", "cache_ttl_hours": 1},
            },
            "priority": {"weight": ["openwearables", "omron"]},
        }
    )

    stored = document.model_dump(mode="json")

    assert all("cache_ttl_hours" not in entry for entry in stored["sources"].values())
    assert stored["sources"]["omron"]["url"] == "https://omron.example.com"
    assert stored["sources"]["openwearables"]["user_id"] == "synthetic-user"
    assert stored["sources"]["strong"]["enabled"] is False
    assert stored["sources"]["strong"]["url"] == "https://strong.test"
    assert stored["sources"]["records"]["url"] == "https://records.test"
    assert stored["priority"]["body_weight"] == ["openwearables", "omron"]


def test_a_stored_row_still_carrying_a_cache_ttl_is_read_with_the_key_dropped():
    """The owner's live row: the key under three sources, all null. It must not brick a boot."""
    SettingsRow.objects.create(
        user=owner(),
        document={
            "version": 1,
            "sources": {
                "omron": {"url": None, "cache_ttl_hours": None, "enabled": True},
                "strong": {"url": "https://strong.test", "cache_ttl_hours": None},
                "records": {"cache_ttl_hours": None},
            },
            "categories": {"disabled": ["waist"]},
        },
    )

    document = read_settings(owner())

    assert all(
        "cache_ttl_hours" not in entry for entry in document.model_dump()["sources"].values()
    )
    assert document.sources["strong"].url == "https://strong.test"
    assert document.categories.disabled == ["waist_cm"]
    assert load_settings(owner()).omron_api_url is None


def test_a_typo_in_a_top_level_key_is_refused_by_name():
    with pytest.raises(ValueError, match="source"):
        SettingsDocument.model_validate({"source": {"omron": {"url": "https://omron.example.com"}}})


def test_a_typo_inside_the_metrics_block_is_refused_by_name():
    with pytest.raises(ValueError, match="disabeld"):
        SettingsDocument.model_validate({"metrics": {"disabeld": ["waist_cm"]}})


def test_a_typo_inside_the_writes_block_is_refused_by_name():
    with pytest.raises(ValueError, match="enabeld"):
        SettingsDocument.model_validate({"writes": {"enabeld": True}})


def test_a_version_this_build_does_not_write_is_refused_naming_both():
    with pytest.raises(ValueError, match=f"version 99; this build writes version {FILE_VERSION}"):
        SettingsDocument.model_validate({"version": 99})


def test_a_whitespace_value_in_the_document_is_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_settings({"sources": {"openwearables": {"url": "  https://ow.test  ", "user_id": "   "}}})

    settings = load_settings(owner())

    assert settings.ow_base_url == "https://ow.test"
    assert settings.ow_user_id is None
    assert settings.ow_api_key is None


def test_duplicate_priority_entries_are_deduplicated():
    document = SettingsDocument.model_validate(
        {"priority": {"weight": ["omron", "omron", "records"]}}
    )
    assert document.priority["body_weight"] == ["omron", "records"]


def test_an_unknown_category_is_refused_by_name():
    with pytest.raises(ValueError, match="Unknown category"):
        SettingsDocument.model_validate({"categories": {"disabled": ["sleepiness"]}})


def test_the_document_alone_supplies_a_source_url_even_when_a_token_row_exists():
    write_settings({"sources": {"omron": {"url": "https://omron.example.com"}}})
    set_source_config(owner(), "omron", token="synthetic-token")

    settings = load_settings(owner())

    assert settings.omron_api_url == "https://omron.example.com"
    assert settings.omron_api_token.get_secret_value() == "synthetic-token"


@pytest.mark.parametrize("field", ["url", "owner_id", "user_id", "enabled"])
def test_a_field_the_row_does_not_own_is_refused_rather_than_ignored(field):
    """The url, the ids and the switch have one home: the document."""
    with pytest.raises(ValueError, match=field):
        set_source_config(owner(), "omron", **{field: "synthetic" if field != "enabled" else False})
    assert get_source_config(owner(), "omron") is None


def legacy_file(tmp_path, monkeypatch, document: object) -> object:
    """An older version's `data/settings.json`, at the path the importer reads."""
    path = tmp_path / "settings.json"
    path.write_text(
        document if isinstance(document, str) else json.dumps(document), encoding="utf-8"
    )
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(path))
    return path


def test_the_old_file_is_imported_intact_and_then_deleted(tmp_path, monkeypatch):
    """The priority orders, categories and writes block are the owner's: they must survive."""
    path = legacy_file(
        tmp_path,
        monkeypatch,
        {
            "version": 1,
            "sources": {"omron": {"url": "https://omron.example.com"}},
            "categories": {"disabled": ["waist"]},
            "priority": {"weight": ["omron", "openwearables"]},
            "writes": {"enabled": True, "collections": ["memory", "measurements"]},
        },
    )

    document = read_settings(owner())

    assert document.sources["omron"].url == "https://omron.example.com"
    assert document.categories.disabled == ["waist_cm"]
    assert document.priority["body_weight"] == ["omron", "openwearables"]
    assert document.writes.collections == ["memory", "measurements"]
    assert read_settings(owner()) == document
    assert not path.exists()


def test_the_old_file_survives_a_row_that_cannot_be_written(tmp_path, monkeypatch):
    """The file is deleted after the row is written, never before."""
    path = legacy_file(tmp_path, monkeypatch, {"version": 1, "writes": {"enabled": True}})

    def boom(user, document):
        raise DatabaseError("database is locked")

    monkeypatch.setattr("health_mcp.config.save_settings", boom)
    with pytest.raises(DatabaseError):
        read_settings(owner())

    assert path.exists()
    assert SettingsRow.objects.count() == 0


def test_the_import_runs_once_and_a_later_file_is_left_alone(tmp_path, monkeypatch):
    path = legacy_file(tmp_path, monkeypatch, {"version": 1, "writes": {"enabled": True}})
    imported = read_settings(owner())

    path.write_text(json.dumps({"version": 1, "writes": {"enabled": False}}), encoding="utf-8")

    assert read_settings(owner()) == imported
    assert path.exists()


def test_the_default_legacy_path_is_the_data_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HEALTH_MCP_SETTINGS", raising=False)
    legacy = tmp_path / "data" / "settings.json"
    legacy.parent.mkdir()
    legacy.write_text(
        json.dumps({"version": 1, "writes": {"collections": ["notes"]}}), encoding="utf-8"
    )

    assert read_settings(owner()).writes.collections == ["notes"]
    assert not legacy.exists()


def test_a_malformed_old_file_is_kept_and_the_defaults_are_served(tmp_path, monkeypatch, caplog):
    path = legacy_file(tmp_path, monkeypatch, "{not json")

    with caplog.at_level(logging.ERROR, logger="health_mcp.config"):
        assert read_settings(owner()) == SettingsDocument()

    assert path.exists()
    assert SettingsRow.objects.count() == 0
    assert "left in place" in caplog.text


def test_the_import_logs_the_document_before_removing_the_file(tmp_path, monkeypatch, caplog):
    """A file this removes must stay rebuildable from the log."""
    path = legacy_file(
        tmp_path,
        monkeypatch,
        {
            "version": 1,
            "sources": {"omron": {"url": "https://omron.example.com"}},
            "priority": {"weight": ["records", "omron"]},
            "writes": {"enabled": True, "collections": ["memory", "measurements"]},
        },
    )

    with caplog.at_level(logging.WARNING, logger="health_mcp.config"):
        read_settings(owner())

    logged = " ".join(record.getMessage() for record in caplog.records)
    assert str(path) in logged
    assert "https://omron.example.com" in logged
    assert "records" in logged
    assert "measurements" in logged
    assert not path.exists()


def test_the_file_is_kept_when_the_row_does_not_read_back_equal(tmp_path, monkeypatch, caplog):
    """Nothing is deleted on the strength of a write nobody checked."""
    path = legacy_file(
        tmp_path,
        monkeypatch,
        {"version": 1, "writes": {"enabled": True, "collections": ["memory"]}},
    )

    def save_something_else(user, document):
        SettingsRow.objects.update_or_create(user=user, defaults={"document": {"version": 1}})

    monkeypatch.setattr("health_mcp.config.save_settings", save_something_else)

    with caplog.at_level(logging.ERROR, logger="health_mcp.config"):
        document = read_settings(owner())

    assert document.writes.collections == ["memory"]
    assert path.exists()
    assert SettingsRow.objects.get(user=owner()).document == {"version": 1}
    assert "left in place" in caplog.text


def test_a_document_the_validators_refuse_is_not_imported(tmp_path, monkeypatch):
    path = legacy_file(tmp_path, monkeypatch, {"sources": {"hevy": {"url": "https://hevy.test"}}})

    assert read_settings(owner()) == SettingsDocument()
    assert path.exists()
    assert SettingsRow.objects.count() == 0


def test_an_old_file_carrying_a_token_is_imported_without_it(tmp_path, monkeypatch):
    path = legacy_file(
        tmp_path,
        monkeypatch,
        {
            "version": 1,
            "sources": {
                "omron": {"url": "https://omron.example.com", "token": "synthetic-token"},
                "records": {"url": "https://records.example.com"},
            },
            "categories": {"disabled": ["waist"]},
        },
    )

    document = read_settings(owner())

    assert document.sources["omron"].url == "https://omron.example.com"
    assert document.sources["records"].url == "https://records.example.com"
    assert document.categories.disabled == ["waist_cm"]
    assert "token" not in document.model_dump()["sources"]["omron"]
    assert "token" not in SettingsRow.objects.get(user=owner()).document["sources"]["omron"]
    assert not path.exists()


def test_an_old_file_with_a_null_token_imports_cleanly(tmp_path, monkeypatch):
    path = legacy_file(
        tmp_path,
        monkeypatch,
        {"version": 1, "sources": {"omron": {"url": "https://omron.example.com", "token": None}}},
    )

    assert read_settings(owner()).sources["omron"].url == "https://omron.example.com"
    assert not path.exists()


# -- a token this key ring cannot open degrades that source, and only that one ---------

SUITE_KEY = "EuQD9NGoN0cBBR-Llr6bX6xLPo7p_dljwf1YMkhGTMQ="
OTHER_KEY = "11x1nQbajnrPI0LIZ0UqDToAnatwT9UKJ7zM3YhR-E8="


def encryption(monkeypatch, key: str) -> None:
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", key)


def test_a_token_this_key_ring_cannot_open_does_not_stop_the_load(monkeypatch, caplog):
    encryption(monkeypatch, OTHER_KEY)
    set_source_config(owner(), "omron", token="synthetic-omron-token")
    encryption(monkeypatch, SUITE_KEY)

    with caplog.at_level(logging.WARNING):
        settings = load_settings(owner())

    assert settings.omron_api_token is None
    assert settings.source_token_unreadable("omron") is True
    assert "omron" in caplog.text
    assert "synthetic-omron-token" not in caplog.text


def test_one_unreadable_token_leaves_the_other_sources_configured(monkeypatch):
    encryption(monkeypatch, OTHER_KEY)
    set_source_config(owner(), "omron", token="synthetic-omron-token")
    encryption(monkeypatch, SUITE_KEY)
    set_source_config(owner(), "strong", token="synthetic-strong-token")
    write_settings({"sources": {"strong": {"url": "https://strong.test"}}})

    settings = load_settings(owner())
    running = plan_sources(settings)

    assert settings.strong_api_token.get_secret_value() == "synthetic-strong-token"
    assert "strong" in running.names
    assert "omron" not in running.names
    assert running.skipped["omron"] == UNREADABLE_SKIP_REASON
    assert running.skipped["openwearables"] != UNREADABLE_SKIP_REASON
