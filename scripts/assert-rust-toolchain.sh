#!/usr/bin/env bash
# assert-rust-toolchain.sh — the Rust toolchain a CI job is about to use is the
# one its install step pinned, read off the tools themselves rather than off the
# workflow's text.
#
#   scripts/assert-rust-toolchain.sh stable      the stable pin below: release, commit and host
#   scripts/assert-rust-toolchain.sh msrv        rust-version from rust/Cargo.toml: MAJOR.MINOR, any
#                                                patch, from the toolchain the install step installed
#   scripts/assert-rust-toolchain.sh 1.87        the same, for a matrix leg that names rust-version
#                                                itself (any other MAJOR.MINOR is refused)
#   scripts/assert-rust-toolchain.sh --cargo-audit X.Y.Z
#                                                the cargo-audit the install step put in
#                                                $HOME/.cargo/bin reports exactly X.Y.Z
#   scripts/assert-rust-toolchain.sh --selftest  plant each failure with fake cargo, rustc, rustdoc,
#                                                rustup and cargo-audit, and require each one's own message
#
# WHY. scripts/check-rust-toolchain-pin.py reads the workflows, but which
# toolchain runs is settled at run time: a job's or step's env, the shell,
# PATH, BASH_ENV, a container, a .cargo/config, a toolchain file, another
# installer. A read of the text cannot see all of that, so this step asks the
# tools. Every job that uses cargo, rustc or rustdoc runs it as the step right
# after its dtolnay/rust-toolchain step, under the same `if:`, before the first
# use; the static check holds that placement.
#
# It fails, with one line per reason, unless all of these hold:
#   - The leg is stable, msrv or rust-version itself, and the runner's host
#     triple is known from RUNNER_OS and RUNNER_ARCH.
#   - None of OVERRIDES below is set, even to an empty value: each one replaces
#     or wraps the compiler cargo runs, or the toolchain rustup picks.
#   - cargo, rustc and rustdoc as PATH finds them, and rustup's own
#     (`rustup which <tool>`, the binary cargo resolves through rustup), report
#     the same `-vV`, and that report is the leg's:
#       stable  release STABLE_VERSION; rustc and rustdoc at STABLE_RUSTC_COMMIT,
#               cargo at STABLE_CARGO_COMMIT (cargo reports its own repository's
#               commit); host the runner's triple.
#       msrv    release MAJOR.MINOR.<any patch> for rust-version MAJOR.MINOR, as
#               a MAJOR.MINOR install takes the newest patch and so fixes no
#               commit; host the runner's triple; and each tool is the one in
#               rustup's toolchain MAJOR.MINOR-<host>, by path: the toolchain
#               dtolnay/rust-toolchain installs and makes the default for that
#               input.
#   - No .cargo/config or .cargo/config.toml from the working directory up to /,
#     in CARGO_HOME, or below the working directory has a line that names
#     rustc, rustdoc, env or include, or holds a backslash, read without regard
#     to case. That covers every spelling of build.rustc, build.rustc-wrapper,
#     build.rustc-workspace-wrapper, build.rustdoc, [env] and include, an
#     escaped key included. A line is named by its number only: a cargo config
#     can hold a registry token.
#   - No rust-toolchain or rust-toolchain.toml, in any case, from / down to the
#     working directory or below it.
# Below the working directory, .git and node_modules are not read: cargo runs
# in neither.
#
# --cargo-audit X.Y.Z: `$HOME/.cargo/bin/cargo-audit --version` prints its name
# and version (`cargo-audit 0.23.0`; through `cargo audit` the name reads
# `cargo-audit-audit`); the last word of the output must be exactly X.Y.Z. It
# fails if the binary is missing, not executable, fails or prints nothing.
#
# What it does not see: a toolchain switch in a later step (a run that calls
# rustup, or writes GITHUB_ENV, GITHUB_PATH or a toolchain file, after this
# step), caches, what the runner image holds beyond the tools above, and the
# toolchain a script picks for itself (scripts/api-surface.py installs a dated
# nightly for its own use).
#
# The pins. Raising the stable pin changes STABLE_VERSION and both commits here,
# and every workflow's toolchain input, in one change; the static check reads
# STABLE_VERSION from this file and refuses a workflow that installs another.
# Source: the channel manifest for 1.100.1 (channel-rust-1.100.1.toml):
# [pkg.rustc] git_commit_hash for rustc and rustdoc, and [pkg.cargo] version
# "0.101.0 (3acc79c0c 2026-11-05)" for cargo, whose `-vV` reports its own
# repository's commit, of which that is the short form; the full hashes are
# what a 1.100.1 rustc, rustdoc and cargo report.
set -euo pipefail

STABLE_VERSION=1.100.1
STABLE_RUSTC_COMMIT=20ddd01716a87c0fcf06ae4752d85a4abc15bcdf
STABLE_CARGO_COMMIT=3acc79c0c841844675bc53a605922dbfc441e750
OVERRIDES="RUSTUP_TOOLCHAIN RUSTC RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER RUSTDOC CARGO_BUILD_RUSTC CARGO_BUILD_RUSTC_WRAPPER CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER CARGO_BUILD_RUSTDOC"
# A config line that may set a key this step refuses (matched without regard to case).
CONFIG_WORDS='rustc|rustdoc|include|\\|(^|[^a-z0-9_-])env([^a-z0-9_-]|$)'

SELF="${BASH_SOURCE[0]}"
case "$SELF" in */*) HERE="${SELF%/*}" ;; *) HERE=. ;; esac
ROOT="$(cd "$HERE/.." && pwd)"

FAILS=()
fail() { FAILS+=("$*"); }
first_line() { printf '%s' "${1%%$'\n'*}"; }

# field <text> <key>: the value of the first "<key>: " line of a -vV report.
field() {
  local line
  while IFS= read -r line; do
    case "$line" in "$2: "*)
      printf '%s\n' "${line#"$2: "}"
      return 0
      ;;
    esac
  done <<<"$1"
  return 1
}

# host_triple: the triple a toolchain for this runner reports as its host.
host_triple() {
  case "${RUNNER_OS:-}/${RUNNER_ARCH:-}" in
    Linux/X64) echo x86_64-unknown-linux-gnu ;;
    Linux/ARM64) echo aarch64-unknown-linux-gnu ;;
    macOS/ARM64) echo aarch64-apple-darwin ;;
    macOS/X64) echo x86_64-apple-darwin ;;
    *) return 1 ;;
  esac
}

# msrv_of: rust-version from rust/Cargo.toml, MAJOR.MINOR, from the first line
# that sets it (the pattern the msrv legs' own step reads it with).
msrv_of() {
  local line re='^rust-version[[:space:]]*=[[:space:]]*"([0-9]+\.[0-9]+)"'
  [ -f "$ROOT/rust/Cargo.toml" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    if [[ $line =~ $re ]]; then
      printf '%s\n' "${BASH_REMATCH[1]}"
      return 0
    fi
  done <"$ROOT/rust/Cargo.toml"
  return 1
}

# check_tool <tool>: the tool PATH finds and rustup's own report the same -vV,
# and that report is the leg's.
check_tool() {
  local tool=$1 at pv vv rel hash host_seen want want_hash
  if ! command -v "$tool" >/dev/null 2>&1; then
    fail "$tool is not on PATH"
    return 0
  fi
  if ! pv="$("$tool" -vV 2>&1)"; then
    fail "$tool -vV, as PATH finds it ($(command -v "$tool")), failed: $(first_line "$pv")"
    return 0
  fi
  command -v rustup >/dev/null 2>&1 || return 0
  if ! at="$(rustup which "$tool" 2>&1)"; then
    fail "rustup which $tool failed: $(first_line "$at")"
    return 0
  fi
  if ! vv="$("$at" -vV 2>&1)"; then
    fail "$at -vV failed: $(first_line "$vv")"
    return 0
  fi
  if [ "$pv" != "$vv" ]; then
    fail "$tool on PATH ($(command -v "$tool")) reports '$(first_line "$pv")', but rustup's $tool, $at, reports '$(first_line "$vv")'"
  fi
  rel="$(field "$vv" release)" || rel=""
  hash="$(field "$vv" commit-hash)" || hash=""
  host_seen="$(field "$vv" host)" || host_seen=""
  if [ "$LEG" = stable ]; then
    if [ "$rel" != "$STABLE_VERSION" ]; then
      fail "$tool ($at) reports release '$rel', not $STABLE_VERSION"
    fi
    want_hash=$STABLE_RUSTC_COMMIT
    if [ "$tool" = cargo ]; then want_hash=$STABLE_CARGO_COMMIT; fi
    if [ "$hash" != "$want_hash" ]; then
      fail "$tool ($at) reports commit-hash '$hash', not $want_hash"
    fi
  else
    if [ -n "$MSRV" ]; then
      if ! [[ $rel =~ ^([0-9]+\.[0-9]+)\.[0-9]+$ ]] || [ "${BASH_REMATCH[1]}" != "$MSRV" ]; then
        fail "$tool ($at) reports release '$rel', not $MSRV.<patch> for rust-version $MSRV"
      fi
    fi
    if ! [[ $hash =~ ^[0-9a-f]{40}$ ]]; then
      fail "$tool ($at) reports commit-hash '$hash', not a full commit"
    fi
    if [ -n "$MSRV" ] && [ -n "$HOST" ] && [ -n "$RUSTUP_HOME_SEEN" ]; then
      want="$RUSTUP_HOME_SEEN/toolchains/$MSRV-$HOST/bin/$tool"
      if [ "$at" != "$want" ]; then
        fail "$tool is $at, not $want, the toolchain the install step installed for rust-version $MSRV"
      fi
    fi
  fi
  if [ -n "$HOST" ] && [ "$host_seen" != "$HOST" ]; then
    fail "$tool ($at) reports host '$host_seen', not $HOST"
  fi
}

SEEN=$'\n'
# once <path>: true the first time a path is offered.
once() {
  case "$SEEN" in *$'\n'"$1"$'\n'*) return 1 ;; esac
  SEEN="$SEEN$1"$'\n'
}

# config_lines <file>: the numbers of the lines that may set a key this step refuses.
config_lines() {
  local line n=0 hits=""
  shopt -s nocasematch
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    if [[ $line =~ $CONFIG_WORDS ]]; then hits="$hits${hits:+, }$n"; fi
  done <"$1"
  shopt -u nocasematch
  printf '%s' "$hits"
}

check_config() {
  local f=$1 hits
  once "$f" || return 0
  [ -e "$f" ] || return 0
  if [ ! -f "$f" ] || [ ! -r "$f" ]; then
    fail "$f is a cargo config this step cannot read as a file"
    return 0
  fi
  if ! hits="$(config_lines "$f")"; then
    fail "$f is a cargo config this step cannot read"
    return 0
  fi
  if [ -n "$hits" ]; then
    fail "$f (line $hits) names rustc, rustdoc, env or include, or holds a backslash: cargo reads this file, and it may set build.rustc, build.rustc-wrapper, build.rustc-workspace-wrapper, build.rustdoc, [env] or include"
  fi
}

check_toolchain_file() {
  once "$1" || return 0
  fail "$1 is a toolchain file: it outranks the install step's default for rustup and cargo at or below its folder"
}

assert() {
  local leg="${1:-}"
  HOST="" MSRV="" RUSTUP_HOME_SEEN="" LEG=""
  case "$leg" in
    stable) LEG=stable ;;
    msrv) LEG=msrv ;;
  esac
  # A matrix leg may also name rust-version itself, as a MAJOR.MINOR literal.
  if [ -z "$LEG" ] && [[ $leg =~ ^[0-9]+\.[0-9]+$ ]] && [ "$leg" = "$(msrv_of || true)" ]; then LEG=msrv; fi
  if [ -z "$LEG" ]; then
    echo "FAIL the leg is '$leg', not stable, msrv or rust-version ($(msrv_of || echo "none in rust/Cargo.toml"))"
    echo "assert-rust-toolchain: 1 failure(s); usage: scripts/assert-rust-toolchain.sh stable|msrv|<rust-version>|--selftest"
    exit 1
  fi
  if ! HOST="$(host_triple)"; then
    HOST=""
    fail "no expected host triple for RUNNER_OS='${RUNNER_OS:-}' RUNNER_ARCH='${RUNNER_ARCH:-}' (Linux or macOS, X64 or ARM64)"
  fi
  if [ "$LEG" = msrv ] && ! MSRV="$(msrv_of)"; then
    MSRV=""
    fail "rust/Cargo.toml has no rust-version = \"MAJOR.MINOR\" line, so the msrv leg's release is unknown"
  fi

  local v d base t rel below
  for v in $OVERRIDES; do
    if [ -n "${!v+set}" ]; then
      fail "$v is set; it replaces or wraps the compiler cargo runs, or the toolchain rustup picks"
    fi
  done

  if ! command -v rustup >/dev/null 2>&1; then
    fail "rustup is not on PATH, so the toolchain cargo resolves through it cannot be named"
  elif [ "$LEG" = msrv ] && ! RUSTUP_HOME_SEEN="$(rustup show home 2>&1)"; then
    fail "rustup show home failed: $(first_line "$RUSTUP_HOME_SEEN")"
    RUSTUP_HOME_SEEN=""
  fi
  for t in cargo rustc rustdoc; do check_tool "$t"; done

  d="$PWD"
  while :; do
    base="${d%/}"
    check_config "$base/.cargo/config"
    check_config "$base/.cargo/config.toml"
    for t in rust-toolchain rust-toolchain.toml; do
      if [ -e "$base/$t" ]; then check_toolchain_file "$base/$t"; fi
    done
    if [ "$d" = / ]; then break; fi
    d="${d%/*}"
    if [ -z "$d" ]; then d=/; fi
  done
  check_config "${CARGO_HOME:-${HOME:-}/.cargo}/config"
  check_config "${CARGO_HOME:-${HOME:-}/.cargo}/config.toml"
  if ! below="$(find . \( -name .git -o -name node_modules \) -prune -o \( -iname rust-toolchain -o -iname rust-toolchain.toml -o -ipath '*/.cargo/config' -o -ipath '*/.cargo/config.toml' \) -print 2>/dev/null)"; then
    fail "the files below $PWD could not be listed, so a .cargo/config or toolchain file there cannot be ruled out"
  fi
  shopt -s nocasematch
  while IFS= read -r rel; do
    [ -n "$rel" ] || continue
    t="${rel##*/}"
    if [[ $t == rust-toolchain || $t == rust-toolchain.toml ]]; then
      check_toolchain_file "$PWD/${rel#./}"
    else
      shopt -u nocasematch
      check_config "$PWD/${rel#./}"
      shopt -s nocasematch
    fi
  done <<<"$below"
  shopt -u nocasematch

  if [ "${#FAILS[@]}" -gt 0 ]; then
    for v in "${FAILS[@]}"; do echo "FAIL $v"; done
    echo "assert-rust-toolchain: ${#FAILS[@]} failure(s) on the $LEG leg: the toolchain that runs is not shown to be the pinned one"
    exit 1
  fi
  local what="release $STABLE_VERSION, rustc and rustdoc at ${STABLE_RUSTC_COMMIT:0:9}, cargo at ${STABLE_CARGO_COMMIT:0:9}"
  if [ "$LEG" = msrv ]; then what="release $MSRV.<patch> from $RUSTUP_HOME_SEEN/toolchains/$MSRV-$HOST"; fi
  echo "assert-rust-toolchain: ok; $LEG leg: cargo, rustc and rustdoc on PATH and rustup's agree on $what, host $HOST; none of $OVERRIDES is set; no cargo config from $PWD up, in ${CARGO_HOME:-${HOME:-}/.cargo} or below names rustc, rustdoc, env or include; no toolchain file"
}

# ------------------------------------------------------------------ selftest

FAKE_HOST=x86_64-unknown-linux-gnu
FAKE_MSRV=1.85
OTHER_COMMIT=1111111111111111111111111111111111111111

# fake_tool <file> <name> <release> <commit> <host>: a tool that prints a -vV report.
fake_tool() {
  cat >"$1" <<EOF
#!/bin/sh
case "\$1" in
  -vV) printf '%s\n' "$2 $3 (${4:0:9} 2026-01-01)" "binary: $2" "commit-hash: $4" "commit-date: 2026-01-01" "host: $5" "release: $3" ;;
  *) exit 0 ;;
esac
EOF
  chmod +x "$1"
}

# fake_toolchain <home> <name> <release> <rustc commit> <cargo commit> <host>
fake_toolchain() {
  local bin="$1/.rustup/toolchains/$2/bin"
  mkdir -p "$bin"
  fake_tool "$bin/cargo" cargo "$3" "$5" "$6"
  fake_tool "$bin/rustc" rustc "$3" "$4" "$6"
  fake_tool "$bin/rustdoc" rustdoc "$3" "$4" "$6"
}

# world <dir>: a repository holding a copy of this script, a home with the
# stable pin and an msrv toolchain installed (stable the default), rustup's
# proxies, and a folder holding find, the one other program this script runs.
world() {
  local w=$1 h="$1/home" t
  mkdir -p "$w/repo/scripts" "$w/repo/rust" "$h/.cargo/bin" "$w/sys"
  cp "$SELF" "$w/repo/scripts/assert-rust-toolchain.sh"
  printf '[package]\nname = "planted"\nrust-version = "%s"\n' "$FAKE_MSRV" >"$w/repo/rust/Cargo.toml"
  fake_toolchain "$h" "$STABLE_VERSION-$FAKE_HOST" "$STABLE_VERSION" "$STABLE_RUSTC_COMMIT" "$STABLE_CARGO_COMMIT" "$FAKE_HOST"
  fake_toolchain "$h" "$FAKE_MSRV-$FAKE_HOST" "$FAKE_MSRV.1" "$OTHER_COMMIT" "$OTHER_COMMIT" "$FAKE_HOST"
  echo "$STABLE_VERSION-$FAKE_HOST" >"$h/.rustup/default"
  for t in cargo rustc rustdoc; do
    cat >"$h/.cargo/bin/$t" <<EOF
#!/bin/sh
tc="\$RUSTUP_TOOLCHAIN"
[ -n "\$tc" ] || read -r tc <"$h/.rustup/default"
exec "$h/.rustup/toolchains/\$tc/bin/$t" "\$@"
EOF
    chmod +x "$h/.cargo/bin/$t"
  done
  cat >"$h/.cargo/bin/rustup" <<EOF
#!/bin/sh
tc="\$RUSTUP_TOOLCHAIN"
[ -n "\$tc" ] || read -r tc <"$h/.rustup/default"
case "\$1" in
  show) [ "\$2" = home ] && { echo "$h/.rustup"; exit 0; } ;;
  which) [ -x "$h/.rustup/toolchains/\$tc/bin/\$2" ] && { echo "$h/.rustup/toolchains/\$tc/bin/\$2"; exit 0; }
         echo "error: '\$2' is not installed for the toolchain '\$tc'" >&2; exit 1 ;;
esac
echo "fake rustup cannot: \$*" >&2
exit 1
EOF
  chmod +x "$h/.cargo/bin/rustup"
  ln -s "$(command -v find)" "$w/sys/find"
}

# run_in <world> <leg> [NAME=value ...]: the copy, run as a CI step would run it
# but with nothing from this shell's environment; sets OUT and RC.
run_in() {
  local w=$1 leg=$2
  shift 2
  set +e
  OUT="$(cd "$w/repo" && env -i PATH="$w/home/.cargo/bin:$w/sys" HOME="$w/home" CARGO_HOME="$w/home/.cargo" \
    RUNNER_OS=Linux RUNNER_ARCH=X64 "$@" "$BASH" "$w/repo/scripts/assert-rust-toolchain.sh" ${leg:+"$leg"} 2>&1)"
  RC=$?
  set -e
}

contains() { case "$1" in *"$2"*) return 0 ;; esac; return 1; }

# Every plant, by name. plant() sets each one up in a fresh world, where every
# other check still passes, and names the line its own failure must print.
PLANTS="leg-unknown leg-missing leg-other-minor host-unknown host-unset
var-RUSTUP_TOOLCHAIN var-RUSTC var-RUSTC_WRAPPER-empty var-RUSTC_WORKSPACE_WRAPPER var-RUSTDOC
var-CARGO_BUILD_RUSTC var-CARGO_BUILD_RUSTC_WRAPPER var-CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER var-CARGO_BUILD_RUSTDOC
no-rustup no-cargo cargo-vv-fails rustup-which-fails
cargo-release cargo-commit cargo-host rustc-release rustc-commit rustc-commit-tail rustc-host rustdoc-release path-shim
config-here-rustc config-here-legacy-name config-above-legacy-name config-above-env config-cargo-home-wrapper
config-below-env config-escaped-key config-include config-rustdoc config-not-a-file below-unlisted
toolchain-file-here toolchain-file-above toolchain-file-below-case
msrv-release msrv-commit msrv-path msrv-no-rust-version msrv-show-home-fails"

# plant <name> <world>: set up the named failure; sets LEG, EXTRA and NEEDLE.
plant() {
  local w=$2 h="$2/home"
  local tc="$h/.rustup/toolchains/$STABLE_VERSION-$FAKE_HOST/bin" here="$2/repo/.cargo"
  local mtc="$h/.rustup/toolchains/$FAKE_MSRV-$FAKE_HOST"
  LEG=stable
  EXTRA=()
  case "$1" in msrv-*) LEG=msrv && echo "$FAKE_MSRV-$FAKE_HOST" >"$h/.rustup/default" ;; esac
  case "$1" in
    leg-unknown) LEG=nightly NEEDLE="FAIL the leg is 'nightly', not stable, msrv or rust-version ($FAKE_MSRV)" ;;
    leg-missing) LEG="" NEEDLE="FAIL the leg is '', not stable, msrv or rust-version ($FAKE_MSRV)" ;;
    leg-other-minor)
      echo "$FAKE_MSRV-$FAKE_HOST" >"$h/.rustup/default"
      LEG=1.86 NEEDLE="FAIL the leg is '1.86', not stable, msrv or rust-version ($FAKE_MSRV)"
      ;;
    host-unknown) EXTRA=(RUNNER_OS=Windows) NEEDLE="FAIL no expected host triple for RUNNER_OS='Windows' RUNNER_ARCH='X64'" ;;
    host-unset) EXTRA=(RUNNER_OS= RUNNER_ARCH=) NEEDLE="FAIL no expected host triple for RUNNER_OS='' RUNNER_ARCH=''" ;;
    var-RUSTUP_TOOLCHAIN) EXTRA=("RUSTUP_TOOLCHAIN=$STABLE_VERSION-$FAKE_HOST") NEEDLE="FAIL RUSTUP_TOOLCHAIN is set" ;;
    var-RUSTC_WRAPPER-empty) EXTRA=(RUSTC_WRAPPER=) NEEDLE="FAIL RUSTC_WRAPPER is set" ;;
    var-*) EXTRA=("${1#var-}=planted") NEEDLE="FAIL ${1#var-} is set" ;;
    no-rustup) rm "$h/.cargo/bin/rustup" && NEEDLE="FAIL rustup is not on PATH" ;;
    no-cargo) rm "$h/.cargo/bin/cargo" && NEEDLE="FAIL cargo is not on PATH" ;;
    cargo-vv-fails)
      printf '#!/bin/sh\necho "error: planted" >&2\nexit 1\n' >"$tc/cargo"
      NEEDLE="FAIL cargo -vV, as PATH finds it ($h/.cargo/bin/cargo), failed: error: planted"
      ;;
    rustup-which-fails)
      # rustdoc on PATH is the pinned one, but rustup's toolchain has none.
      rm "$h/.cargo/bin/rustdoc" && mv "$tc/rustdoc" "$h/.cargo/bin/rustdoc"
      NEEDLE="FAIL rustup which rustdoc failed: error: 'rustdoc' is not installed"
      ;;
    cargo-release)
      fake_tool "$tc/cargo" cargo 1.99.0 "$STABLE_CARGO_COMMIT" "$FAKE_HOST"
      NEEDLE="FAIL cargo ($tc/cargo) reports release '1.99.0', not $STABLE_VERSION"
      ;;
    cargo-commit)
      fake_tool "$tc/cargo" cargo "$STABLE_VERSION" "$OTHER_COMMIT" "$FAKE_HOST"
      NEEDLE="FAIL cargo ($tc/cargo) reports commit-hash '$OTHER_COMMIT', not $STABLE_CARGO_COMMIT"
      ;;
    cargo-host)
      fake_tool "$tc/cargo" cargo "$STABLE_VERSION" "$STABLE_CARGO_COMMIT" aarch64-unknown-linux-gnu
      NEEDLE="FAIL cargo ($tc/cargo) reports host 'aarch64-unknown-linux-gnu', not $FAKE_HOST"
      ;;
    rustc-release)
      fake_tool "$tc/rustc" rustc 1.100.0 "$STABLE_RUSTC_COMMIT" "$FAKE_HOST"
      NEEDLE="FAIL rustc ($tc/rustc) reports release '1.100.0', not $STABLE_VERSION"
      ;;
    rustc-commit)
      # cargo's commit is the right one for cargo, not for rustc.
      fake_tool "$tc/rustc" rustc "$STABLE_VERSION" "$STABLE_CARGO_COMMIT" "$FAKE_HOST"
      NEEDLE="FAIL rustc ($tc/rustc) reports commit-hash '$STABLE_CARGO_COMMIT', not $STABLE_RUSTC_COMMIT"
      ;;
    rustc-commit-tail)
      # the right short form, so only a full comparison tells the commits apart
      fake_tool "$tc/rustc" rustc "$STABLE_VERSION" "${STABLE_RUSTC_COMMIT:0:39}0" "$FAKE_HOST"
      NEEDLE="FAIL rustc ($tc/rustc) reports commit-hash '${STABLE_RUSTC_COMMIT:0:39}0', not $STABLE_RUSTC_COMMIT"
      ;;
    rustc-host)
      fake_tool "$tc/rustc" rustc "$STABLE_VERSION" "$STABLE_RUSTC_COMMIT" x86_64-unknown-linux-musl
      NEEDLE="FAIL rustc ($tc/rustc) reports host 'x86_64-unknown-linux-musl', not $FAKE_HOST"
      ;;
    rustdoc-release)
      fake_tool "$tc/rustdoc" rustdoc 1.98.0 "$STABLE_RUSTC_COMMIT" "$FAKE_HOST"
      NEEDLE="FAIL rustdoc ($tc/rustdoc) reports release '1.98.0', not $STABLE_VERSION"
      ;;
    path-shim)
      mkdir -p "$w/shim"
      fake_tool "$w/shim/rustc" rustc 1.101.0 "$OTHER_COMMIT" "$FAKE_HOST"
      EXTRA=("PATH=$w/shim:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL rustc on PATH ($w/shim/rustc) reports 'rustc 1.101.0 (111111111 2026-01-01)', but rustup's rustc, $tc/rustc, reports 'rustc $STABLE_VERSION"
      ;;
    config-here-rustc)
      mkdir -p "$here" && printf '[build]\nrustc = "/x/c"\n' >"$here/config.toml"
      NEEDLE="FAIL $here/config.toml (line 2) names rustc"
      ;;
    config-here-legacy-name)
      mkdir -p "$here" && printf 'build.rustc-workspace-wrapper = "/x/w"\n' >"$here/config"
      NEEDLE="FAIL $here/config (line 1) names rustc"
      ;;
    config-above-legacy-name)
      mkdir -p "$w/.cargo" && printf '[build]\nrustc-wrapper = "/x/w"\n' >"$w/.cargo/config"
      NEEDLE="FAIL $w/.cargo/config (line 2) names rustc"
      ;;
    config-not-a-file)
      mkdir -p "$here/config.toml"
      NEEDLE="FAIL $here/config.toml is a cargo config this step cannot read as a file"
      ;;
    below-unlisted)
      rm "$w/sys/find" && printf '#!/bin/sh\necho "find: planted" >&2\nexit 1\n' >"$w/sys/find" && chmod +x "$w/sys/find"
      NEEDLE="FAIL the files below $w/repo could not be listed"
      ;;
    config-above-env)
      mkdir -p "$w/.cargo" && printf '[env]\nRUSTUP_TOOLCHAIN = "nightly"\n' >"$w/.cargo/config.toml"
      NEEDLE="FAIL $w/.cargo/config.toml (line 1) names rustc"
      ;;
    config-cargo-home-wrapper)
      printf '[build]\nrustc-wrapper = "/x/w"\n' >"$h/.cargo/config.toml"
      NEEDLE="FAIL $h/.cargo/config.toml (line 2) names rustc"
      ;;
    config-below-env)
      mkdir -p "$w/repo/rust/.cargo" && printf '[net]\nretry = 2\nenv.CC = "/x/c"\n' >"$w/repo/rust/.cargo/config.toml"
      NEEDLE="FAIL $w/repo/rust/.cargo/config.toml (line 3) names rustc"
      ;;
    config-escaped-key)
      mkdir -p "$here" && printf 'build."\\u0072ustc" = "/x/c"\n' >"$here/config.toml"
      NEEDLE="FAIL $here/config.toml (line 1) names rustc"
      ;;
    config-include)
      mkdir -p "$here" && printf '[net]\nInclude = "other.toml"\n' >"$here/config.toml"
      NEEDLE="FAIL $here/config.toml (line 2) names rustc"
      ;;
    config-rustdoc)
      mkdir -p "$here" && printf '[build]\n\n\nrustdoc = "/x/d"\n' >"$here/config.toml"
      NEEDLE="FAIL $here/config.toml (line 4) names rustc"
      ;;
    toolchain-file-here)
      printf '[toolchain]\nchannel = "nightly"\n' >"$w/repo/rust-toolchain.toml"
      NEEDLE="FAIL $w/repo/rust-toolchain.toml is a toolchain file"
      ;;
    toolchain-file-above)
      echo nightly >"$w/rust-toolchain"
      NEEDLE="FAIL $w/rust-toolchain is a toolchain file"
      ;;
    toolchain-file-below-case)
      echo nightly >"$w/repo/rust/Rust-Toolchain.TOML"
      NEEDLE="FAIL $w/repo/rust/Rust-Toolchain.TOML is a toolchain file"
      ;;
    msrv-release)
      fake_toolchain "$h" "$FAKE_MSRV-$FAKE_HOST" 1.86.0 "$OTHER_COMMIT" "$OTHER_COMMIT" "$FAKE_HOST"
      NEEDLE="FAIL rustc ($mtc/bin/rustc) reports release '1.86.0', not $FAKE_MSRV.<patch> for rust-version $FAKE_MSRV"
      ;;
    msrv-commit)
      fake_toolchain "$h" "$FAKE_MSRV-$FAKE_HOST" "$FAKE_MSRV.1" unknown "$OTHER_COMMIT" "$FAKE_HOST"
      NEEDLE="FAIL rustdoc ($mtc/bin/rustdoc) reports commit-hash 'unknown', not a full commit"
      ;;
    msrv-path)
      # A toolchain that reports the right release, but not the one installed for rust-version.
      mv "$mtc" "$h/.rustup/toolchains/$FAKE_MSRV.1-$FAKE_HOST"
      echo "$FAKE_MSRV.1-$FAKE_HOST" >"$h/.rustup/default"
      NEEDLE="FAIL cargo is $h/.rustup/toolchains/$FAKE_MSRV.1-$FAKE_HOST/bin/cargo, not $mtc/bin/cargo, the toolchain the install step installed for rust-version $FAKE_MSRV"
      ;;
    msrv-no-rust-version)
      printf '[package]\nname = "planted"\n# rust-version = "%s"\n' "$FAKE_MSRV" >"$w/repo/rust/Cargo.toml"
      NEEDLE="FAIL rust/Cargo.toml has no rust-version"
      ;;
    msrv-show-home-fails)
      sed 's/show) \[/show) false \&\& [/' "$h/.cargo/bin/rustup" >"$w/rustup"
      mv "$w/rustup" "$h/.cargo/bin/rustup" && chmod +x "$h/.cargo/bin/rustup"
      NEEDLE="FAIL rustup show home failed: fake rustup cannot: show home"
      ;;
    *)
      echo "selftest: no plant named $1" >&2
      return 1
      ;;
  esac
}

selftest() {
  local tmp w name bad=0 n=0 control_out="" line hit want
  for line in "$STABLE_VERSION" "$STABLE_RUSTC_COMMIT" "$STABLE_CARGO_COMMIT"; do
    if ! [[ $line =~ ^([0-9]+\.[0-9]+\.[0-9]+|[0-9a-f]{40})$ ]]; then
      echo "selftest FAIL: the pin '$line' is neither an X.Y.Z release nor a full commit"
      return 1
    fi
  done
  # The physical path, so the paths the copy prints are the ones built here.
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/assert-rust-toolchain.XXXXXX")"
  tmp="$(cd "$tmp" && pwd -P)"
  # shellcheck disable=SC2064 # the path is fixed now, on purpose
  trap "case '$tmp' in */assert-rust-toolchain.*) rm -rf -- '$tmp' ;; esac" EXIT

  # The controls: each must pass, with the ok line and no FAIL line.
  for name in stable msrv rust-version-leg config-without-refused-keys; do
    w="$tmp/control-$name"
    world "$w"
    LEG=stable
    case "$name" in
      msrv) LEG=msrv && echo "$FAKE_MSRV-$FAKE_HOST" >"$w/home/.rustup/default" ;;
      rust-version-leg) LEG=$FAKE_MSRV && echo "$FAKE_MSRV-$FAKE_HOST" >"$w/home/.rustup/default" ;;
      config-without-refused-keys)
        mkdir -p "$w/repo/.cargo" "$w/repo/rust/.cargo"
        printf '[net]\nretry = 2\n# environment-free\n' >"$w/repo/.cargo/config.toml"
        printf '[term]\ncolor = "never"\n' >"$w/repo/rust/.cargo/config.toml"
        ;;
    esac
    run_in "$w" "$LEG"
    control_out="$control_out$OUT"$'\n'
    want=stable
    if [ "$LEG" != stable ]; then want=msrv; fi
    if [ "$RC" -eq 0 ] && contains "$OUT" "assert-rust-toolchain: ok; $want leg" && ! contains "$OUT" "FAIL"; then
      echo "selftest: control '$name' passes: $(first_line "$OUT" | cut -c1-150)"
    else
      echo "selftest FAIL: control '$name' does not pass (rc $RC):"
      printf '%s\n' "$OUT" | sed 's/^/    /'
      bad=$((bad + 1))
    fi
  done

  for name in $PLANTS; do
    n=$((n + 1))
    w="$tmp/plant-$name"
    world "$w"
    NEEDLE=""
    plant "$name" "$w"
    run_in "$w" "$LEG" ${EXTRA[@]+"${EXTRA[@]}"}
    hit=""
    while IFS= read -r line; do
      if contains "$line" "$NEEDLE"; then hit=$line && break; fi
    done <<<"$OUT"
    if [ "$RC" -ne 0 ] && [ -n "$NEEDLE" ] && [ -n "$hit" ] && ! contains "$OUT" "assert-rust-toolchain: ok" \
      && ! contains "$control_out" "$NEEDLE"; then
      echo "selftest: caught '$name': $(printf '%s' "$hit" | cut -c1-200)"
    else
      echo "selftest FAIL: '$name' was not refused with its own line ($NEEDLE), rc $RC:"
      printf '%s\n' "$OUT" | sed 's/^/    /'
      bad=$((bad + 1))
    fi
  done

  audit_selftest "$tmp"
  bad=$((bad + AUDIT_BAD))
  if [ "$bad" -ne 0 ]; then
    echo "assert-rust-toolchain selftest: $bad of $((n + 4 + AUDIT_N)) cases wrong"
    return 1
  fi
  echo "assert-rust-toolchain selftest: all $n planted failures refused, each with its own line; the stable, msrv, rust-version-leg and harmless-config controls pass; $AUDIT_N cargo-audit cases, controls included, give the verdict planted"
}

# audit_assert <X.Y.Z>: the cargo-audit the install step put in $HOME/.cargo/bin
# reports exactly that version.
audit_assert() {
  local want=${1:-} bin="${HOME:-}/.cargo/bin/cargo-audit" out last
  local -a words
  if ! [[ $want =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "FAIL the cargo-audit version asked for is '$want', not X.Y.Z"
    exit 1
  fi
  if [ ! -e "$bin" ]; then
    echo "FAIL cargo-audit is not installed at $bin"
    exit 1
  fi
  if [ ! -f "$bin" ] || [ ! -x "$bin" ]; then
    echo "FAIL $bin is not an executable file"
    exit 1
  fi
  if ! out="$("$bin" --version 2>&1)"; then
    echo "FAIL $bin --version failed: $(first_line "$out")"
    exit 1
  fi
  last="${out##*$'\n'}"
  read -r -a words <<<"$last" || true
  if [ "${#words[@]}" -eq 0 ]; then
    echo "FAIL $bin --version printed nothing"
    exit 1
  fi
  if [ "${words[${#words[@]}-1]}" != "$want" ]; then
    echo "FAIL cargo-audit at $bin reports '$(first_line "$last")', not version $want"
    exit 1
  fi
  echo "assert-rust-toolchain: ok; cargo-audit at $bin reports version $want"
}

# audit_selftest <tmp>: plant each way the installed cargo-audit can be wrong;
# sets AUDIT_BAD and AUDIT_N.
audit_selftest() {
  local tmp=$1 name w bin line hit needle rc out want=0.23.0
  AUDIT_BAD=0 AUDIT_N=0
  for name in control-plain control-name-only-form other-version suffix prefix-v empty missing not-executable fails; do
    w="$tmp/audit-$name"
    bin="$w/home/.cargo/bin/cargo-audit"
    mkdir -p "$w/home/.cargo/bin"
    needle=""
    case "$name" in
      control-plain) printf '#!/bin/sh\necho "cargo-audit %s"\n' "$want" >"$bin" ;;
      control-name-only-form) printf '#!/bin/sh\necho "cargo-audit-audit %s"\n' "$want" >"$bin" ;;
      other-version)
        printf '#!/bin/sh\necho "cargo-audit 0.23.1"\n' >"$bin"
        needle="FAIL cargo-audit at $bin reports 'cargo-audit 0.23.1', not version $want"
        ;;
      suffix)
        printf '#!/bin/sh\necho "cargo-audit 0.23.0-rc1"\n' >"$bin"
        needle="FAIL cargo-audit at $bin reports 'cargo-audit 0.23.0-rc1', not version $want"
        ;;
      prefix-v)
        printf '#!/bin/sh\necho "cargo-audit v0.23.0"\n' >"$bin"
        needle="FAIL cargo-audit at $bin reports 'cargo-audit v0.23.0', not version $want"
        ;;
      empty)
        printf '#!/bin/sh\nexit 0\n' >"$bin"
        needle="FAIL $bin --version printed nothing"
        ;;
      missing) needle="FAIL cargo-audit is not installed at $bin" ;;
      not-executable)
        printf '#!/bin/sh\necho "cargo-audit %s"\n' "$want" >"$bin"
        chmod -x "$bin"
        needle="FAIL $bin is not an executable file"
        ;;
      fails)
        printf '#!/bin/sh\necho "error: planted" >&2\nexit 3\n' >"$bin"
        needle="FAIL $bin --version failed: error: planted"
        ;;
    esac
    if [ -e "$bin" ] && [ "$name" != not-executable ]; then chmod +x "$bin"; fi
    set +e
    out="$(env -i PATH=/usr/bin:/bin HOME="$w/home" "$BASH" "$SELF" --cargo-audit "$want" 2>&1)"
    rc=$?
    set -e
    AUDIT_N=$((AUDIT_N + 1))
    if [ -z "$needle" ]; then
      if [ "$rc" -eq 0 ] && contains "$out" "assert-rust-toolchain: ok; cargo-audit" && ! contains "$out" FAIL; then
        echo "selftest: audit control '$name' passes: $out"
      else
        echo "selftest FAIL: audit control '$name' does not pass (rc $rc):"
        printf '%s\n' "$out" | sed 's/^/    /'
        AUDIT_BAD=$((AUDIT_BAD + 1))
      fi
      continue
    fi
    hit=""
    while IFS= read -r line; do
      if [ "$line" = "$needle" ]; then hit=$line && break; fi
    done <<<"$out"
    if [ "$rc" -ne 0 ] && [ -n "$hit" ] && ! contains "$out" "assert-rust-toolchain: ok"; then
      echo "selftest: caught audit '$name': $hit"
    else
      echo "selftest FAIL: audit '$name' was not refused with its own line ($needle), rc $rc:"
      printf '%s\n' "$out" | sed 's/^/    /'
      AUDIT_BAD=$((AUDIT_BAD + 1))
    fi
  done
}

case "${1:-}" in
  --selftest) selftest ;;
  --cargo-audit)
    if [ "$#" -ne 2 ]; then
      echo "usage: scripts/assert-rust-toolchain.sh --cargo-audit X.Y.Z" >&2
      exit 1
    fi
    audit_assert "$2"
    ;;
  *) assert "$@" ;;
esac
