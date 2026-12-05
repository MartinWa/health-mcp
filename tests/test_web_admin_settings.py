"""The settings row in the admin: creatable on a fresh install, and applied on save."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from health_mcp import runtime
from health_mcp.config import SETTINGS_ROW, SettingsDocument, save_settings
from health_mcp.web.models import SettingsRow

pytestmark = pytest.mark.django_db

PASSWORD = "synthetic-passphrase"
ADMIN_PATH = "/admin/web/settingsrow/"
ADD_PATH = f"{ADMIN_PATH}add/"


@pytest.fixture
def admin() -> User:
    return User.objects.create_superuser("boss", password=PASSWORD)


@pytest.fixture
def signed_in(admin: User) -> Client:
    client = Client()
    client.force_login(admin)
    return client


def test_the_first_row_can_be_created_in_the_admin(signed_in: Client) -> None:
    assert not SettingsRow.objects.exists()

    response = signed_in.get(ADD_PATH)

    assert response.status_code == 200


def test_a_second_row_cannot_be_added(signed_in: Client) -> None:
    save_settings(SettingsDocument())

    response = signed_in.get(ADD_PATH)

    assert response.status_code == 403


def test_a_saved_document_is_applied_without_a_restart(signed_in: Client, monkeypatch) -> None:
    applied: list[int] = []

    class FakeMcp:
        async def reload_sources(self) -> None:
            applied.append(1)

    monkeypatch.setattr(runtime, "mcp", FakeMcp())
    response = signed_in.post(
        ADD_PATH,
        {
            "document": '{"writes": {"enabled": true, "collections": ["memory", "notes"]}}',
        },
    )

    assert response.status_code == 302
    stored = SettingsRow.objects.get(pk=SETTINGS_ROW).document
    assert stored["writes"] == {"enabled": True, "collections": ["memory", "notes"]}
    assert applied == [1]
