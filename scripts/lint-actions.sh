#!/usr/bin/env bash
# lint-actions.sh — actionlint over .github/workflows/*.yml (expression/type
# errors, action-input mismatches, SHA-pin syntax, and shellcheck over every
# embedded `run:` block), plus shellcheck directly over this repository's
# standalone shell scripts, which actionlint never sees.
#
#   scripts/lint-actions.sh
#
# The ShellCheck binary itself is not installed here: CI's lint-actions job
# installs a pinned one (.github/workflows/ci.yml), and it is a common local
# dev-machine tool too — install it yourself (`brew install shellcheck` / your
# distro's package) if `command -v shellcheck` fails below. It must be 0.11 or
# newer: 0.11 added SC2337, a grep -q fed by a pipe under pipefail, whose exit
# status races (a match can read as none), and an older ShellCheck passes that
# shape without a word, so this script refuses one. actionlint is pure Go, so it is
# `go install`'d on demand into .bin/, pinned, the same way
# scripts/lint-spelling.sh handles misspell.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"

if ! command -v shellcheck >/dev/null 2>&1; then
  echo "shellcheck not found on PATH — install it (CI pins one; elsewhere: your package manager)." >&2
  exit 1
fi
if ! sc_version_out="$(shellcheck --version 2>&1)"; then
  echo "shellcheck --version failed: $sc_version_out" >&2
  exit 1
fi
SHELLCHECK_VERSION="$(sed -n 's/^version: *//p' <<<"$sc_version_out")"
# Both numbers digits only, so a version like 0.10rc1 is refused, not compared.
if [[ ! $SHELLCHECK_VERSION =~ ^([0-9]+)\.([0-9]+)(\.|-|$) ]]; then
  echo "could not read shellcheck's version (got '$SHELLCHECK_VERSION')." >&2
  exit 1
fi
sc_major="${BASH_REMATCH[1]}"; sc_minor="${BASH_REMATCH[2]}"
if [ "$sc_major" -eq 0 ] && [ "$sc_minor" -lt 11 ]; then
  echo "shellcheck $SHELLCHECK_VERSION is older than 0.11, which added SC2337; it would pass a racing pipefail grep -q. Install 0.11 or newer." >&2
  exit 1
fi
echo "==> shellcheck $SHELLCHECK_VERSION" >&2

ACTIONLINT_VERSION="v1.7.8"
LOCAL_BIN="$ROOT/.bin"
ACTIONLINT="$LOCAL_BIN/actionlint-$ACTIONLINT_VERSION"

if [ ! -x "$ACTIONLINT" ]; then
  echo "==> Installing actionlint $ACTIONLINT_VERSION" >&2
  mkdir -p "$LOCAL_BIN"
  GOBIN="$LOCAL_BIN" go install "github.com/rhysd/actionlint/cmd/actionlint@$ACTIONLINT_VERSION"
  mv "$LOCAL_BIN/actionlint" "$ACTIONLINT"
fi

echo "==> actionlint (workflows, with embedded shellcheck)" >&2
"$ACTIONLINT" -shellcheck "$(command -v shellcheck)"

echo "==> shellcheck (every tracked *.sh)" >&2
# Tracked-file discovery, not a hard-coded directory list: a shell script can
# land anywhere in the tree (today: scripts/, playground/) and this must
# keep finding it after a directory rename.
mapfile -t sh_files < <(git ls-files '*.sh')
if [ "${#sh_files[@]}" -eq 0 ]; then
  echo "no tracked *.sh files found" >&2
  exit 1
fi
shellcheck -x -P SCRIPTDIR --severity=warning "${sh_files[@]}"
