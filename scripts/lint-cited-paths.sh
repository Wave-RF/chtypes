#!/usr/bin/env bash
# lint-cited-paths.sh — no tracked file may cite a repository path that does not exist.
#
# WHY THIS EXISTS. A `rows-export.md` design proposal's path was cited six
# times — in include/chtypes.h and in all four bindings' source, every one of
# which ships inside the crate, the sdist, the module and the npm tarball —
# for a file that is not in this repository (it lives under the private
# repository's own proposal directory; naming that path here would be exactly
# the kind of leak lint-public.sh now also checks for, so this WHY names the
# file, not where it actually lives). Four more dead citations were found the
# same way
# (`docs/defaults-matrix.md`, `docs/type-coverage.md`, `docs/fetch.md` after it
# moved under guides/, and a `scripts/check-parity-doc.sh` that has never
# existed while the check it named was real and living in the Python suite).
#
# Each was a pointer a public reader cannot follow. lint-public.sh catches the
# private repository by NAME; this catches the other half of the same failure —
# a path that simply is not there. Between them a sweep that "removed" a
# pointer by changing its shape cannot pass quietly again.
#
#   scripts/lint-cited-paths.sh             check every tracked file
#   scripts/lint-cited-paths.sh --selftest  prove the rule fires, and does not overfire
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

scan() {
  ( cd "$1" && git ls-files -z | python3 -c '
import os, re, sys

# Top-level directories whose names are unambiguous repository paths.
TOP = r"(?:docs|examples|scripts|include|goldens|spec|tests)"
# A real extension is required: a bare word after a slash is a glob or prose.
PAT = re.compile(r"(?<![A-Za-z0-9_./-])(" + TOP + r"/[A-Za-z0-9_./-]*\.[A-Za-z][A-Za-z0-9]{1,4})\b")
# Skipped, each for a reason rather than to make the check pass:
#   .gitignore    holds patterns, not paths
#   Cargo.toml    its paths are crate-relative by definition
#   CHANGELOG.md  deliberately names things that were removed
#   this script   it quotes the shapes it looks for
def skipped(f):
    b = os.path.basename(f)
    return b in (".gitignore", "Cargo.toml", "CHANGELOG.md", "lint-cited-paths.sh")

# This repository is four sibling packages, and a cited path may be relative to
# any of their roots rather than to the repository — a doc-comment inside rust/
# naming tests/integration.rs, or a script that cds into python/ before naming
# tests/test_parity.py. Accept a path that resolves under any of the four.
ROOTS = ("go", "python", "ts", "rust")
bad = []
for f in sys.stdin.read().split("\0"):
    if not f or skipped(f): continue
    try: text = open(f, encoding="utf-8", errors="ignore").read()
    except OSError: continue
    for i, line in enumerate(text.splitlines(), 1):
        for m in PAT.finditer(line):
            p = m.group(1).rstrip(".,;:)")
            if os.path.exists(p): continue
            if any(os.path.exists(os.path.join(r, p)) for r in ROOTS): continue
            bad.append((f, i, p))
for f, i, p in bad:
    print(f"    {f}:{i}: {p}", file=sys.stderr)
if bad:
    print(f"lint-cited-paths: {len(bad)} citation(s) of a path that is not in this repository", file=sys.stderr)
    print("  A reader cannot follow it. Cite something that exists, or say what the thing IS.", file=sys.stderr)
    sys.exit(1)
' )
}

if [ "${1:-}" = "--selftest" ]; then
  # The rule must FIRE on a dead path and must NOT fire on a live one or on a
  # language-relative one. A check that silently matches nothing is the failure
  # this script exists to prevent, so prove all three.
  tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
  git init -q "$tmp"
  mkdir -p "$tmp/docs/guides" "$tmp/rust/tests" "$tmp/go" "$tmp/tests/fixtures/fetch-v1"
  printf 'ok\n'                       > "$tmp/docs/guides/fetch-v1.md"
  printf 'ok\n'                       > "$tmp/rust/tests/integration.rs"
  printf 'see docs/gone/missing.md\n' > "$tmp/planted.md"
  printf 'see docs/guides/fetch-v1.md\n' > "$tmp/live.md"
  printf '// see tests/integration.rs\n' > "$tmp/rust/lib.rs"
  printf 'run pytest tests/integration.rs from rust/\n' > "$tmp/sibling.md"
  # The v0 fetch fixtures were exempt until their generator stopped citing
  # paths that do not exist here (#224, then the regeneration that removed the
  # exemption; the v0 fixtures themselves were deleted with v0, #431). A dead
  # path planted in generated fixture prose must be caught like anywhere else.
  printf 'the rule is docs/fetch.md, section 3a\n' > "$tmp/tests/fixtures/fetch-v1/README.md"
  git -C "$tmp" add -A
  out="$(scan "$tmp" 2>&1)" && { echo "SELFTEST FAILED: the planted dead path was not caught" >&2; exit 1; }
  # Every check below reads its text from a here-string (has), never from a
  # pipe: under pipefail, `printf ... | grep -q` exits 141 when grep stops at an
  # early match while printf is still writing, which reads a match as none. A
  # presence check then fails for nothing, and an absence check passes when it
  # should fire (ShellCheck SC2337). So the output is checked with 1 MiB of
  # filler lines after it, past any pipe buffer, and the pipe-buffer plant
  # proves has sees a match ahead of that filler and none in the filler alone.
  pad="$(awk 'BEGIN { s = sprintf("%63s", ""); gsub(/ /, "~", s); for (i = 0; i < 16384; i++) print s }')"
  has() { local text=$1; shift; grep -q "$@" <<<"$text"; }
  has "pipe-buffer-plant"$'\n'"$pad" -- pipe-buffer-plant || { echo "SELFTEST FAILED: the pipe-buffer plant: has missed a match ahead of 1 MiB of output" >&2; exit 1; }
  has "$pad" -- pipe-buffer-plant && { echo "SELFTEST FAILED: the pipe-buffer plant: has matched 1 MiB of filler" >&2; exit 1; }
  out+=$'\n'"$pad"
  has "$out" -- 'planted.md' || { echo "SELFTEST FAILED: rule did not fire on planted.md" >&2; exit 1; }
  has "$out" -- 'tests/fixtures/fetch-v1/README.md' || { echo "SELFTEST FAILED: rule did not fire inside tests/fixtures/fetch-v1/" >&2; exit 1; }
  has "$out" -- 'live.md'    && { echo "SELFTEST FAILED: a path that exists was flagged" >&2; exit 1; }
  has "$out" -- 'rust/lib.rs' && { echo "SELFTEST FAILED: a crate-relative path was flagged" >&2; exit 1; }
  echo "lint-cited-paths: selftest ok — fires on a dead path (fixtures included), silent on live and crate-relative ones"
  exit 0
fi

scan "$HERE"
echo "lint-cited-paths: ok — every cited repository path exists"
