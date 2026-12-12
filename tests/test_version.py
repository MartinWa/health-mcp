"""The reported version is the release tag, and nothing else."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

from health_mcp import VERSION_ENV, _git_version, _resolve_version

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
STABLE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.([0-9][0-9]*)")


def declared_version() -> str:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]


def untagged(monkeypatch) -> None:
    """A process with no tag in the environment and no repository to read one from."""
    monkeypatch.delenv(VERSION_ENV, raising=False)
    monkeypatch.setattr("health_mcp._git_version", lambda *_args: None)


def git(tree: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=synthetic",
            "-c",
            "user.email=synthetic",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *arguments,
        ],
        cwd=tree,
        check=True,
        capture_output=True,
        text=True,
    )


def commit(tree: Path) -> None:
    (tree / "file.txt").write_text("synthetic\n", encoding="utf-8")
    git(tree, "add", "file.txt")
    git(tree, "commit", "-q", "-m", "synthetic")


def test_the_tag_is_the_reported_version(monkeypatch):
    monkeypatch.setenv(VERSION_ENV, "9.8.7")
    assert _resolve_version() == "9.8.7"


def test_a_blank_tag_reports_unknown(monkeypatch):
    monkeypatch.setenv(VERSION_ENV, "  ")
    monkeypatch.setattr("health_mcp._git_version", lambda *_args: None)
    assert _resolve_version() == "0.0.0+unknown"


def test_an_untagged_tree_reports_unknown(monkeypatch):
    """Neither the environment nor a repository names a release, and the answer says so."""
    untagged(monkeypatch)
    assert _resolve_version() == "0.0.0+unknown"


def test_the_package_metadata_is_never_consulted(monkeypatch):
    """The metadata is bumped per release, so it names a version nothing was deployed from."""

    def unreachable(*_args, **_kwargs):
        raise AssertionError("the reported version must not read the package metadata")

    monkeypatch.setattr("importlib.metadata.version", unreachable)
    untagged(monkeypatch)
    assert _resolve_version() == "0.0.0+unknown"


def test_a_checkout_reports_the_tag_it_is_on(tmp_path):
    """No build argument needed: the tag in the repository is the release number."""
    git(tmp_path, "init", "-q")
    commit(tmp_path)
    git(tmp_path, "tag", "-a", "9.9.9", "-m", "Release 9.9.9")

    assert _git_version(tmp_path) == "9.9.9"


def test_a_checkout_edited_past_its_tag_says_so(tmp_path):
    """The tag still names the code, so the marker travels with it rather than a false number."""
    git(tmp_path, "init", "-q")
    commit(tmp_path)
    git(tmp_path, "tag", "-a", "9.9.9", "-m", "Release 9.9.9")
    (tmp_path / "file.txt").write_text("changed\n", encoding="utf-8")

    assert _git_version(tmp_path) == "9.9.9-dirty"


def test_a_repository_with_no_tag_reports_none(tmp_path):
    """A clone that carries no tag has a commit, not a release number."""
    git(tmp_path, "init", "-q")
    commit(tmp_path)

    assert _git_version(tmp_path) is None


def test_a_checkout_tags_a_lightweight_release(tmp_path):
    """A tag made without `-a` is still a tag, so `--tags` is what finds it."""
    git(tmp_path, "init", "-q")
    commit(tmp_path)
    git(tmp_path, "tag", "9.9.8")

    assert _git_version(tmp_path) == "9.9.8"


def test_a_machine_without_git_reports_none(monkeypatch):
    """The runtime image ships no git binary, and importing the package must still work."""

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr("health_mcp.subprocess.run", missing)

    assert _git_version() is None


def test_the_environment_outranks_the_repository(monkeypatch):
    monkeypatch.setenv(VERSION_ENV, "9.8.7")
    monkeypatch.setattr("health_mcp._git_version", lambda *_args: "0.0.1")
    assert _resolve_version() == "9.8.7"


def test_the_repository_answers_when_the_environment_is_silent(monkeypatch):
    monkeypatch.delenv(VERSION_ENV, raising=False)
    monkeypatch.setattr("health_mcp._git_version", lambda *_args: "9.9.9")
    assert _resolve_version() == "9.9.9"


def test_the_declared_version_keeps_the_release_shape():
    assert STABLE.fullmatch(declared_version())
