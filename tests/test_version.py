"""The reported version is the release tag, and nothing else."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from health_mcp import VERSION_ENV, _resolve_version

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
STABLE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.([0-9][0-9]*)")


def declared_version() -> str:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]


def test_the_tag_is_the_reported_version(monkeypatch):
    monkeypatch.setenv(VERSION_ENV, "9.8.7")
    assert _resolve_version() == "9.8.7"


def test_a_blank_tag_reports_unknown(monkeypatch):
    monkeypatch.setenv(VERSION_ENV, "  ")
    assert _resolve_version() == "0.0.0+unknown"


def test_an_unset_tag_reports_unknown(monkeypatch):
    """A source tree that was never deployed has no version, and says so."""
    monkeypatch.delenv(VERSION_ENV, raising=False)
    assert _resolve_version() == "0.0.0+unknown"


def test_the_package_metadata_is_never_consulted(monkeypatch):
    """The metadata is bumped per release, so it names a version nothing was deployed from."""

    def unreachable(*_args, **_kwargs):
        raise AssertionError("the reported version must not read the package metadata")

    monkeypatch.setattr("importlib.metadata.version", unreachable)
    monkeypatch.delenv(VERSION_ENV, raising=False)
    assert _resolve_version() == "0.0.0+unknown"


def test_the_declared_version_keeps_the_release_shape():
    assert STABLE.fullmatch(declared_version())
