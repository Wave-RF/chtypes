#!/usr/bin/env bash
# release-verify.sh — the post-publish check of every release workflow, in ONE
# place, so the dry run and the tag path cannot drift. On this branch it
# verifies a release of either mode scripts/release-channel.sh defines (THE
# MODES there: the version alone selects it), and refuses any other version;
# 1.x releases are verified by main's copy of this script.
#
#   scripts/release-verify.sh <rust|ts|python|go> registry <version>
#   scripts/release-verify.sh <rust|ts|python|go> local <version> <source>
#   scripts/release-verify.sh <rust|ts|python|go> standin <version> <source>
#   scripts/release-verify.sh --selftest
#
# `registry` installs the PUBLISHED package from its public registry, anonymously,
# retrying for registry lag. `local` installs the package a dry run just built,
# and skips only that retry loop. <source> is, per binding: rust, the crate
# directory; ts, the packed tarball; python, the built wheel; go, the module
# directory (a `replace` points the clean module at it). <version> is the tag's
# version (2.0.0-dev.N, or 2.N.N).
#
# `standin` is `local` for a STABLE dry run, against the stand-in (#597):
# production chtypes/v2 holds nothing until the lock, so the production
# channel's base and trust point at the staging dev repository and the staging
# key, through that channel's own overrides (CHTYPES_ARTIFACTS_URL, and
# --trusted-keys with a file this script writes; check 6 gives the same key to
# the public API's trusted-keys option; scripts/release-channel.sh,
# channel_standin and channel_trusted_keys). It is
# refused unless RELEASE_DRY_RUN=true and the run is not a tag push: a real
# release is verified against production and nothing else. Everything else
# stays the stable mode's (the signature algorithm, the v2 cache subroot,
# record schema 2, abi 2, no alias step). The shipped CLI speaks the
# production channel by default once the spec is locked, and the stand-in runs
# it as is.
#
# The stand-in has two forms, and spec/fetch-v1/constants.json selects one,
# never the caller:
#   full      the staging key is of the production channel's algorithm. The same
#             six checks as every mode's run against that registry and key.
#   loopback  it is of another, so production verifies nothing that staging
#             serves. Checks 1 and 2 run, and then the installed CLI goes
#             through scripts/fetch-v1/loopback-production.py: a test-signed
#             build on 127.0.0.1, without a list, with wrong keys and with the
#             right one. Checks 3 to 6 are not run. The run always prints a
#             NOT SHOWN line for each thing that leaves unshown, and ends in
#             PARTIAL, never in the OK of six checks. Those are left for the full
#             form or for the release's own `registry` verify.
#
# Every other mode, and the full form, needs the key its channel's builds are signed with
# (scripts/release-channel.sh, channel_key). A channel that lists none, a key of
# another algorithm than the channel's and an id that is not the key's are each
# refused before anything is installed.
#
# A stable release needs a locked spec. SDK major == ABI major, and each major
# is fully locked before any stable release, so the script refuses to verify a
# stable version while spec/abi-v2/abi.json is not `locked`, in every mode
# (locked_spec_gate below), before anything is installed. The dev mode has no
# such gate.
#
# Every mode but the stand-in's loopback form then runs six checks, in a clean
# directory with a clean cache, and reports every one of them: PASS, FAIL, or NOT RUN when an earlier failure left
# nothing honest to check (a NOT RUN is never a pass). The script fails unless
# all six pass. The bracketed names are the selected mode's, from
# scripts/release-channel.sh:
#   1. fingerprint: the binding's generation-[ABI] fingerprint constant equals
#      CHS_ABI_FINGERPRINT in [HEADER] (include/v2/chtypes.h), never the v1
#      header;
#   2. cache root: `chtypes where` names <CHTYPES_CACHE>/[CACHE_SUBROOT] (v2-dev
#      in the dev mode, rule r5 of spec/abi-v2/docs.md; v2 in the stable mode),
#      so the CLI speaks the mode's channel, not a 1.x one or the other mode's;
#   3. listing: `chtypes list` names at least one line, every line it names
#      is a tag that [REGISTRY_BASE] serves, read here independently from that
#      repository's own tags/list, AND the listing provably came from that
#      registry (#523). Tag names alone cannot prove it: staging serves the
#      same line tags as production, so a 1.x CLI listing production matches
#      them. No CLI's `list` or `where` names its registry, or a digest, so the
#      proof is a probe: `chtypes fetch <newest line>` into a throwaway cache,
#      whose install directory is named by the manifest digest the CLI
#      verified, must be the platform manifest [REGISTRY_BASE] serves for that
#      line. The probe runs only after the names matched, and its cache is
#      discarded; check 4 still fetches into the real one. The stable mode's
#      production repository caches its tags and tags/list for 300 s, so there
#      this check retries for [READBACK_WINDOW] seconds (360) before it fails;
#      the dev mode reads once, as it always did;
#   4. fetch: `chtypes fetch <newest line>` installs into
#      <CHTYPES_CACHE>/[CACHE_SUBROOT]/unpacked/sha256/<hex>, and sha256:<hex>
#      is the platform manifest [REGISTRY_BASE] serves THIS binding for that
#      line on this platform. On a channel with [FP_ALIAS] (the dev channel,
#      docs/guides/fetch-v1.md §3) that is the manifest of the alias
#      <line>--fp-<the header's fingerprint> when the registry serves it, and
#      the line's own tag's when it answers the alias 404; the CLI resolves
#      exactly so, and any other answer is no manifest at all, as the CLI
#      does not fall back then either. The production channel has no alias
#      step, so there it is the line's own tag's. The probe of check 3
#      compares the same way. An install directory is named by the digest of
#      the manifest it was verified from, so this proves the bytes the CLI
#      installed are that registry's, whatever the CLI was configured with;
#   5. record: that directory's verified.json is record schema
#      [RECORD_SCHEMA], signed by the mode's key [KEY_ID] (the staging key in
#      the dev mode and the stand-in, production's own in the stable mode), and
#      its predicate names abi [ABI] and the header's fingerprint;
#   6. load: the public API loads that line, and the library's own build_info
#      reports abi [ABI] and the header's fingerprint. In every binding the
#      probe also compiles `CREATE TABLE t (x UInt8) ...`, submits the
#      JSONEachRow row {"x":256} asking for every document group, and requires
#      an accepted batch of one row with exactly one transformed entry whose
#      reason is overflow_wrap. THE PLANTED CONTROL: the probe is then run a
#      second time with CHTYPES_RELEASE_VERIFY_PLANT=no-docflags, which drops the
#      document-group request; that run must fail on the assertion, and both
#      outcomes are printed. Without it, a passing check 6 would not show that it
#      can see a documents regression.
#
# Checks 3 to 6 are the registry assertion. The dev bindings are hard-wired to
# the staging dev repository with no override (rule r6), so a verify that ran
# against the production v1 registry and "passed" is exactly the failure this
# exists to refuse. When check 3 fails nothing is fetched: a line the CLI was
# not shown to have listed from the mode's registry is never downloaded.
#
# Where each binding keeps its generation-[ABI] constant (`abi<N>` beside v1's
# `abi1`) is the bindings' to decide; the paths are in the fingerprint_*
# functions below, one place to change.
#
# WHY THE PARSER IS HERE. The CLI prints flat lines (`installed <version>
# <platform> <dir>`, `published <spelling> support unknown`), and a parser that
# waited for a header or expected bare `26.9` lines found nothing on 1.0.0's
# first publish (measured, release-rust run 37170693890). The dry run never ran
# this, so the class was invisible before an irreversible publish. Only the
# `published` rows and only their second column are read.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
# The modes (release_mode, channel_select, channel_standin, channel_key,
# channel_trusted_keys, spec_stability) and what each defines: VERSION_RE, ABI,
# HEADER, REGISTRY_BASE, KEY, KEY_ID, KEY_ALGORITHM, CACHE_SUBROOT, RECORD_SCHEMA, FP_ALIAS, READBACK_WINDOW, GO_MODULE,
# NPM_PACKAGE, and parse_json and http_get.
# shellcheck source=release-channel.sh
. "$HERE/release-channel.sh"

fail() { echo "::error::$*" >&2; exit 1; }

# parse_line: stdin is `chtypes list`; stdout is the newest published two-part
# line, or nothing.
parse_line() {
  awk '$1=="published" && $2 ~ /^[0-9]+\.[0-9]+$/ {print $2}' | sort -V | tail -n 1
}
# published_lines: stdin is `chtypes list`; stdout is every spelling it lists as published.
published_lines() { awk '$1=="published" {print $2}'; }

# header_fingerprint <header>: its CHS_ABI_FINGERPRINT.
header_fingerprint() { sed -n 's/^#define CHS_ABI_FINGERPRINT "\(sha256:[0-9a-f]\{64\}\)".*/\1/p' "$1"; }

# registry_api <base>: the OCI API root of a repository-qualified base
# (`https://host/a/b` -> `https://host/v2/a/b`).
registry_api() {
  local rest="${1#https://}"
  printf 'https://%s/v2/%s\n' "${rest%%/*}" "${rest#*/}"
}
# this_platform: the OCI os/arch of this machine.
this_platform() {
  local os arch
  case "$(uname -s)" in Linux) os=linux ;; Darwin) os=darwin ;; *) os="$(uname -s)" ;; esac
  case "$(uname -m)" in x86_64 | amd64) arch=amd64 ;; aarch64 | arm64) arch=arm64 ;; *) arch="$(uname -m)" ;; esac
  printf '%s %s\n' "$os" "$arch"
}
tags_of() { parse_json '"\n".join(d.get("tags") or [])'; }
manifest_for() { # <os> <arch>: stdin is an OCI index; stdout is that platform's manifest digest
  parse_json 'next((m["digest"] for m in d.get("manifests") or [] if (m.get("platform") or {}).get("os") == a[0] and (m.get("platform") or {}).get("architecture") == a[1]), None)' "$1" "$2"
}

# alias_tag <line> <fingerprint>: the dev channel's own-fingerprint alias of
# <line>, <line>--fp-<64 hex> (docs/guides/fetch-v1.md §3).
alias_tag() { printf '%s--fp-%s\n' "$1" "${2#sha256:}"; }
# served_ref <the alias's HTTP status>: which tag the CLI resolves, by the rule
# it follows (§3): `alias` when the registry serves the alias, `line` when it
# answers the alias 404, and nothing otherwise (the CLI does not fall back).
served_ref() { case "$1" in 200) echo alias ;; 404) echo line ;; *) echo "" ;; esac; }
# fetch_index <ref>: GET the channel registry's index for <ref> into
# $work/index.json; stdout is the HTTP status, empty when the request failed.
fetch_index() {
  local s
  s="$(curl -sS -A "$RC_UA" --retry 3 --retry-all-errors -o "$work/index.json" -w '%{http_code}' \
    -H 'Accept: application/vnd.oci.image.index.v1+json' "$api/manifests/$1")" || s=""
  printf '%s' "$s"
}
# staging_manifest <line>: the platform manifest digest the channel's registry
# serves THIS binding for <line> (check 4): with FP_ALIAS, the alias for the
# header's fingerprint ($want) when it is served, else, on a 404, the line's
# own tag. Leaves the ref it compared and that ref's HTTP status in
# $work/manifest.ref and $work/manifest.status (a $(...) caller cannot see a
# variable). Empty when the registry serves none.
staging_manifest() {
  local ref="$1" s
  if [ "${FP_ALIAS:-0}" = 1 ]; then
    ref="$(alias_tag "$1" "$want")"
    s="$(fetch_index "$ref")"
    if [ "$(served_ref "$s")" = line ]; then
      ref="$1"
      s="$(fetch_index "$ref")"
    fi
  else
    s="$(fetch_index "$ref")"
  fi
  printf '%s' "$ref" > "$work/manifest.ref"
  printf '%s' "$s" > "$work/manifest.status"
  [ "$s" != 200 ] || manifest_for "$os" "$arch" < "$work/index.json"
}

# ---- the checks: each prints what it found and returns its verdict ----

check_fingerprint() { # <binding's constant> <header's>
  [ -n "$1" ] || { echo "the binding carries no generation-$ABI fingerprint constant"; return 1; }
  [ "$1" = "$2" ] || { echo "the binding speaks '$1', $HEADER says '$2'"; return 1; }
  echo "the binding speaks $1, as $HEADER does"
}
check_cache_root() { # <`chtypes where`> <want>
  [ "$1" = "$2" ] || { echo "'chtypes where' names '${1:-<nothing>}', and a channel build caches under '$2' (rule r5): this CLI is not a $CHANNEL build"; return 1; }
  echo "'chtypes where' names $1"
}
check_listing() { # <the CLI's published lines> <the registry's tags>: newline-separated
  local cli="$1" tags="$2" l missing=""
  [ -n "$cli" ] || { echo "the CLI listed no published line"; return 1; }
  while IFS= read -r l; do
    grep -qxF -- "$l" <<<"$tags" || missing="$missing $l"
  done <<<"$cli"
  [ -z "$missing" ] || { echo "the CLI listed$missing, which $REGISTRY_BASE does not serve (it serves: $(paste -sd' ' - <<<"${tags:-<no tags>}")): the CLI did not list the channel's registry"; return 1; }
  echo "every line the CLI listed ($(paste -sd' ' - <<<"$cli")) is a tag $REGISTRY_BASE serves"
}
check_origin() { # <dir the probe fetch printed> <the registry's manifest digest for that line>
  local dir="$1" want="$2" hex="${1##*/}"
  [ "$(basename "$(dirname "$dir")")" = sha256 ] && [[ "$hex" =~ ^[0-9a-f]{64}$ ]] || { echo "the probe fetch installed into '${dir:-<nothing>}', which is not named by a manifest digest, so the listing's origin is unproven"; return 1; }
  [ -n "$want" ] || { echo "$REGISTRY_BASE serves no manifest for this platform, so the listing's origin cannot be proven"; return 1; }
  [ "sha256:$hex" = "$want" ] || { echo "the names match, but the CLI's manifest for that line is sha256:$hex and $REGISTRY_BASE serves $want: the listing came from another registry"; return 1; }
  echo "the CLI's manifest for that line is $want, the one $REGISTRY_BASE serves"
}
check_fetch_dir() { # <dir the CLI printed> <cache root> <the registry's manifest digest>
  local dir="$1" root="$2" want="$3" hex
  case "$dir" in
    "$root"/unpacked/sha256/*) hex="${dir#"$root"/unpacked/sha256/}" ;;
    *) echo "the CLI installed into '${dir:-<nothing>}', not under $root/unpacked/sha256/"; return 1 ;;
  esac
  [[ "$hex" =~ ^[0-9a-f]{64}$ ]] || { echo "'$dir' is not named by a manifest digest"; return 1; }
  [ -n "$want" ] || { echo "$REGISTRY_BASE serves no manifest for this platform, so nothing can match sha256:$hex"; return 1; }
  [ "sha256:$hex" = "$want" ] || { echo "the CLI installed manifest sha256:$hex, and $REGISTRY_BASE serves $want for that line: the bytes came from another registry"; return 1; }
  echo "the CLI installed manifest $want, the one $REGISTRY_BASE serves"
}
check_record() { # <verified.json> <header fingerprint>
  [ -f "$1" ] || { echo "no record at $1"; return 1; }
  [ -n "$KEY_ID" ] || { echo "the $CHANNEL channel has no key to compare the record's signer with"; return 1; }
  python3 -c '
import json, sys
path, schema, key_id, abi, fp = sys.argv[1:]
try:
    r = json.load(open(path))
    p = r.get("predicate") or {}
    got = (r.get("schema"), r.get("signed_by"), p.get("abi"), p.get("abi_fingerprint"))
except (OSError, ValueError, AttributeError) as e:
    print(f"the record does not parse: {e}"); sys.exit(1)
want = (int(schema), key_id, int(abi), fp)
names = ("schema", "signed_by", "predicate.abi", "predicate.abi_fingerprint")
bad = [f"{n} is {g!r}, wanted {w!r}" for n, g, w in zip(names, got, want) if g != w]
if bad:
    print("the record says " + "; ".join(bad)); sys.exit(1)
print(f"record schema {got[0]}, signed by {got[1]}, abi {got[2]}, {got[3]}")
' "$1" "$RECORD_SCHEMA" "$KEY_ID" "$ABI" "$2"
}
check_loaded() { # <"abi fingerprint" as the loaded library reports them> <header fingerprint>
  local abi="${1%% *}" fp="${1#* }"
  [ -n "$1" ] && [ "$abi" != "$1" ] || { echo "the load printed '${1:-<nothing>}', not '<abi> <fingerprint>'"; return 1; }
  [ "$abi" = "$ABI" ] && [ "$fp" = "$2" ] || { echo "the loaded library reports abi $abi and $fp; the channel is abi $ABI and $2"; return 1; }
  echo "the loaded library reports abi $abi and $fp"
}

# check_control <exit status> <stderr>: the planted control of check 6. The
# probe is run a second time with CHTYPES_RELEASE_VERIFY_PLANT=no-docflags,
# which drops its request for the document groups (the default is none); the
# probe's assertion must then fail, and fail on the assertion ("unexpected
# answer"), not on a missing library or a network error. If it still passes,
# check 6 cannot see a documents regression and passes whatever the binding does.
check_control() {
  [ "$1" != 0 ] || { echo "the probe without the doc-flags request still passed: its documents assertion cannot fail"; return 1; }
  grep -qF "unexpected answer" <<<"$2" || { echo "the probe without the doc-flags request failed, but not on its assertion: $(paste -sd' ' - <<<"$2" | cut -c1-300)"; return 1; }
  echo "the probe without the doc-flags request fails its documents assertion (exit $1), as it must"
}

# readback <seconds> <attempt function> <args...>: run one attempt of a check
# until it passes, retrying every 30 s for <seconds> (READBACK_WINDOW: 0 in the
# dev mode, which reads once as it always did; more than the production
# repository's 300 s tag cache in the stable mode). The attempt runs in this
# shell, so what it sets survives, and it leaves what it saw in
# readback_detail, which is printed on every retry: a retry never hides what
# the check found.
readback() {
  local limit="$1" deadline; shift
  deadline=$((SECONDS + limit))
  while :; do
    if "$@"; then return 0; fi
    [ "$SECONDS" -lt "$deadline" ] || return 1
    echo "  not yet: ${readback_detail:-}; the registry caches its tags for up to 300 s, so retrying in 30s" >&2
    sleep 30
  done
}

# locked_spec_gate <release kind> <spec_stability>: a stable release needs a
# locked spec. SDK major == ABI major, and each major is fully locked before
# any stable release, so a stable version of a spec that is not `locked` is
# refused; the dev mode has no such gate. Fails closed: an unreadable spec has
# no stability, and is refused.
locked_spec_gate() {
  [ "$1" = stable ] || return 0
  [ "$2" != locked ] || return 0
  echo "a stable release needs a locked spec: SDK major == ABI major, and each major is fully locked before any stable release (spec_stability is '${2:-<none>}')"
  return 1
}

# cli <command> <args...>: the installed CLI. In the stand-in, a command that
# judges a signature gets the trusted-keys file ($trust_file); `list` and
# `where` judge none and take no such flag. Without a file nothing is added.
cli() {
  local command="$1"; shift
  case "$command" in
    fetch | verify) if [ -n "${trust_file:-}" ]; then set -- --trusted-keys "$trust_file" "$@"; fi ;;
  esac
  "$CLI" "$command" "$@"
}

# loopback_end <checks failed>: how the stand-in's loopback form ends. What it
# did not show is printed first, whether its checks passed or not, and the last
# line of a run that passed says PARTIAL.
loopback_end() {
  cat <<'NOTSHOWN'
NOT SHOWN  3 listing: the lines the registry publishes
NOT SHOWN  4 fetch: a real build of any line, over the network
NOT SHOWN  5 record: this package's fingerprint in the signed statement of a real build
NOT SHOWN  6 load: a library that the public API opens, and its answers
NOT SHOWN  production's own key, and the default trust list that names it
NOTSHOWN
  [ "$1" = 0 ] || fail "$1 of the loopback form's 3 checks did not pass, and the NOT SHOWN lines above were not checked at all"
  echo "::warning::PARTIAL stable dry run: the staging key is not of the production channel's algorithm, so checks 3 to 6 did not run"
  echo "PARTIAL: $lang $version (the stand-in's loopback form): the fingerprint, the cache root and the trust rules hold; no real build was listed, fetched or loaded, and each NOT SHOWN line above is still to be shown, by the stand-in's full form or by the release's own verify"
}

if [ "${1:-}" = "--selftest" ]; then
  n=0
  expect() { # name, want, got
    if [ "$2" != "$3" ]; then echo "selftest FAIL: $1: wanted '$2', got '$3'" >&2; exit 1; fi
    echo "selftest ok: $1 -> '$3'"; n=$((n + 1))
  }
  passes() { # name, check...
    local name="$1" out; shift
    out="$("$@")" || { echo "selftest FAIL: $name: refused: $out" >&2; exit 1; }
    echo "selftest ok: $name passes"; n=$((n + 1))
  }
  refuses() { # name, phrase, check...
    local name="$1" phrase="$2" out; shift 2
    if out="$("$@")"; then echo "selftest FAIL: $name: passed: $out" >&2; exit 1; fi
    grep -qF -- "$phrase" <<<"$out" || { echo "selftest FAIL: $name: refused without '$phrase': $out" >&2; exit 1; }
    echo "selftest ok: $name refused ('$phrase')"; n=$((n + 1))
  }
  # Every row below up to the stable mode's is the dev mode's, as before #597.
  channel_select dev
  flat=$'installed 26.3.1 linux-amd64 /c/26.3.1\npublished 26.3 support unknown\npublished 26.10 support unknown\npublished 26.9 support unknown\npublished 26.8.1 support unknown\npublished latest support unknown'
  expect "newest two-part line, numeric not lexical" "26.10" "$(printf '%s\n' "$flat" | parse_line)"
  expect "installed rows are not published lines" "" "$(printf 'installed 26.3 linux-amd64 /c/26.3\n' | parse_line)"
  expect "three-part spellings are not lines" "" "$(printf 'published 26.8.1 support unknown\n' | parse_line)"
  expect "the old bare form is not what the CLI prints" "" "$(printf '26.9\n' | parse_line)"
  expect "empty listing" "" "$(printf '' | parse_line)"
  expect "every published spelling" $'26.3\n26.10\n26.9\n26.8.1\nlatest' "$(printf '%s\n' "$flat" | published_lines)"

  # The channel's identity.
  dev="$(header_fingerprint "$ROOT/$HEADER")"; v1="$(header_fingerprint "$ROOT/include/chtypes.h")"
  [[ "$dev" =~ ^sha256:[0-9a-f]{64}$ ]] && [ "$dev" != "$v1" ] || { echo "selftest FAIL: $HEADER's fingerprint '$dev' is missing or is v1's" >&2; exit 1; }
  echo "selftest ok: the channel's header is $HEADER ($dev), not include/chtypes.h ($v1)"; n=$((n + 1))
  channel_version_ok 2.0.0-dev.3 && ! channel_version_ok 1.0.4 || { echo "selftest FAIL: the channel's version rule" >&2; exit 1; }
  echo "selftest ok: the channel takes 2.0.0-dev.3 and refuses 1.0.4"; n=$((n + 1))
  expect "the registry's API root" "https://registry-staging.wavehouse.dev/v2/chtypes/v2-dev" "$(registry_api "$REGISTRY_BASE")"

  # 1. fingerprint
  passes "the dev fingerprint" check_fingerprint "$dev" "$dev"
  refuses "a binding that speaks v1" "the binding speaks '$v1'" check_fingerprint "$v1" "$dev"
  refuses "a binding with no generation-2 layer" "no generation-$ABI fingerprint" check_fingerprint "" "$dev"
  # 2. cache root
  passes "the dev cache subroot" check_cache_root /c/v2-dev /c/v2-dev
  refuses "a 1.x CLI's cache root (the whole CHTYPES_CACHE)" "is not a $CHANNEL build" check_cache_root /c /c/v2-dev
  # 3. listing
  passes "lines the channel's registry serves" check_listing $'26.8\n26.9' $'26.8\n26.8.15\n26.9\n26.9.8'
  refuses "production's lines against an empty dev repository" "did not list the channel's registry" check_listing $'26.3\n26.9' ""
  refuses "one line the dev repository does not serve" "the CLI listed 26.7" check_listing $'26.9\n26.7' $'26.9\n26.9.8'
  refuses "no line listed" "listed no published line" check_listing "" $'26.9'
  # 3b. the listing's origin (#523): names that match are not enough
  prod_names=$'26.3\n26.9'
  passes "the production-shaped listing's names DO match staging's (why names are not proof)" check_listing "$prod_names" $'26.3\n26.9\n26.9.8'
  stg="sha256:$(printf 'b%.0s' {1..64})"; prod="sha256:$(printf 'c%.0s' {1..64})"
  refuses "a production-shaped listing with matching names (the probe lands on production's manifest)" "the listing came from another registry" check_origin "/p/unpacked/sha256/${prod#sha256:}" "$stg"
  passes "a true staging listing (positive control)" check_origin "/p/v2-dev/unpacked/sha256/${stg#sha256:}" "$stg"
  refuses "a probe that installed outside a digest directory" "origin is unproven" check_origin /p/unpacked/26.9 "$stg"
  refuses "a probe with nothing printed" "origin is unproven" check_origin "" "$stg"
  refuses "no staging manifest for this platform" "listing's origin cannot be proven" check_origin "/p/unpacked/sha256/${stg#sha256:}" ""
  # 4. fetch
  index='{"manifests":[{"digest":"sha256:aaaa","platform":{"os":"darwin","architecture":"arm64"}},{"digest":"sha256:'"$(printf 'b%.0s' {1..64})"'","platform":{"os":"linux","architecture":"amd64"}}]}'
  bdigest="sha256:$(printf 'b%.0s' {1..64})"; cdigest="sha256:$(printf 'c%.0s' {1..64})"
  expect "the platform's manifest" "$bdigest" "$(manifest_for linux amd64 <<<"$index")"
  expect "a platform the index lacks" "" "$(manifest_for linux arm64 <<<"$index")"
  passes "the registry's manifest, in the subroot" check_fetch_dir "/c/v2-dev/unpacked/sha256/${bdigest#sha256:}" /c/v2-dev "$bdigest"
  refuses "another registry's manifest" "the bytes came from another registry" check_fetch_dir "/c/v2-dev/unpacked/sha256/${cdigest#sha256:}" /c/v2-dev "$bdigest"
  refuses "an install outside the subroot" "not under /c/v2-dev/unpacked/sha256/" check_fetch_dir "/c/unpacked/sha256/${bdigest#sha256:}" /c/v2-dev "$bdigest"
  refuses "a directory not named by a digest" "is not named by a manifest digest" check_fetch_dir /c/v2-dev/unpacked/sha256/26.9 /c/v2-dev "$bdigest"
  refuses "no manifest for this platform" "serves no manifest for this platform" check_fetch_dir "/c/v2-dev/unpacked/sha256/${bdigest#sha256:}" /c/v2-dev ""
  # 4b. which index check 4 (and the probe of check 3) compares against: the
  # alias for this binding's fingerprint, the CLI's own first choice (§3).
  expect "the channel resolves its alias" "1" "${FP_ALIAS:-0}"
  expect "the alias of a line" "26.9--fp-${dev#sha256:}" "$(alias_tag 26.9 "$dev")"
  expect "an alias served: the alias" alias "$(served_ref 200)"
  expect "an alias not found: the line" line "$(served_ref 404)"
  expect "an alias that fails: nothing (no fallback)" "" "$(served_ref 503)"
  expect "an alias request that did not complete: nothing" "" "$(served_ref "")"
  # The same, end to end, against a stand-in registry: `curl` below answers
  # the alias with $stub_alias (and $alias_index on a 200), and the line's own
  # tag with 200 and $line_index.
  work="$(mktemp -d)"; api="https://registry.example/v2/chtypes/v2-dev"; os=linux; arch=amd64; want="$dev"
  line_index='{"manifests":[{"digest":"'"$bdigest"'","platform":{"os":"linux","architecture":"amd64"}}]}'
  alias_index='{"manifests":[{"digest":"'"$cdigest"'","platform":{"os":"linux","architecture":"amd64"}}]}'
  stub_alias=200
  curl() {
    local out="" url=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -o) out="$2"; shift 2 ;;
        -A | -w | -H | --retry) shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
      esac
    done
    case "$url" in
      "$api/manifests/26.9--fp-${dev#sha256:}")
        [ "$stub_alias" != 200 ] || printf '%s' "$alias_index" > "$out"
        printf '%s' "$stub_alias" ;;
      "$api/manifests/26.9") printf '%s' "$line_index" > "$out"; printf 200 ;;
      *) printf 404 ;;
    esac
  }
  expect "an alias served: its manifest, not the line's" "$cdigest" "$(staging_manifest 26.9)"
  expect "  ... and the ref compared is the alias" "26.9--fp-${dev#sha256:}" "$(cat "$work/manifest.ref")"
  stub_alias=404
  expect "no alias: the line's own manifest" "$bdigest" "$(staging_manifest 26.9)"
  expect "  ... and the ref compared is the line" "26.9" "$(cat "$work/manifest.ref")"
  stub_alias=503
  expect "an alias that fails: no manifest, never the line's" "" "$(staging_manifest 26.9)"
  stub_alias=200; alias_index='{"manifests":[{"digest":"'"$cdigest"'","platform":{"os":"darwin","architecture":"arm64"}}]}'
  expect "an alias without this platform: no manifest, never the line's" "" "$(staging_manifest 26.9)"
  unset -f curl; rm -rf "$work"
  # 5. record
  t="$(mktemp -d)"
  record() { printf '{"schema":%s,"signed_by":"%s","predicate":{"abi":%s,"abi_fingerprint":"%s"}}' "$1" "$2" "$3" "$4" > "$t/verified.json"; }
  record "$RECORD_SCHEMA" "$KEY_ID" "$ABI" "$dev"
  passes "a channel record" check_record "$t/verified.json" "$dev"
  record 1 "$KEY_ID" "$ABI" "$dev"
  refuses "a 1.x record (schema 1)" "schema is 1, wanted $RECORD_SCHEMA" check_record "$t/verified.json" "$dev"
  record "$RECORD_SCHEMA" deb275922dbff76e "$ABI" "$dev"
  refuses "signed by another key, not the staging key" "signed_by is 'deb275922dbff76e', wanted '$KEY_ID'" check_record "$t/verified.json" "$dev"
  record "$RECORD_SCHEMA" "$KEY_ID" 1 "$v1"
  refuses "a generation-1 library" "predicate.abi is 1, wanted $ABI" check_record "$t/verified.json" "$dev"
  printf 'not json' > "$t/verified.json"
  refuses "an unparsable record" "does not parse" check_record "$t/verified.json" "$dev"
  refuses "no record" "no record at" check_record "$t/none.json" "$dev"
  # 6. load
  passes "a dev library" check_loaded "$ABI $dev" "$dev"
  refuses "a v1 library" "reports abi 1 and $v1" check_loaded "1 $v1" "$dev"
  refuses "another dev fingerprint" "reports abi $ABI and $v1" check_loaded "$ABI $v1" "$dev"
  refuses "a load that printed nothing" "printed '<nothing>'" check_loaded "" "$dev"
  refuses "a load that printed only a fingerprint (1.x's program)" "not '<abi> <fingerprint>'" check_loaded "$dev" "$dev"
  # ---- The stable mode (#597): the production generation-2 channel ----
  dev_key_id="$KEY_ID"
  channel_select stable
  expect "the stable mode's registry API root" "https://registry.wavehouse.dev/v2/chtypes/v2" "$(registry_api "$REGISTRY_BASE")"
  expect "the stable mode resolves no alias" "0" "$FP_ALIAS"
  passes "the stable cache subroot" check_cache_root /c/v2 /c/v2
  refuses "a dev CLI's cache root, in the stable mode" "is not a v2 build" check_cache_root /c/v2-dev /c/v2
  t="$(mktemp -d)"
  KEY_ID=""
  record "$RECORD_SCHEMA" "" "$ABI" "$dev"
  refuses "a record with no signer, on a channel with no key" "has no key to compare" check_record "$t/verified.json" "$dev"
  KEY_ID=0123456789abcdef
  record "$RECORD_SCHEMA" "$KEY_ID" "$ABI" "$dev"
  passes "a stable record, signed by production's key" check_record "$t/verified.json" "$dev"
  record "$RECORD_SCHEMA" "$dev_key_id" "$ABI" "$dev"
  refuses "a record signed by the staging key, in the stable mode" "signed_by is '$dev_key_id', wanted '$KEY_ID'" check_record "$t/verified.json" "$dev"
  # With no alias step, checks 3 and 4 compare the line's own manifest even
  # where the registry serves an alias, and never ask for the alias.
  work="$(mktemp -d)"; api="https://registry.example/v2/chtypes/v2"; os=linux; arch=amd64; want="$dev"
  line_index='{"manifests":[{"digest":"'"$bdigest"'","platform":{"os":"linux","architecture":"amd64"}}]}'
  alias_index='{"manifests":[{"digest":"'"$cdigest"'","platform":{"os":"linux","architecture":"amd64"}}]}'
  curl() {
    local out="" url=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -o) out="$2"; shift 2 ;;
        -A | -w | -H | --retry) shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
      esac
    done
    case "$url" in
      "$api/manifests/26.9--fp-"*) echo "$url" >> "$work/asked"; printf '%s' "$alias_index" > "$out"; printf 200 ;;
      "$api/manifests/26.9") printf '%s' "$line_index" > "$out"; printf 200 ;;
      *) printf 404 ;;
    esac
  }
  expect "the stable mode compares the line's own manifest, though an alias is served" "$bdigest" "$(staging_manifest 26.9)"
  expect "  ... the ref compared is the line" "26.9" "$(cat "$work/manifest.ref")"
  expect "  ... and the alias was never asked for" "" "$(cat "$work/asked" 2>/dev/null || true)"
  unset -f curl; rm -rf "$work"

  # ---- The stand-in: a stable dry run only ----
  # The full form, on constants whose staging key is of production's algorithm.
  mkdir -p "$t/tree/spec/fetch-v1"
  python3 -c 'import json,sys; d = json.load(open(sys.argv[1])); d["prod_v2"].update(signature_algorithm=d["dev_v2"]["signature_algorithm"], keys=[]); json.dump(d, open(sys.argv[2], "w"))' "$ROOT/spec/fetch-v1/constants.json" "$t/tree/spec/fetch-v1/constants.json"
  own_root="$RC_ROOT"; RC_ROOT="$t/tree"
  channel_select stable
  GITHUB_EVENT_NAME=workflow_dispatch channel_standin true
  RC_ROOT="$own_root"
  expect "a staging key of production's algorithm: the full form" "full" "$STANDIN_FORM"
  expect "the stand-in's registry is the staging dev repository" "$DEV_REGISTRY_BASE" "$REGISTRY_BASE"
  expect "the stand-in trusts the staging key" "$dev_key_id" "$KEY_ID"
  expect "the stand-in keeps the production cache subroot" "v2" "$CACHE_SUBROOT"
  expect "the stand-in keeps the production channel's lack of an alias step" "0" "$FP_ALIAS"
  record "$RECORD_SCHEMA" "$dev_key_id" "$ABI" "$dev"
  passes "a stand-in record, signed by the staging key" check_record "$t/verified.json" "$dev"
  record "$RECORD_SCHEMA" 0123456789abcdef "$ABI" "$dev"
  refuses "a record signed by another key against the stand-in" "signed_by is '0123456789abcdef', wanted '$dev_key_id'" check_record "$t/verified.json" "$dev"
  rm -rf "$t"
  # A real run refuses the stand-in before anything is installed.
  standin_refused() { # name, phrase, environment...
    local name="$1" phrase="$2" out; shift 2
    if out="$(env "$@" bash "${BASH_SOURCE[0]}" ts standin 2.0.0 /nonexistent.tgz 2>&1)"; then echo "selftest FAIL: $name: the stand-in ran" >&2; exit 1; fi
    grep -qF -- "$phrase" <<<"$out" || { echo "selftest FAIL: $name: refused without '$phrase': $out" >&2; exit 1; }
    echo "selftest ok: $name refused ('$phrase')"; n=$((n + 1))
  }
  standin_refused "the stand-in on a real run (dry_run=false)" "the stand-in is for a dry run only" RELEASE_DRY_RUN=false GITHUB_EVENT_NAME=workflow_dispatch
  standin_refused "the stand-in with no dry_run at all" "the stand-in is for a dry run only" -u RELEASE_DRY_RUN GITHUB_EVENT_NAME=workflow_dispatch
  standin_refused "the stand-in on a tag push, even claiming a dry run" "this run is a tag push" RELEASE_DRY_RUN=true GITHUB_EVENT_NAME=push
  if out="$(env RELEASE_DRY_RUN=true GITHUB_EVENT_NAME=workflow_dispatch bash "${BASH_SOURCE[0]}" ts standin 2.0.0-dev.3 /nonexistent.tgz 2>&1)"; then echo "selftest FAIL: the stand-in ran in the dev mode" >&2; exit 1; fi
  grep -qF "the stand-in is the stable mode's" <<<"$out" || { echo "selftest FAIL: the dev mode's stand-in refusal: $out" >&2; exit 1; }
  echo "selftest ok: the stand-in in the dev mode is refused"; n=$((n + 1))
  if out="$(bash "${BASH_SOURCE[0]}" ts registry 3.0.0 2>&1)"; then echo "selftest FAIL: a 3.0.0 was verified" >&2; exit 1; fi
  grep -qF "is not a release of this branch" <<<"$out" || { echo "selftest FAIL: the 3.0.0 refusal: $out" >&2; exit 1; }
  echo "selftest ok: a version neither mode releases is refused"; n=$((n + 1))

  # ---- The planted control of check 6 ----
  passes "the planted control: the probe fails on its assertion" check_control 1 "unexpected answer: {Outcome:accepted}"
  refuses "the planted control: a probe that still passes" "cannot fail" check_control 0 ""
  refuses "the planted control: a probe that fails for another reason" "not on its assertion" check_control 1 "dial tcp: lookup failed"
  # The read-back loop: an attempt that passes on its third try passes within a
  # window, and fails at once with none (sleep stubbed: no time passes).
  sleep() { :; }
  tries=0; attempt() { tries=$((tries + 1)); readback_detail="try $tries"; [ "$tries" -ge 3 ]; }
  passes "a read-back that passes on the third try, within the window" readback 360 attempt
  tries=0
  expect "  ... and it ran exactly three tries" "3" "$(readback 360 attempt 2>/dev/null; echo "$tries")"
  tries=0
  readback_once() { readback 0 attempt 2>/dev/null || { echo "$readback_detail"; return 1; }; }
  refuses "a read-back with no window: one try only" "try 1" readback_once
  unset -f sleep

  # ---- A stable release needs a locked spec: the gate, on spec_stability's
  # own reading of a tree ----
  channel_select stable
  t="$(mktemp -d)"; mkdir -p "$t/spec/abi-v$ABI"
  printf '{"stability": "unstable"}\n' > "$t/spec/abi-v$ABI/abi.json"
  refuses "a stable version of an unlocked spec" "a stable release needs a locked spec: SDK major == ABI major, and each major is fully locked before any stable release (spec_stability is 'unstable')" locked_spec_gate stable "$(spec_stability "$t")"
  passes "a dev version of the same unlocked spec (the dev mode has no gate)" locked_spec_gate dev "$(spec_stability "$t")"
  printf '{"stability": "locked"}\n' > "$t/spec/abi-v$ABI/abi.json"
  passes "a stable version of a locked spec" locked_spec_gate stable "$(spec_stability "$t")"
  rm -f "$t/spec/abi-v$ABI/abi.json"
  refuses "a stable version of an unreadable spec (fails closed)" "(spec_stability is '<none>')" locked_spec_gate stable "$(spec_stability "$t" 2>/dev/null)"
  rm -rf "$t"
  # End to end, on this tree: before the lock the script itself refuses a
  # stable version, in a mode the dry-run refusals do not cover, before it
  # installs anything; after the lock the gate lets this tree through.
  if [ "$(spec_stability "$ROOT")" != locked ]; then
    if out="$(bash "${BASH_SOURCE[0]}" ts local 2.0.0 /nonexistent.tgz 2>&1)"; then echo "selftest FAIL: a stable version of this unlocked tree was verified" >&2; exit 1; fi
    grep -qF "a stable release needs a locked spec" <<<"$out" || { echo "selftest FAIL: the unlocked-spec refusal: $out" >&2; exit 1; }
    echo "selftest ok: this tree's spec is '$(spec_stability "$ROOT")', and the script refuses a stable version of it"; n=$((n + 1))
  else
    passes "this tree's locked spec passes the gate" locked_spec_gate stable "$(spec_stability "$ROOT")"
  fi

  # ---- The keys, end to end: this script itself, in a tree whose spec is
  # locked and whose constants.json has planted lists, refuses each bad key
  # before it installs anything. The npm it would call only ends the
  # script, so a run that got as far as an install fails here, and at once ----
  t="$(mktemp -d)"
  mkdir -p "$t/scripts" "$t/spec/abi-v$ABI" "$t/spec/fetch-v1" "$t/$(dirname "$HEADER")" "$t/run" "$t/bin"
  printf '#!/bin/sh\nkill "$PPID"\n' > "$t/bin/npm" && chmod +x "$t/bin/npm"
  cp "$HERE/release-verify.sh" "$HERE/release-channel.sh" "$t/scripts/"
  cp "$ROOT/$HEADER" "$t/$HEADER"
  printf '{"stability": "locked"}\n' > "$t/spec/abi-v$ABI/abi.json"
  key_refused() { # name, phrase, <python over d: dev_v2 and prod_v2>, mode, source
    local name="$1" phrase="$2" out
    python3 - "$ROOT/spec/fetch-v1/constants.json" "$t/spec/fetch-v1/constants.json" "$3" <<'PY'
import hashlib, json, sys
def entry(raw, algorithm):
    return {"keyid": hashlib.sha256(raw).hexdigest()[:16], "algorithm": algorithm, "public_key_hex": raw.hex()}
hybrid = "MLDSA65-Ed25519-SHA512"
one, long = entry(b"1" * 32, "Ed25519"), entry(b"3" * 1984, hybrid)
d = json.load(open(sys.argv[1], encoding="utf-8"))
exec(sys.argv[3])
json.dump(d, open(sys.argv[2], "w", encoding="utf-8"))
PY
    if out="$(env PATH="$t/bin:$PATH" RUNNER_TEMP="$t/run" RELEASE_DRY_RUN=true GITHUB_EVENT_NAME=workflow_dispatch bash "$t/scripts/release-verify.sh" ts "$4" 2.0.0 "$t/none.tgz" 2>&1)"; then echo "selftest FAIL: $name: was verified" >&2; exit 1; fi
    grep -qF -- "$phrase" <<<"$out" || { echo "selftest FAIL: $name: refused without '$phrase': $out" >&2; exit 1; }
    [ -z "$(ls -A "$t/run")" ] || { echo "selftest FAIL: $name: refused, but only after it began: $(ls "$t/run")" >&2; exit 1; }
    echo "selftest ok: $name refused ('$phrase')"; n=$((n + 1))
  }
  hybrid_prod='d["prod_v2"].update(signature_algorithm=hybrid, keys=[long])'
  for m in registry local; do
    key_refused "a stable $m verify with a missing key" "the v2 channel has no key" 'd["prod_v2"].update(signature_algorithm=hybrid, keys=[])' "$m"
    key_refused "a stable $m verify with a key of the wrong algorithm" "is of algorithm Ed25519, and the v2 channel requires MLDSA65-Ed25519-SHA512" 'd["prod_v2"].update(signature_algorithm=hybrid, keys=[one])' "$m"
    key_refused "a stable $m verify with a key's wrong id" "and the key's own id is" 'd["prod_v2"].update(signature_algorithm=hybrid, keys=[dict(long, keyid=one["keyid"])])' "$m"
  done
  STANDIN=1 STANDIN_FORM=loopback STANDIN_OF=elsewhere key_refused "a stable registry verify with a missing key, the stand-in's variables set" "the v2 channel has no key" 'd["prod_v2"].update(signature_algorithm=hybrid, keys=[])' registry
  key_refused "the stand-in with a missing staging key" "the v2-dev channel has no key" "$hybrid_prod"'; d["dev_v2"].update(keys=[])' standin
  key_refused "the stand-in with a staging key of another algorithm than its channel's" "is of algorithm Ed25519, and the v2-dev channel requires MLDSA65-Ed25519-SHA512" "$hybrid_prod"'; d["dev_v2"].update(signature_algorithm=hybrid, keys=[one])' standin
  key_refused "the stand-in with a staging key's wrong id" "and the key's own id is" "$hybrid_prod"'; d["dev_v2"].update(signature_algorithm=hybrid, keys=[dict(long, keyid=one["keyid"])])' standin

  # ---- The stand-in's two forms, end to end in that tree: npm, node and the
  # loopback command are replaced by programs that answer as a right package
  # does. Its `list` fails, so the full form ends at check 3 and asks no
  # registry ----
  mkdir -p "$t/fakes" "$t/scripts/fetch-v1"
  cat > "$t/fakes/npm" <<FAKE
#!/bin/sh
mkdir -p node_modules/.bin "node_modules/$NPM_PACKAGE/dist/abi$ABI"
: > "node_modules/$NPM_PACKAGE/dist/abi$ABI/decls.gen.js"
printf '#!/bin/sh\n[ "\$1" = where ] && echo "\$CHTYPES_CACHE/\${FAKE_SUBROOT:-v2}"\n' > node_modules/.bin/chtypes
chmod +x node_modules/.bin/chtypes
FAKE
  printf '#!/bin/sh\nprintf %%s "%s"\n' "$(header_fingerprint "$ROOT/$HEADER")" > "$t/fakes/node"
  chmod +x "$t/fakes/npm" "$t/fakes/node"
  printf 'import os, sys\nprint("loopback ran", sys.argv[1:])\nsys.exit(int(os.environ.get("FAKE_LOOPBACK", "0")))\n' > "$t/scripts/fetch-v1/loopback-production.py"
  form_run() { # <dev_v2's algorithm> <prod_v2's> <environment...>: sets out and rc
    python3 - "$ROOT/spec/fetch-v1/constants.json" "$t/spec/fetch-v1/constants.json" "$1" "$2" <<'PY'
import hashlib, json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
raw = b"1" * (32 if sys.argv[3] == "Ed25519" else 1984)
key = {"keyid": hashlib.sha256(raw).hexdigest()[:16], "algorithm": sys.argv[3], "public_key_hex": raw.hex()}
d["dev_v2"].update(signature_algorithm=sys.argv[3], keys=[key])
d["prod_v2"].update(signature_algorithm=sys.argv[4], keys=[])
json.dump(d, open(sys.argv[2], "w", encoding="utf-8"))
PY
    shift 2
    rc=0
    out="$(env PATH="$t/fakes:$PATH" RUNNER_TEMP="$t/run" RELEASE_DRY_RUN=true GITHUB_EVENT_NAME=workflow_dispatch "$@" bash "$t/scripts/release-verify.sh" ts standin 2.0.0 "$t/none.tgz" 2>&1)" || rc=$?
  }
  # A run of the loopback form: its exit status, all five NOT SHOWN lines, the
  # loopback command given the installed CLI, and no line that reads as the full
  # form's pass.
  loopback_run() { # <name> <exit status wanted> <phrase of the end>
    local name="$1" shown
    shown="$(grep -c '^NOT SHOWN  ' <<<"$out" || true)"
    expect "$name: exit status" "$2" "$rc"
    expect "  ... its NOT SHOWN lines" "5" "$shown"
    for c in "3 listing" "4 fetch" "5 record" "6 load" "production's own key"; do
      grep -qF "NOT SHOWN  $c" <<<"$out" || { echo "selftest FAIL: $name: no NOT SHOWN line for $c: $out" >&2; exit 1; }
    done
    grep -qF "loopback ran ['--cli', 'ts=$t/run/release-verify-ts/node_modules/.bin/chtypes']" <<<"$out" || { echo "selftest FAIL: $name: the loopback command was not given the installed CLI: $out" >&2; exit 1; }
    ! grep -qE '^OK: |^PASS +[3456] ' <<<"$out" || { echo "selftest FAIL: $name: reads as the full form's pass: $out" >&2; exit 1; }
    grep -qF -- "$3" <<<"$out" || { echo "selftest FAIL: $name: its end does not say '$3': $out" >&2; exit 1; }
    echo "selftest ok:   ... every part named, and '$3'"; n=$((n + 1))
  }
  hybrid=MLDSA65-Ed25519-SHA512
  form_run Ed25519 "$hybrid"
  loopback_run "a staging key production does not verify: the loopback form" 0 "PARTIAL: ts 2.0.0"
  form_run "$hybrid" Ed25519
  loopback_run "  ... the other way round too" 0 "PARTIAL: ts 2.0.0"
  form_run Ed25519 "$hybrid" FAKE_LOOPBACK=1
  loopback_run "the loopback form, its command failing" 1 "1 of the loopback form's 3 checks did not pass"
  ! grep -q 'PARTIAL' <<<"$out" || { echo "selftest FAIL: a failed loopback form ended in PARTIAL: $out" >&2; exit 1; }
  form_run Ed25519 "$hybrid" FAKE_SUBROOT=v2-dev
  loopback_run "the loopback form, a CLI that speaks the dev channel" 1 "1 of the loopback form's 3 checks did not pass"
  for a in Ed25519 "$hybrid"; do
    form_run "$a" "$a"
    expect "a staging key of production's algorithm ($a): the full form, which fails without a listing" "1" "$rc"
    grep -qF "of 6 checks did not pass" <<<"$out" && ! grep -qE 'NOT SHOWN|PARTIAL|loopback ran' <<<"$out" || { echo "selftest FAIL: the full form was not the one that ran: $out" >&2; exit 1; }
    echo "selftest ok:   ... all six checks were counted, and nothing of the loopback form ran"; n=$((n + 1))
  done
  rm -rf "$t"

  # The commands that take the trusted-keys file get it, and no other does.
  # What it starts here prints its arguments.
  CLI="echo" trust_file=""
  expect "no file: fetch as a stranger runs it" "fetch 26.9" "$(cli fetch 26.9)"
  trust_file=/w/trusted-keys.json
  expect "the stand-in: fetch takes the file" "fetch --trusted-keys /w/trusted-keys.json 26.9" "$(cli fetch 26.9)"
  expect "the stand-in: verify takes the file" "verify --trusted-keys /w/trusted-keys.json" "$(cli verify)"
  expect "the stand-in: list takes none" "list" "$(cli list)"
  expect "the stand-in: where takes none" "where" "$(cli where)"

  # The script refuses a version outside the channel before it installs anything.
  if out="$(bash "${BASH_SOURCE[0]}" ts local 1.0.4 /nonexistent.tgz 2>&1)"; then echo "selftest FAIL: a 1.x version was verified" >&2; exit 1; fi
  grep -qF "1.x releases are verified from main" <<<"$out" || { echo "selftest FAIL: the 1.x refusal: $out" >&2; exit 1; }
  echo "selftest ok: a 1.x version is refused before anything is installed"; n=$((n + 1))
  echo "selftest: $n cases, every refusal fired and every good input passed"
  exit 0
fi

# channel_standin alone sets these. A value from the environment is dropped, so
# no variable selects a form of the stand-in for a run that is not one.
unset STANDIN STANDIN_FORM STANDIN_OF
lang="${1:-}"; mode="${2:-}"; version="${3:-}"; source_arg="${4:-}"
case "$lang" in rust | ts | python | go) ;; *) fail "usage: release-verify.sh <rust|ts|python|go> <registry|local|standin> <version> [source]" ;; esac
case "$mode" in registry) ;; local | standin) [ -n "$source_arg" ] || fail "$mode mode needs a <source>" ;; *) fail "mode is registry, local or standin, not '$mode'" ;; esac
[ -n "$version" ] || fail "no version"
# The version selects the mode (scripts/release-channel.sh, THE MODES), and nothing else does.
release_kind="$(release_mode "$version")" || fail "$version is not a release of this branch (2.0.0-dev.N, the dev mode, or 2.N.N, the stable mode: scripts/release-channel.sh, THE MODES; #511, #597); 1.x releases are verified from main"
channel_select "$release_kind"
# The stand-in (a stable dry run only; refused otherwise), which runs the
# shipped CLI.
standin_path=""
if [ "$mode" = standin ]; then
  channel_standin "${RELEASE_DRY_RUN:-false}"
  standin_path=default
fi
# A stable release needs a locked spec, in every mode (locked_spec_gate).
gate_out="$(locked_spec_gate "$release_kind" "$(spec_stability "$ROOT")")" || fail "$gate_out"
# The key every check of a signer compares with, before anything is installed.
# The stand-in's loopback form has none: its command uses the corpus's test key.
[ "${STANDIN_FORM:-}" = loopback ] || channel_key
[ -z "$source_arg" ] || source_arg="$(cd "$(dirname "$source_arg")" && pwd)/$(basename "$source_arg")"

want="$(header_fingerprint "$ROOT/$HEADER")"
[ -n "$want" ] || fail "could not read CHS_ABI_FINGERPRINT from $HEADER"

work="${RUNNER_TEMP:-$(mktemp -d)}/release-verify-$lang"
rm -rf "$work"; mkdir -p "$work"
export CHTYPES_CACHE="$work/cache"
cache_root="$CHTYPES_CACHE/$CACHE_SUBROOT"
# No credentials, no override of the registry or the trust: exactly a stranger.
unset CHTYPES_ARTIFACTS_URL CHTYPES_TRUSTED_KEYS CHTYPES_ALLOW_UNSIGNED CHTYPES_DOWNLOAD_TOKEN CHTYPES_RELEASE_VERIFY_TRUSTED_KEY
echo "verifying $lang $version from $mode${source_arg:+ ($source_arg)} in the $MODE mode, on the $CHANNEL channel: abi $ABI, $want, from ${REGISTRY_BASE:-a test-signed build on loopback}, key ${KEY_ID:-of the conformance corpus}"
trust_file=""
if [ "${STANDIN_FORM:-}" = loopback ]; then
  echo "THE STAND-IN, LOOPBACK FORM (a dry run only): production $STANDIN_OF holds nothing until the lock, and the staging key is not of the algorithm that the production channel verifies ($ALGORITHM), so nothing that staging serves can stand in for it"
elif [ -n "$standin_path" ]; then
  # The stand-in, through the production channel's OWN overrides, which the
  # dev channel would ignore (scripts/release-channel.sh, channel_standin). The
  # commands read the file, and the programs of check 6 give the key to the
  # public API's option, from a variable that only they read. Without the
  # stand-in there is no file and no variable, and the option is left out.
  trust_file="$work/trusted-keys.json"
  channel_trusted_keys "$trust_file"
  export CHTYPES_ARTIFACTS_URL="$REGISTRY_BASE" CHTYPES_RELEASE_VERIFY_TRUSTED_KEY="$KEY_ALGORITHM:$KEY"
  echo "THE STAND-IN (a dry run only): production $STANDIN_OF holds nothing until the lock, so the production channel's base and trust point at $REGISTRY_BASE and the staging key $KEY_ID, through CHTYPES_ARTIFACTS_URL and --trusted-keys $trust_file; the cache subroot ($CACHE_SUBROOT), record schema $RECORD_SCHEMA, abi $ABI and the lack of an alias step stay the production channel's"
  echo "  spec/abi-v$ABI/abi.json is locked, so the shipped CLI speaks the production channel by default, and the checks run it as is"
fi

# retry <seconds> <what> <command...>: the registry-lag loop. Registry mode only.
retry() {
  local limit="$1" what="$2"; shift 2
  local deadline=$((SECONDS + limit))
  until "$@" > "$work/install.log" 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      tail -n 20 "$work/install.log"
      fail "$what did not become installable within ${limit}s"
    fi
    echo "$what is not installable yet; retrying in 30s"
    sleep 30
  done
}

# ---- per binding: install (sets CLI, and what the accessors read) ----

install_rust() {
  if [ "$mode" = registry ]; then
    retry 900 "chtypes $version" cargo install "chtypes@=$version" --locked --root "$work/bin"
  else
    cargo install --path "$source_arg" --locked --root "$work/bin"
  fi
  CLI="$work/bin/bin/chtypes"
  mkdir -p "$work/proj" && cd "$work/proj"
  cargo init --name chtypes-verify --vcs none >/dev/null 2>&1
  if [ "$mode" = registry ]; then cargo add "chtypes@=$version" >/dev/null 2>&1; else cargo add chtypes --path "$source_arg" >/dev/null 2>&1; fi
  PKG="$(dirname "$(cargo metadata --format-version 1 | python3 -c 'import json,sys; print(next(p["manifest_path"] for p in json.load(sys.stdin)["packages"] if p["name"] == "chtypes"))')")"
}
fingerprint_rust() {
  local f="$PKG/src/abi$ABI/decls.rs"
  [ -f "$f" ] || { echo "no $f" >&2; return 0; }
  sed -n 's/^ *"\(sha256:[0-9a-f]*\)";$/\1/p' "$f" | head -n 1
}
load_rust() {
  cat > src/main.rs <<RS
use chtypes::{CompileOptions, DocFlags, FetchOptions, Format, Outcome, Reason, RegistryOptions, RowsOptions};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    // The stand-in's key, in a dry run against it; else the default trust list.
    let trusted_keys = std::env::var("CHTYPES_RELEASE_VERIFY_TRUSTED_KEY").ok().map(|key| vec![key]);
    let fetch = FetchOptions { trusted_keys, ..Default::default() };
    let registry = chtypes::Registry::new(RegistryOptions { fetch, ..Default::default() })?;
    let lib = registry.for_version("$1")?;
    // The documents path: every document group is requested (the default is
    // none), unless the planted control drops the request.
    let plant = std::env::var("CHTYPES_RELEASE_VERIFY_PLANT").as_deref() == Ok("no-docflags");
    let options = if plant {
        RowsOptions::default()
    } else {
        RowsOptions { doc_flags: Some(DocFlags::ALL), ..Default::default() }
    };
    let schema = lib.compile_table("CREATE TABLE t (x UInt8) ENGINE = MergeTree ORDER BY x", &CompileOptions::default())?;
    let batch = schema.rows(Format::JsonEachRow, br#"{"x":256}"#, &options)?;
    if batch.outcome != Outcome::Accepted
        || batch.rows.len() != 1
        || batch.rows[0].transformed.len() != 1
        || batch.rows[0].transformed[0].reason != Reason::OverflowWrap
    {
        eprintln!("unexpected answer: {batch:?}");
        std::process::exit(1);
    }
    let info = lib.build_info();
    println!("{} {}", info.abi, info.abi_fingerprint);
    Ok(())
}
RS
  cargo run --quiet || return 1
}

install_ts() {
  cd "$work"
  : > .npmrc   # no token
  echo '{"name":"verify","private":true}' > package.json
  if [ "$mode" = registry ]; then
    retry 3600 "$NPM_PACKAGE@$version" npm install --no-audit --no-fund --userconfig ./.npmrc "$NPM_PACKAGE@$version"
  else
    npm install --no-audit --no-fund --userconfig ./.npmrc "$source_arg"
  fi
  CLI="$work/node_modules/.bin/chtypes"
  PKG="$work/node_modules/$NPM_PACKAGE"
}
fingerprint_ts() {
  # The constant lives in the generated layer, which the entry point does not re-export: import it by file URL.
  local f="$PKG/dist/abi$ABI/decls.gen.js"
  [ -f "$f" ] || { echo "no $f" >&2; return 0; }
  node --input-type=module -e "
    import { pathToFileURL } from 'node:url';
    const m = await import(pathToFileURL(process.argv[1]).href);
    process.stdout.write(String(m.ABI_FINGERPRINT ?? ''));
  " "$f"
}
# load_* run inside `if`, where errexit does not apply: every step returns its own failure.
load_ts() {
  cli verify >&2 || return 1
  LINE="$1" node --input-type=module -e "
    import { inspect } from 'node:util';
    import { Registry, Format, DocFlags, Outcome, Reason } from '$NPM_PACKAGE';
    // The stand-in's key, in a dry run against it; else the default trust list.
    const key = process.env.CHTYPES_RELEASE_VERIFY_TRUSTED_KEY;
    const registry = await Registry.open(key === undefined ? {} : { fetch: { trustedKeys: [key] } });
    const lib = await registry.for(process.env.LINE);
    const type = lib.validateType('UInt8').toString();
    if (type !== 'UInt8') throw new Error('validateType(UInt8) answered ' + JSON.stringify(type));
    // The documents path: every document group is requested (the default is none),
    // unless the planted control drops the request.
    const plant = process.env.CHTYPES_RELEASE_VERIFY_PLANT === 'no-docflags';
    const schema = lib.compileTable('CREATE TABLE t (x UInt8) ENGINE = MergeTree ORDER BY x');
    let batch;
    try {
      batch = schema.rows(Format.JSONEachRow, Buffer.from(JSON.stringify({ x: 256 })), plant ? {} : { docFlags: DocFlags.All });
    } finally {
      schema.close();
    }
    if (batch.outcome !== Outcome.Accepted || batch.rows.length !== 1 || batch.rows[0].transformed.length !== 1 || batch.rows[0].transformed[0].reason !== Reason.OverflowWrap) {
      throw new Error('unexpected answer: ' + inspect(batch, { depth: 6 }));
    }
    process.stdout.write(lib.buildInfo.abi + ' ' + lib.buildInfo.abiFingerprint);
  " || return 1
}

install_python() {
  cd "$work"
  export UV_NO_CONFIG=1
  unset PIP_INDEX_URL UV_INDEX_URL UV_EXTRA_INDEX_URL
  uv venv --quiet --python 3.13 "$work/venv"
  if [ "$mode" = registry ]; then
    retry 900 "chtypes==$version" uv pip install --quiet --python "$work/venv/bin/python" --refresh --no-cache "chtypes==$version"
  else
    uv pip install --quiet --python "$work/venv/bin/python" "$source_arg"
  fi
  CLI="$work/venv/bin/chtypes"
  PY="$work/venv/bin/python"
}
fingerprint_python() {
  "$PY" -c "
import importlib, sys
try:
    m = importlib.import_module('chtypes._abi$ABI._decls')
except ImportError as e:
    print(f'no chtypes._abi$ABI._decls: {e}', file=sys.stderr)
    sys.exit(0)
print(m.CHS_ABI_FINGERPRINT)
"
}
load_python() {
  LINE="$1" "$PY" -c '
import os
import sys
import chtypes
from chtypes import DocFlags, Format, Outcome, Reason
# The key of the stand-in, in a dry run against it; else the default trust list.
key = os.environ.get("CHTYPES_RELEASE_VERIFY_TRUSTED_KEY")
fetch = None if key is None else chtypes.FetchOptions(trusted_keys=[key])
library = chtypes.Registry(fetch=fetch).for_version(os.environ["LINE"])
assert library.validate_type("UInt8") == b"UInt8"
# The documents path: every document group is requested (the default is none),
# unless the planted control drops the request (see "the planted control").
plant = os.environ.get("CHTYPES_RELEASE_VERIFY_PLANT") == "no-docflags"
with library.compile_table("CREATE TABLE t (x UInt8) ENGINE = MergeTree ORDER BY x") as schema:
    batch = schema.rows(Format.JSON_EACH_ROW, b"{\"x\":256}", **({} if plant else {"doc_flags": DocFlags.ALL}))
if (
    batch.outcome != Outcome.ACCEPTED
    or len(batch.rows) != 1
    or len(batch.rows[0].transformed) != 1
    or batch.rows[0].transformed[0].reason != Reason.OVERFLOW_WRAP
):
    print("unexpected answer:", batch, file=sys.stderr)
    sys.exit(1)
print(library.build_info.abi, library.build_info.abi_fingerprint)
' || return 1
}

install_go() {
  mkdir -p "$work/mod" && cd "$work/mod"
  export GOPROXY="${GOPROXY:-https://proxy.golang.org}"
  go mod init published.example >/dev/null 2>&1
  if [ "$mode" = registry ]; then
    local ok=0 attempt
    for attempt in $(seq 1 20); do
      if go get "$GO_MODULE@v$version" > "$work/install.log" 2>&1; then ok=1; break; fi
      echo "attempt $attempt: $version is not served yet; waiting for the proxy"
      sleep 30
    done
    [ "$ok" = 1 ] || { tail -n 20 "$work/install.log"; fail "the proxy never served $GO_MODULE@v$version"; }
    PKG="$(go list -m -f '{{.Dir}}' "$GO_MODULE")"
    GOBIN="$work/bin" go install "$GO_MODULE/cmd/chtypes@v$version"
  else
    go mod edit -replace "$GO_MODULE=$source_arg"
    PKG="$source_arg"
    (cd "$source_arg" && go build -o "$work/bin/chtypes" ./cmd/chtypes)
  fi
  CLI="$work/bin/chtypes"
}
fingerprint_go() {
  local f="$PKG/internal/abi$ABI/abi_gen.go"
  [ -f "$f" ] || { echo "no $f" >&2; return 0; }
  sed -n 's/^const ChsAbiFingerprint = "\(sha256:[0-9a-f]*\)".*/\1/p' "$f"
}
load_go() {
  cat > main.go <<'GO'
package main

import (
	"fmt"
	"os"

	"MODULE/chtypes"
)

func main() {
	// The key of the stand-in, in a dry run against it; else the default trust list.
	var registryOpts []chtypes.RegistryOption
	if key, ok := os.LookupEnv("CHTYPES_RELEASE_VERIFY_TRUSTED_KEY"); ok {
		registryOpts = append(registryOpts, chtypes.WithFetchOptions(chtypes.FetchOptions{TrustedKeys: []string{key}}))
	}
	reg, err := chtypes.NewRegistry(registryOpts...)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	lib, err := reg.For(os.Args[1])
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	schema, err := lib.CompileTable("CREATE TABLE t (x UInt8) ENGINE = MergeTree ORDER BY x")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	defer schema.Close()
	var opts []chtypes.RowsOption
	if os.Getenv("CHTYPES_RELEASE_VERIFY_PLANT") != "no-docflags" {
		opts = append(opts, chtypes.WithDocFlags(chtypes.DocAll))
	}
	batch, err := schema.Rows(chtypes.JSONEachRow, []byte(`{"x":256}`), opts...)
	if err != nil || batch.Outcome != chtypes.Accepted || len(batch.Rows) != 1 || len(batch.Rows[0].Transformed) != 1 || batch.Rows[0].Transformed[0].Reason != chtypes.ReasonOverflowWrap {
		fmt.Fprintf(os.Stderr, "unexpected answer: %+v, %v\n", batch, err)
		os.Exit(1)
	}
	fmt.Println(lib.BuildInfo().ABI, lib.BuildInfo().ABIFingerprint)
}
GO
  sed -i.bak "s#\"MODULE/chtypes\"#\"$GO_MODULE/chtypes\"#" main.go && rm main.go.bak || return 1
  # A consumer's own `go mod tidy`, with no -e and no masking: it fails loudly
  # if the module ships any file, under any build tag except `ignore`, that
  # imports a package the module does not contain (go/v1.0.0 did: #454).
  go mod tidy >&2 || return 1
  go run . "$1" || return 1
}

# ---- the six checks ----

failed=0
verdict() { # PASS|FAIL|NOT-RUN <check> <detail>
  case "$1" in
    PASS) echo "PASS     $2: $3" ;;
    FAIL) echo "::error::FAIL $2: $3"; failed=$((failed + 1)) ;;
    NOT-RUN) echo "NOT RUN  $2: $3"; failed=$((failed + 1)) ;;
  esac
  summary="${summary:-}$(printf '\n  %-8s %s' "$1" "$2")"
}
run_check() { # <check> <check function> <args...>
  local name="$1" out; shift
  if out="$("$@")"; then verdict PASS "$name" "$out"; else verdict FAIL "$name" "$out"; fi
}

"install_$lang"

# 1
run_check "1 fingerprint" check_fingerprint "$("fingerprint_$lang")" "$want"
# 2
where_out="$(cli where 2>"$work/where.err")" || where_out=""
[ -s "$work/where.err" ] && sed 's/^/  chtypes where: /' "$work/where.err"
run_check "2 cache root" check_cache_root "$where_out" "$cache_root"
if [ "${STANDIN_FORM:-}" = loopback ]; then
  if python3 "$ROOT/scripts/fetch-v1/loopback-production.py" --cli "$lang=$(printf '%q' "$CLI")"; then
    verdict PASS "trust, on loopback" "the installed CLI refuses and fetches a test-signed build as the production channel requires"
  else
    verdict FAIL "trust, on loopback" "scripts/fetch-v1/loopback-production.py did not pass; read its lines above"
  fi
  loopback_end "$failed"
  exit 0
fi
# 3
api="$(registry_api "$REGISTRY_BASE")"
read -r os arch <<<"$(this_platform)"
# listing_attempt: check 3, once. Sets `line` (the newest line, on a pass only)
# and readback_detail (what it found), and returns the verdict.
listing_attempt() {
  local listing status out newest want_manifest manifest_status manifest_ref probe_dir origin
  line=""
  if ! listing="$(cli list 2>"$work/list.err")"; then
    readback_detail="'chtypes list' failed: $(paste -sd' ' - < "$work/list.err")"
    return 1
  fi
  if ! status="$(http_get "$api/tags/list" "$work/tags.json")" || [ "$status" != 200 ]; then
    readback_detail="could not read $api/tags/list (HTTP ${status:-none}), so nothing the CLI listed can be checked"
    return 1
  fi
  echo "--- chtypes list ---"; printf '%s\n' "$listing"; echo "--------------------"
  if ! out="$(check_listing "$(published_lines <<<"$listing")" "$(tags_of < "$work/tags.json")")"; then
    readback_detail="$out"
    return 1
  fi
  newest="$(parse_line <<<"$listing")"
  if [ -z "$newest" ]; then
    readback_detail="$out, but none is a two-part line"
    return 1
  fi
  # The origin probe (#523): the names matched, which production's listing would also do.
  want_manifest="$(staging_manifest "$newest")"
  manifest_status="$(cat "$work/manifest.status")"; manifest_ref="$(cat "$work/manifest.ref")"
  echo "  the probe compares against $api/manifests/$manifest_ref"
  [ "$manifest_status" = 200 ] || echo "  $api/manifests/$manifest_ref answered HTTP ${manifest_status:-none}"
  probe_dir="$(export CHTYPES_CACHE="$work/probe-cache"; cli fetch "$newest" 2>"$work/probe.err" | tail -n 1)" || probe_dir=""
  [ ! -s "$work/probe.err" ] || sed 's/^/  probe fetch: /' "$work/probe.err"
  rm -rf "$work/probe-cache"
  if origin="$(check_origin "$probe_dir" "$want_manifest")"; then
    line="$newest"
    readback_detail="$out; newest line $newest; $origin"
    return 0
  fi
  readback_detail="$origin"
  return 1
}
readback_detail=""
if readback "$READBACK_WINDOW" listing_attempt; then
  verdict PASS "3 listing" "$readback_detail"
else
  line=""
  verdict FAIL "3 listing" "$readback_detail"
fi
# 4, 5, 6
if [ -z "$line" ]; then
  for c in "4 fetch" "5 record" "6 load"; do verdict NOT-RUN "$c" "no line was shown to come from $REGISTRY_BASE, so nothing is fetched"; done
else
  dir=""
  if ! dir="$(cli fetch "$line" | tail -n 1)"; then
    verdict FAIL "4 fetch" "'chtypes fetch $line' failed"
  else
    manifest="$(staging_manifest "$line")"
    manifest_status="$(cat "$work/manifest.status")"; manifest_ref="$(cat "$work/manifest.ref")"
    echo "  check 4 compares against $api/manifests/$manifest_ref"
    [ "$manifest_status" = 200 ] || echo "  $api/manifests/$manifest_ref answered HTTP ${manifest_status:-none}"
    run_check "4 fetch" check_fetch_dir "$dir" "$cache_root" "$manifest"
  fi
  if [ -n "$dir" ] && [ -d "$dir" ]; then
    run_check "5 record" check_record "$dir/verified.json" "$want"
    if loaded="$("load_$lang" "$line")"; then
      run_check "6 load" check_loaded "$loaded" "$want"
      # The planted control: the same probe, with the doc-flags request dropped,
      # must FAIL its documents assertion. Both outcomes are printed.
      control_rc=0
      ( export CHTYPES_RELEASE_VERIFY_PLANT=no-docflags; "load_$lang" "$line" ) > "$work/control.out" 2> "$work/control.err" || control_rc=$?
      echo "--- check 6, planted control (CHTYPES_RELEASE_VERIFY_PLANT=no-docflags): exit $control_rc ---"
      sed 's/^/  control stdout: /' "$work/control.out"; sed 's/^/  control stderr: /' "$work/control.err" | tail -n 20
      run_check "6 load (planted control)" check_control "$control_rc" "$(cat "$work/control.err")"
    else
      verdict FAIL "6 load" "the public API did not load $line"
    fi
  else
    verdict NOT-RUN "5 record" "nothing was installed"
    verdict NOT-RUN "6 load" "nothing was installed"
  fi
fi

echo "$lang $version ($mode) in the $MODE mode, on the $CHANNEL channel${standin_path:+ against the stand-in ($REGISTRY_BASE, the staging key $KEY_ID; reached through the $standin_path path)}:$summary"
[ "$failed" = 0 ] || fail "$failed of 6 checks did not pass; read each line above (NOT RUN is never a pass)"
echo "OK: $lang $version ($mode) speaks $want, listed, fetched and loaded $line from $REGISTRY_BASE${standin_path:+, the stand-in for production}"
