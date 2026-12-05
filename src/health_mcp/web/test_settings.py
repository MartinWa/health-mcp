"""The suite's Django settings: in-memory database, fixed keys, lockout switched off."""

from __future__ import annotations

import os

os.environ.setdefault("HEALTH_MCP_SECRET_KEY", "test-only-key-0123456789abcdefghijklmnop")
os.environ.setdefault("HEALTH_MCP_ENCRYPTION_KEYS", "Wwnpz1LA1tWYWB1XuvSL1ecRXrwFbvbum_MQ_5svILA=")

from health_mcp.web.settings import *  # noqa: E402,F403
from health_mcp.web.settings import DATABASES  # noqa: E402

DATABASES["default"]["NAME"] = ":memory:"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
AXES_ENABLED = False
