#!/usr/bin/env bash
# PII / secret audit for this repository.
#
# This repository is public, so the scan has two layers: generic classes that
# are never acceptable here (absolute user paths, NAS volume paths, private
# IPs, e-mail addresses, private keys, secret values) and an allowlist of
# public URL hosts, so a deployment hostname has to be argued for; plus
# host-specific terms read from scripts/pii_terms.local, which is gitignored so
# the public script never names the namespace, a host or a personal value.
#
# Scans every file in the tree except vendored, generated and private paths,
# and fails on any hit that is not justified in scripts/pii_allowlist.txt.
# An allowlist line is "<extended-regex>|<reason>"; the regex is matched
# against whole rg output lines (file:line:match).
set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

if ! command -v rg >/dev/null 2>&1; then
  echo "pii_audit: ripgrep (rg) is required" >&2
  exit 2
fi

excludes=(
  --glob '!.git/**'
  --glob '!.git'
  --glob '!.venv/**'
  --glob '!planning/**'
  --glob '!data/**'
  --glob '!.ruff_cache/**'
  --glob '!.pytest_cache/**'
  --glob '!uv.lock'
  # The audit itself necessarily contains the patterns it looks for.
  --glob '!scripts/pii_audit.sh'
  --glob '!scripts/pii_allowlist.txt'
  --glob '!scripts/pii_terms.local'
)

personal=(
  -e 'C:/Users/'
  -e 'C:\\\\Users'
  -e '/volume[0-9]+/'
  -e '\b(10(\.[0-9]{1,3}){3}|192\.168(\.[0-9]{1,3}){2}|172\.(1[6-9]|2[0-9]|3[01])(\.[0-9]{1,3}){2}|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])(\.[0-9]{1,3}){2})\b'
  -e '\b[A-Za-z0-9-]+\.(local|lan|internal|home\.arpa)\b'
  -e '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  -e '[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}'
)

secrets=(
  -e "[A-Za-z0-9_-]*(api[_-]?key|token|secret|password|passwd|pass)[A-Za-z0-9_-]*[[:space:]]*[:=][[:space:]]*[\"'][^\"']{14,}[\"']"
  -e "[\"'][A-Za-z0-9_-]*(api[_-]?key|token|secret|password|passwd|pass)[\"'][[:space:]]*:[[:space:]]*[\"'][^\"']{14,}"
  -e "[A-Za-z0-9_-]*(api[_-]?key|token|secret|password|passwd|pass)[A-Za-z0-9_-]*[[:space:]]*[:=][[:space:]]*[A-Za-z0-9_+/=-]{16,}[[:space:]]*$"
  -e "[Bb]earer[[:space:]]+[A-Za-z0-9._+/=-]{14,}"
)

# A scan that cannot run must not read as a clean tree: ripgrep exits 1 for "no
# match" and 2 for a pattern or path error, and only the first is a pass.
scan () {
  local out
  out="$(rg -n --hidden -i "${excludes[@]}" "$@" . 2>/dev/null)"
  local rc=$?
  if [[ "$rc" -gt 1 ]]; then
    echo "pii_audit: FAIL — ripgrep could not run its search (exit $rc)" >&2
    exit 2
  fi
  printf '%s\n' "$out"
}
personal_hits="$(scan "${personal[@]}")"; personal_rc=$?
secrets_hits="$(scan "${secrets[@]}")"; secrets_rc=$?
if [[ "$personal_rc" -eq 2 || "$secrets_rc" -eq 2 ]]; then
  exit 2
fi
hits="$(
  {
    printf '%s\n' "$personal_hits"
    printf '%s\n' "$secrets_hits"
  } | grep -v '^[[:space:]]*$' | sort -u
)"
# Any URL whose host is not a known public host fails the audit, so a private
# domain cannot be added by habit.
public_hosts='(files[.]pythonhosted[.]org|pypi[.]org|github[.]com|raw[.]githubusercontent[.]com|img[.]shields[.]io|ghcr[.]io|openwearables[.]io|modelcontextprotocol[.]io|polyformproject[.]org|cla-assistant[.]io|www[.]harmonyagreements[.]org|([A-Za-z0-9-]+[.])?example[.]com|([A-Za-z0-9-]+[.])?example[.]org|localhost|127[.]0[.]0[.]1|0[.]0[.]0[.]0|strong[.]test|ow[.]test|records[.]test|test|x)'

urls="$(rg -n --hidden -o "${excludes[@]}" 'https?://[A-Za-z0-9._-]+' . 2>/dev/null)"
if [[ $? -gt 1 ]]; then
  echo "pii_audit: FAIL — ripgrep could not scan for URLs" >&2
  exit 2
fi
bad_urls="$(sort -u <<<"$urls" | grep -vE "://${public_hosts}\$" || true)"
if [[ -n "$bad_urls" ]]; then
  hits="$( { [[ -n "$hits" ]] && echo "$hits"; echo "$bad_urls"; } | sort -u )"
fi

# Host-specific terms - the owner's namespace, hostnames, personal names - live in
# an untracked file: the public script must not name them. CI has no copy and
# relies on the generic checks above; a local run catches the rest.
terms=()
if [[ -f scripts/pii_terms.local ]]; then
  while IFS= read -r line; do
    line=${line%$'\r'}
    [[ -z "${line// }" ]] && continue
    [[ "$line" == "#"* ]] && continue
    terms+=(-e "$line")
  done <scripts/pii_terms.local
fi
if ((${#terms[@]})); then
  local_hits="$(rg -n --hidden -i "${excludes[@]}" "${terms[@]}" . 2>/dev/null)"
  if [[ $? -gt 1 ]]; then
    echo "pii_audit: FAIL — ripgrep could not scan for the local terms" >&2
    exit 2
  fi
  if [[ -n "$local_hits" ]]; then
    hits="$( { [[ -n "$hits" ]] && echo "$hits"; echo "$local_hits"; } | sort -u )"
  fi
fi

allowed=0

if [[ -f scripts/pii_allowlist.txt ]]; then
  while IFS='|' read -r pattern reason; do
    [[ -z "${pattern// }" ]] && continue
    [[ "$pattern" == \#* ]] && continue
    [[ -z "$hits" ]] && break
    before="$(printf '%s\n' "$hits" | grep -cE -- "$pattern" || true)"
    if [[ "$before" -gt 0 ]]; then
      allowed=$((allowed + before))
      hits="$(printf '%s\n' "$hits" | grep -vE -- "$pattern" || true)"
    fi
  done < scripts/pii_allowlist.txt
fi

# The excluded paths must stay untracked, not merely be skipped: if one is ever
# force-added, the scan would be quiet about exactly the files that matter.
tracked_private="$(git ls-files --cached --ignored --exclude-per-directory=.gitignore 2>/dev/null || true)"
if [[ -n "$tracked_private" ]]; then
  echo "pii_audit: FAIL — private path is tracked by git:" >&2
  printf '%s
' "$tracked_private" >&2
  echo "Run: git rm --cached <path>  (the audit skips these paths on purpose)." >&2
  exit 1
fi

if [[ -n "${hits//[[:space:]]/}" ]]; then
  echo "pii_audit: FAIL — personal data or a secret value is present:" >&2
  printf '%s\n' "$hits" >&2
  echo >&2
  echo "Fix the hit, or add a narrow '<regex>|<reason>' line to" >&2
  echo "scripts/pii_allowlist.txt if it is a deliberate placeholder." >&2
  exit 1
fi

echo "pii_audit: OK (${allowed} allowlisted occurrence(s))"
