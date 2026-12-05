"""Suite-wide guards: no test may read, import or delete this repository's own data."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    """Keep the data directory and the legacy settings path inside the test's tmp dir."""
    monkeypatch.setenv("HEALTH_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "legacy-settings.json"))
