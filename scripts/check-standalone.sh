#!/usr/bin/env bash
# check-standalone.sh — prove the Go SDK builds, vets and passes its tests from
# a bare copy of go/: no header beside it, no core repository, no environment
# but what the tests start themselves. That copy is the tree a consumer's
# `go get` produces.
#
#   scripts/check-standalone.sh [--no-artifacts]
#   scripts/check-standalone.sh --selftest
#
# WHY. The default build is dlopen-only and the linked path sits behind the
# `chtypes_linked` tag — but "the default build needs nothing" is a claim about
# a tree this checkout can never be, because here include/ always sits two
# levels up. So this copies go/ to a scratch directory with nothing around it,
# builds there (untagged, as a consumer does), vets, proves the linked API is
# UNDEFINED without its tag and the test seams are UNDEFINED without theirs,
# then runs the suite under `-race` and reads its verdict off the `go test
# -json` census (scripts/lib/standalone_census.py): the build's exit is only
# the first gate, and a suite that ran zero assertions fails. Tests that need
# something this bare copy does not have (the fetch fixtures, a stub library)
# SKIP by name in the census; the repository's own jobs (v1-conformance,
# v1-abi-conformance) run them with those inputs.
#
# THE TEST SEAMS. The fetch layer's test-only channel selectors
# (go/internal/ocifetch/seams.go) are compiled only under the chtypes_testseams
# build tag, so every `go vet` and `go test` here passes `-tags
# chtypes_testseams` explicitly (never through GOFLAGS), and no `go build`
# does. Without the tag this module's tests do not compile: a plain `go test
# ./...` fails loudly, it never skips.
#
# --no-artifacts reproduces a contributor's machine: an empty XDG_CACHE_HOME
# and no $CHTYPES_REGISTRY, so this machine's own cache is invisible.
set -euo pipefail

SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$SCRIPTS")"
die()  { printf 'check-standalone: %s\n' "$*" >&2; exit 1; }
say()  { printf '\033[1m==> %s\033[0m\n' "$*" >&2; }
note() { printf '    %s\n' "$*" >&2; }

# --selftest drives the census logic directly against synthetic go-test -json
# logs, needing no `go` on PATH. A checker nobody has seen fail is not a
# checker.
if [ "${1:-}" = "--selftest" ]; then
  command -v python3 >/dev/null 2>&1 || die "python3 is not on PATH; the selftest cannot run"
  python3 "$SCRIPTS/lib/standalone_census.py" --selftest || exit 1
  exit 0
fi

while [ $# -gt 0 ]; do
  case "$1" in
    --no-artifacts)
      SCRATCH_CACHE="$(mktemp -d "${TMPDIR:-/tmp}/chtypes-no-artifacts.XXXXXX")"
      export XDG_CACHE_HOME="$SCRATCH_CACHE"
      unset CHTYPES_REGISTRY CHTYPES_AUTOFETCH
      say "--no-artifacts: XDG_CACHE_HOME=$SCRATCH_CACHE (empty), CHTYPES_REGISTRY unset" ;;
    -h|--help)  sed -n '2,31p' "$0"; exit 0 ;;
    *)          die "unknown argument: $1" ;;
  esac
  shift
done
command -v go >/dev/null 2>&1 || die "go is not on PATH; the check cannot run and must not be reported as passing"
command -v python3 >/dev/null 2>&1 || die "python3 is not on PATH; the census cannot run"
SRC="$ROOT/go"
[ -d "$SRC/chtypes" ] || die "no Go SDK at $SRC"

# Say which ABI this binding was built against (scripts/lib/provenance.py):
# the header of the major spec/binding-majors.json gives go
# (scripts/abi-v1/majors.py; include/v2/chtypes.h once go speaks ABI v2).
python3 "$SCRIPTS/lib/provenance.py" --header "$ROOT/$(python3 "$SCRIPTS/abi-v1/majors.py" header go)"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/chtypes-standalone.XXXXXX")"
trap 'rm -rf "$TMP" "${SCRATCH_CACHE:-}"' EXIT
DEST="$TMP/go"
mkdir -p "$DEST"
( cd "$SRC" && tar --exclude='./.git' -cf - . ) | ( cd "$DEST" && tar -xf - )
[ ! -e "$TMP/include" ] || die "scratch tree unexpectedly has an include/ next to go/"

SEAMS_TAG=chtypes_testseams

say "go build ./... (dlopen-only, untagged, in $DEST — nothing beside it)"
( cd "$DEST" && go build ./... ) || die "the dlopen-only build FAILED outside the repository"
say "go vet -tags $SEAMS_TAG ./..."
( cd "$DEST" && go vet -tags "$SEAMS_TAG" ./... ) || die "go vet failed on the dlopen-only build"

# linked_absent: is OpenLinked undefined in package chtypes without
# chtypes_linked? A probe test calls it and package chtypes is vetted with the
# seams tag (its tests need it) and without chtypes_linked. Only a vet failure
# that names OpenLinked, in the probe, as undefined is proof: any other vet
# failure (a syntax error, a dependency that does not compile, a test that
# needs the seams tag) stops vet before it judges the probe, and proves
# nothing. Returns 0 on proof; otherwise sets PROBE_WHY and returns 1.
PROBE_FILE="$DEST/chtypes/zz_probe_test.go"
PROBE_WHY=""
linked_absent() {
  local out rc=0
  cat > "$PROBE_FILE" <<'GO'
package chtypes

import "testing"

func TestProbeLinkedAbsent(t *testing.T) { _, _ = OpenLinked() }
GO
  out="$( cd "$DEST" && go vet -tags "$SEAMS_TAG" ./chtypes/ 2>&1 )" || rc=$?
  rm -f "$PROBE_FILE"
  [ ! -e "$PROBE_FILE" ] || die "could not remove the probe $PROBE_FILE"
  if [ "$rc" -eq 0 ]; then
    PROBE_WHY="go vet passed: OpenLinked compiled WITHOUT chtypes_linked, so the linked path leaked into the default build"
    return 1
  fi
  if ! grep -qE '(^|/)zz_probe_test\.go:[0-9]+:[0-9]+: undefined: OpenLinked$' <<<"$out"; then
    PROBE_WHY="go vet failed (exit $rc) without naming OpenLinked as undefined in the probe, so it proves nothing about the linked path:
$out"
    return 1
  fi
  return 0
}

say "the linked API is absent without its tag"
linked_absent || die "$PROBE_WHY"
note "OpenLinked is undefined without the tag, by name (as it must be)"

# The probe's plants: each one makes go vet fail, or pass, for a reason other
# than an undefined OpenLinked, and the probe must refuse every one. The old
# probe took ANY vet failure as proof, and was green on the first two.
plant_probe() { # <label> <file under $DEST> <needle> <content>
  local label="$1" file="$DEST/$2" needle="$3" content="$4"
  [ ! -e "$file" ] || die "probe plant '$label': $file already exists"
  printf '%s\n' "$content" > "$file"
  grep -qF -- "$needle" "$file" || { rm -f "$file"; die "probe plant '$label' did not change its target: $needle is not in $file"; }
  PROBE_WHY=""
  if linked_absent; then
    rm -f "$file"; die "probe plant '$label': the probe read this as proof that OpenLinked is undefined; it must not"
  fi
  rm -f "$file"
  [ ! -e "$file" ] || die "could not remove probe plant $file"
  [ -n "$PROBE_WHY" ] || die "probe plant '$label': the probe refused it without saying why"
  note "probe plant refused: $label"
}
plant_probe "a syntax error elsewhere in package chtypes" "chtypes/zz_plant_syntax.go" "func zzPlant(" \
  "$(printf 'package chtypes\n\nfunc zzPlant( {')"
plant_probe "an unrelated undefined name in a dependency (internal/ocifetch)" "internal/ocifetch/zz_plant_undefined.go" "zzPlantUndefined" \
  "$(printf 'package ocifetch\n\nvar _ = zzPlantUndefined')"
plant_probe "OpenLinked defined in the default build (the leak itself)" "chtypes/zz_plant_leak.go" "func OpenLinked(" \
  "$(printf 'package chtypes\n\nfunc OpenLinked() (*Library, error) { return nil, nil }')"

# The seams are absent without their tag: a NON-test file that names each
# selector fails `go build` untagged, with an error naming every one, and vets
# clean with the tag (the control: a probe that misspelled a name would
# otherwise fail for that reason).
say "the test seams are absent without their tag"
SEAMS_PROBE="$DEST/chtypes/zz_probe_seams.go"
SEAM_NAMES=(UseFetchV1ForTests UseProdV2ForTests AllowOverridesForTests UseOwnFingerprintForTests UseDevChannelForTests ResetRevocationMemoForTests)
module="$( cd "$DEST" && go list -m )" || die "go list -m failed in $DEST"
[ -n "$module" ] || die "go list -m named no module in $DEST"
{
  printf 'package chtypes\n\nimport "%s/internal/ocifetch"\n\nvar _ = []any{\n' "$module"
  for n in "${SEAM_NAMES[@]}"; do printf '\tocifetch.%s,\n' "$n"; done
  printf '}\n'
} > "$SEAMS_PROBE"
seams_rc=0
seams_out="$( cd "$DEST" && go build ./chtypes/ 2>&1 )" || seams_rc=$?
control_rc=0
control_out="$( cd "$DEST" && go vet -tags "$SEAMS_TAG" ./chtypes/ 2>&1 )" || control_rc=$?
rm -f "$SEAMS_PROBE"
[ ! -e "$SEAMS_PROBE" ] || die "could not remove the probe $SEAMS_PROBE"
[ "$control_rc" -eq 0 ] || die "the seams probe does not vet with -tags $SEAMS_TAG, so it names something other than the seams:
$control_out"
[ "$seams_rc" -ne 0 ] || die "a non-test file naming the test seams BUILT without -tags $SEAMS_TAG: the seams leaked into the default build"
for n in "${SEAM_NAMES[@]}"; do
  grep -qE "zz_probe_seams\.go:[0-9]+:[0-9]+: undefined: ocifetch\.$n\$" <<<"$seams_out" \
    || die "the untagged build of the seams probe failed (exit $seams_rc) without naming ocifetch.$n as undefined:
$seams_out"
done
note "all ${#SEAM_NAMES[@]} test seams are undefined without the tag, by name (as they must be)"

LOG_DIR="$ROOT/scratch"; mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/check-standalone.json"
# The bare copy has no tests/fixtures by design, so a test that requires a
# shared fixture where CHTYPES_REQUIRE_FIXTURES is set (the main CI sets it)
# must skip here, loudly, as it does on a contributor's machine.
unset CHTYPES_REQUIRE_FIXTURES
say "go test -race -tags $SEAMS_TAG ./... (-json into $LOG)"
rc=0
( cd "$DEST" && go test -race -json -count=1 -tags "$SEAMS_TAG" ./... ) > "$LOG" 2>&1 || rc=$?
[ -s "$LOG" ] || die "go test produced no -json output (rc=$rc)"
# The verdict logic lives in scripts/lib/standalone_census.py, not here, so
# `--selftest` above can drive it directly against a synthetic log.
set +e
python3 "$SCRIPTS/lib/standalone_census.py" "$LOG" "$rc"
census_rc=$?
set -e
[ "$census_rc" -eq 0 ] || die "the standalone suite did not pass its census (go test rc=$rc); see $LOG"
[ "$rc" -eq 0 ] || die "go test exited $rc; see $LOG"
