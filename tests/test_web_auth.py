"""Login, logout, the admin gate and the lockout wiring, all from `contrib.auth`."""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module, reload

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.test import Client

pytestmark = pytest.mark.django_db

PASSWORD = "synthetic-passphrase"
USER = "synthetic-user"


@pytest.fixture
def member() -> User:
    return User.objects.create_user(USER, password=PASSWORD)


@pytest.fixture
def admin() -> User:
    return User.objects.create_superuser("boss", password=PASSWORD)


def test_a_page_redirects_an_anonymous_visitor_to_the_login() -> None:
    response = Client().get("/settings")
    assert response.status_code == 302
    assert response["location"].startswith("/accounts/login/")


def test_the_login_page_renders(member: User) -> None:
    body = Client().get("/accounts/login/").content.decode()
    assert "Sign in" in body
    assert 'name="username"' in body
    assert 'name="password"' in body


def test_a_wrong_password_does_not_sign_anyone_in(member: User) -> None:
    client = Client()
    response = client.post("/accounts/login/", {"username": USER, "password": "wrong"})
    assert response.status_code == 200
    assert "_auth_user_id" not in client.session


def test_the_right_password_signs_in_and_opens_the_page(member: User) -> None:
    client = Client()
    response = client.post("/accounts/login/", {"username": USER, "password": PASSWORD})
    assert response.status_code == 302
    assert response["location"] == "/settings"
    assert client.get("/settings").status_code == 200


def test_a_disabled_account_cannot_sign_in(member: User) -> None:
    member.is_active = False
    member.save()
    client = Client()
    client.post("/accounts/login/", {"username": USER, "password": PASSWORD})
    assert "_auth_user_id" not in client.session


def test_logout_is_a_post_and_ends_the_session(member: User) -> None:
    client = Client()
    client.login(username=USER, password=PASSWORD)
    assert client.get("/accounts/logout/").status_code == 405
    assert client.post("/accounts/logout/").status_code == 302
    assert "_auth_user_id" not in client.session


def test_the_admin_needs_a_staff_account(member: User) -> None:
    client = Client()
    client.login(username=USER, password=PASSWORD)
    response = client.get("/admin/")
    assert response.status_code == 302
    assert "/admin/login/" in response["location"]


def test_an_administrator_opens_the_user_admin(admin: User) -> None:
    client = Client()
    client.login(username="boss", password=PASSWORD)
    response = client.get("/admin/auth/user/")
    assert response.status_code == 200
    assert USER.encode() not in response.content


def test_the_admin_lists_the_accounts(admin: User, member: User) -> None:
    client = Client()
    client.login(username="boss", password=PASSWORD)
    assert USER in client.get("/admin/auth/user/").content.decode()


def test_the_last_administrator_cannot_be_demoted(admin: User) -> None:
    admin.is_superuser = False
    with pytest.raises(PermissionDenied, match="last active administrator"):
        admin.save()


def test_the_last_administrator_cannot_be_disabled(admin: User) -> None:
    admin.is_active = False
    with pytest.raises(PermissionDenied, match="last active administrator"):
        admin.save()


@pytest.mark.django_db(transaction=True)
def test_the_last_administrator_cannot_be_deleted(admin: User) -> None:
    with pytest.raises(PermissionDenied, match="last active administrator"):
        admin.delete()
    assert User.objects.filter(pk=admin.pk).exists()


def test_a_trusted_proxy_makes_the_forwarded_scheme_count(monkeypatch) -> None:
    """The proxy terminates TLS, so without this every POST is refused as foreign."""
    module = import_module("health_mcp.web.settings")
    monkeypatch.setenv("HEALTH_MCP_TRUSTED_PROXY", "proxy.test")
    assert reload(module).SECURE_PROXY_SSL_HEADER == ("HTTP_X_FORWARDED_PROTO", "https")

    monkeypatch.delenv("HEALTH_MCP_TRUSTED_PROXY")
    assert reload(module).SECURE_PROXY_SSL_HEADER is None


def test_the_admin_keeps_its_own_stylesheet(admin: User) -> None:
    client = Client()
    client.force_login(admin)

    body = client.get("/admin/").content.decode()

    assert "/static/admin/css/base.css" in body
    assert client.get("/static/admin/css/base.css").status_code == 200


def test_a_second_administrator_makes_the_first_removable(admin: User) -> None:
    User.objects.create_superuser("second", password=PASSWORD)
    admin.is_superuser = False
    admin.save()
    assert not User.objects.get(pk=admin.pk).is_superuser


def test_the_lockout_is_the_configured_axes_one() -> None:
    """The dict this replaced reset on restart; axes keeps its attempts in the database."""
    assert "axes.backends.AxesStandaloneBackend" == django_settings.AUTHENTICATION_BACKENDS[0]
    assert "axes.middleware.AxesMiddleware" == django_settings.MIDDLEWARE[-1]
    assert django_settings.AXES_FAILURE_LIMIT == 5
    assert django_settings.AXES_COOLOFF_TIME == timedelta(minutes=15)


def test_the_session_cookie_is_hardened() -> None:
    assert django_settings.SESSION_COOKIE_HTTPONLY is True
    assert django_settings.SESSION_COOKIE_SAMESITE == "Strict"


def test_a_post_without_the_csrf_token_is_refused(member: User) -> None:
    client = Client(enforce_csrf_checks=True)
    client.login(username=USER, password=PASSWORD)
    response = client.post("/tokens", {"action": "create", "name": "laptop-agent"})
    assert response.status_code == 403
