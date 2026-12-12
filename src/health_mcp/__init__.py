"""health-mcp: one MCP endpoint over personal health sources, read by GET."""

import os

# The release tag is the only version. The release image carries it in
# HEALTH_MCP_VERSION, a Docker build arg filled from the tag, so what a deployment
# reports is exactly what was tagged; the package metadata is not read at all,
# because it is only bumped when a release is cut and would name a version nothing
# was deployed from.
VERSION_ENV = "HEALTH_MCP_VERSION"

# A tree that was never deployed: no tag reached this process.
UNKNOWN_VERSION = "0.0.0+unknown"


def _resolve_version() -> str:
    return os.environ.get(VERSION_ENV, "").strip() or UNKNOWN_VERSION


__version__ = _resolve_version()

__all__ = ["VERSION_ENV", "__version__"]
