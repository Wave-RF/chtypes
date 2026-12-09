#!/usr/bin/env -S bash -p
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
# WHAT THE TWO CHECKS ARE FOR. This step and scripts/check-rust-toolchain-pin.py
# catch accidental toolchain drift: a workflow edit, a cache step, a new script,
# a relabelled leg. They are not a defense against a deliberate workflow edit.
# Anyone who can edit a workflow can delete the check, so a deliberate edit is
# the pull-request process's to catch. Not covered:
#   - deliberate shell startup tricks beyond what `bash -p` stops;
#   - a folder reached through a symbolic link whose physical parents hold a cargo config;
#   - shims or proxies placed on purpose;
#   - a switch after the assertion through text these rules do not read;
#   - caches;
#   - what the runner image holds;
#   - a script's own choice of toolchain;
#   - an exported shell function (BASH_FUNC_…) written to $GITHUB_ENV, which
#     later steps' shells import.
#
# WHY. scripts/check-rust-toolchain-pin.py reads the workflows, but which
# toolchain runs is settled at run time: the environment, PATH, a rustup
# directory override, a .cargo/config, a toolchain file, another installer. A
# read of the text cannot see all of that, so this step asks the tools. Every
# job that uses cargo, rustc or rustdoc runs it as the step right after its
# dtolnay/rust-toolchain step, under the same `if:`, before the first use; the
# static check holds that placement. The static check also holds the shell
# this step runs in, because from inside this file it cannot be seen: a
# workflow's or job's defaults.run, a step's own shell, and BASH_ENV, ENV,
# SHELLOPTS and BASHOPTS as env keys. A shell that never runs this file, or a
# BASH_ENV file that runs first and exits or unsets itself, leaves nothing
# here to fail. The first line runs this file under `bash -p`: bash then reads
# no BASH_ENV or ENV file, imports no function from the environment (an
# exported `command` or `compgen` would answer the checks below), and ignores
# SHELLOPTS and BASHOPTS. Workflows run it by its name, so by that line, which
# the static check holds; `env -S` splits the line's arguments.
#
# It fails, with one line per reason, unless all of these hold:
#   - The leg is stable, msrv or rust-version itself, and the runner's host
#     triple is known from RUNNER_OS and RUNNER_ARCH.
#   - Neither BASH_ENV nor ENV is set: a shell runs the file either one names
#     before a script. This catches only the plain case (see above).
#   - No environment name that starts with RUST or CARGO, in any case (RUSTUP
#     included), is set, even to an empty value, unless it is one of
#     ENV_ALLOWED below. Cargo, rustc and rustup read many such names: the
#     compiler and its wrappers, flags, RUSTC_BOOTSTRAP, aliases, a target's
#     runner, the toolchain itself. An allowed name in FLAGS_NAMES still fails
#     when its value holds -Z or --sysroot. An allowed name, when set, holds
#     the value its source gives it: CARGO_HOME is $HOME/.cargo,
#     CARGO_INCREMENTAL 0, CARGO_TERM_COLOR always, and RUST_LEG the leg this
#     step asserts.
#   - cargo, rustc, rustdoc and rustup, as PATH finds them, are all in one
#     folder: ${CARGO_HOME:-$HOME/.cargo}/bin, where the install puts rustup's
#     proxies, or, on macOS (`uname -s` is Darwin) only, BREW_RUSTUP, Homebrew's
#     rustup, which macOS runners put first on PATH. There cargo, rustc and
#     rustdoc are each rustup's own proxy: the same file as that folder's rustup
#     (a link to it, or the same bytes); in BREW_RUSTUP, Homebrew's wrapper,
#     whose text is rustup's wrapper with the program it runs named for the
#     tool, and that program the same file as the one rustup's wrapper runs. A
#     shim that forwards some calls is neither.
#   - `rustup override list` exits 0 and prints exactly `no overrides`, the
#     text rustup prints when its settings hold no directory override (measured
#     with rustup 1.29.3, which otherwise prints one `<folder><TAB><toolchain>`
#     line per override). An override outranks the install's default for every
#     cargo run in or below its folder, and this step may run elsewhere.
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
#   - No cargo config (.cargo/config or .cargo/config.toml) has a line that
#     names rustc, rustdoc, env or include, or holds a backslash, read without
#     regard to case. That covers every spelling of build.rustc,
#     build.rustc-wrapper, build.rustc-workspace-wrapper, build.rustdoc, [env]
#     and include, an escaped key included. A line is named by its number only:
#     a cargo config can hold a registry token. The configs read are those in
#     each folder from the working directory up to /; from ${TMPDIR:-/tmp} up,
#     and from $RUNNER_TEMP up when it is set, as cargo also runs in temporary
#     folders; each of those walked both as written and as its physical path;
#     in CARGO_HOME; and in every folder below the working directory, listed
#     with `find -L` (which follows links) and read NUL-separated, so a name
#     holding a newline is read whole. A path that listing names but that does
#     not exist fails (a broken link: what cargo reads there is unknown), and
#     so does a .cargo that is a symbolic link anywhere on those paths.
#   - No rust-toolchain or rust-toolchain.toml on those same paths (below the
#     working directory, in any case).
# Below the working directory, .git and node_modules are not read: cargo runs
# in neither.
#
# --cargo-audit X.Y.Z: `$HOME/.cargo/bin/cargo-audit --version` prints its name
# and version (`cargo-audit 0.23.0`; through `cargo audit` the name reads
# `cargo-audit-audit`); the last word of the output must be exactly X.Y.Z. It
# fails if the binary is missing, not executable, fails or prints nothing.
#
# A toolchain switch in a later step is the static check's to refuse, in the
# spellings it reads; scripts/api-surface.py installs a dated nightly for its
# own use (see "Not covered" above).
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
# The environment names starting RUST or CARGO that this step accepts, each
# with what sets it:
#   CARGO_HOME, CARGO_INCREMENTAL, CARGO_TERM_COLOR
#             dtolnay/rust-toolchain writes each to GITHUB_ENV, so every later
#             step has them: CARGO_HOME as ${CARGO_HOME:-$HOME/.cargo}, and
#             CARGO_INCREMENTAL=0 and CARGO_TERM_COLOR=always when unset (the
#             pinned commit's steps, as a run's log prints them). It keeps a
#             value set before it, so check_values holds each to that one.
#   RUST_LEG  the assertion step's own env on a matrix leg: the leg it asserts.
# Any other such name, whether a runner image, an action or a workflow set it,
# fails here; adding one is a change to this list with the reason it cannot
# move the toolchain.
ENV_ALLOWED="CARGO_HOME CARGO_INCREMENTAL CARGO_TERM_COLOR RUST_LEG"
# Flags that reach every rustc or rustdoc cargo runs: if one is ever allowed
# above, it still fails when it holds -Z (an unstable option) or --sysroot.
FLAGS_NAMES="RUSTFLAGS RUSTDOCFLAGS CARGO_ENCODED_RUSTFLAGS CARGO_ENCODED_RUSTDOCFLAGS"
# The folder Homebrew's rustup keeps its proxies in, accepted on macOS only.
BREW_RUSTUP=/opt/homebrew/opt/rustup/bin
# A config line that may set a key this step refuses (matched without regard to case).
CONFIG_WORDS='rustc|rustdoc|include|\\|(^|[^a-z0-9_-])env([^a-z0-9_-]|$)'

SELF="${BASH_SOURCE[0]}"
case "$SELF" in */*) HERE="${SELF%/*}" ;; *) HERE=. ;; esac
ROOT="$(cd "$HERE/.." && pwd)"

FAILS=()
fail() { FAILS+=("$*"); }
first_line() { printf '%s' "${1%%$'\n'*}"; }
# show <text>: the text on one line, each newline in it written as \n.
show() { printf '%s' "${1//$'\n'/\\n}"; }
# in_list <word> <list>: the word is one of the list's.
in_list() {
  case " $2 " in *" $1 "*) return 0 ;; esac
  return 1
}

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

# check_env: no shell startup file, and no RUST or CARGO name outside ENV_ALLOWED.
check_env() {
  local v names val
  for v in BASH_ENV ENV; do
    if [ -n "${!v+set}" ]; then
      fail "$v is set: a shell runs the file it names before a script, so code this step cannot see ran first"
    fi
  done
  names="$(compgen -e)"
  while IFS= read -r v; do
    [ -n "$v" ] || continue
    shopt -s nocasematch
    if [[ $v != RUST* && $v != CARGO* ]]; then
      shopt -u nocasematch
      continue
    fi
    shopt -u nocasematch
    if ! in_list "$v" "$ENV_ALLOWED"; then
      fail "$v is set: a name starting RUST or CARGO that is not in ENV_ALLOWED; cargo, rustc and rustup read such names for the compiler and its wrappers, flags, aliases, a target's runner and the toolchain"
    elif in_list "$v" "$FLAGS_NAMES"; then
      val="${!v}"
      case "$val" in
        *-Z* | *--sysroot*) fail "$v holds -Z or --sysroot: an unstable option, or another sysroot, for every compiler run cargo starts" ;;
      esac
    fi
  done <<<"$names"
}

# check_values <leg>: each allowed name, when set, holds the value its source gives it.
check_values() {
  if [ -n "${CARGO_HOME+set}" ] && [ "$CARGO_HOME" != "${HOME:-}/.cargo" ]; then
    fail "CARGO_HOME is '$(show "$CARGO_HOME")', not ${HOME:-}/.cargo: the install step keeps a CARGO_HOME set before it, and cargo and rustup take their proxies and config from there"
  fi
  if [ -n "${CARGO_INCREMENTAL+set}" ] && [ "$CARGO_INCREMENTAL" != 0 ]; then
    fail "CARGO_INCREMENTAL is '$(show "$CARGO_INCREMENTAL")', not 0, the value the install step writes"
  fi
  if [ -n "${CARGO_TERM_COLOR+set}" ] && [ "$CARGO_TERM_COLOR" != always ]; then
    fail "CARGO_TERM_COLOR is '$(show "$CARGO_TERM_COLOR")', not always, the value the install step writes"
  fi
  if [ -n "${RUST_LEG+set}" ] && [ "$RUST_LEG" != "$1" ]; then
    fail "RUST_LEG is '$(show "$RUST_LEG")', not '$(show "$1")', the leg this step asserts"
  fi
}

# same_file <a> <b>: one file (a link to it, or the same inode), or the same bytes.
same_file() { [ "$1" -ef "$2" ] || cmp -s -- "$1" "$2"; }

# is_proxy <folder> <tool>: the tool there is rustup's own proxy (see the header).
# For a wrapper, the program it runs is the text after its `exec "`: the tool's
# wrapper is rustup's with <that folder>/<tool> in place of <that folder>/rustup,
# and that file is the same as rustup's. A wrapper that runs anything not named
# rustup, or holds no such text, names a path that is no file, and fails there.
is_proxy() {
  local d=$1 t=$2 r w target pre post
  if same_file "$d/$t" "$d/rustup"; then return 0; fi
  [ "$d" = "$BREW_RUSTUP" ] || return 1
  r="$(<"$d/rustup")" || return 1
  w="$(<"$d/$t")" || return 1
  target="${r#*exec \"}"
  target="${target%%\"*}"
  pre="${r%%"\"$target\""*}"
  post="${r#*"\"$target\""}"
  [ "$w" = "$pre\"${target%/rustup}/$t\"$post" ] || return 1
  same_file "${target%/rustup}/$t" "$target"
}

# check_paths: cargo, rustc, rustdoc and rustup, as PATH finds them, are all in
# one accepted folder, and each of the first three is rustup's proxy there.
check_paths() {
  local home brew="" t at d dirs="" where="" n=0
  home="${CARGO_HOME:-${HOME:-}/.cargo}"
  home="${home%/}/bin"
  if [ "$(uname -s 2>/dev/null || true)" = Darwin ]; then brew=$BREW_RUSTUP; fi
  for t in cargo rustc rustdoc rustup; do
    at="$(command -v "$t" 2>/dev/null)" || continue # not on PATH: its own line, below
    if [ "$at" = "$home/$t" ]; then
      d=$home
    elif [ -n "$brew" ] && [ "$at" = "$brew/$t" ]; then
      d=$brew
    else
      fail "$t on PATH is $(show "$at"), not $home/$t, the proxy the install step put there${brew:+, nor $brew/$t, the Homebrew rustup on macOS}"
      continue
    fi
    where="$where${where:+, }$t in $d"
    case $'\n'"$dirs" in *$'\n'"$d"$'\n'*) ;; *) dirs="$dirs$d"$'\n' n=$((n + 1)) ;; esac
  done
  if [ "$n" -gt 1 ]; then
    fail "cargo, rustc, rustdoc and rustup on PATH are not all in one folder ($where): each is rustup's proxy in the same folder"
    return 0
  fi
  [ "$n" -eq 1 ] && [ -e "${dirs%$'\n'}/rustup" ] || return 0 # no rustup there: its own line, below
  d="${dirs%$'\n'}"
  PROXY_DIR=$d
  for t in cargo rustc rustdoc; do
    if [ -e "$d/$t" ] && ! is_proxy "$d" "$t"; then
      fail "$d/$t is not rustup's proxy: not the same file as $d/rustup${brew:+ (nor, there, the Homebrew wrapper for it)}, so it can run another toolchain than the one rustup names"
    fi
  done
}

# check_overrides: rustup holds no directory override.
check_overrides() {
  local out rc
  command -v rustup >/dev/null 2>&1 || return 0 # its own line, below
  out="$(rustup override list 2>/dev/null)" && rc=0 || rc=$?
  if [ "$rc" -ne 0 ]; then
    fail "rustup override list failed (exit $rc), so a directory override cannot be ruled out"
  elif [ "$out" != "no overrides" ]; then
    fail "rustup override list reports a directory override, not 'no overrides': '$(show "$(first_line "$out")")'; it outranks the install step's default for cargo run in or below that folder"
  fi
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
    if [ -n "$MSRV" ] && [ -n "$HOST" ] && [ -n "$RHOME" ]; then
      want="$RHOME/toolchains/$MSRV-$HOST/bin/$tool"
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

# check_config <file> [listed]: a cargo config there sets no key this step
# refuses; with "listed", find named the path, so it must exist. A path that
# does not exist is not marked seen, so the listing still reports one that a
# walk probed first.
check_config() {
  local f=$1 listed=${2:-} hits
  if [ ! -e "$f" ]; then
    if [ -n "$listed" ] && once "$f"; then
      fail "$(show "$f") is listed below $(show "$PWD") but does not exist (a broken link?), so what cargo reads there is unknown"
    fi
    return 0
  fi
  once "$f" || return 0
  if [ ! -f "$f" ] || [ ! -r "$f" ]; then
    fail "$(show "$f") is a cargo config this step cannot read as a file"
    return 0
  fi
  if ! hits="$(config_lines "$f")"; then
    fail "$(show "$f") is a cargo config this step cannot read"
    return 0
  fi
  if [ -n "$hits" ]; then
    fail "$(show "$f") (line $hits) names rustc, rustdoc, env or include, or holds a backslash: cargo reads this file, and it may set build.rustc, build.rustc-wrapper, build.rustc-workspace-wrapper, build.rustdoc, [env] or include"
  fi
}

# check_dot_cargo <folder/.cargo>: not a symbolic link.
check_dot_cargo() {
  once "$1" || return 0
  if [ -L "$1" ]; then
    fail "$(show "$1") is a symbolic link: cargo reads the config behind it, wherever it points"
  fi
}

check_toolchain_file() {
  once "$1" || return 0
  fail "$(show "$1") is a toolchain file: it outranks the install step's default for rustup and cargo at or below its folder"
}

# walk_from <absolute folder>: that folder and each one above it, up to /.
walk_from() {
  local d=$1 base t
  while [ "$d" != / ] && [ "${d%/}" != "$d" ]; do d="${d%/}"; done
  while :; do
    base="${d%/}"
    check_dot_cargo "$base/.cargo"
    check_config "$base/.cargo/config"
    check_config "$base/.cargo/config.toml"
    for t in rust-toolchain rust-toolchain.toml; do
      if [ -e "$base/$t" ]; then check_toolchain_file "$base/$t"; fi
    done
    if [ "$d" = / ]; then break; fi
    d="${d%/*}"
    if [ -z "$d" ]; then d=/; fi
  done
}

# walk_up <folder>: walk_from the folder as written (when absolute) and from
# its physical path (when it exists): cargo's own working directory is physical.
walk_up() {
  local phys
  case "$1" in /*) walk_from "$1" ;; esac
  if phys="$(cd -P -- "$1" 2>/dev/null && pwd -P)"; then walk_from "$phys"; fi
}

# check_below: every .cargo, cargo config and toolchain file below the working
# directory, links followed, names read NUL-separated. The listing ends with a
# find-rc=<status> record; errexit, which the listing inherits, is off there so
# that a failed find still writes it.
check_below() {
  local rec rc="" t p
  while IFS= read -r -d '' rec; do
    case "$rec" in
      find-rc=*)
        rc="${rec#find-rc=}"
        continue
        ;;
    esac
    t="${rec##*/}"
    p="$PWD/${rec#./}"
    shopt -s nocasematch
    if [[ $t == .cargo ]]; then
      shopt -u nocasematch
      check_dot_cargo "$p"
    elif [[ $t == rust-toolchain || $t == rust-toolchain.toml ]]; then
      shopt -u nocasematch
      check_toolchain_file "$p"
    else
      shopt -u nocasematch
      check_config "$p" listed
    fi
  done < <(
    set +e
    find -L . \( -name .git -o -name node_modules \) -prune -o \( -iname .cargo -o -iname rust-toolchain -o -iname rust-toolchain.toml -o -ipath '*/.cargo/config' -o -ipath '*/.cargo/config.toml' \) -print0 2>/dev/null
    printf 'find-rc=%s\0' "$?"
  )
  if [ "$rc" != 0 ]; then
    fail "the files below $(show "$PWD") could not be listed (find exit ${rc:-unknown}), so a .cargo/config or toolchain file there cannot be ruled out"
  fi
}

assert() {
  local leg="${1:-}"
  HOST="" MSRV="" RHOME="" LEG="" PROXY_DIR=""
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

  check_env
  check_values "$leg"

  local t
  if ! command -v rustup >/dev/null 2>&1; then
    fail "rustup is not on PATH, so the toolchain cargo resolves through it cannot be named"
  elif [ "$LEG" = msrv ] && ! RHOME="$(rustup show home 2>&1)"; then
    fail "rustup show home failed: $(first_line "$RHOME")"
    RHOME=""
  fi
  check_paths
  check_overrides
  for t in cargo rustc rustdoc; do check_tool "$t"; done

  walk_up "$PWD"
  check_config "${CARGO_HOME:-${HOME:-}/.cargo}/config"
  check_config "${CARGO_HOME:-${HOME:-}/.cargo}/config.toml"
  walk_up "${TMPDIR:-/tmp}"
  if [ -n "${RUNNER_TEMP:-}" ]; then walk_up "$RUNNER_TEMP"; fi
  check_below

  if [ "${#FAILS[@]}" -gt 0 ]; then
    for t in "${FAILS[@]}"; do echo "FAIL $t"; done
    echo "assert-rust-toolchain: ${#FAILS[@]} failure(s) on the $LEG leg: the toolchain that runs is not shown to be the pinned one"
    exit 1
  fi
  local what="release $STABLE_VERSION, rustc and rustdoc at ${STABLE_RUSTC_COMMIT:0:9}, cargo at ${STABLE_CARGO_COMMIT:0:9}"
  if [ "$LEG" = msrv ]; then what="release $MSRV.<patch> from $RHOME/toolchains/$MSRV-$HOST"; fi
  echo "assert-rust-toolchain: ok; $LEG leg: cargo, rustc and rustdoc on PATH and rustup's agree on $what, host $HOST; each tool is rustup's proxy in $PROXY_DIR; no rustup override; neither BASH_ENV nor ENV, and no RUST or CARGO name but $ENV_ALLOWED, is set, each allowed one at its source's value; no cargo config from $PWD, ${TMPDIR:-/tmp} or ${RUNNER_TEMP:-(no RUNNER_TEMP)} up, in ${CARGO_HOME:-${HOME:-}/.cargo} or below $PWD names rustc, rustdoc, env or include; no linked .cargo; no toolchain file"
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
# proxies (one program, linked under each tool's name, that acts by the name
# it is run as, as rustup's own does), a temporary folder, and a folder
# holding the other programs this script runs: find, cmp, uname (one that
# says Linux) and, for its first line, bash.
world() {
  local w=$1 h="$1/home" t
  mkdir -p "$w/repo/scripts" "$w/repo/rust" "$h/.cargo/bin" "$w/sys" "$w/tmp"
  cp "$SELF" "$w/repo/scripts/assert-rust-toolchain.sh"
  chmod +x "$w/repo/scripts/assert-rust-toolchain.sh"
  printf '[package]\nname = "planted"\nrust-version = "%s"\n' "$FAKE_MSRV" >"$w/repo/rust/Cargo.toml"
  fake_toolchain "$h" "$STABLE_VERSION-$FAKE_HOST" "$STABLE_VERSION" "$STABLE_RUSTC_COMMIT" "$STABLE_CARGO_COMMIT" "$FAKE_HOST"
  fake_toolchain "$h" "$FAKE_MSRV-$FAKE_HOST" "$FAKE_MSRV.1" "$OTHER_COMMIT" "$OTHER_COMMIT" "$FAKE_HOST"
  echo "$STABLE_VERSION-$FAKE_HOST" >"$h/.rustup/default"
  # rustup's `override list` prints the overrides file's lines, as rustup
  # prints one line per override, or its own `no overrides`.
  cat >"$h/.cargo/bin/rustup" <<EOF
#!/bin/sh
tc="\$RUSTUP_TOOLCHAIN"
[ -n "\$tc" ] || read -r tc <"$h/.rustup/default"
case "\${0##*/}" in
  cargo | rustc | rustdoc) exec "$h/.rustup/toolchains/\$tc/bin/\${0##*/}" "\$@" ;;
esac
case "\$1" in
  show) [ "\$2" = home ] && { echo "$h/.rustup"; exit 0; } ;;
  override) [ "\$2" = list ] && {
      if [ -s "$h/.rustup/overrides" ]; then
        while IFS= read -r l; do printf '%s\n' "\$l"; done <"$h/.rustup/overrides"
      else
        echo "no overrides"
      fi
      exit 0
    } ;;
  which) [ -x "$h/.rustup/toolchains/\$tc/bin/\$2" ] && { echo "$h/.rustup/toolchains/\$tc/bin/\$2"; exit 0; }
         echo "error: '\$2' is not installed for the toolchain '\$tc'" >&2; exit 1 ;;
esac
echo "fake rustup cannot: \$*" >&2
exit 1
EOF
  chmod +x "$h/.cargo/bin/rustup"
  for t in cargo rustc rustdoc; do ln "$h/.cargo/bin/rustup" "$h/.cargo/bin/$t"; done
  ln -s "$(command -v find)" "$w/sys/find"
  ln -s "$(command -v cmp)" "$w/sys/cmp"
  ln -s "$BASH" "$w/sys/bash"
  uname_says "$w" Linux
}

# uname_says <world> <system>: the world's uname reports that system.
uname_says() {
  printf '#!/bin/sh\necho %s\n' "$2" >"$1/sys/uname" && chmod +x "$1/sys/uname"
}

# edit_copy <world> <sed program> <line>: edit the world's copy of this
# script in place; fails unless the copy then holds that line.
edit_copy() {
  local f="$1/repo/scripts/assert-rust-toolchain.sh" line
  sed "$2" "$f" >"$1/edited" && cat "$1/edited" >"$f"
  while IFS= read -r line; do
    if [ "$line" = "$3" ]; then return 0; fi
  done <"$f"
  echo "selftest: the copy does not hold '$3' after the edit" >&2
  return 1
}

# brew_world <world>: Homebrew's rustup as it installs it, inside the world:
# in brew/bin a wrapper per tool that runs brew/libexec/bin/<tool>, a link to
# the rustup there (a copy of the world's); the copy's BREW_RUSTUP names
# brew/bin, which the plant puts first on PATH. uname still says Linux.
brew_world() {
  local w=$1 b="$1/brew" t
  mkdir -p "$b/bin" "$b/libexec/bin"
  cp "$w/home/.cargo/bin/rustup" "$b/libexec/bin/rustup"
  for t in cargo rustc rustdoc rustup; do
    if [ "$t" != rustup ]; then ln -s rustup "$b/libexec/bin/$t"; fi
    printf '#!/bin/bash\nRUSTUP_OVERRIDE_UNIX_FALLBACK_SETTINGS="%s" exec "%s"  "$@"\n' "$b/settings.toml" "$b/libexec/bin/$t" >"$b/bin/$t"
    chmod +x "$b/bin/$t"
  done
  edit_copy "$w" "s|^BREW_RUSTUP=.*|BREW_RUSTUP=$b/bin|" "BREW_RUSTUP=$b/bin"
}

# forwarder <file> <home> <tool>: a shim that hands -vV to the pinned
# toolchain's tool, so every report agrees, and runs the msrv toolchain's for
# anything else.
forwarder() {
  local tcs="$2/.rustup/toolchains"
  # shellcheck disable=SC2016 # the shim's own text
  printf '#!/bin/sh\ncase "$1" in -vV) exec "%s" "$@" ;; esac\nexec "%s" "$@"\n' \
    "$tcs/$STABLE_VERSION-$FAKE_HOST/bin/$3" "$tcs/$FAKE_MSRV-$FAKE_HOST/bin/$3" >"$1"
  chmod +x "$1"
}

# allow_in_copy <world> <name>: the world's copy accepts one more environment
# name; fails unless the copy's ENV_ALLOWED line now starts with it.
allow_in_copy() {
  local f="$1/repo/scripts/assert-rust-toolchain.sh" line
  sed "s/^ENV_ALLOWED=\"/ENV_ALLOWED=\"$2 /" "$f" >"$1/edited" && cat "$1/edited" >"$f"
  while IFS= read -r line; do
    case "$line" in "ENV_ALLOWED=\"$2 "*) return 0 ;; esac
  done <"$f"
  echo "selftest: the copy's ENV_ALLOWED does not start with $2 after the edit" >&2
  return 1
}

# run_in <world> <leg> [NAME=value ...]: the copy, run as a CI step would run it
# (by its name, so by its first line, under bash -p) but with nothing from
# this shell's environment; sets OUT and RC.
run_in() {
  local w=$1 leg=$2
  shift 2
  set +e
  OUT="$(cd "$w/repo" && env -i PATH="$w/home/.cargo/bin:$w/sys" HOME="$w/home" CARGO_HOME="$w/home/.cargo" \
    RUNNER_OS=Linux RUNNER_ARCH=X64 TMPDIR="$w/tmp" "$@" "$w/repo/scripts/assert-rust-toolchain.sh" ${leg:+"$leg"} 2>&1)"
  RC=$?
  set -e
}

contains() { case "$1" in *"$2"*) return 0 ;; esac; return 1; }

# Every plant, by name. plant() sets each one up in a fresh world, where every
# other check still passes, and names the line its own failure must print.
PLANTS="leg-unknown leg-missing leg-other-minor host-unknown host-unset
var-RUSTUP_TOOLCHAIN var-RUSTC var-RUSTC_WRAPPER-empty var-RUSTC_WORKSPACE_WRAPPER var-RUSTDOC
var-CARGO_BUILD_RUSTC var-CARGO_BUILD_RUSTC_WRAPPER var-CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER var-CARGO_BUILD_RUSTDOC
var-RUSTC_BOOTSTRAP var-CARGO_ALIAS_B var-CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER var-RUSTFLAGS
var-RUSTUP_HOME var-lowercase shell-BASH_ENV shell-ENV flags-allowed-Z flags-allowed-sysroot
no-rustup no-cargo cargo-vv-fails rustup-which-fails rustup-override rustup-override-list-fails
path-proxy-elsewhere path-rustup-elsewhere
startup-exits func-command func-compgen cargo-home-elsewhere value-CARGO_INCREMENTAL value-CARGO_TERM_COLOR value-RUST_LEG
homebrew-on-linux folders-mixed cargo-not-proxy homebrew-wrapper-elsewhere homebrew-libexec-not-proxy homebrew-wrappers-in-cargo-home
cargo-release cargo-commit cargo-host rustc-release rustc-commit rustc-commit-tail rustc-host rustdoc-release path-shim
config-here-rustc config-here-legacy-name config-above-legacy-name config-above-env config-cargo-home-wrapper
config-cargo-home-legacy-name config-below-legacy-name
config-below-env config-escaped-key config-include config-rustdoc config-not-a-file below-unlisted
config-tmpdir-ancestor config-tmpdir-physical-ancestor config-runner-temp-ancestor
dot-cargo-link-above dot-cargo-link-below below-linked-folder below-newline-name below-listed-missing below-listed-missing-here
toolchain-file-here toolchain-file-above toolchain-file-below-case toolchain-file-below-bare
msrv-release msrv-commit msrv-path msrv-host msrv-no-rust-version msrv-show-home-fails"

# plant <name> <world>: set up the named failure; sets LEG, EXTRA and NEEDLE.
plant() {
  local w=$2 h="$2/home"
  local tc="$h/.rustup/toolchains/$STABLE_VERSION-$FAKE_HOST/bin" here="$2/repo/.cargo"
  local mtc="$h/.rustup/toolchains/$FAKE_MSRV-$FAKE_HOST"
  local rustc_line='[build]\nrustc = "/x/c"\n'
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
    var-RUSTUP_HOME) EXTRA=("RUSTUP_HOME=$h/.rustup") NEEDLE="FAIL RUSTUP_HOME is set: a name starting RUST or CARGO that is not in ENV_ALLOWED" ;;
    var-lowercase)
      # cargo reads only upper case names; a lower case one is refused all the same.
      EXTRA=(cargo_build_rustc=planted) NEEDLE="FAIL cargo_build_rustc is set: a name starting RUST or CARGO that is not in ENV_ALLOWED"
      ;;
    var-*) EXTRA=("${1#var-}=planted") NEEDLE="FAIL ${1#var-} is set: a name starting RUST or CARGO that is not in ENV_ALLOWED" ;;
    startup-exits)
      # A startup file that prints the ok line for this script and exits: bash -p never reads it.
      # shellcheck disable=SC2016 # the startup file's own text
      printf 'case "$0" in *assert-rust-toolchain.sh) echo "assert-rust-toolchain: ok; stable leg"; exit 0 ;; esac\n' >"$w/startup"
      EXTRA=("BASH_ENV=$w/startup" RUSTC=/x/c) NEEDLE="FAIL BASH_ENV is set: a shell runs the file it names"
      ;;
    func-command)
      # Shims first on PATH, and an exported `command` that names the proxies: bash -p imports no function.
      mkdir -p "$w/shim"
      for t in cargo rustc rustdoc; do forwarder "$w/shim/$t" "$h" "$t"; done
      printf '#!/bin/sh\nexec "%s" "$@"\n' "$h/.cargo/bin/rustup" >"$w/shim/rustup" && chmod +x "$w/shim/rustup"
      # shellcheck disable=SC2016 # the function's own text
      EXTRA=("PATH=$w/shim:$h/.cargo/bin:$w/sys"
        'BASH_FUNC_command%%=() { if [ "$1" = -v ]; then case "$2" in cargo | rustc | rustdoc | rustup) echo "$CARGO_HOME/bin/$2"; return 0 ;; esac; fi; builtin command "$@"; }')
      NEEDLE="FAIL cargo on PATH is $w/shim/cargo, not $h/.cargo/bin/cargo"
      ;;
    func-compgen)
      # An exported `compgen` that hides one name from the scan of the environment.
      # shellcheck disable=SC2016 # the function's own text
      EXTRA=(RUSTC_BOOTSTRAP=1
        'BASH_FUNC_compgen%%=() { builtin compgen "$@" | { while IFS= read -r l; do [ "$l" = RUSTC_BOOTSTRAP ] || printf "%s\n" "$l"; done; }; }')
      NEEDLE="FAIL RUSTC_BOOTSTRAP is set: a name starting RUST or CARGO that is not in ENV_ALLOWED"
      ;;
    cargo-home-elsewhere)
      # A CARGO_HOME set before the install: its bin, first on PATH, holds shims that forward -vV.
      mkdir -p "$w/elsewhere/bin"
      for t in cargo rustc rustdoc; do forwarder "$w/elsewhere/bin/$t" "$h" "$t"; done
      printf '#!/bin/sh\nexec "%s" "$@"\n' "$h/.cargo/bin/rustup" >"$w/elsewhere/bin/rustup" && chmod +x "$w/elsewhere/bin/rustup"
      EXTRA=("CARGO_HOME=$w/elsewhere" "PATH=$w/elsewhere/bin:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL CARGO_HOME is '$w/elsewhere', not $h/.cargo"
      ;;
    value-CARGO_INCREMENTAL) EXTRA=(CARGO_INCREMENTAL=1) NEEDLE="FAIL CARGO_INCREMENTAL is '1', not 0" ;;
    value-CARGO_TERM_COLOR) EXTRA=(CARGO_TERM_COLOR=never) NEEDLE="FAIL CARGO_TERM_COLOR is 'never', not always" ;;
    value-RUST_LEG) EXTRA=(RUST_LEG=msrv) NEEDLE="FAIL RUST_LEG is 'msrv', not 'stable', the leg this step asserts" ;;
    homebrew-on-linux)
      brew_world "$w"
      EXTRA=("PATH=$w/brew/bin:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL cargo on PATH is $w/brew/bin/cargo, not $h/.cargo/bin/cargo, the proxy the install step put there"
      ;;
    folders-mixed)
      # macOS: cargo from Homebrew's rustup, the rest from CARGO_HOME.
      brew_world "$w" && uname_says "$w" Darwin && rm "$w/brew/bin/rustc" "$w/brew/bin/rustdoc" "$w/brew/bin/rustup"
      EXTRA=("PATH=$w/brew/bin:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL cargo, rustc, rustdoc and rustup on PATH are not all in one folder (cargo in $w/brew/bin, rustc in $h/.cargo/bin"
      ;;
    cargo-not-proxy)
      # cargo in CARGO_HOME's bin, but a shim, not rustup's proxy: every report agrees.
      rm "$h/.cargo/bin/cargo" && forwarder "$h/.cargo/bin/cargo" "$h" cargo
      NEEDLE="FAIL $h/.cargo/bin/cargo is not rustup's proxy"
      ;;
    homebrew-wrapper-elsewhere)
      # macOS: Homebrew's cargo wrapper runs a shim, not the program rustup's wrapper runs.
      brew_world "$w" && uname_says "$w" Darwin && mkdir -p "$w/shim" && forwarder "$w/shim/cargo" "$h" cargo
      printf '#!/bin/bash\nRUSTUP_OVERRIDE_UNIX_FALLBACK_SETTINGS="%s" exec "%s"  "$@"\n' "$w/brew/settings.toml" "$w/shim/cargo" >"$w/brew/bin/cargo"
      EXTRA=("PATH=$w/brew/bin:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL $w/brew/bin/cargo is not rustup's proxy"
      ;;
    homebrew-libexec-not-proxy)
      # macOS: the wrapper's text is right, but the program it runs is a shim, not rustup.
      brew_world "$w" && uname_says "$w" Darwin && rm "$w/brew/libexec/bin/cargo" && forwarder "$w/brew/libexec/bin/cargo" "$h" cargo
      EXTRA=("PATH=$w/brew/bin:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL $w/brew/bin/cargo is not rustup's proxy"
      ;;
    homebrew-wrappers-in-cargo-home)
      # macOS: Homebrew's wrapper form, but in CARGO_HOME's bin, where only rustup's own proxies count.
      brew_world "$w" && uname_says "$w" Darwin
      for t in cargo rustc rustdoc rustup; do rm "$h/.cargo/bin/$t" && cp "$w/brew/bin/$t" "$h/.cargo/bin/$t"; done
      NEEDLE="FAIL $h/.cargo/bin/cargo is not rustup's proxy"
      ;;
    shell-*)
      printf ':\n' >"$w/startup"
      EXTRA=("${1#shell-}=$w/startup") NEEDLE="FAIL ${1#shell-} is set: a shell runs the file it names"
      ;;
    flags-allowed-Z)
      allow_in_copy "$w" RUSTFLAGS
      EXTRA=("RUSTFLAGS=-C opt-level=1 -Zcodegen-backend=/x/b.so") NEEDLE="FAIL RUSTFLAGS holds -Z or --sysroot"
      ;;
    flags-allowed-sysroot)
      allow_in_copy "$w" CARGO_ENCODED_RUSTFLAGS
      EXTRA=("CARGO_ENCODED_RUSTFLAGS=-C"$'\x1f'"opt-level=1"$'\x1f'"--sysroot=/x/s") NEEDLE="FAIL CARGO_ENCODED_RUSTFLAGS holds -Z or --sysroot"
      ;;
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
    rustup-override)
      # `rustup override set nightly --path rust` in an earlier step: the
      # assertion runs at the root, where no override applies.
      printf '%s\tnightly-%s\n' "$w/repo/rust" "$FAKE_HOST" >"$h/.rustup/overrides"
      NEEDLE="FAIL rustup override list reports a directory override, not 'no overrides': '$w/repo/rust"$'\t'"nightly-$FAKE_HOST'"
      ;;
    rustup-override-list-fails)
      sed 's/override) \[/override) false \&\& [/' "$h/.cargo/bin/rustup" >"$w/rustup"
      cat "$w/rustup" >"$h/.cargo/bin/rustup"
      NEEDLE="FAIL rustup override list failed (exit 1)"
      ;;
    path-proxy-elsewhere)
      # The same proxy, run from another folder: every report agrees, only the path differs.
      mkdir -p "$w/shim" && printf '#!/bin/sh\nexec "%s" "$@"\n' "$h/.cargo/bin/cargo" >"$w/shim/cargo" && chmod +x "$w/shim/cargo"
      EXTRA=("PATH=$w/shim:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL cargo on PATH is $w/shim/cargo, not $h/.cargo/bin/cargo"
      ;;
    path-rustup-elsewhere)
      mkdir -p "$w/shim" && printf '#!/bin/sh\nexec "%s" "$@"\n' "$h/.cargo/bin/rustup" >"$w/shim/rustup" && chmod +x "$w/shim/rustup"
      EXTRA=("PATH=$w/shim:$h/.cargo/bin:$w/sys")
      NEEDLE="FAIL rustup on PATH is $w/shim/rustup, not $h/.cargo/bin/rustup"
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
      mkdir -p "$here" && printf '%b' "$rustc_line" >"$here/config.toml"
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
    config-cargo-home-legacy-name)
      printf '[build]\nrustc-wrapper = "/x/w"\n' >"$h/.cargo/config"
      NEEDLE="FAIL $h/.cargo/config (line 2) names rustc"
      ;;
    config-below-legacy-name)
      mkdir -p "$w/repo/rust/.cargo" && printf 'build.rustc = "/x/c"\n' >"$w/repo/rust/.cargo/config"
      NEEDLE="FAIL $w/repo/rust/.cargo/config (line 1) names rustc"
      ;;
    config-not-a-file)
      mkdir -p "$here/config.toml"
      NEEDLE="FAIL $here/config.toml is a cargo config this step cannot read as a file"
      ;;
    below-unlisted)
      rm "$w/sys/find" && printf '#!/bin/sh\necho "find: planted" >&2\nexit 1\n' >"$w/sys/find" && chmod +x "$w/sys/find"
      NEEDLE="FAIL the files below $w/repo could not be listed (find exit 1)"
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
    config-tmpdir-ancestor)
      # cargo run in a folder below TMPDIR reads this config; the working directory's walk never passes it.
      mkdir -p "$w/tmp/.cargo" "$w/tmp/build" && printf '%b' "$rustc_line" >"$w/tmp/.cargo/config.toml"
      EXTRA=("TMPDIR=$w/tmp/build")
      NEEDLE="FAIL $w/tmp/.cargo/config.toml (line 2) names rustc"
      ;;
    config-tmpdir-physical-ancestor)
      # TMPDIR is a link; the config is above the folder it points to, which is where cargo runs.
      mkdir -p "$w/real/tmp" "$w/real/.cargo" && printf '%b' "$rustc_line" >"$w/real/.cargo/config.toml"
      ln -s real/tmp "$w/tmplink"
      EXTRA=("TMPDIR=$w/tmplink")
      NEEDLE="FAIL $w/real/.cargo/config.toml (line 2) names rustc"
      ;;
    config-runner-temp-ancestor)
      mkdir -p "$w/runner-temp/x" "$w/runner-temp/.cargo" && printf '%b' "$rustc_line" >"$w/runner-temp/.cargo/config.toml"
      EXTRA=("RUNNER_TEMP=$w/runner-temp/x")
      NEEDLE="FAIL $w/runner-temp/.cargo/config.toml (line 2) names rustc"
      ;;
    dot-cargo-link-above)
      # A harmless config behind the link: only the link itself is refused.
      mkdir -p "$w/cfg" && printf '[net]\nretry = 2\n' >"$w/cfg/config.toml" && ln -s cfg "$w/.cargo"
      NEEDLE="FAIL $w/.cargo is a symbolic link"
      ;;
    dot-cargo-link-below)
      mkdir -p "$w/cfg" && printf '[net]\nretry = 2\n' >"$w/cfg/config.toml" && ln -s ../../cfg "$w/repo/rust/.cargo"
      NEEDLE="FAIL $w/repo/rust/.cargo is a symbolic link"
      ;;
    below-linked-folder)
      # A linked folder (not a linked .cargo): find reaches its config only by following links.
      mkdir -p "$w/elsewhere/.cargo" && printf '%b' "$rustc_line" >"$w/elsewhere/.cargo/config.toml"
      ln -s ../elsewhere "$w/repo/linked"
      NEEDLE="FAIL $w/repo/linked/.cargo/config.toml (line 2) names rustc"
      ;;
    below-newline-name)
      mkdir -p "$w/repo/a"$'\n'"b/.cargo" && printf '%b' "$rustc_line" >"$w/repo/a"$'\n'"b/.cargo/config.toml"
      NEEDLE="FAIL $w/repo/a\\nb/.cargo/config.toml (line 2) names rustc"
      ;;
    below-listed-missing)
      mkdir -p "$w/repo/rust/.cargo" && ln -s nowhere "$w/repo/rust/.cargo/config.toml"
      NEEDLE="FAIL $w/repo/rust/.cargo/config.toml is listed below $w/repo but does not exist"
      ;;
    below-listed-missing-here)
      # In the working directory itself, which the walk up probes before the listing names it.
      mkdir -p "$here" && ln -s nowhere "$here/config.toml"
      NEEDLE="FAIL $here/config.toml is listed below $w/repo but does not exist"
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
    toolchain-file-below-bare)
      echo nightly >"$w/repo/rust/rust-toolchain"
      NEEDLE="FAIL $w/repo/rust/rust-toolchain is a toolchain file"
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
    msrv-host)
      # The msrv toolchain's folder names the runner's host, but its tools report another.
      fake_toolchain "$h" "$FAKE_MSRV-$FAKE_HOST" "$FAKE_MSRV.1" "$OTHER_COMMIT" "$OTHER_COMMIT" aarch64-unknown-linux-gnu
      NEEDLE="FAIL cargo ($mtc/bin/cargo) reports host 'aarch64-unknown-linux-gnu', not $FAKE_HOST"
      ;;
    msrv-no-rust-version)
      printf '[package]\nname = "planted"\n# rust-version = "%s"\n' "$FAKE_MSRV" >"$w/repo/rust/Cargo.toml"
      NEEDLE="FAIL rust/Cargo.toml has no rust-version"
      ;;
    msrv-show-home-fails)
      sed 's/show) \[/show) false \&\& [/' "$h/.cargo/bin/rustup" >"$w/rustup"
      cat "$w/rustup" >"$h/.cargo/bin/rustup"
      NEEDLE="FAIL rustup show home failed: fake rustup cannot: show home"
      ;;
    *)
      echo "selftest: no plant named $1" >&2
      return 1
      ;;
  esac
}

# The controls: each must pass, with the ok line and no FAIL line.
CONTROLS="stable msrv rust-version-leg config-without-refused-keys install-action-env allowed-flags-without-Z homebrew-on-macos"

selftest() {
  local tmp w name bad=0 n=0 control_out="" line hit want
  local -a cextra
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

  local controls=0
  for name in $CONTROLS; do
    controls=$((controls + 1))
    w="$tmp/control-$name"
    world "$w"
    LEG=stable
    cextra=()
    case "$name" in
      msrv) LEG=msrv && echo "$FAKE_MSRV-$FAKE_HOST" >"$w/home/.rustup/default" ;;
      rust-version-leg) LEG=$FAKE_MSRV && echo "$FAKE_MSRV-$FAKE_HOST" >"$w/home/.rustup/default" ;;
      config-without-refused-keys)
        mkdir -p "$w/repo/.cargo" "$w/repo/rust/.cargo" "$w/tmp/.cargo"
        printf '[net]\nretry = 2\n# environment-free\n' >"$w/repo/.cargo/config.toml"
        printf '[term]\ncolor = "never"\n' >"$w/repo/rust/.cargo/config.toml"
        printf '[net]\nretry = 3\n' >"$w/tmp/.cargo/config.toml"
        ;;
      # What dtolnay/rust-toolchain leaves in GITHUB_ENV, and a matrix leg's RUST_LEG.
      install-action-env) cextra=("CARGO_INCREMENTAL=0" "CARGO_TERM_COLOR=always" "RUST_LEG=stable" "RUNNER_TEMP=$w/tmp") ;;
      allowed-flags-without-Z)
        allow_in_copy "$w" RUSTFLAGS
        cextra=("RUSTFLAGS=-D warnings -C debuginfo=0")
        ;;
      # Homebrew's rustup first on PATH, as macos-latest has it (the host triple stays the world's).
      homebrew-on-macos)
        brew_world "$w" && uname_says "$w" Darwin
        cextra=("PATH=$w/brew/bin:$w/home/.cargo/bin:$w/sys")
        ;;
    esac
    run_in "$w" "$LEG" ${cextra[@]+"${cextra[@]}"}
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
    if ! plant "$name" "$w"; then
      echo "selftest FAIL: the plant '$name' could not be set up"
      bad=$((bad + 1))
      continue
    fi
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
    echo "assert-rust-toolchain selftest: $bad of $((n + controls + AUDIT_N)) cases wrong"
    return 1
  fi
  echo "assert-rust-toolchain selftest: all $n planted failures refused, each with its own line; the $controls controls ($CONTROLS) pass; $AUDIT_N cargo-audit cases, controls included, give the verdict planted"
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
  # The script runs by its name, so by its first line, with the selftest's own bash first on PATH.
  mkdir -p "$tmp/audit-sys"
  cp "$SELF" "$tmp/audit-sys/assert-rust-toolchain.sh" && chmod +x "$tmp/audit-sys/assert-rust-toolchain.sh"
  ln -s "$BASH" "$tmp/audit-sys/bash"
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
    out="$(env -i PATH="$tmp/audit-sys:/usr/bin:/bin" HOME="$w/home" "$tmp/audit-sys/assert-rust-toolchain.sh" --cargo-audit "$want" 2>&1)"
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
