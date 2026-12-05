"""Django settings for the pages half of health-mcp.

FastMCP owns `/mcp`; Django owns accounts, sessions, tokens and the settings page.
Two secrets are required before the pages start, and both are refused at import:
`HEALTH_MCP_SECRET_KEY` signs the session cookie and `HEALTH_MCP_ENCRYPTION_KEYS`
opens the source tokens the database stores.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from health_mcp.config import encryption_keys, ensure_database_dir, secret_key, trusted_proxy

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = secret_key()
# A token in the database cannot be opened without this key ring, so a missing or
# malformed one must stop the pages from starting. The value is not kept in a setting:
# `manage.py diffsettings` prints custom upper-case settings, and this is a secret.
encryption_keys()
DEBUG = False

# A reverse proxy names the host and the bearer token is the real gate on `/mcp`; this
# list exists for Django's Host check, not for authorization.
ALLOWED_HOSTS = [host for host in os.environ.get("HEALTH_MCP_ALLOWED_HOSTS", "*").split(",")]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "axes",
    "health_mcp.web",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "health_mcp.web.views.security_headers",
    "axes.middleware.AxesMiddleware",
]

AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

ROOT_URLCONF = "health_mcp.web.urls"
WSGI_APPLICATION = None
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # On a fresh clone the data directory does not exist yet, and SQLite will not
        # create it: `manage.py migrate` is the first thing that would fail.
        "NAME": ensure_database_dir(),
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
# Absolute, or the admin's `{% static %}` resolves against /admin/ and 404s.
STATIC_URL = "/static/"

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/settings"
LOGOUT_REDIRECT_URL = "/accounts/login/"

# The proxy terminates TLS, so the browser's scheme is https while the app sees http.
# Without the header Django compares the browser's https Origin against http and refuses
# every POST; believing it only makes the Origin Django expects stricter.
_proxy = trusted_proxy()
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if _proxy else None
SESSION_COOKIE_SECURE = bool(_proxy) or os.environ.get("HEALTH_MCP_SECURE_COOKIES") == "1"
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Strict"
SESSION_COOKIE_AGE = 24 * 3600
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
CSRF_TRUSTED_ORIGINS = [
    origin for origin in os.environ.get("HEALTH_MCP_CSRF_TRUSTED_ORIGINS", "").split(",") if origin
]

USE_TZ = True
TIME_ZONE = "UTC"

# The login lockout the three sibling apps already run, instead of a per-process dict.
AXES_ENABLED = True
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=15)
AXES_LOCKOUT_PARAMETERS = [["username"], ["ip_address"]]
AXES_RESET_ON_SUCCESS = True

LOGGING = {"version": 1, "disable_existing_loggers": False}
