"""health-mcp: one MCP endpoint over personal health sources, read by GET."""

import os
import subprocess
from pathlib import Path

# The release tag is the only version, read from two places because one artifact has no
# repository to read: an image carries it in `HEALTH_MCP_VERSION`, a build arg filled from
# the tag, since `.git` is not in the build context; a checkout asks `git describe`, so a
# tree reports the tag it is actually on — and `-dirty` once it is not that tag any more.
VERSION_ENV = "HEALTH_MCP_VERSION"

# Neither a tag in the environment nor a repository to read one from.
UNKNOWN_VERSION = "0.0.0+unknown"

# `git describe` in a checkout is local and quick; an import must not wait on a slow disk.
GIT_TIMEOUT = 5

# The directory `git describe` runs in: the package's parent, a subdirectory of the
# checkout, so git still finds the repository above it.
REPOSITORY_ROOT = Path(__file__).resolve().parent.parent


def _git_version(path: Path | None = None) -> str | None:
    """The nearest tag, how far past it and which commit, or None without one.

    `--tags` because a lightweight tag is still a tag, and no `--always`: a clone that
    carries no tag at all has no release number to report, only a commit nobody tagged.
    """
    try:
        answer = subprocess.run(
            ["git", "describe", "--tags", "--dirty"],
            cwd=path or REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    described = answer.stdout.strip()
    return described if answer.returncode == 0 and described else None


def _resolve_version() -> str:
    return os.environ.get(VERSION_ENV, "").strip() or _git_version() or UNKNOWN_VERSION


__version__ = _resolve_version()

__all__ = ["VERSION_ENV", "__version__"]
