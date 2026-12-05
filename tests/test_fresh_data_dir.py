"""A clone with no data directory must be able to migrate, by either entrypoint."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SECRET = "synthetic-settings-key-0123456789abcdef"
BOOT = (
    ("manage.py", ["manage.py", "migrate", "--no-input"]),
    (
        "the server",
        [
            "-c",
            "from health_mcp.asgi import prepare; prepare();"
            "from django.core.management import call_command;"
            "call_command('migrate', verbosity=0)",
        ],
    ),
)


@pytest.mark.parametrize(("entrypoint", "command"), BOOT, ids=[name for name, _ in BOOT])
def test_a_data_directory_that_does_not_exist_yet_still_migrates(tmp_path, entrypoint, command):
    fresh = tmp_path / "never-created"
    # The suite runs `web.test_settings`, whose database is in memory: a child booting the
    # real entrypoint must not inherit that.
    env = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
    env |= {
        "HEALTH_MCP_DATA_DIR": str(fresh),
        "HEALTH_MCP_SETTINGS": str(tmp_path / "no-legacy-file.json"),
        "HEALTH_MCP_SECRET_KEY": SECRET,
    }
    assert not fresh.exists()

    done = subprocess.run(
        [sys.executable, *command], cwd=REPO, env=env, capture_output=True, text=True
    )

    assert done.returncode == 0, done.stderr
    assert (fresh / "db.sqlite3").is_file(), (done.stdout, done.stderr)
