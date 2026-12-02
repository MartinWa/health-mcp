"""The audit is the only guard between this public repo and a private host or a token.

These tests drive the real script, because a pattern that reads correctly can still be
split by the shell before it reaches ripgrep. A hit exits 1; exit 2 means the audit
could not run at all, and must never be mistaken for a clean tree.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
AUDIT = ROOT / "scripts" / "pii_audit.sh"
ALLOWLIST = ROOT / "scripts" / "pii_allowlist.txt"

RG = shutil.which("rg")
BASH = shutil.which("bash")
GIT = shutil.which("git")

pytestmark = pytest.mark.skipif(
    RG is None or BASH is None or GIT is None, reason="the audit needs bash, ripgrep and git"
)


def _tree(tmp_path: Path, body: str) -> Path:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(AUDIT, scripts / "pii_audit.sh")
    shutil.copy2(ALLOWLIST, scripts / "pii_allowlist.txt")
    (tmp_path / "probe.md").write_text(body + "\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


def _run(tree: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PATH"] = str(Path(str(RG)).parent) + os.pathsep + env.get("PATH", "")
    return subprocess.run(
        [str(BASH), "scripts/pii_audit.sh"],
        cwd=tree,
        capture_output=True,
        text=True,
        env=env,
    )


def _assert_caught(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 1, f"expected a hit, got {result.returncode}: {result.stderr}"


def _assert_clean(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "line",
    [
        'RECORDS_API_TOKEN="9f2c1d7e4b8a6c3f5e0d2b9a7c4f1e8d"',
        "api_token='9f2c1d7e4b8a6c3f5e0d2b9a7c4f1e8d'",
        "RECORDS_API_TOKEN=9f2c1d7e4b8a6c3f5e0d2b9a7c4f1e8d",
        '{"token": "9f2c1d7e4b8a6c3f"}',
        "token: 9f2c1d7e4b8a6c3f",
        'DB_PASS="hunter2hunter2"',
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        'password: "hunter2hunter2"',
    ],
)
def test_a_token_in_a_quoted_or_bare_value_fails_the_audit(tmp_path, line):
    _assert_caught(_run(_tree(tmp_path, line)))


@pytest.mark.parametrize(
    "line",
    [
        "host: nas.lan",
        "host: recorder.local",
        "host: vault.internal",
        "host: 10.0.0.5",
        "host: 172.16.4.9",
        "host: 100.101.102.103",
    ],
)
def test_a_private_host_or_address_fails_the_audit(tmp_path, line):
    _assert_caught(_run(_tree(tmp_path, line)))


@pytest.mark.parametrize(
    "line",
    [
        "MCP_HOST=0.0.0.0",
        "health http://127.0.0.1:8000/healthz",
        "see https://github.com/MartinWa/health-mcp",
        "uvx --from pip-audit==2.10.1 pip-audit",
        'assert out["remaining"] == 10.0',
    ],
)
def test_a_public_value_or_a_version_number_still_passes(tmp_path, line):
    _assert_clean(_run(_tree(tmp_path, line)))


def test_a_force_added_ignored_file_fails_the_audit(tmp_path):
    tree = _tree(tmp_path, "harmless")
    (tree / ".gitignore").write_text("data/\n", encoding="utf-8")
    data = tree / "data"
    data.mkdir()
    (data / "backup.json").write_text('{"host": "nas.lan"}\n', encoding="utf-8")
    subprocess.run(
        ["git", "add", "-f", "data/backup.json"], cwd=tree, check=True, capture_output=True
    )
    _assert_caught(_run(tree))


def test_a_worktree_pointer_file_does_not_fail_the_audit(tmp_path):
    """A git worktree's .git is a file holding an absolute path, not a directory."""
    tree = _tree(tmp_path, "harmless")
    shutil.rmtree(tree / ".git", ignore_errors=True)
    (tree / ".git").write_text("gitdir: C:/Users/someone/repo/.git/worktrees/x\n", encoding="utf-8")
    _assert_clean(_run(tree))
