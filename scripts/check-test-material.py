#!/usr/bin/env python3
r"""scripts/check-test-material.py — no fixture key and no test-channel switch in
any package this repository publishes, read from the built packages themselves.

    scripts/check-test-material.py --wheel W --sdist S --npm T --crate C --go go
                                     every format, one census, one verdict
    scripts/check-test-material.py --only wheel --wheel W [--only sdist --sdist S]
                                     the named formats only (the release workflows)
    scripts/check-test-material.py --source
                                     the source rules (SOURCE RULES), no package
    scripts/check-test-material.py --selftest
                                     every guard planted on synthetic packages,
                                     offline, and each guard deleted in turn
    scripts/check-test-material.py --ci-plants --wheel W --sdist S --npm T --crate C --go go
                                     each test key, half and seed, and the known
                                     answer, planted into a copy of each REAL
                                     package, and a switch into a copy of go/:
                                     each must be named where its control passes
    scripts/check-test-material.py --write-status SHA
    scripts/check-test-material.py --gate --job-result packages=R --status REC --sha SHA
                                     the packages job's status record, and the
                                     required check's reading of it (THE GATE)

    --sums FILE   with a package check: write the sha256 of each package file,
                  computed over the bytes the check read, in sha256sum's format

The script is Python standard library only. It needs `go` on PATH for the Go
format and for the selftest.

WHAT THE CHECK IS FOR. It catches these accidents before a package reaches a
registry:

  - a renderer, or a hand edit, writing a fixture key (a test key or an
    untrusted one, of any length) into a shipped file, in any encoding below;
  - a test module, helper or key table moved or copied into shipped code: into
    a package's files, or for Go into a file a consumer's build compiles;
  - a packaging change that starts shipping test files: an sdist without its
    allowlist, a crate `include` widened, npm `files` or the TypeScript build
    taking `test/`;
  - a test-channel switch, a test hook or a test-runner gate re-added under a
    known name (SWITCHES), or any `…ForTests`/`…_for_tests` name that is not on
    its binding's closed allowlist (HOOK_ALLOWLIST);
  - a shipped Python module that imports `active` from `_channel` by name, or
    keeps a reference to `_channel.active`, which the tests' channel patch
    cannot then reach;
  - a private key file packaged, matched by its name;
  - in the release workflows, a published file that differs from the one this
    check read.

Not covered:

  - a deliberate edit of this script, its lists, its key floor, its allowlist
    or the workflow steps that run it: that is the pull request process's job,
    and scripts/ and .github/ are protected paths;
  - a channel switch with no seam-shaped name, such as a new environment
    variable read in shipped code: each binding's run-time default-trust test
    covers the trust its channels use;
  - a Go build with `-tags chtypes_testseams`, which is a deliberate opt-in
    (every selector behind it still refuses outside a test binary);
  - Go `_test.go` files and `testdata/` in the module zip, which the Go
    toolchain never compiles into a consumer's build (a `testdata/` package
    that shipped code imports is read);
  - a `.go` file whose one `//go:build` line is exactly `ignore`, which the
    toolchain never builds (a listing that sets the tag `ignore` is REFUSED);
  - encodings outside ENCODINGS: UTF-16, XOR or other obfuscation, a key split
    across files, data compressed inside another format (a PNG, a PDF stream);
  - a decimal key array with a number between its elements, such as one inside
    a comment there, which is read as one more element;
  - `active` reached by `getattr`, through `importlib`, or through a module
    re-exporting it under another name;
  - the bytes of a fixture PRIVATE key inside a file of another name: this
    script never opens a private key, so it does not know them;
  - run-time behavior, such as which keys a channel trusts.

THE PACKAGES, and what "shipped" means for each:

  wheel  every member of the .whl (a zip): pip installs all of them.
  sdist  every member of the .tar.gz: anyone building from it receives them.
  npm    every member of the `pnpm pack` tarball (`package/…`): the registry
         serves exactly that tarball.
  crate  every member of the `cargo package` .crate: crates.io serves exactly
         that file, and docs.rs builds from it.
  go     Go has no package file: the module zip is the whole go/ tree, test
         source included by design, and the Go toolchain compiles only part of
         it. So shipped means what a consumer's build can compile, the union
         of:
           - every file `go list -e -mod=readonly -deps ./...` names (Go, C,
             header, assembly, syso and embedded files) for the module's own
             packages, and for the packages they import of a nested module:
             a module replaced by a folder (a `replace` with no version),
             whatever its path, or one whose path lies under the module's
             path less its major-version suffix (`/v2`), the path a consumer
             fetches a module in a folder of go/ by; on every port `go tool
             dist list` names, each with no tag and with `chtypes_linked`,
             cgo on. A consumer ignores a `replace`: it fetches a module
             under that path from go/<the rest of its path> in the published
             module, so one a `replace` points at any other folder (compared
             by realpath) is REFUSED. The go command runs with
             `-mod=readonly`, GOFLAGS cleared, GOWORK=off and GOENV=off, so
             no vendor/ folder, workspace or `go env -w` settings file
             changes what is listed.
             So a file only one port compiles is read, and with it what only
             that file embeds or imports, from a `_…` or `testdata/` folder
             too. A port that does not list
             cleanly (a package it needs has no file for that port) is one a
             consumer's build cannot compile the module for: the census
             counts it, and what it did list is read. The floor, linux/amd64,
             linux/arm64 and darwin/arm64, must list cleanly, the port
             listing must name at least GO_PORT_COUNT_FLOOR ports, and a
             nested module's files must lie inside go/, or the run is
             REFUSED;
           - go.mod;
           - every other non-test source file (GO_SOURCE_EXTS) found by
             walking go/ the way `./...` does (testdata/, folders starting
             with `_` or `.`, and nested modules skipped), and every one
             directly in the folder of a package any listing names, inside
             go/, wherever that folder is (a `_…` or testdata/ folder, a
             nested module), so a file only another build configuration
             compiles (a tag of the consumer's own, cgo off, `-race`) is read
             too. Such a `.go` file FAILs by name as well: what it embeds or
             imports is never listed, so the check cannot read it. A file no
             consumer compiles belongs under testdata/ or a folder starting
             with `_`, in a package no listed package imports. Exempt, not
             read and named in the census: a `.go` file whose one
             `//go:build` line is exactly `ignore`, Go's documented
             convention for a file no build compiles, which the toolchain
             never builds (no listing here sets the tag, or the run is
             REFUSED);
           - every file the floor's `chtypes_testseams` listing compiles that
             no untagged listing does and that is not a test seam, wherever
             it lies;
         less the test seams: the files the listing compiles only when
         `chtypes_testseams` is set AND whose own `//go:build` line requires
         it (the tag alone, or a conjunction `&&` with it as a term), so they
         compile on no platform without the tag. A file the tag merely
         enables (`chtypes_testseams || windows`) is read like any other. The
         tag control: at least one such file must exist, and the listing must
         place every one of them outside every untagged build, or the run is
         REFUSED. Every file a census line names as read must have been
         read, or the run is REFUSED.

Every member is read as bytes; nothing is parsed as a language except a
shipped `.py` file for the import rule (Python's own `ast`; a file it cannot
parse is REFUSED). A member that is itself an archive (zip, gzip, tar) is also
opened, one level deep; an archive inside that, or a member compressed in a
format this script does not open (bzip2, xz, zstd, lz4, 7z, rar, lzip, compress,
lzo, or a zip method the standard library lacks), is REFUSED, never skipped.

THE KEY SET. Every file under tests/fixtures named `public.hex` or
`key.pub.hex`, found by name and decoded (lowercase hex only), plus
spec/fetch-v1/constants.json `test_keys[]`: each entry's `public_key_hex` or
`ed25519_hex`, exactly one of them. A key is class `test` when constants.json
lists it, else `untrusted`. A 1,984-byte key is an ML-DSA-65 key followed by an
Ed25519 key, and each half is searched for as a key of its own, because code
that verifies with it holds the halves apart. Such a key is no secret: the
README.md beside its file states the sentence each half's seed is the sha256
of, so the two seeds are in the set too (class `seed`), and the sentence, up to
the half's name, is searched for as text; a composite key file whose README
states none is REFUSED. The keys of the cases tests/fixtures/signature-v2/cases.json
says verify are in the set as `untrusted`. Keys are printed by their key
id (the first 16 hex digits of sha256 over the key's bytes), never whole.
Below KEY_FILES_FLOOR files or DISTINCT_KEYS_FLOOR distinct keys the run is
REFUSED, so a moved fixture folder fails loudly instead of passing on an empty
set. Release and staging keys are never in the set: they must ship.

THE KNOWN ANSWER. Each composite algorithm's known answer
(`signature_algorithms.*.known_answer` in constants.json) ships in the
constants, because a binding checks itself with it. Anybody can hold its
private key, so its public key may stand there and nowhere else: once in each
file ANSWER_PLACES names, as the literal of the constant whose name ends in
KNOWN_ANSWER_PUBLIC_KEY_HEX. With that one literal taken out, the key, each
half and the key id of each are searched for in every member, in every encoding
below, and a find is an `answer` hit. Like the bytes of any key, it is found
where it is written, not where the constant is used by its name.

ENCODINGS, per key K, in every member:

  hex                 hex(K), any case
  hex-digits-in-order hex(K) among the member's hex digits read in order, every
                      other character dropped: a chunked literal, a separator,
                      a split line
  0x-bytes            K among the bytes of the member's `0x..` and `\x..`
                      tokens, read in order
  decimal-bytes       K among the member's decimal integers 0-255 read in
                      order, whatever separates them (commas, whitespace alone
                      as Go's `%v` prints, a line break, a comment inside an
                      array), each with or without a Rust `u8`/`_u8` suffix;
                      a sentence's closing period does not end a run, a number
                      inside a word or a dotted number (`1.5`) is not read,
                      and a value over 255 splits the run
  base64, base64url   for each byte alignment of K inside a larger blob, the
                      run of characters that depends on K alone (so padded,
                      unpadded, PEM, SPKI and JWK forms are all found)
  base64-in-order     the same runs among the member's base64 characters read
                      in order (a wrapped line, a split literal)
  raw                 the bytes of K
  keyid               K's key id, any case
  keyid-in-order      K's key id among the member's hex digits read in order

NAMES.

  name    a member named `private*`, `*.pem` or `*.key`, in any case, is a hit
          by its name and is never read; the same for a link's target.
  switch  SWITCHES, the closed list per binding: the test-channel switches,
          the gated hooks, the test-runner gates and the test-key table names.
          Matched as whole words, case-sensitive, comments included. The union
          applies to every package, so one binding's name is caught in any.
  hook    any other identifier that contains `ForTest` (`ForTests`,
          `ForTesting`, `…ForTestsOnly`) or `_for_test` in any case
          (`_for_tests`, `_FOR_TESTS`, `…_for_tests_only`), anywhere in it,
          and is not on its own binding's HOOK_ALLOWLIST. Each allowed
          hook carries the reason it stays and the file:line that shows it
          touches no trust, channel, revocation or verification path; a hook
          that touches one moves out of the package instead. Every package
          check reads each row: it needs a reason, and an anchor `path:a` or
          `path:a-b` of at most 40 lines (any prose may follow) naming a
          file under the repository root that names the hook on lines a..b,
          or the run is REFUSED, naming the row.
  import  in a shipped `.py` or `.pyi` file: `from …_channel import active` in
          any form (aliased, parenthesized, several names, `*`), and any
          `_channel.active` that is not called on the spot, the module bound
          under any name.

VERDICT. A census header lists the keys by id and class, then one census line
per package (format, file name, sha256, file count, hits), and one `HIT` line
per finding:

  HIT <format>:<package> <member>:<line> <key|answer|sentence|switch|hook|import|name> <what> <key id or ->

  exit 0  VERDICT: PASS      every requested format read, every package over 0
                             files, the key floor met, the Go tag control
                             proven, and no hit
  exit 1  VERDICT: FAIL      any hit (a refusal is printed too, but a hit is a
                             finding and decides the verdict)
  exit 2  VERDICT: REFUSED   no hit, but a missing, unreadable, empty or
                             unknown package, a key set below its floor or
                             malformed, a hook allowlist row without its
                             reason or a true anchor, a Go floor port that
                             does not list cleanly, a port listing below its
                             floor, a nested module's file outside go/, a
                             nested module replaced by a folder other than
                             the one a consumer fetches it from, a
                             Go listing that sets the tag `ignore`, a
                             census line naming a file not read, a failed
                             tag control, or a usage error

The last line is always the verdict, and the exit status always matches it.
An unexpected error is REFUSED, with its traceback.

SOURCE RULES (`--source`), the same exit contract:

  - no Go `_test.go` file has a build constraint naming chtypes_testseams: a
    tagged test file would be skipped silently by an untagged run, where today
    an untagged run of a test that uses a seam fails to compile, loudly;
  - each generated test-only output (TEST_ONLY_OUTPUTS) exists, and sits on no
    path a package ships, by each format's own packaging configuration: the
    wheel's `src/`, the sdist's `only-include`, npm `files` and the TypeScript
    sources, the crate's `include`, and Go's non-test files. A configuration
    this script cannot read is taken as shipping the path.

THE GATE. The `packages` job in ci.yml is not a required check itself. Its
last step runs only when every step before it passed, and writes a status
record (`--write-status`) naming the commit. The required `checks` job runs
after it whatever its result (`if: always()`), and its gate step
(`--gate`) passes only on the job result `success` AND a record that names
this commit: a missing record (the job failed, was canceled or was skipped),
a record for another commit, or a malformed one is FAIL. A plain `needs:`
would not do, because a required job skipped after its dependency failed reads
as passing.

SELFTEST. On a fabricated repository root with its own keys (three classes
and one 1,984-byte key) and synthetic packages of every format: a control that
passes; a key plant, a switch plant and an empty package per format; a plant
per key class, per encoding and per name rule; nested archives, an archive two
levels deep and a member compressed with xz; every hook and import rule form;
each hook allowlist row rule; Go's untagged, linked-only, darwin-only and
windows-only files, a file only darwin embeds, a windows-only package, what
only a windows file embeds or imports (from `_fixtures/` and `testdata/`), a
file only a tag of its own compiles, a port that does not list cleanly and
one where a single package cannot load, a nested module imported from inside
and from outside the tree, a `/v2` module's nested module replaced by its
folder, by a link to it and by a clean copy elsewhere, a module at another
path replaced by a folder inside and outside the tree, a module under the
module's path from the module cache, a vendor/ folder holding a clean copy of
a nested module, a settings file (GOENV) setting GOFLAGS, the folders the
walk skips, a file only a race build
compiles in a `_fixtures` package a shipped file imports, a file whose
constraint is exactly `ignore` and forms that are not, a file the seams tag
merely enables and a `_fixtures` package only it imports, tagged files that
must pass and a missing seams file; every refusal path (a tar member that is
neither a file, a folder nor a link, a zip member the reader cannot
decompress, a Go file outside the module, a floor port that does not list
cleanly, a port listing below its floor, a listing that sets the tag
`ignore`, a census line naming a file not read, a package given outside
`--only`, a gate `--sha` that is not a commit, a key file that is a link, a
CI plant that changed nothing, a decimal run split by a value over 255); the
source rules; the gate; the CI plants; and `--sums`. Each plant must change
its target (its package's sha256 differs from the control's, the needle is in
the planted bytes and not in the control's) and flip the verdict. Then every guard is deleted in turn and at
least one of its plants must go red. Last, the script runs itself as CI runs
it, on a control, a plant and an empty package, and its exit status and last
line must agree.
"""

from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import traceback
import zipfile
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11: the source rules refuse instead
    tomllib = None  # type: ignore[assignment]

# The repository root, from this script's own path as it was run (never
# resolved through a link).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FORMATS = ("wheel", "sdist", "npm", "crate", "go")
BINDING = {"wheel": "python", "sdist": "python", "npm": "ts", "crate": "rust", "go": "go"}

KEY_DIR = os.path.join("tests", "fixtures")
KEY_FILE_NAMES = ("public.hex", "key.pub.hex")
CONSTANTS = os.path.join("spec", "fetch-v1", "constants.json")
# Measured on the tree this script was written against: 5 key files, 3
# distinct keys (one test key, two untrusted ones).
KEY_FILES_FLOOR = 5
DISTINCT_KEYS_FLOOR = 3
# A composite MLDSA65-Ed25519-SHA512 public key, and where its Ed25519 half starts.
COMPOSITE_KEY_BYTES = 1984
COMPOSITE_ED25519_AT = 1952
# The members of a `test_keys` entry that may hold its key.
TEST_KEY_MEMBERS = ("public_key_hex", "ed25519_hex")

# A name that says private key. Matched on the base name, in any case, and
# never opened.
# The published vectors of the composite algorithm; the keys of the ones that verify.
VECTORS = os.path.join("tests", "fixtures", "signature-v2", "cases.json")
# The sentence a composite key's README gives for its ML-DSA-65 seed; the
# Ed25519 seed's is the same with that ending.
SENTENCE = re.compile(r"`([^`\n]+ never a trusted key: [^`\n]+), ML-DSA-65`")
# Where each package holds the known answer's public key: the end of the
# member's name, and its constant's literal (split over lines in Python).
ANSWER_PLACES = {
    "wheel": ("chtypes/_ocifetch/_constants.py",),
    "sdist": ("/src/chtypes/_ocifetch/_constants.py",),
    "npm": ("/dist/ocifetch/constants.gen.js", "/dist/ocifetch/constants.gen.d.ts"),
    "crate": ("/src/ocifetch/constants.rs",),
    "go": ("internal/ocifetch/constants_gen.go",),
}
ANSWER_LITERAL = re.compile(rb"KNOWN_?ANSWER_?PUBLIC_?KEY_?HEX\b[^\"'`\n]{0,40}\n?\s*"
                            rb"([\"'`][0-9a-f]+[\"'`](?:\s+[\"'`][0-9a-f]+[\"'`])*)", re.IGNORECASE)

PRIVATE_NAME = re.compile(r"^(?:private.*|.*\.pem|.*\.key)$", re.IGNORECASE)

# The closed list, per binding: the test-channel switches, the gated hooks, the
# test-runner gates and the test-key table names, as they stood in shipped
# code before they moved out of it.
SWITCHES: dict[str, tuple[str, ...]] = {
    "go": (
        # switches
        "UseFetchV1ForTests", "UseProdV2ForTests", "AllowOverridesForTests",
        "UseOwnFingerprintForTests", "UseDevChannelForTests", "UseSignatureAlgorithmForTests",
        # gated hook
        "ResetRevocationMemoForTests",
        # gates
        "testOnly", "testing.Testing",
        # test-key table
        "TestKeys", "TestKey",
    ),
    "python": (
        "use_fetch_v1_for_tests", "use_prod_v2_for_tests", "allow_overrides_for_tests",
        "use_own_fingerprint_for_tests", "use_dev_channel_for_tests", "use_signature_algorithm_for_tests",
        "reset_revocation_memo_for_tests", "reset_memo_for_tests",
        "_forget_warnings_for_tests", "_restore_warnings_for_tests", "fixture_trusted_keys",
        "_test_only", "PYTEST_CURRENT_TEST", "_pytest",
        "TEST_KEYS",
    ),
    "ts": (
        "useFetchV1ForTests", "useProdV2ForTests", "allowOverridesForTests",
        "useOwnFingerprintForTests", "useDevChannelForTests", "useSignatureAlgorithmForTests",
        "captureIgnoredForTests", "resetRevocationMemoForTests", "setRevocationCheckDeadlineForTests",
        "testOnly", "inTestRunner", "VITEST_WORKER_ID", "VITEST",
        "TEST_KEYS",
    ),
    "rust": (
        "use_fetch_v1_for_tests", "use_prod_v2_for_tests", "allow_overrides_for_tests",
        "use_own_fingerprint_for_tests", "use_dev_channel_for_tests", "use_signature_algorithm_for_tests",
        "ChannelGuard", "TEST_CHANNEL",
        "TEST_KEYS", "TestKey",
    ),
}

# The ungated test hooks that stay in shipped code, per binding: (why it
# stays, the file:line that shows it touches no trust, channel, revocation or
# verification path). Not listed, so they must move: Go's
# ResetRevocationMemoForTests, Python's memo and warnings resets, TypeScript's
# captureIgnoredForTests, resetRevocationMemoForTests and
# setRevocationCheckDeadlineForTests, and Rust's reset_revocation_memo_for_tests
# (rust/src/ocifetch/revocation.rs:794-799 clears the revocation memo) and
# DEADLINE_FOR_TESTS (revocation.rs:807-823 shortens the revocation check's
# deadline in check_deadline): each touches the revocation path or a channel.
HOOK_ALLOWLIST: dict[str, dict[str, tuple[str, str]]] = {
    "go": {},
    "python": {
        "_reset_for_tests": (
            "forgets the process setup record (image zone, default settings) and its latch",
            "python/src/chtypes/_setup.py:144-151 (assigns _state, _latched, _replaceable only)"),
    },
    "ts": {
        "resetSetupForTests": (
            "forgets the process setup record (image zone, default settings), its latch and unlock",
            "ts/src/setup.ts:112-116 (assigns recorded, latched, replaceable only)"),
        "onFetchWaitForTests": (
            "an observer called with the request when a caller starts waiting on a fetch already started",
            "ts/src/registry.ts:192-193 (a WeakMap of callbacks), called at :418 after the fetch is started or "
            "joined, its return value discarded"),
        "finalizersForTest": (
            "counts handles a finalizer freed",
            "ts/src/abi2/handles.ts:104-110 (two counters a finalizer increments before it frees the handle)"),
        "asyncCallsForTest": (
            "an observer of each native call's return, and a drain of calls in flight",
            "ts/src/cancel.ts:89-98, called at :152 after the call returned"),
        "onRequestForTests": (
            "an observer called with the method and URL of each request made while its channel is the active one",
            "ts/src/ocifetch/transport.ts:236-268 (a WeakMap of observers keyed by channel), called by observeRequest at "
            ":304 (send) and from http.ts's readFileUrl (:527) before the request is made, its return value discarded and "
            "an error it throws handed back on a microtask, never changing the request"),
    },
    "rust": {},
}

# An allowlist row's anchor: `path:line` or `path:first-last`, then any prose.
ANCHOR = re.compile(r"(?P<path>[^\s:]+):(?P<a>[1-9][0-9]*)(?:-(?P<b>[1-9][0-9]*))?(?=$|[\s,;])")
# The most lines an anchor's range may span: enough for a hook's definition,
# too few to name a whole file.
ANCHOR_SPAN_CAP = 40


def allowlist_problems(root: str, allowlist: dict[str, dict[str, tuple[str, str]]]) -> list[str]:
    """Each row of the hook allowlist must carry a reason and an anchor,
    `path:a` or `path:a-b` spanning at most ANCHOR_SPAN_CAP lines, whose file
    exists under the repository root and names the hook on one of lines a..b:
    a row whose code moved, or that was added without its evidence, is
    refused, never trusted."""
    out: list[str] = []
    real_root = os.path.realpath(root)
    for binding, rows in sorted(allowlist.items()):
        for name, (reason, anchor) in sorted(rows.items()):
            where = f"allowlist: {binding} {name}"
            if on("allowlist-reason") and not (isinstance(reason, str) and reason.strip()):
                out.append(f"{where}: the row gives no reason")
            m = ANCHOR.match(anchor) if isinstance(anchor, str) else None
            if m is None or int(m["b"] or m["a"]) < int(m["a"]):
                if on("allowlist-anchor"):
                    out.append(f"{where}: the anchor {anchor!r} is not path:line or path:first-last")
                continue
            a, b = int(m["a"]), int(m["b"] or m["a"])
            if on("allowlist-range") and b - a + 1 > ANCHOR_SPAN_CAP:
                out.append(f"{where}: the anchor {anchor!r} spans {b - a + 1} lines, more than {ANCHOR_SPAN_CAP}")
                continue
            path = os.path.join(root, m["path"])
            inside = (not os.path.isabs(m["path"])
                      and os.path.realpath(path).startswith(real_root + os.sep))
            if not (inside and os.path.isfile(path)) or private_name(path):
                if on("allowlist-path"):
                    out.append(f"{where}: {m['path']} is not a file under the repository root")
                continue
            try:
                text = read_public(path).decode("utf-8", "replace").splitlines()[a - 1:b]
            except OSError as e:
                out.append(f"{where}: {m['path']} cannot be read ({e.__class__.__name__})")
                continue
            word = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])")
            if on("allowlist-name") and not any(word.search(ln) for ln in text):
                out.append(f"{where}: {m['path']} does not name it on lines {a}-{b}")
    return out


# A whole identifier that contains `ForTest` (so `ForTests`, `ForTesting`,
# `…ForTestsOnly`) or `_for_test` in any case (`_for_tests`, `_FOR_TESTS`),
# anywhere in it.
HOOK_NAME = re.compile(
    rb"(?<![A-Za-z0-9_])[A-Za-z0-9_]*"
    rb"(?:ForTest|_[Ff][Oo][Rr]_[Tt][Ee][Ss][Tt])"
    rb"[A-Za-z0-9_]*")

# Go: the ports that must list cleanly (the floor; every other port `go tool
# dist list` names is listed too), the fewest ports that listing may name
# (go1.27 names 47), the tag sets a consumer builds with, and the seams tag.
GO_FLOOR_PORTS = (("linux", "amd64"), ("linux", "arm64"), ("darwin", "arm64"))
GO_PORT_COUNT_FLOOR = 40
GO_TAG_SETS = ("", "chtypes_linked")
SEAMS_TAG = "chtypes_testseams"
GO_COMPILED_FIELDS = ("GoFiles", "CgoFiles", "CFiles", "CXXFiles", "MFiles", "HFiles", "FFiles",
                      "SFiles", "SwigFiles", "SwigCXXFiles", "SysoFiles", "EmbedFiles")
# Every file name ending the go command builds from (go/build's source
# kinds): Go, C, C++, Objective-C, headers, Fortran, assembly, SWIG and syso.
GO_SOURCE_EXTS = (".go", ".c", ".cc", ".cpp", ".cxx", ".m", ".h", ".hh", ".hpp", ".hxx",
                  ".f", ".F", ".for", ".f90", ".s", ".S", ".sx", ".swig", ".swigcxx", ".syso")

# The generated test-only outputs (written by scripts/fetch-v1/gen-constants.py):
# each holds the fixture test-key table and must sit on no shipped path.
TEST_ONLY_OUTPUTS = (
    "go/internal/ocifetch/testkeys_gen_test.go",
    "go/cmd/chtypes/testkeys_gen_test.go",
    "python/tests/_fixture_keys.py",
    "ts/test/support/fixture-keys.gen.ts",
    "rust/tests/unit/fixture_keys.rs",
)

# The packages job's status record, and the stages its steps ran.
STATUS_STAGES = "packages,source,plants"

ARCHIVE_SIZE_CAP = 512 * 1024 * 1024
UNREAD_COMPRESSED = (
    (re.compile(rb"^BZh[1-9]1AY&SY"), "bzip2"),
    (re.compile(rb"^\xfd7zXZ\x00"), "xz"),
    (re.compile(rb"^\x28\xb5\x2f\xfd"), "zstd"),
    (re.compile(rb"^\x04\x22\x4d\x18"), "lz4"),
    (re.compile(rb"^7z\xbc\xaf\x27\x1c"), "7z"),
    (re.compile(rb"^Rar!\x1a\x07"), "rar"),
    (re.compile(rb"^LZIP"), "lzip"),
    (re.compile(rb"^\x1f\x9d"), "compress"),
    (re.compile(rb"^\x89LZO\x00"), "lzo"),
)

# Each guard family by name. The selftest deletes each in turn (DISABLED) and
# requires one of its plants to go red; nothing outside the selftest sets it.
GUARDS = (
    "name", "key-hex", "key-hex-in-order", "key-0x", "key-decimal", "key-base64",
    "key-base64-in-order", "key-raw", "key-id", "key-id-in-order", "switch", "hook",
    "import", "nested", "unread-compressed", "empty", "missing-format", "key-floor",
    "go-control", "go-union", "go-ports", "go-port-list", "go-list-e", "go-walk", "go-seam-expr", "go-tag-read",
    "go-census-read", "go-nested-module", "go-nested-replace", "go-mod-readonly", "go-listed-dirs", "go-unlisted",
    "go-ignore-exempt", "go-ignore-tag", "go-env-off", "go-nested-canonical",
    "gate-result", "gate-record",
    "source-test-constraint", "source-outputs",
    "allowlist-reason", "allowlist-anchor", "allowlist-range", "allowlist-path", "allowlist-name",
    "tar-irregular", "zip-unreadable", "go-outside", "go-list-failed", "usage-only", "gate-sha",
    "key-symlink", "key-halves", "key-member", "ci-plant-changed",
    "key-seed", "key-sentence", "key-vectors", "key-no-sentence", "answer", "answer-place", "answer-once",
    "decimal-split", "decimal-period", "decimal-gaps",
)
DISABLED: set[str] = set()


def on(guard: str) -> bool:
    assert guard in GUARDS, guard
    return guard not in DISABLED


# ---------------------------------------------------------------- reading files


def private_name(path: str) -> bool:
    return PRIVATE_NAME.match(os.path.basename(path.rstrip("/"))) is not None


def read_public(path: str) -> bytes:
    """Read a file this script may read. A name that says private key is
    refused here, whatever the caller meant."""
    if private_name(path):
        raise PermissionError(f"refusing to open {path}: its name says private key")
    with open(path, "rb") as f:
        return f.read()


def sha256_file_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- the key set


@dataclass(frozen=True)
class Key:
    raw: bytes
    keyid: str
    cls: str
    sources: tuple[str, ...]


@dataclass
class Needles:
    key: Key
    hex: bytes
    keyid: bytes
    b64: tuple[bytes, ...]
    b64url: tuple[bytes, ...]


def keyid_of(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def load_sentences(root: str, problems: list[str]) -> list[str]:
    """The sentence, up to the half's name, that each composite key file's
    README gives for its seeds."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(os.path.join(root, KEY_DIR)):
        dirnames.sort()
        for name in sorted(set(filenames) & set(KEY_FILE_NAMES)):
            path = os.path.join(dirpath, name)
            try:
                if len(read_public(path).split()[0]) != 2 * COMPOSITE_KEY_BYTES:
                    continue
                found = SENTENCE.findall(read_public(os.path.join(dirpath, "README.md")).decode("utf-8"))
            except (OSError, UnicodeDecodeError, IndexError):
                found = []
                if not os.path.isfile(path) or os.path.getsize(path) < 2 * COMPOSITE_KEY_BYTES:
                    continue  # no composite key: load_keys judges the file
            if len(found) != 1 and on("key-no-sentence"):
                problems.append(f"keys: {os.path.relpath(path, root)} is a composite key, and the README.md beside it "
                                f"states {len(found)} seed sentences, not one")
            out += [s for s in found if s not in out]
    return out


def seeds_of(sentences: list[str]) -> list[Key]:
    return [Key(raw, keyid_of(raw), "seed", (f"the {half} seed of {s!r}",))
            for s in sentences for half in ("ML-DSA-65", "Ed25519")
            for raw in (hashlib.sha256(f"{s}, {half}".encode()).digest(),)]


def load_vectors(root: str, problems: list[str], known: set[bytes]) -> list[Key]:
    """The public keys of the vectors that verify, less those in `known`."""
    out: dict[bytes, Key] = {}
    try:
        for c in json.loads(read_public(os.path.join(root, VECTORS)))["cases"]:
            raw = base64.b64decode(c["public_key"], validate=True)
            if not c["refused_by"] and raw not in known:
                out.setdefault(raw, Key(raw, keyid_of(raw), "untrusted", (f"{VECTORS} {c['name']}",)))
    except (OSError, ValueError, KeyError, TypeError) as e:
        problems.append(f"keys: {VECTORS} cannot be read ({e})")
    if not out:
        problems.append(f"keys: {VECTORS} names no key that verifies")
    return list(out.values())


def load_answers(root: str, problems: list[str]) -> list[Key]:
    """Each known answer's public key, then its halves."""
    out: list[Key] = []
    try:
        for name, a in json.loads(read_public(os.path.join(root, CONSTANTS)))["signature_algorithms"].items():
            if "known_answer" in a:
                raw = bytes.fromhex(a["known_answer"]["public_key_hex"])
                out.append(Key(raw, keyid_of(raw), "answer", (f"{CONSTANTS} {name}'s known answer",)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        problems.append(f"keys: {CONSTANTS} signature_algorithms cannot be read ({e})")
    if not out:
        problems.append(f"keys: {CONSTANTS} holds no known answer")
    return out + halves_of(out)


def without_answer(fmt: str, member: str, data: bytes, answers: list[Key]) -> bytes:
    """`data` with the known answer's one literal at its own place blanked."""
    if on("answer-place") and not member.endswith(ANSWER_PLACES[fmt]):
        return data
    whole = {k.raw.hex().encode() for k in answers}
    for m in ANSWER_LITERAL.finditer(data):
        if NOT_HEX.sub(b"", m.group(1)) in whole:
            data = data[:m.start(1)] + re.sub(rb"[^\n]", b" ", m.group(1)) + data[m.end(1):]
            if on("answer-once"):
                break
    return data


def load_keys(root: str, problems: list[str]) -> list[Key]:
    found: dict[bytes, list[str]] = {}
    files = 0
    base = os.path.join(root, KEY_DIR)
    if not os.path.isdir(base):
        problems.append(f"keys: {KEY_DIR} is not a folder")
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        for name in sorted(filenames):
            if name not in KEY_FILE_NAMES:
                continue
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path) and on("key-symlink"):
                problems.append(f"keys: {rel} is a symbolic link")
                continue
            try:
                text = read_public(path).decode("ascii").strip()
            except (OSError, UnicodeDecodeError) as e:
                problems.append(f"keys: {rel} cannot be read as ASCII ({e.__class__.__name__})")
                continue
            if not re.fullmatch(r"(?:[0-9a-f]{2}){16,}", text):
                problems.append(f"keys: {rel} is not lowercase hex of at least 16 bytes")
                continue
            files += 1
            found.setdefault(bytes.fromhex(text), []).append(rel)
    test_raw: set[bytes] = set()
    cpath = os.path.join(root, CONSTANTS)
    try:
        doc = json.loads(read_public(cpath))
        entries = doc["test_keys"]
        if not isinstance(entries, list) or not entries:
            raise ValueError("test_keys is not a non-empty list")
        for i, e in enumerate(entries):
            held = [m for m in TEST_KEY_MEMBERS if m in e]
            if len(held) != 1 and on("key-member"):
                raise ValueError(f"test_keys[{i}] holds {len(held)} of {', '.join(TEST_KEY_MEMBERS)}, not one")
            h = e[held[0]]
            if not isinstance(h, str) or not re.fullmatch(r"(?:[0-9a-f]{2}){16,}", h):
                raise ValueError(f"test_keys[{i}].{held[0]} is not lowercase hex")
            raw = bytes.fromhex(h)
            test_raw.add(raw)
            found.setdefault(raw, []).append(f"{CONSTANTS} test_keys[{i}]")
    except (OSError, ValueError, KeyError, TypeError) as e:
        problems.append(f"keys: {CONSTANTS} test_keys cannot be read ({e})")
    keys = [Key(raw, keyid_of(raw), "test" if raw in test_raw else "untrusted", tuple(src))
            for raw, src in found.items()]
    keys.sort(key=lambda k: (k.cls != "test", k.keyid))
    if on("key-floor"):
        if files < KEY_FILES_FLOOR:
            problems.append(f"keys: {files} key files under {KEY_DIR}, below the floor of {KEY_FILES_FLOOR}")
        if len(keys) < DISTINCT_KEYS_FLOOR:
            problems.append(f"keys: {len(keys)} distinct keys, below the floor of {DISTINCT_KEYS_FLOOR}")
    if on("key-vectors"):
        keys += load_vectors(root, problems, set(found) | {k.raw for k in load_answers(root, [])})
    keys += halves_of(keys) if on("key-halves") else []
    return keys + (seeds_of(load_sentences(root, problems)) if on("key-seed") else [])


def halves_of(keys: list[Key]) -> list[Key]:
    """The two keys inside each composite key, neither counted as a fixture key."""
    return [Key(raw, keyid_of(raw), k.cls, (f"the {half} half of {k.keyid}",))
            for k in keys if len(k.raw) == COMPOSITE_KEY_BYTES
            for half, raw in (("ML-DSA-65", k.raw[:COMPOSITE_ED25519_AT]), ("Ed25519", k.raw[COMPOSITE_ED25519_AT:]))]


def b64_cores(raw: bytes, urlsafe: bool) -> tuple[bytes, ...]:
    """For each byte alignment of `raw` inside a larger blob, the base64 run
    that depends on `raw` alone: the encoding of its bytes that start a fresh
    3-byte group, whole groups only."""
    out = []
    for start in (0, 1, 2):
        n = (len(raw) - start) // 3
        if n <= 0:
            continue
        chunk = raw[start:start + 3 * n]
        enc = base64.urlsafe_b64encode(chunk) if urlsafe else base64.b64encode(chunk)
        out.append(enc)
    return tuple(out)


def needles_of(keys: list[Key]) -> list[Needles]:
    return [Needles(k, k.raw.hex().encode(), k.keyid.encode(), b64_cores(k.raw, False), b64_cores(k.raw, True))
            for k in keys]


# ---------------------------------------------------------------- findings


@dataclass(frozen=True)
class Hit:
    package: str
    member: str
    line: int
    kind: str
    what: str
    keyid: str

    def text(self) -> str:
        where = f"{self.member}:{self.line}" if self.line else self.member
        return f"HIT {self.package} {where} {self.kind} {self.what} {self.keyid}"


def line_of(data: bytes, offset: int) -> int:
    return data.count(b"\n", 0, max(offset, 0)) + 1


HEX_CHAR = re.compile(rb"[0-9a-fA-F]")
NOT_HEX = re.compile(rb"[^0-9a-fA-F]+")
NOT_B64 = re.compile(rb"[^A-Za-z0-9+/]+")
NOT_B64URL = re.compile(rb"[^A-Za-z0-9_-]+")
BYTE_TOKEN = re.compile(rb"0[xX]([0-9a-fA-F]{1,2})(?![0-9a-fA-F])|\\x([0-9a-fA-F]{2})")
# A decimal integer read as one element of a byte run, with an optional Rust
# `u8`/`_u8` suffix (its digits are group 1, never the `8` of `u8`): never
# part of a word, a longer token or a dotted number (`1.5`, `1.2.3`), while a
# sentence's closing period, or one before the number (`v.185`), is allowed.
DECIMAL_TOKEN = re.compile(rb"(?<![0-9A-Za-z_])(?<!\d\.)(\d+)(?:_?u8)?(?![0-9A-Za-z_]|\.\d)")
# The selftest's deletions only: an element with no period on either side, and
# a run whose elements are separated by a comma or by whitespace alone.
DECIMAL_TOKEN_NO_PERIOD = re.compile(rb"(?<![0-9A-Za-z_.])(\d+)(?:_?u8)?(?![0-9A-Za-z_.])")
DECIMAL_SEPARATOR = re.compile(rb"\s*,\s*|\s+")


def decimal_runs(data: bytes, shortest: int) -> list[tuple[bytes, list[int]]]:
    """The member's decimal integers read in order as bytes, whatever lies
    between them (a comma, whitespace, a line break, a comment inside an
    array), cut at each value over 255: (a run's bytes, each byte's offset),
    for each run of at least `shortest` bytes. One linear pass per member,
    as the 0x leg reads its tokens."""
    token = DECIMAL_TOKEN if on("decimal-period") else DECIMAL_TOKEN_NO_PERIOD
    runs: list[tuple[bytes, list[int]]] = []
    run, offs = bytearray(), []
    end = -1
    for t in token.finditer(data):
        if not on("decimal-gaps") and end >= 0 and not DECIMAL_SEPARATOR.fullmatch(data, end, t.start()):
            if len(run) >= shortest:
                runs.append((bytes(run), offs))
            run, offs = bytearray(), []
        end = t.end()
        digits = t.group(1).lstrip(b"0") or b"0"
        if len(digits) > 3 or int(digits) > 255:
            if not on("decimal-split"):
                run, offs = bytearray(), []
                break  # the guard deleted: a run holding a value over 255 is read not at all
            if len(run) >= shortest:
                runs.append((bytes(run), offs))
            run, offs = bytearray(), []
            continue
        run.append(int(digits))
        offs.append(t.start())
    if len(run) >= shortest:
        runs.append((bytes(run), offs))
    return runs


def offset_in_order(data: bytes, char: re.Pattern[bytes], k: int) -> int:
    """The offset in `data` of the k-th character matching `char`."""
    for i, m in enumerate(char.finditer(data)):
        if i == k:
            return m.start()
    return 0


def scan_keys(data: bytes, needles: list[Needles]) -> list[tuple[int, str, str]]:
    """(offset, encoding, keyid) for each key found in `data`."""
    out: list[tuple[int, str, str]] = []
    lower = data.lower()
    digits: bytes | None = None
    b64s: bytes | None = None
    b64u: bytes | None = None
    tokens: tuple[bytes, list[int]] | None = None
    runs: list[tuple[bytes, list[int]]] | None = None
    for n in needles:
        kid = n.key.keyid
        found_hex = False
        if on("key-hex"):
            i = lower.find(n.hex)
            if i >= 0:
                out.append((i, "hex", kid))
                found_hex = True
        if not found_hex and on("key-hex-in-order"):
            if digits is None:
                digits = NOT_HEX.sub(b"", data).lower()
            i = digits.find(n.hex)
            if i >= 0:
                out.append((offset_in_order(data, HEX_CHAR, i), "hex-digits-in-order", kid))
        found_id = False
        if on("key-id"):
            i = lower.find(n.keyid)
            if i >= 0:
                out.append((i, "keyid", kid))
                found_id = True
        if not found_id and on("key-id-in-order"):
            if digits is None:
                digits = NOT_HEX.sub(b"", data).lower()
            i = digits.find(n.keyid)
            if i >= 0:
                out.append((offset_in_order(data, HEX_CHAR, i), "keyid-in-order", kid))
        if on("key-raw"):
            i = data.find(n.key.raw)
            if i >= 0:
                out.append((i, "raw", kid))
        found_b64 = False
        if on("key-base64"):
            for label, cores in (("base64", n.b64), ("base64url", n.b64url)):
                hit = min((i for i in (data.find(c) for c in cores) if i >= 0), default=-1)
                if hit >= 0:
                    out.append((hit, label, kid))
                    found_b64 = True
                    break
        if not found_b64 and on("key-base64-in-order"):
            if b64s is None:
                b64s = NOT_B64.sub(b"", data)
                b64u = NOT_B64URL.sub(b"", data)
            assert b64u is not None
            for stream, cores, alphabet in ((b64s, n.b64, rb"[A-Za-z0-9+/]"), (b64u, n.b64url, rb"[A-Za-z0-9_-]")):
                hit = min((i for i in (stream.find(c) for c in cores) if i >= 0), default=-1)
                if hit >= 0:
                    out.append((offset_in_order(data, re.compile(alphabet), hit), "base64-in-order", kid))
                    break
        if on("key-0x"):
            if tokens is None:
                vals, offs = bytearray(), []
                for m in BYTE_TOKEN.finditer(data):
                    vals.append(int(m.group(1) or m.group(2), 16))
                    offs.append(m.start())
                tokens = (bytes(vals), offs)
            i = tokens[0].find(n.key.raw)
            if i >= 0:
                out.append((tokens[1][i], "0x-bytes", kid))
        if on("key-decimal"):
            if runs is None:
                runs = decimal_runs(data, min(len(x.key.raw) for x in needles))
            for vals, offs in runs:
                i = vals.find(n.key.raw)
                if i >= 0:
                    out.append((offs[i], "decimal-bytes", kid))
                    break
    return out


def switch_pattern() -> re.Pattern[bytes]:
    names = sorted({n for names in SWITCHES.values() for n in names}, key=len, reverse=True)
    return re.compile(rb"(?<![A-Za-z0-9_])(?:" + b"|".join(re.escape(n.encode()) for n in names) + rb")(?![A-Za-z0-9_])")


SWITCH_RE = switch_pattern()
SWITCH_NAMES = {n for names in SWITCHES.values() for n in names}


def scan_names(data: bytes, binding: str) -> list[tuple[int, str, str]]:
    out: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    if on("switch"):
        for m in SWITCH_RE.finditer(data):
            name = m.group(0).decode()
            if name not in seen:
                seen.add(name)
                out.append((m.start(), "switch", name))
    if on("hook"):
        allowed = HOOK_ALLOWLIST.get(binding, {})
        for m in HOOK_NAME.finditer(data):
            name = m.group(0).decode()
            if name in seen or name in SWITCH_NAMES or name in allowed:
                continue
            seen.add(name)
            out.append((m.start(), "hook", name))
    return out


def scan_python_imports(member: str, data: bytes, problems: list[str], pkg: str) -> list[tuple[int, str]]:
    """(line, what) for each `from …_channel import active`, or a reference to
    `_channel.active` that is not called on the spot."""
    if not on("import"):
        return []
    try:
        tree = ast.parse(data, filename=member)
    except (SyntaxError, ValueError) as e:
        problems.append(f"{pkg}: {member} cannot be parsed as Python ({e.__class__.__name__}: {e})")
        return []
    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    # The names the `_channel` module itself is bound to in this file.
    module_names = {"_channel"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module_names |= {a.asname for a in node.names if a.name == "_channel" and a.asname}
        elif isinstance(node, ast.Import):
            module_names |= {a.asname for a in node.names
                             if a.asname and a.name.split(".")[-1] == "_channel"}
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[-1] == "_channel":
            for alias in node.names:
                if alias.name in ("active", "*"):
                    spelled = f"from {'.' * node.level}{node.module} import {alias.name}"
                    if alias.asname:
                        spelled += f" as {alias.asname}"
                    out.append((node.lineno, spelled.replace(" ", "_")))
        elif isinstance(node, ast.Attribute) and node.attr == "active" and id(node) not in called:
            v = node.value
            if (isinstance(v, ast.Name) and v.id in module_names) or (isinstance(v, ast.Attribute) and v.attr == "_channel"):
                out.append((node.lineno, "_channel.active_kept_uncalled"))
    return out


# ---------------------------------------------------------------- packages


@dataclass
class Member:
    name: str
    data: bytes | None  # None: not read (a name that says private key)
    top: bool = True


@dataclass
class Package:
    fmt: str
    label: str
    sha256: str = ""
    members: list[Member] = field(default_factory=list)
    census_extra: list[str] = field(default_factory=list)
    flagged: list[tuple[str, str]] = field(default_factory=list)  # (member, what): a FAIL by name


def sniff(data: bytes) -> str | None:
    if data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06"):
        return "zip"
    if data.startswith(b"\x1f\x8b"):
        return "gzip"
    if len(data) >= 262 and data[257:262] == b"ustar":
        return "tar"
    if on("unread-compressed"):
        for pat, kind in UNREAD_COMPRESSED:
            if pat.match(data):
                return "unread:" + kind
    return None


def gunzip(data: bytes, where: str, problems: list[str]) -> bytes | None:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as g:
            out = g.read(ARCHIVE_SIZE_CAP + 1)
    except (OSError, EOFError, zlib.error) as e:
        problems.append(f"{where}: not a readable gzip stream ({e.__class__.__name__}: {e})")
        return None
    if len(out) > ARCHIVE_SIZE_CAP:
        problems.append(f"{where}: decompresses past {ARCHIVE_SIZE_CAP} bytes")
        return None
    return out


def zip_members(data: bytes, prefix: str, where: str, problems: list[str]) -> list[tuple[str, bytes | None]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as e:
        problems.append(f"{where}: not a readable zip ({e})")
        return []
    out: list[tuple[str, bytes | None]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = prefix + info.filename
        if private_name(info.filename):
            out.append((name, None))
            continue
        try:
            out.append((name, zf.read(info)))
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, zlib.error) as e:
            if on("zip-unreadable"):
                problems.append(f"{where}: member {info.filename} cannot be read ({e.__class__.__name__}: {e})")
    return out


LINK_SEP = " -> "


def member_names(member: str) -> list[str]:
    """Each name a member carries: its own, an inner member's, a link's target."""
    return [n for seg in member.split("!") for n in seg.split(LINK_SEP) if n]


def tar_members(data: bytes, prefix: str, where: str, problems: list[str]) -> list[tuple[str, bytes | None]]:
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
        infos = tf.getmembers()
    except (tarfile.TarError, OSError, EOFError) as e:
        problems.append(f"{where}: not a readable tar ({e})")
        return []
    out: list[tuple[str, bytes | None]] = []
    for ti in infos:
        name = prefix + ti.name
        if ti.isdir():
            continue
        if ti.issym() or ti.islnk():
            # A link carries no bytes of its own: its name and its target are
            # what a consumer receives.
            name = f"{name}{LINK_SEP}{ti.linkname}"
            if private_name(ti.name) or private_name(ti.linkname):
                out.append((name, None))
            else:
                out.append((name, ti.linkname.encode("utf-8", "surrogateescape")))
            continue
        if not ti.isreg():
            if on("tar-irregular"):
                problems.append(f"{where}: member {ti.name} is neither a file, a folder nor a link")
            continue
        if private_name(ti.name):
            out.append((name, None))
            continue
        f = tf.extractfile(ti)
        if f is None:
            problems.append(f"{where}: member {ti.name} cannot be read")
            continue
        out.append((name, f.read()))
    return out


def open_archive(kind: str, data: bytes, prefix: str, where: str, problems: list[str]) -> list[tuple[str, bytes | None]] | None:
    """The members of an archive `data` of `kind`, or None when it is not one."""
    if kind == "zip":
        return zip_members(data, prefix, where, problems)
    if kind == "tar":
        return tar_members(data, prefix, where, problems)
    if kind == "gzip":
        inner = gunzip(data, where, problems)
        if inner is None:
            return []
        if sniff(inner) == "tar":
            return tar_members(inner, prefix, where, problems)
        return [(prefix.rstrip("!") + "!", inner)]
    return None


def expand(members: list[tuple[str, bytes | None]], pkgname: str, problems: list[str]) -> list[Member]:
    """Top-level members, and the members of each that is an archive, one
    level deep."""
    out: list[Member] = []
    for name, data in members:
        out.append(Member(name, data, True))
        if data is None:
            continue
        kind = sniff(data)
        if kind is None:
            continue
        if kind.startswith("unread:"):
            problems.append(f"{pkgname}: member {name} is compressed with {kind[7:]}, which this check does not open")
            continue
        if not on("nested"):
            continue
        inner = open_archive(kind, data, name + "!", f"{pkgname}: member {name}", problems) or []
        for iname, idata in inner:
            out.append(Member(iname, idata, False))
            if idata is None:
                continue
            ikind = sniff(idata)
            if ikind is not None:
                if ikind.startswith("unread:"):
                    problems.append(f"{pkgname}: member {iname} is compressed with {ikind[7:]}, which this check does not open")
                else:
                    problems.append(f"{pkgname}: member {iname} is an archive two levels deep, which this check does not open")
    return out


def read_archive_package(fmt: str, path: str, problems: list[str]) -> Package | None:
    label = f"{fmt}:{os.path.basename(path)}"
    if private_name(path):
        problems.append(f"{label}: the package's own name says private key")
        return None
    try:
        data = read_public(path)
    except OSError as e:
        problems.append(f"{label}: cannot be read ({e.__class__.__name__}: {e})")
        return None
    pkg = Package(fmt, label, sha256_file_bytes(data))
    want = "zip" if fmt == "wheel" else "gzip"
    kind = sniff(data)
    if kind != want:
        problems.append(f"{label}: is not a {want} file (a {fmt} must be)")
        return pkg
    if fmt == "wheel":
        top = zip_members(data, "", label, problems)
    else:
        inner = gunzip(data, label, problems)
        if inner is None:
            return pkg
        if sniff(inner) != "tar":
            problems.append(f"{label}: the gzip stream does not hold a tar")
            return pkg
        top = tar_members(inner, "", label, problems)
    pkg.members = expand(top, label, problems)
    return pkg


# ---------------------------------------------------------------- Go


def go_env(**extra: str) -> dict[str, str]:
    """The go command's environment: no GOFLAGS (a tag never comes from it),
    no workspace, and no settings file (GOENV=off): the go command reads an
    empty GOFLAGS as unset and takes a `go env -w` file's instead, which
    could pass -modfile. So the module is read as a consumer receives it."""
    return dict(os.environ, GOFLAGS="", GOWORK="off", **({"GOENV": "off"} if on("go-env-off") else {}), **extra)


def go_ports(go_dir: str, problems: list[str], text: str | None = None) -> list[tuple[str, str]]:
    """Every port the go command builds for, as `go tool dist list` names
    them, the floor first. Naming fewer than GO_PORT_COUNT_FLOOR is refused,
    so a changed or failed listing cannot shrink the matrix unseen. `text`
    stands in for the command's output in the selftest only."""
    why = ""
    if text is None:
        try:
            p = subprocess.run(["go", "tool", "dist", "list"], cwd=go_dir, env=go_env(),
                               capture_output=True, text=True, timeout=600)
            text = p.stdout
            why = f", and exited {p.returncode}" if p.returncode else ""
        except (OSError, subprocess.TimeoutExpired) as e:
            text, why = "", f", and could not run ({e.__class__.__name__}: {e})"
    found = {(m[1], m[2]) for m in re.finditer(r"(?m)^([a-z0-9]+)/([a-z0-9]+)\s*$", text)}
    if on("go-port-list") and (why or len(found) < GO_PORT_COUNT_FLOOR):
        problems.append(f"go: `go tool dist list` named {len(found)} ports{why}; the floor is {GO_PORT_COUNT_FLOOR}")
    if not on("go-ports"):
        return list(GO_FLOOR_PORTS)
    return list(GO_FLOOR_PORTS) + sorted(found - set(GO_FLOOR_PORTS))


@dataclass
class GoListing:
    """One `go list -e -deps` run: the packages read (the module's own, and a
    nested module's), each error it reported, and why the command itself
    failed, if it did."""
    goos: str
    goarch: str
    tags: str
    pkgs: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    failed: str = ""
    # (module path, the folder its `replace` names, the folder a consumer
    # fetches it from) for each nested module replaced by another folder.
    misplaced: set[tuple[str, str, str]] = field(default_factory=set)

    @property
    def where(self) -> str:
        return f"{self.goos}/{self.goarch} tags=[{self.tags}]"

    @property
    def clean(self) -> bool:
        return not self.failed and not self.errors


def go_list(go_dir: str, goos: str, goarch: str, tags: str) -> GoListing:
    """`go list -e -deps ./...` for one port and tag set. With -e a package
    that cannot load is still listed, with its Error, and each package that
    imports it with DepsErrors; both are collected, never raised."""
    ls = GoListing(goos, goarch, tags)
    fields = ",".join(("ImportPath", "Name", "Dir", "Module", "Error", "DepsErrors") + GO_COMPILED_FIELDS)
    # -mod=readonly: a vendor/ folder never stands in for the modules it
    # copies (the go command would read it by default).
    cmd = (["go", "list"] + (["-e"] if on("go-list-e") else []) + (["-mod=readonly"] if on("go-mod-readonly") else [])
           + ["-deps", f"-json={fields}", f"-tags={tags}", "./..."])
    env = go_env(GOOS=goos, GOARCH=goarch, CGO_ENABLED="1")
    try:
        p = subprocess.run(cmd, cwd=go_dir, env=env, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        ls.failed = f"could not run ({e.__class__.__name__}: {e})"
        return ls
    if p.returncode != 0:
        ls.failed = f"exited {p.returncode}: " + " | ".join(p.stderr.strip().splitlines()[:5])
        return ls
    dec = json.JSONDecoder()
    s, i, out = p.stdout, 0, []
    try:
        while True:
            while i < len(s) and s[i].isspace():
                i += 1
            if i >= len(s):
                break
            obj, i = dec.raw_decode(s, i)
            out.append(obj)
    except json.JSONDecodeError as e:
        ls.failed = f"printed JSON this check cannot read ({e})"
        return ls
    for o in out:
        errs = ([o["Error"]] if o.get("Error") else []) + list(o.get("DepsErrors") or [])
        for e in errs:
            text = f"{o.get('ImportPath', '?')}: {(e or {}).get('Err', e)}"
            if text not in ls.errors:
                ls.errors.append(text)
    # The module's own packages, and those of a nested module it imports,
    # which a consumer's build compiles from that module's own copy: a module
    # replaced by a folder (a `replace` with no version, which the go command
    # accepts only for a folder path), whatever its path; and a module whose
    # path lies under the module's path less its major-version suffix, since
    # a module in go/<dir> of a `/v2` module is fetched as `<path>/<dir>`.
    # Either one's files outside go/ are refused below.
    mains = {o["Module"].get("Path"): o["Module"].get("Dir") or go_dir
             for o in out if (o.get("Module") or {}).get("Main")}
    bases = {re.sub(r"/v[0-9]+$", "", m): d for m, d in mains.items() if m}  # each with its module's folder

    def ours(o: dict) -> bool:
        mod = o.get("Module") or {}
        if mod.get("Main"):
            return True
        rep = mod.get("Replace") or {}
        if on("go-nested-replace") and rep.get("Path") and not rep.get("Version"):
            return True
        path = mod.get("Path") or ""
        return on("go-nested-module") and any(path == b or path.startswith(b + "/") for b in bases)

    ls.pkgs = [o for o in out if ours(o)]
    # A consumer ignores a dependency's `replace`: it fetches a module under a
    # base from the published module, out of the folder at its path less the
    # base. One a `replace` points at any other folder (by realpath) is not
    # what a consumer compiles, so the run is refused.
    if on("go-nested-canonical"):
        for o in out:
            mod = o.get("Module") or {}
            rep, path = mod.get("Replace") or {}, mod.get("Path") or ""
            if mod.get("Main") or not rep.get("Path") or rep.get("Version"):
                continue
            for b, d in bases.items():
                rest = path[len(b) + 1:] if path.startswith(b + "/") else ""
                if rest and (os.path.realpath(rep.get("Dir") or os.path.join(d, rep["Path"]))
                             != os.path.realpath(os.path.join(d, *rest.split("/")))):
                    ls.misplaced.add((path, rep["Path"], "./" + rest))
    return ls


def go_files(pkgs: list[dict], fields: tuple[str, ...]) -> set[str]:
    out = set()
    for p in pkgs:
        if not p.get("Dir"):
            continue  # a package that could not be found: it has no files
        for f in fields:
            for name in p.get(f) or ():
                out.add(os.path.normpath(os.path.join(os.path.realpath(p["Dir"]), name)))
    return out


def go_walk(go_dir: str) -> set[str]:
    """Every non-test source file of the module under `go_dir`, found by
    walking it the way the go command's `./...` does: testdata/, folders
    whose names start with `_` or `.`, and nested modules (a folder with its
    own go.mod) are skipped. Whether any platform compiles a file plays no
    part, so a package that no listed platform builds is read too."""
    out: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(go_dir):
        dirnames[:] = sorted(d for d in dirnames
                             if d != "testdata" and not d.startswith(("_", "."))
                             and not os.path.isfile(os.path.join(dirpath, d, "go.mod")))
        real = os.path.realpath(dirpath)
        for name in filenames:
            if name.endswith(GO_SOURCE_EXTS) and not name.endswith("_test.go"):
                out.add(os.path.normpath(os.path.join(real, name)))
    return out


def go_listed_dir_files(dirs: set[str], real_root: str) -> set[str]:
    """Every non-test source file directly in the folder of a package a
    listing names, for each such folder inside go/ (`dirs` are realpaths),
    whatever the walk skips there: a `_…` or testdata/ folder, a nested
    module. A folder outside go/ is not read: its listed files are refused."""
    out: set[str] = set()
    for d in sorted(dirs):
        if d != real_root and not d.startswith(real_root + os.sep):
            continue
        for name in os.listdir(d):
            if (name.endswith(GO_SOURCE_EXTS) and not name.endswith("_test.go")
                    and not os.path.isdir(os.path.join(d, name))):
                out.add(os.path.normpath(os.path.join(d, name)))
    return out


GO_EXPR_TOKEN = re.compile(r"\s*(\(|\)|&&|\|\||!|[A-Za-z0-9_.]+)")


def go_expr_tokens(expr: str) -> list[str] | None:
    """A `//go:build` expression's tokens, or None when it holds anything
    that is not one."""
    toks: list[str] = []
    i, text = 0, expr.strip()
    while i < len(text):
        m = GO_EXPR_TOKEN.match(text, i)
        if not m:
            return None
        toks.append(m.group(1))
        i = m.end()
    return toks


def requires_seams_tag(expr: str) -> bool:
    """Whether a `//go:build` expression is the seams tag alone, or a
    conjunction (`&&`) one of whose terms is: the only shapes that compile on
    no platform without the tag. Anything else that mentions the tag
    (`chtypes_testseams || windows`, `!chtypes_testseams`) is not a seam."""
    toks = go_expr_tokens(expr)
    if toks is None:
        return False

    def implies(t: list[str]) -> bool:
        while len(t) >= 2 and t[0] == "(":
            # The token that closes the opening parenthesis; an unbalanced
            # one closes at the end.
            depth, close = 0, len(t) - 1
            for j, x in enumerate(t):
                depth += (x == "(") - (x == ")")
                if depth == 0:
                    close = j
                    break
            if close != len(t) - 1:
                break
            t = t[1:-1]
        parts: list[list[str]] = [[]]
        depth = 0
        for x in t:
            depth += (x == "(") - (x == ")")
            if depth == 0 and x == "||":
                return False
            if depth == 0 and x == "&&":
                parts.append([])
            else:
                parts[-1].append(x)
        if len(parts) == 1:
            return t == [SEAMS_TAG]
        return any(implies(q) for q in parts)

    return implies(toks)


def is_seam(path: str) -> bool:
    """A file the listing compiles only with the seams tag counts as a test
    seam only when its own `//go:build` line requires the tag."""
    if not on("go-seam-expr"):
        return True
    if private_name(path):
        return False
    try:
        c = go_constraint(read_public(path).decode("utf-8", "replace"))
    except OSError:
        return False
    return c is not None and requires_seams_tag(c)


GO_PACKAGE_CLAUSE = re.compile(r"^package\s")


def go_never_built(path: str) -> bool:
    """Whether a `.go` file's constraint is exactly `//go:build ignore`, Go's
    documented convention for a file no build compiles. Read strictly: every
    line before the package clause is blank or a `//` comment, exactly one
    of them is a `//go:build` line, and its expression's tokens (by the
    parser requires_seams_tag uses) are the single tag `ignore`. A `/* */`
    comment there, a second constraint, or any other expression (`ignore ||
    linux`, `ignore && x`, `!ignore`, `(ignore)`) is read like any other."""
    if not on("go-ignore-exempt") or private_name(path) or not path.endswith(".go"):
        return False
    try:
        text = read_public(path).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    exprs: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if GO_PACKAGE_CLAUSE.match(s):
            return len(exprs) == 1 and go_expr_tokens(exprs[0]) == ["ignore"]
        if s and not s.startswith("//"):
            return False
        m = GO_BUILD_LINE.match(s)
        if m:
            exprs.append(m.group(1))
    return False


def read_go_package(go_dir: str, problems: list[str], tag_sets: tuple[str, ...] = GO_TAG_SETS) -> Package | None:
    """`tag_sets` stands in for GO_TAG_SETS in the selftest only."""
    label = f"go:{os.path.basename(os.path.normpath(go_dir))}"
    pkg = Package("go", label)
    if not os.path.isfile(os.path.join(go_dir, "go.mod")):
        problems.append(f"{label}: {go_dir} holds no go.mod")
        return pkg
    if shutil.which("go") is None:
        problems.append(f"{label}: `go` is not on PATH")
        return pkg
    real_root = os.path.realpath(go_dir)
    compiled: set[str] = set()
    listed_any = False
    nested: set[str] = set()  # the nested modules whose packages are read
    misplaced: set[tuple[str, str, str]] = set()
    # Every port, with each tag set: then the floor's tagged listings, which
    # find the test seams. The listings run in parallel; each is one `go list`.
    ports = go_ports(go_dir, problems)
    configs = [(goos, goarch, tags) for goos, goarch in ports for tags in tag_sets]
    if not on("go-union"):
        configs = configs[:1]
    tagged_configs = [("linux", "amd64", tags) for tags in (SEAMS_TAG, "chtypes_linked," + SEAMS_TAG)]
    # The `//go:build ignore` exemption holds only while no listing sets the
    # tag.
    ignore_sets = sorted({t for _, _, t in configs + tagged_configs if "ignore" in t.split(",")})
    if ignore_sets and on("go-ignore-tag"):
        problems.append(f"{label}: a listing sets the tag `ignore` (tags=[{'], ['.join(ignore_sets)}]), so a file "
                        "whose //go:build line is exactly `ignore` is no longer one no build compiles")
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        listings = list(pool.map(lambda c: go_list(go_dir, *c), configs + tagged_configs))
    tagged: set[str] = set()
    not_clean: list[GoListing] = []
    packages: set[str] = set()
    listed_dirs: set[str] = set()  # the folder of every package any listing names
    for i, ls in enumerate(listings):
        if not ls.clean:
            # A port that does not list cleanly is one a consumer's build
            # cannot compile this module for: counted, not refused, unless it
            # is the floor (or a tagged listing, which runs on the floor).
            if (ls.goos, ls.goarch) in GO_FLOOR_PORTS and on("go-list-failed"):
                problems.append(f"go: `go list` for {ls.where} did not list cleanly: "
                                + (ls.failed or " | ".join(ls.errors[:5])))
            if i < len(configs):
                not_clean.append(ls)
        nested |= {p["Module"].get("Path", "") for p in ls.pkgs if not p["Module"].get("Main")}
        misplaced |= ls.misplaced
        listed_dirs |= {os.path.realpath(p["Dir"]) for p in ls.pkgs if p.get("Dir")}
        if i >= len(configs):
            tagged |= go_files(ls.pkgs, GO_COMPILED_FIELDS)
            continue
        listed_any = listed_any or bool(ls.pkgs)
        packages |= {p.get("ImportPath", "") for p in ls.pkgs}
        compiled |= go_files(ls.pkgs, GO_COMPILED_FIELDS)
    for path, got, want in sorted(misplaced):
        problems.append(f"{label}: the nested module {path} is replaced by the folder {got}, but a consumer fetches "
                        f"it from {want} of the published module, so the copy read here is not the one it compiles")
    pkg.census_extra.append(
        f"census: go listed {len(ports)} ports x {len(tag_sets)} tag sets ({len(configs)} listings): "
        f"{len(configs) - len(not_clean)} clean"
        + (f", {len(not_clean)} not clean (" + ", ".join(
            f"{ls.where} " + ("the command failed" if ls.failed else f"{len(ls.errors)} errors")
            for ls in not_clean) + ")" if not_clean else "")
        + f"; {len(packages)} packages, {len(compiled)} files compiled in their union")
    tag_only = tagged - compiled
    seams = {f for f in tag_only if is_seam(f)}
    # Read beyond the listing: every non-test file the walk finds and every
    # one in a listed package's folder, and every file the tagged listing
    # compiles that is not a seam (a package only such a file imports
    # included, wherever it lies), less what is compiled.
    walked = go_walk(go_dir) if on("go-walk") else set()
    if on("go-listed-dirs"):
        walked |= go_listed_dir_files(listed_dirs, real_root)
    tag_read = tag_only - seams if on("go-tag-read") else set()
    extra = (walked | tag_read) - compiled - seams
    # A file no listing compiles whose //go:build line is exactly `ignore`:
    # no build compiles it, so it is neither read nor flagged.
    exempt = {p for p in extra - tagged if go_never_built(p)}
    extra -= exempt
    rel = lambda p: os.path.relpath(p, real_root)  # noqa: E731
    if tag_only - seams:
        pkg.census_extra.append(
            f"census: go {len(tag_only - seams)} files compiled only with -tags {SEAMS_TAG} whose //go:build "
            "line does not require it, read: " + ", ".join(sorted(rel(p) for p in tag_only - seams)))
    pkg.census_extra.append(
        "census: go test seams (compiled only with -tags " + SEAMS_TAG + ", excluded): "
        + (", ".join(sorted(rel(p) for p in seams)) if seams else "none"))
    pkg.census_extra.append(
        f"census: go {len(extra)} non-test files no listing compiles, read anyway"
        + (": " + ", ".join(sorted(rel(p) for p in extra)) if extra else ""))
    pkg.census_extra.append(
        f"census: go {len(exempt)} files whose //go:build line is exactly `ignore` (no build compiles them), "
        "exempt, not read" + (": " + ", ".join(sorted(rel(p) for p in exempt)) if exempt else ""))
    # A .go file no listing compiles: what it embeds or imports is never
    # listed, so it cannot be read. It FAILs by name.
    if on("go-unlisted"):
        unlisted = [p for p in sorted(extra) if p.endswith(".go")]
        pkg.flagged += [(rel(p), "not-compiled-by-any-listing") for p in unlisted]
        if unlisted:
            pkg.census_extra.append(
                f"census: go {len(unlisted)} .go files no listing compiles, each a FAIL by name: what such a file "
                "embeds or imports is never listed, so this check cannot read it. Give a file no build compiles "
                "the single line `//go:build ignore`, or move it under testdata/ or a folder starting with `_` "
                "that no shipped package imports")
    in_tree = sorted(os.path.relpath(d, go_dir) for d, _, names in os.walk(go_dir)
                     if "go.mod" in names and os.path.realpath(d) != real_root)
    pkg.census_extra.append(
        f"census: go nested modules in the tree: {', '.join(in_tree) or 'none'}; imported by the module's "
        f"packages, so read: {', '.join(sorted(nested)) or 'none'}")
    if on("go-control") and not seams:
        problems.append(f"{label}: no non-test file is compiled only with -tags {SEAMS_TAG}, so the tag "
                        "control has nothing to prove (the test seams file is missing, or the tag no longer "
                        "selects it)")
    if not listed_any and on("empty"):
        problems.append(f"{label}: `go list ./...` named no package of the module")
    top: list[tuple[str, bytes | None]] = []
    read: set[str] = set()
    for path in sorted(compiled | extra):
        if not os.path.realpath(path).startswith(real_root + os.sep) and on("go-outside"):
            problems.append(f"{label}: {path} lies outside {go_dir}")
            continue
        r = rel(path)
        if private_name(r):
            top.append((r, None))
            read.add(path)
            continue
        try:
            top.append((r, read_public(path)))
            read.add(path)
        except OSError as e:
            problems.append(f"{label}: {r} cannot be read ({e.__class__.__name__})")
    # Every file a census line above names as read was read.
    if on("go-census-read"):
        for path in sorted(((tag_only - seams) | extra) - read):
            problems.append(f"{label}: the census names {rel(path)} as read, but it was not read")
    if top:
        top.append(("go.mod", read_public(os.path.join(go_dir, "go.mod"))))
    pkg.members = expand(top, label, problems)
    return pkg


# ---------------------------------------------------------------- the run


@dataclass
class Result:
    lines: list[str]
    hits: list[Hit]
    problems: list[str]
    sums: list[tuple[str, str]]

    @property
    def verdict(self) -> str:
        if self.hits:
            return "FAIL"
        if self.problems:
            return "REFUSED"
        return "PASS"

    @property
    def code(self) -> int:
        return {"PASS": 0, "FAIL": 1, "REFUSED": 2}[self.verdict]

    def output(self) -> str:
        body = list(self.lines)
        body += [h.text() for h in self.hits]
        body += [f"REFUSED {p}" for p in self.problems]
        body.append(f"VERDICT: {self.verdict}")
        return "\n".join(body) + "\n"


def scan_package(pkg: Package, needles: list[Needles], problems: list[str], answers: list[Key],
                 sentences: list[str]) -> list[Hit]:
    hits: list[Hit] = []
    seen: set[tuple[str, str, str, str]] = set()
    binding = BINDING[pkg.fmt]
    answer_needles = needles_of(answers)

    def add(member: str, data: bytes | None, off: int, kind: str, what: str, kid: str, line: int | None = None) -> None:
        k = (member, kind, what, kid)
        if k in seen:
            return
        seen.add(k)
        ln = line if line is not None else (line_of(data, off) if data is not None else 0)
        hits.append(Hit(pkg.label, member, ln, kind, what, kid))

    for member, what in pkg.flagged:
        add(member, None, 0, "go-file", what, "-")
    for m in pkg.members:
        if on("name") and any(private_name(n) for n in member_names(m.name)):
            add(m.name, None, 0, "name", "private-key-name", "-")
        if m.data is None:
            continue
        for off, enc, kid in sorted(scan_keys(m.data, needles)):
            add(m.name, m.data, off, "key", enc, kid)
        if on("answer"):
            rest = without_answer(pkg.fmt, m.name, m.data, answers)
            for off, enc, kid in sorted(scan_keys(rest, answer_needles)):
                add(m.name, m.data, off, "answer", enc, kid)
        if on("key-sentence"):
            for s in sentences:
                if (at := m.data.find(s.encode())) >= 0:
                    add(m.name, m.data, at, "sentence", "seed-sentence", "-")
        for off, kind, name in scan_names(m.data, binding):
            add(m.name, m.data, off, kind, name, "-")
        if m.name.endswith((".py", ".pyi")):
            for line, what in scan_python_imports(m.name, m.data, problems, pkg.label):
                add(m.name, m.data, 0, "import", what, "-", line)
    return hits


def run_check(root: str, paths: dict[str, str], only: list[str] | None) -> Result:
    problems: list[str] = []
    lines: list[str] = []
    hits: list[Hit] = []
    sums: list[tuple[str, str]] = []
    keys = load_keys(root, problems)
    needles = needles_of(keys)
    answers = load_answers(root, problems)
    sentences = load_sentences(root, [])
    lines.append(f"keys: {len(keys)} distinct fixture keys, composite halves and seeds from {root}")
    for k in keys + answers:
        lines.append(f"key {k.keyid} {len(k.raw)} bytes class={k.cls} from {', '.join(k.sources)}")
    problems.extend(allowlist_problems(root, HOOK_ALLOWLIST))
    lines.append(f"allowlist: {sum(len(r) for r in HOOK_ALLOWLIST.values())} hook rows, each read at its anchor")
    wanted = list(only) if only else list(FORMATS)
    for fmt in FORMATS:
        if fmt not in wanted and paths.get(fmt) and on("usage-only"):
            problems.append(f"usage: --{fmt} given, but --only does not name {fmt}")
    for fmt in wanted:
        path = paths.get(fmt)
        if not path:
            if on("missing-format"):
                problems.append(f"{fmt}: no package given (--{fmt})")
            continue
        if fmt == "go":
            pkg = read_go_package(path, problems)
        else:
            pkg = read_archive_package(fmt, path, problems)
        if pkg is None:
            continue
        lines.extend(pkg.census_extra)
        top = sum(1 for m in pkg.members if m.top)
        inner = len(pkg.members) - top
        if top == 0 and on("empty"):
            problems.append(f"{pkg.label}: holds no file")
        phits = scan_package(pkg, needles, problems, answers, sentences)
        hits.extend(phits)
        sha = f" sha256={pkg.sha256}" if pkg.sha256 else ""
        lines.append(f"census: {pkg.label}{sha} {top} files"
                     + (f" (+{inner} inside archives)" if inner else "") + f" {len(phits)} hits")
        if pkg.sha256:
            sums.append((pkg.sha256, os.path.basename(path)))
    return Result(lines, hits, problems, sums)


# ---------------------------------------------------------------- source rules


GO_BUILD_LINE = re.compile(r"^//go:build\s+(.*)$")


def go_constraint(text: str) -> str | None:
    for line in text.splitlines():
        s = line.strip()
        m = GO_BUILD_LINE.match(s)
        if m:
            return m.group(1)
        if s.startswith("package "):
            return None
    return None


def path_under(rel: str, entry: str) -> bool:
    entry = entry.strip("/")
    return rel == entry or rel.startswith(entry + "/")


def glob_shipped(rel: str, pattern: str) -> bool:
    """Whether a crate `include` pattern takes `rel`. A pattern this does not
    read is taken as taking it."""
    p = pattern.lstrip("/")
    if p.endswith("/**"):
        return path_under(rel, p[:-3])
    if not any(c in p for c in "*?[!"):
        return path_under(rel, p)
    rx = re.escape(p).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
    if "[" in p or "!" in p:
        return True
    return re.fullmatch(rx, rel) is not None


def shipped_by(root: str, path: str, problems: list[str]) -> list[str]:
    """The formats whose packaging configuration ships repository path `path`."""
    out = []
    if path.startswith("go/") and path.endswith(".go") and not path.endswith("_test.go") and "/testdata/" not in path:
        out.append("go")
    if path.startswith("python/"):
        rel = path[len("python/"):]
        if path_under(rel, "src"):
            out.append("wheel")
        only = None
        try:
            with open(os.path.join(root, "python", "pyproject.toml"), "rb") as f:
                cfg = tomllib.load(f) if tomllib else None
            if cfg is not None:
                only = cfg.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {}).get("sdist", {}).get("only-include")
        except (OSError, ValueError) as e:
            problems.append(f"source: python/pyproject.toml cannot be read ({e})")
        if not isinstance(only, list) or not all(isinstance(e, str) for e in only) or any(path_under(rel, e) for e in only):
            out.append("sdist")
    if path.startswith("ts/"):
        rel = path[len("ts/"):]
        try:
            with open(os.path.join(root, "ts", "package.json"), "rb") as f:
                files = json.load(f).get("files")
        except (OSError, ValueError) as e:
            problems.append(f"source: ts/package.json cannot be read ({e})")
            files = None
        if (not isinstance(files, list) or not all(isinstance(e, str) for e in files)
                or any(any(c in e for c in "*?[!") or path_under(rel, e) for e in files)
                or path_under(rel, "src")):
            out.append("npm")
    if path.startswith("rust/"):
        rel = path[len("rust/"):]
        include = None
        try:
            with open(os.path.join(root, "rust", "Cargo.toml"), "rb") as f:
                cfg = tomllib.load(f) if tomllib else None
            if cfg is not None:
                include = cfg.get("package", {}).get("include")
        except (OSError, ValueError) as e:
            problems.append(f"source: rust/Cargo.toml cannot be read ({e})")
        if not isinstance(include, list) or not all(isinstance(e, str) for e in include) or any(glob_shipped(rel, e) for e in include):
            out.append("crate")
    return out


def run_source(root: str) -> Result:
    problems: list[str] = []
    hits: list[Hit] = []
    lines: list[str] = []
    if tomllib is None:
        problems.append("source: Python 3.11 or later is needed to read the packaging configuration")
    go_root = os.path.join(root, "go")
    tested = 0
    for dirpath, dirnames, filenames in os.walk(go_root):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.endswith("_test.go"):
                continue
            tested += 1
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            try:
                c = go_constraint(read_public(path).decode("utf-8", "replace"))
            except OSError as e:
                problems.append(f"source: {rel} cannot be read ({e.__class__.__name__})")
                continue
            if on("source-test-constraint") and c is not None and re.search(r"(?<![A-Za-z0-9_])" + SEAMS_TAG + r"(?![A-Za-z0-9_])", c):
                hits.append(Hit("source", rel, 1, "switch", "test-file-under-" + SEAMS_TAG, "-"))
    lines.append(f"census: source {tested} Go test files read for their build constraint")
    if tested == 0 and on("empty"):
        problems.append("source: no Go test file under go/")
    for out in TEST_ONLY_OUTPUTS:
        if not os.path.isfile(os.path.join(root, out)):
            problems.append(f"source: the generated test-only output {out} does not exist")
        formats = shipped_by(root, out, problems) if on("source-outputs") else []
        lines.append(f"census: source {out} shipped by: {', '.join(formats) if formats else 'none'}")
        for fmt in formats:
            hits.append(Hit("source", out, 0, "key", f"test-only-output-shipped-by-{fmt}", "-"))
    return Result(lines, hits, problems, [])


# ---------------------------------------------------------------- the gate


def status_record(sha: str) -> str:
    return f"check-test-material/packages v1 PASS sha={sha} stages={STATUS_STAGES}"


def run_gate(results: list[str], status: str, sha: str) -> Result:
    lines: list[str] = []
    hits: list[Hit] = []
    problems: list[str] = []
    jobs: dict[str, str] = {}
    for r in results:
        name, sep, value = r.partition("=")
        if not sep or name != "packages":
            problems.append(f"gate: --job-result {r!r} does not name the packages job")
        elif name in jobs:
            problems.append(f"gate: --job-result names {name} twice")
        else:
            jobs[name] = value
    if "packages" not in jobs:
        problems.append("gate: no --job-result for the packages job")
    if on("gate-sha") and not re.fullmatch(r"[0-9a-f]{40}", sha):
        problems.append(f"gate: --sha {sha!r} is not a commit")
    if problems:
        return Result(lines, hits, problems, [])
    result = jobs["packages"]
    lines.append(f"gate: the packages job's result: {result or '(empty)'}")
    lines.append(f"gate: the packages job's status record: {status or '(missing)'}")
    if on("gate-result") and result != "success":
        hits.append(Hit("gate", "packages", 0, "gate", f"job-result-{result or 'empty'}", "-"))
    if on("gate-record"):
        if not status:
            hits.append(Hit("gate", "packages", 0, "gate", "status-record-missing", "-"))
        elif status != status_record(sha):
            hits.append(Hit("gate", "packages", 0, "gate", "status-record-not-for-this-commit-or-malformed", "-"))
    return Result(lines, hits, problems, [])


# ---------------------------------------------------------------- CI plants


PLANT_STEM = "zz_test_material_plant/plant"


def add_member(fmt: str, src: str, dst: str, name: str, payload: bytes) -> None:
    """Copy package `src` to `dst` with one more member `name` holding
    `payload`: under the package's own top folder for a tar."""
    data = read_public(src)
    if fmt == "wheel":
        shutil.copyfile(src, dst)
        with zipfile.ZipFile(dst, "a") as zf:
            zf.writestr(name, payload)
        return
    raw = gzip.decompress(data)
    tin = tarfile.open(fileobj=io.BytesIO(raw), mode="r:")
    top = next((t.name.split("/")[0] for t in tin.getmembers() if "/" in t.name), "package")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tout:
        for t in tin.getmembers():
            tout.addfile(t, tin.extractfile(t) if t.isreg() else None)
        ti = tarfile.TarInfo(f"{top}/{name}")
        ti.size = len(payload)
        ti.mtime = 0
        tout.addfile(ti, io.BytesIO(payload))
    with open(dst, "wb") as f:
        f.write(gzip.compress(buf.getvalue(), mtime=0))


def self_run(root: str | None, args: list[str]) -> tuple[int, str]:
    cmd = [sys.executable, os.path.abspath(__file__)] + (["--root", root] if root else []) + args
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return p.returncode, p.stdout


def last_verdict(out: str) -> str:
    v = [ln for ln in out.splitlines() if ln.startswith("VERDICT: ")]
    return v[-1] if v else ""


def run_ci_plants(root: str | None, paths: dict[str, str],
                  add: Callable[[str, str, str, str, bytes], None] = add_member) -> Result:
    """Into a copy of each real package: every test key, its halves and seeds,
    and the known answer with its halves, each whole and by key id, each in a
    file of its own; and for go/ a switch too. Each control must pass, and the
    planted copy must fail with a finding that names each planted file. `add` is
    the archive plant writer; only the selftest passes another (one that
    writes nothing), to prove the changed-nothing guard."""
    problems: list[str] = []
    lines: list[str] = []
    hits: list[Hit] = []
    r = root or ROOT
    keys = load_keys(r, problems)
    test = next((k for k in keys if k.cls == "test"), None)
    if test is None:
        problems.append("plants: no test key in the key set")
        return Result(lines, hits, problems, [])
    parts = {f"the {h} half of {k.keyid}" for k in keys if k.cls == "test" for h in ("ML-DSA-65", "Ed25519")}
    planted: list[tuple[str, bytes, str, str]] = []  # (file stem, bytes, finding, key id)
    for k in keys + load_answers(r, problems):
        if k.cls in ("test", "seed", "answer") or k.sources[0] in parts:
            kind = "answer" if k.cls == "answer" else "key"
            planted += [(f"{PLANT_STEM}{len(planted)}", k.raw.hex().encode(), f"{kind} hex", k.keyid),
                        (f"{PLANT_STEM}{len(planted) + 1}", k.keyid.encode(), f"{kind} keyid", k.keyid)]
    with tempfile.TemporaryDirectory(prefix="tm-plants-") as tmp:
        for fmt in FORMATS:
            src = paths.get(fmt)
            if not src:
                problems.append(f"plants: no --{fmt} given")
                continue
            rc0, out0 = self_run(root, ["--only", fmt, f"--{fmt}", src])
            if rc0 != 0 or last_verdict(out0) != "VERDICT: PASS":
                hits.append(Hit("plants", fmt, 0, "plant", f"control-did-not-pass-rc{rc0}", "-"))
                lines.append(out0.rstrip())
                continue
            if fmt == "go":
                dst = os.path.join(tmp, "go")
                shutil.copytree(src, dst, symlinks=True)
                os.makedirs(os.path.join(dst, "zz_test_material_plant"))
                plant = os.path.join(dst, "zz_test_material_plant", "plant.go")
                needle = b"UseFetchV1ForTests"
                with open(plant, "wb") as f:
                    f.write(b"// Package zzplant is a planted defect: it names " + needle + b".\npackage zzplant\n")
                for i, (stem, payload, _, _) in enumerate(planted):
                    with open(os.path.join(dst, f"{stem}.go"), "wb") as f:
                        f.write(b"package zzplant\n\nconst plant" + str(i).encode() + b" = \"" + payload + b"\"\n")
                wanted = [f"{stem}.go:3 {what} {kid}" for stem, _, what, kid in planted]
                wanted.append("zz_test_material_plant/plant.go:1 switch UseFetchV1ForTests -")
                changed = needle in read_public(plant) and not os.path.exists(os.path.join(src, "zz_test_material_plant"))
            else:
                dst = os.path.join(tmp, f"planted-{os.path.basename(src)}")
                last = src
                for i, (stem, payload, _, _) in enumerate(planted):
                    step = f"{dst}.{i}" if i < len(planted) - 1 else dst
                    add(fmt, last, step, f"{stem}.txt", payload + b"\n")
                    last = step
                wanted = [f"{stem}.txt:1 {what} {kid}" for stem, _, what, kid in planted]
                changed = sha256_file_bytes(read_public(src)) != sha256_file_bytes(read_public(dst))
            if not changed and on("ci-plant-changed"):
                hits.append(Hit("plants", fmt, 0, "plant", "the-plant-changed-nothing", "-"))
                continue
            rc1, out1 = self_run(root, ["--only", fmt, f"--{fmt}", dst])
            found = [ln for ln in out1.splitlines() if ln.startswith("HIT ")]
            missed = [w for w in wanted if not any(ln.endswith(w) for ln in found)]
            ok = rc1 == 1 and last_verdict(out1) == "VERDICT: FAIL" and not missed
            # No `<path>.go:` followed by a space here: CI's Go problem matcher
            # would annotate the line as an error.
            lines.append(f"plant: {fmt} control rc={rc0} {last_verdict(out0)}; {len(wanted)} plants (rc={rc1} "
                         f"{last_verdict(out1)}, {len(wanted) - len(missed)} named)")
            lines.extend(f"plant: {fmt} not named: {w.replace('.go:', '.go line ')}" for w in missed)
            if not ok:
                hits.append(Hit("plants", fmt, 0, "plant", f"plant-not-caught-rc{rc1}", "-"))
                lines.append(out1.rstrip())
    return Result(lines, hits, problems, [])


# ---------------------------------------------------------------- selftest


SELFTEST_FAILURES: list[str] = []
MUTANT_RED: dict[str, str] = {}


def expect(cond: bool, what: str) -> None:
    if not cond:
        SELFTEST_FAILURES.append(what)


def mutant(guard: str, red: bool, plant: str) -> None:
    """Record that deleting `guard` turned `plant` red (or failed to)."""
    if red:
        MUTANT_RED.setdefault(guard, plant)
    else:
        SELFTEST_FAILURES.append(f"mutant {guard}: deleting it left the plant '{plant}' green")


def det_bytes(label: str, n: int) -> bytes:
    out = b""
    i = 0
    while len(out) < n:
        out += hashlib.sha256(f"{label}/{i}".encode()).digest()
        i += 1
    return out[:n]


K_TEST = det_bytes("selftest test key", 32)
K_OTHER = det_bytes("selftest other key", 32)
K_REVOKE = det_bytes("selftest revocation key", 32)
K_LONG = det_bytes("selftest composite key", COMPOSITE_KEY_BYTES)
K_VECTOR = det_bytes("selftest vector key", COMPOSITE_KEY_BYTES)
K_ANSWER = det_bytes("selftest known answer", COMPOSITE_KEY_BYTES)
K_ANSWER_HALVES = (K_ANSWER[:COMPOSITE_ED25519_AT], K_ANSWER[COMPOSITE_ED25519_AT:])
K_SENTENCE = "a selftest key, never a trusted key: long key"
K_SEEDS = tuple(hashlib.sha256(f"{K_SENTENCE}, {h}".encode()).digest() for h in ("ML-DSA-65", "Ed25519"))
K_LONG_HALVES = (K_LONG[:COMPOSITE_ED25519_AT], K_LONG[COMPOSITE_ED25519_AT:])


def make_root(base: str) -> str:
    root = os.path.join(base, "root")

    def put(rel: str, data: bytes) -> None:
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    for v in ("fetch-v1", "fetch-v2"):
        put(f"tests/fixtures/{v}/test-key/public.hex", K_TEST.hex().encode() + b"\n")
        put(f"tests/fixtures/{v}/test-key/private.pem", b"never opened\n")
        put(f"tests/fixtures/{v}/other-key/public.hex", K_OTHER.hex().encode() + b"\n")
        put(f"tests/fixtures/{v}/other-key/private.pem", b"never opened\n")
    put("tests/fixtures/revocation-statement/key.pub.hex", K_REVOKE.hex().encode() + b"\n")
    # A fabricated folder, named in parts: no such path exists in this repository.
    put(os.path.join("tests", "fixtures", "selftest-long", "key.pub.hex"), K_LONG.hex().encode() + b"\n")
    put(os.path.join("tests", "fixtures", "selftest-long", "README.md"), f"Seeds: `{K_SENTENCE}, ML-DSA-65`.\n".encode())
    put(VECTORS, json.dumps({"cases": [
        {"name": name, "public_key": base64.b64encode(k).decode(), "refused_by": by}
        for name, k, by in (("good", K_VECTOR, []), ("bad", det_bytes("selftest refused vector", 40), ["go"]))]}).encode())
    put(CONSTANTS, json.dumps({"signature_algorithms": {"Ed25519": {}, "Composite": {"known_answer": {
        "public_key_hex": K_ANSWER.hex()}}}, "test_keys": [{"keyid": keyid_of(K_TEST), "ed25519_hex": K_TEST.hex(),
                                              "trusted_by_default": False}]}).encode())
    # Each hook allowlist row's anchor, so the real rows hold on this root: a
    # file naming the hook on the anchor's first line. A malformed anchor gets
    # no file, and every check on this root is then refused.
    anchored: dict[str, dict[int, str]] = {}
    for rows in HOOK_ALLOWLIST.values():
        for name, (_, anchor) in rows.items():
            m = ANCHOR.match(anchor)
            if m:
                anchored.setdefault(m["path"], {})[int(m["a"])] = name
    for rel, at in anchored.items():
        put(rel, "".join(f"{at.get(i, '')}\n" for i in range(1, max(at) + 1)).encode())
    return root


def tar_bytes(files: dict[str, bytes], links: dict[str, str] | None = None, fifos: tuple[str, ...] = ()) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = 0
            t.addfile(ti, io.BytesIO(data))
        for name, target in (links or {}).items():
            ti = tarfile.TarInfo(name)
            ti.type = tarfile.SYMTYPE
            ti.linkname = target
            t.addfile(ti)
        for name in fifos:
            ti = tarfile.TarInfo(name)
            ti.type = tarfile.FIFOTYPE
            t.addfile(ti)
    return buf.getvalue()


def zip_bytes(files: dict[str, bytes], methods: dict[str, int] | None = None) -> bytes:
    """A zip of `files`, every member stored (a ZipInfo's default). Each
    member named in `methods` then has its compression method field
    rewritten, in its local header and the central directory, so a reader
    meets a method it may not know."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), data)
        offsets = {i.filename: i.header_offset for i in z.infolist()}
    raw = bytearray(buf.getvalue())
    for name, method in (methods or {}).items():
        at = offsets[name]
        assert raw[at:at + 4] == b"PK\x03\x04"
        raw[at + 8:at + 10] = method.to_bytes(2, "little")
        i, hits = raw.find(b"PK\x01\x02"), 0
        while i >= 0:
            n = int.from_bytes(raw[i + 28:i + 30], "little")
            if raw[i + 46:i + 46 + n] == name.encode():
                raw[i + 10:i + 12] = method.to_bytes(2, "little")
                hits += 1
            i = raw.find(b"PK\x01\x02", i + 46 + n)
        assert hits == 1, name
    return bytes(raw)


DECOY = det_bytes("selftest release key", 32).hex().encode()
ANSWER = K_ANSWER.hex().encode()
ANSWER_PY = (b"A_KNOWN_ANSWER_PUBLIC_KEY_HEX: Final[str] = (\n"
             + b"".join(b'    "' + ANSWER[i:i + 64] + b'"\n' for i in range(0, len(ANSWER), 64)) + b")\n")
CLEAN: dict[str, dict[str, bytes]] = {
    "wheel": {
        "chtypes/__init__.py": b"from chtypes._ocifetch import _channel\n\ndef f():\n    return _channel.active()\n",
        "chtypes/_setup.py": b"def _reset_for_tests() -> None:\n    pass\n",
        "chtypes/_ocifetch/_constants.py": ANSWER_PY,
        "chtypes/_constants.py": b"RELEASE_KEYS = ('" + DECOY + b"',)\n",
        "chtypes-0.0.0.dist-info/METADATA": b"Name: chtypes\n",
    },
    "sdist": {
        "chtypes-0.0.0/pyproject.toml": b"[project]\nname = 'chtypes'\n",
        "chtypes-0.0.0/src/chtypes/_ocifetch/_constants.py": ANSWER_PY,
        "chtypes-0.0.0/src/chtypes/__init__.py": b"from . import _channel\nx = _channel.active()\n",
        "chtypes-0.0.0/src/chtypes/_ocifetch/_channel.py": b"def active():\n    return None\n",
    },
    "npm": {
        "package/package.json": b'{"name": "@x/chtypes", "files": ["dist"]}\n',
        "package/dist/index.js": b"export function resetSetupForTests() {}\nexport const k = '" + DECOY + b"';\n",
        "package/dist/ocifetch/constants.gen.js": b"export const A_KNOWN_ANSWER_PUBLIC_KEY_HEX = \"" + ANSWER + b"\";\n",
        "package/dist/ocifetch/constants.gen.d.ts":
            b"export declare const A_KNOWN_ANSWER_PUBLIC_KEY_HEX: \"" + ANSWER + b"\";\n",
        "package/dist/index.d.ts": b"export declare function resetSetupForTests(): void;\n",
    },
    "crate": {
        "chtypes-0.0.0/Cargo.toml": b"[package]\nname = \"chtypes\"\n",
        "chtypes-0.0.0/src/ocifetch/constants.rs":
            b"pub const A_KNOWN_ANSWER_PUBLIC_KEY_HEX: &str = \"" + ANSWER + b"\";\n",
        "chtypes-0.0.0/src/lib.rs": b"pub const RELEASE: &str = \"" + DECOY + b"\";\n",
    },
}
GO_CLEAN = {
    "go.mod": b"module example.com/selftest\n\ngo 1.21\n",
    "internal/ocifetch/constants_gen.go": b"package ocifetch\n\nconst AKnownAnswerPublicKeyHex = `" + ANSWER + b"`\n",
    "p/p.go": b"package p\n\nconst Release = \"" + DECOY + b"\"\n",
    "p/linked.go": b"//go:build chtypes_linked\n\npackage p\n\nconst Linked = 1\n",
    "p/seams.go": (b"//go:build chtypes_testseams\n\npackage p\n\n// UseFetchV1ForTests is a seam.\n"
                   b"const seamKey = \"" + K_TEST.hex().encode() + b"\"\n"),
    "p/p_test.go": b"package p\n\nconst testKey = \"" + K_TEST.hex().encode() + b"\"\n",
}


def build_pkg(base: str, fmt: str, files: dict[str, bytes], name: str, links: dict[str, str] | None = None,
              fifos: tuple[str, ...] = (), zip_methods: dict[str, int] | None = None,
              outside: dict[str, bytes] | None = None) -> str:
    """A synthetic package of `fmt` in `base`. For Go, a module folder: each of
    `links` is a symbolic link, and `outside` files are written beside the
    module, outside it."""
    os.makedirs(base, exist_ok=True)
    if fmt == "go":
        d = os.path.join(base, name)
        for rel, data in list(files.items()) + [(os.path.join("..", r), b) for r, b in (outside or {}).items()]:
            p = os.path.join(d, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        for rel, target in (links or {}).items():
            p = os.path.join(d, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            os.symlink(target, p)
        os.makedirs(d, exist_ok=True)
        return d
    ext = {"wheel": ".whl", "sdist": ".tar.gz", "npm": ".tgz", "crate": ".crate"}[fmt]
    path = os.path.join(base, name + ext)
    data = zip_bytes(files, zip_methods) if fmt == "wheel" else gzip.compress(tar_bytes(files, links, fifos), mtime=0)
    with open(path, "wb") as f:
        f.write(data)
    return path


GO_EXCLUDED_BY_DESIGN = ("p/seams.go", "p/p_test.go")


def tree_bytes(path: str, exclude: tuple[str, ...] = ()) -> bytes:
    if os.path.isdir(path):
        out = b""
        for d, dns, ns in os.walk(path):
            dns.sort()
            for n in sorted(ns):
                rel = os.path.relpath(os.path.join(d, n), path)
                if rel in exclude:
                    continue
                out += rel.encode() + b"\0" + read_public(os.path.join(d, n)) + b"\0"
        return out
    return read_public(path)


def all_member_bytes(path: str, exclude: tuple[str, ...] = ()) -> bytes:
    """Every byte a needle could be found in: the package file, and its members."""
    if os.path.isdir(path):
        return tree_bytes(path, exclude)
    data = read_public(path)
    probs: list[str] = []
    out = data
    if data.startswith(b"PK"):
        ms = zip_members(data, "", "x", probs)
    else:
        raw = gzip.decompress(data)
        ms = tar_members(raw, "", "x", probs)
        out += raw  # the tar stream: a member this reader skips still shows its name
    for n, d in ms:
        out += n.encode() + b"\0" + (d or b"") + b"\0"
        if d is not None and sniff(d) in ("zip", "gzip", "tar"):
            for n2, d2 in open_archive(sniff(d) or "", d, "", "x", probs) or []:
                out += n2.encode() + b"\0" + (d2 or b"") + b"\0"
    return out


def member_paths(path: str) -> set[str]:
    """The paths a synthetic package holds: a Go module folder's files, or an
    archive's member names."""
    if os.path.isdir(path):
        return {os.path.relpath(os.path.join(d, n), path) for d, _, ns in os.walk(path) for n in ns}
    data = read_public(path)
    if data.startswith(b"PK"):
        return set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    return set(tarfile.open(fileobj=io.BytesIO(gzip.decompress(data)), mode="r:").getnames())


@dataclass
class Plant:
    label: str
    fmt: str
    add: dict[str, bytes]
    needle: bytes
    expect: str           # FAIL or REFUSED or PASS
    names: tuple[str, ...]  # substrings each required in the output (HIT or REFUSED lines)
    guards: tuple[str, ...] = ()
    drop: tuple[str, ...] = ()
    links: dict[str, str] | None = None
    replace_all: bool = False
    fifos: tuple[str, ...] = ()
    zip_methods: dict[str, int] | None = None
    outside: dict[str, bytes] | None = None
    # Environment variables set while the plant is checked; `{beside}` is the
    # folder that holds the Go module and its `outside` files.
    env: dict[str, str] | None = None


@contextlib.contextmanager
def plant_env(p: Plant, path: str) -> Iterator[None]:
    env = {k: v.replace("{beside}", os.path.dirname(path)) for k, v in (p.env or {}).items()}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def go_h1(files: dict[str, bytes]) -> str:
    """The go command's `h1:` hash of a set of files (its dirhash Hash1), for
    a go.sum line."""
    summary = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in sorted(files.items()))
    return "h1:" + base64.b64encode(hashlib.sha256(summary.encode()).digest()).decode()


def plants() -> list[Plant]:
    kt, ko, kr, kl = (keyid_of(k) for k in (K_TEST, K_OTHER, K_REVOKE, K_LONG))
    th = K_TEST.hex()
    P: list[Plant] = []

    # One key plant and one switch plant per format.
    sample = {"wheel": "chtypes/zz.py", "sdist": "chtypes-0.0.0/src/chtypes/zz.py", "npm": "package/dist/zz.js",
              "crate": "chtypes-0.0.0/src/zz.rs", "go": "p/zz.go"}
    for fmt in FORMATS:
        m = sample[fmt]
        pre = b"package p\n\n" if fmt == "go" else b""
        com = b"# " if m.endswith(".py") else b"// "
        P.append(Plant(f"{fmt}: the test key in hex", fmt, {m: pre + com + b"k = " + th.encode() + b"\n"},
                       th.encode(), "FAIL", (f" {m}:", f" key hex {kt}"), ("key-hex",)))
        P.append(Plant(f"{fmt}: a switch name", fmt, {m: pre + com + b"see UseDevChannelForTests\n"},
                       b"UseDevChannelForTests", "FAIL", (" switch UseDevChannelForTests -",), ("switch",)))
    # One plant per key class, and the 1,984-byte key.
    w = "chtypes/k.txt"
    P.append(Plant("an untrusted key (other-key)", "wheel", {w: K_OTHER.hex().encode()}, K_OTHER.hex().encode(),
                   "FAIL", (f" key hex {ko}",), ("key-hex",)))
    P.append(Plant("an untrusted key (revocation)", "wheel", {w: K_REVOKE.hex().encode()}, K_REVOKE.hex().encode(),
                   "FAIL", (f" key hex {kr}",), ("key-hex",)))
    P.append(Plant("a 1,984-byte key", "wheel", {w: K_LONG.hex().encode()}, K_LONG.hex().encode(),
                   "FAIL", (f" key hex {kl}",), ("key-hex",)))
    for label, raw in zip(("ML-DSA-65", "Ed25519"), K_LONG_HALVES):
        P.append(Plant(f"the {label} half of a composite key", "wheel", {w: b"k = " + raw.hex().encode() + b"\n"},
                       raw.hex().encode(), "FAIL", (f" key hex {keyid_of(raw)}",), ("key-halves",)))
    for label, raw in zip(("ML-DSA-65", "Ed25519"), K_SEEDS):
        P.append(Plant(f"the {label} seed of a composite key", "wheel", {w: b"k = " + raw.hex().encode() + b"\n"},
                       raw.hex().encode(), "FAIL", (f" key hex {keyid_of(raw)}",), ("key-seed",)))
    P.append(Plant("the sentence of a composite key's seeds", "wheel", {w: K_SENTENCE.encode()}, K_SENTENCE.encode(),
                   "FAIL", (" sentence seed-sentence -",), ("key-sentence",)))
    P.append(Plant("a published vector's key", "wheel", {w: K_VECTOR.hex().encode()}, K_VECTOR.hex().encode(),
                   "FAIL", (f" key hex {keyid_of(K_VECTOR)}",), ("key-vectors",)))
    # The known answer, in each package: whole, each half and each key id in
    # another file, and a second time in its own file.
    for fmt in FORMATS:
        m = sample[fmt]
        own = next(f for f in (GO_CLEAN if fmt == "go" else CLEAN[fmt]) if f.endswith(ANSWER_PLACES[fmt]))
        pre, com = (b"package p\n\n", b"// ") if fmt == "go" else (b"", b"# " if m.endswith(".py") else b"// ")
        for label, raw in (("", K_ANSWER), ("'s ML-DSA-65 half", K_ANSWER_HALVES[0]), ("'s Ed25519 half", K_ANSWER_HALVES[1])):
            for what, text in (("hex", raw.hex().encode()), ("keyid", keyid_of(raw).encode())):
                P.append(Plant(f"{fmt}: the known answer{label} ({what}) in another file", fmt, {m: pre + com + text + b"\n"},
                               com + text, "FAIL", (f" {m}:", f" answer {what} {keyid_of(raw)}"), ("answer",)))
        named = b"A_KNOWN_ANSWER_PUBLIC_KEY_HEX = \"" + ANSWER + b"\"\n"
        P.append(Plant(f"{fmt}: the known answer's constant in another file", fmt, {m: pre + com + named}, named, "FAIL",
                       (f" {m}:", f" answer hex {keyid_of(K_ANSWER)}"), ("answer-place",)))
        base = (GO_CLEAN if fmt == "go" else CLEAN[fmt])[own]
        P.append(Plant(f"{fmt}: the known answer twice in its own file", fmt, {own: base + com + named}, com + named, "FAIL",
                       (f" {own}:", f" answer hex {keyid_of(K_ANSWER)}"), ("answer-once",)))
    # One plant per encoding.
    up = th.upper().encode()
    split = ('"' + '" "'.join(th[i:i + 8] for i in range(0, 64, 8)) + '"\n').encode()
    xs = ", ".join(f"0x{b:02x}" for b in K_TEST).encode()
    esc = "".join(f"\\x{b:02X}" for b in K_TEST).encode()
    dec = ", ".join(str(b) for b in K_TEST).encode()
    dec_u8 = ", ".join(f"{b}u8" for b in K_TEST).encode()
    dec_u8_first = ", ".join(f"{b}u8" if i == 0 else str(b) for i, b in enumerate(K_TEST)).encode()
    dec_u8_under = ", ".join(f"{b}_u8" for b in K_TEST).encode()
    dec_spaced = " ".join(str(b) for b in K_TEST).encode()

    def dec_comment(sep: bytes) -> bytes:
        """The test key as a decimal array, `sep` (holding a comment) after
        its 16th element."""
        half = [str(b).encode() for b in K_TEST]
        return b"[" + b", ".join(half[:16]) + sep + b", ".join(half[16:]) + b"]\n"

    std = base64.b64encode(b"\x00" + K_TEST)
    url = base64.urlsafe_b64encode(b"\x00\x00" + K_TEST).rstrip(b"=")
    pem = b"-----BEGIN PUBLIC KEY-----\n" + b"\n".join(
        [base64.b64encode(b"\x30\x2a\x30\x05\x06\x03\x2b\x65\x70\x03\x21\x00" + K_TEST)[i:i + 20]
         for i in range(0, 60, 20)]) + b"\n-----END PUBLIC KEY-----\n"
    for label, content, needle, enc, guard in (
            ("hex, uppercase", b"K = '" + up + b"'\n", up, "hex", "key-hex"),
            ("hex digits split over literals", split, split, "hex-digits-in-order", "key-hex-in-order"),
            ("0x bytes", b"[" + xs + b"]\n", xs, "0x-bytes", "key-0x"),
            ("\\x escapes", b"b'" + esc + b"'\n", esc, "0x-bytes", "key-0x"),
            ("decimal bytes", b"[" + dec + b"]\n", dec, "decimal-bytes", "key-decimal"),
            ("decimal bytes, each u8-suffixed", b"[" + dec_u8 + b"]\n", dec_u8, "decimal-bytes", "key-decimal"),
            ("decimal bytes, the first u8-suffixed", b"[" + dec_u8_first + b"]\n", dec_u8_first, "decimal-bytes",
             "key-decimal"),
            ("decimal bytes, each _u8-suffixed", b"[" + dec_u8_under + b"]\n", dec_u8_under, "decimal-bytes",
             "key-decimal"),
            ("decimal bytes inside a run split by values over 255", b"[300, " + dec + b", 400]\n", dec,
             "decimal-bytes", "decimal-split"),
            ("decimal bytes in prose, the last one ending a sentence", b"The key bytes are " + dec + b".\n",
             dec + b".", "decimal-bytes", "decimal-period"),
            ("decimal bytes after a period", b"v." + dec + b"\n", b"v." + dec, "decimal-bytes", "decimal-period"),
            ("decimal bytes, a // comment inside the array", dec_comment(b", // half\n"),
             dec_comment(b", // half\n"), "decimal-bytes", "decimal-gaps"),
            ("decimal bytes, a /* */ comment inside the array", dec_comment(b", /* half */ "),
             dec_comment(b", /* half */ "), "decimal-bytes", "decimal-gaps"),
            ("decimal bytes, a # comment inside the list", dec_comment(b",  # half\n    "),
             dec_comment(b",  # half\n    "), "decimal-bytes", "decimal-gaps"),
            ("base64 at offset 1", b"x = '" + std + b"'\n", std, "base64", "key-base64"),
            ("base64url unpadded at offset 2", b"x = '" + url + b"'\n", url, "base64url", "key-base64"),
            ("base64 wrapped (PEM)", pem, pem, "base64-in-order", "key-base64-in-order"),
            ("raw bytes", b"\x00\x01" + K_TEST + b"\xff", K_TEST, "raw", "key-raw"),
            ("the key id", b"id = '" + kt.encode() + b"'\n", kt.encode(), "keyid", "key-id"),
            ("the key id, uppercase", b"id = '" + kt.upper().encode() + b"'\n", kt.upper().encode(), "keyid", "key-id"),
            ("the key id split", b"'" + kt[:8].encode() + b"' + '" + kt[8:].encode() + b"'\n",
             kt[8:].encode(), "keyid-in-order", "key-id-in-order"),
    ):
        P.append(Plant(f"encoding: {label}", "wheel", {"chtypes/enc.bin": content}, needle, "FAIL",
                       (f" key {enc} {kt}",), (guard,)))
    # Go's `%v` of a byte slice: decimals separated by single spaces, in a text
    # member and in a Go file.
    P.append(Plant("encoding: decimal bytes, space-separated, in a .txt member", "wheel",
                   {"chtypes/enc.txt": b"key: [" + dec_spaced + b"]\n"}, dec_spaced, "FAIL",
                   (f"chtypes/enc.txt:1 key decimal-bytes {kt}",), ("key-decimal",)))
    P.append(Plant("encoding: decimal bytes, space-separated, in a .go file", "go",
                   {"p/zz.go": b"package p\n\n// key: [" + dec_spaced + b"]\n"}, dec_spaced, "FAIL",
                   (f"p/zz.go:3 key decimal-bytes {kt}",), ("key-decimal",)))
    # Names that say private key, never read.
    for name in ("chtypes/private.pem", "chtypes/keys/PRIVATE_key.txt", "chtypes/signer.key"):
        P.append(Plant(f"name: {name}", "wheel", {name: b"anything"}, name.encode(), "FAIL",
                       (f" {name} name private-key-name",), ("name",)))
    P.append(Plant("name: a link to a private key", "crate", {}, b"private.pem", "FAIL",
                   (" name private-key-name",), ("name",),
                   links={"chtypes-0.0.0/src/signer": "../../tests/fixtures/test-key/private.pem"}))
    # Nested archives: one level opened, two refused, an unread compressor refused.
    inner_zip = zip_bytes({"deep/k.txt": th.encode()})
    inner_tgz = gzip.compress(tar_bytes({"deep/k.txt": b"see allowOverridesForTests"}), mtime=0)
    two_deep = zip_bytes({"a.zip": zip_bytes({"b.txt": b"x"})})
    P.append(Plant("nested: a zip member holding the key", "npm", {"package/dist/blob.zip": inner_zip},
                   th.encode(), "FAIL", (f"package/dist/blob.zip!deep/k.txt:1 key hex {kt}",), ("nested",)))
    P.append(Plant("nested: a tar.gz member holding a switch", "sdist", {"chtypes-0.0.0/data.tar.gz": inner_tgz},
                   b"allowOverridesForTests", "FAIL", ("data.tar.gz!deep/k.txt:1 switch allowOverridesForTests",),
                   ("nested",)))
    P.append(Plant("nested: an archive two levels deep", "wheel", {"chtypes/two.zip": two_deep}, b"a.zip",
                   "REFUSED", ("two levels deep",), ("nested",)))
    P.append(Plant("tar: a member that is neither a file, a folder nor a link", "crate", {}, b"chtypes-0.0.0/src/pipe",
                   "REFUSED", ("member chtypes-0.0.0/src/pipe is neither a file, a folder nor a link",),
                   ("tar-irregular",), fifos=("chtypes-0.0.0/src/pipe",)))
    P.append(Plant("zip: a member compressed with a method the reader lacks", "wheel", {"chtypes/blob.bin": b"x" * 64},
                   b"chtypes/blob.bin", "REFUSED", ("member chtypes/blob.bin cannot be read (NotImplementedError",),
                   ("zip-unreadable",), zip_methods={"chtypes/blob.bin": 99}))
    P.append(Plant("nested: an xz member", "crate", {"chtypes-0.0.0/data.xz": b"\xfd7zXZ\x00" + b"\x00" * 40},
                   b"\xfd7zXZ", "REFUSED", ("compressed with xz",), ("unread-compressed",)))
    # Hooks: a new name, an allowlisted name in its own binding, and in another.
    P.append(Plant("hook: an unlisted ForTests name", "npm", {"package/dist/zz.js": b"export function primeCacheForTests() {}\n"},
                   b"primeCacheForTests", "FAIL", (" hook primeCacheForTests -",), ("hook",)))
    P.append(Plant("hook: an unlisted _FOR_TESTS name", "crate", {"chtypes-0.0.0/src/zz.rs": b"static DEADLINE_FOR_TESTS: u8 = 0;\n"},
                   b"DEADLINE_FOR_TESTS", "FAIL", (" hook DEADLINE_FOR_TESTS -",), ("hook",)))
    P.append(Plant("hook: an unlisted ForTesting name", "go", {"p/zz.go": b"package p\n\nfunc resetForTesting() {}\n"},
                   b"resetForTesting", "FAIL", (" hook resetForTesting -",), ("hook",)))
    P.append(Plant("hook: a name with ForTests inside it", "npm",
                   {"package/dist/zz.js": b"export function resetForTestsOnly() {}\n"},
                   b"resetForTestsOnly", "FAIL", (" hook resetForTestsOnly -",), ("hook",)))
    P.append(Plant("hook: a name with _for_tests inside it", "wheel",
                   {"chtypes/zz.py": b"def reset_for_tests_only():\n    pass\n"},
                   b"reset_for_tests_only", "FAIL", (" hook reset_for_tests_only -",), ("hook",)))
    P.append(Plant("hook: another binding's allowed name", "wheel", {"chtypes/zz.py": b"def resetSetupForTests(): pass\n"},
                   b"resetSetupForTests", "FAIL", (" hook resetSetupForTests -",), ("hook",)))
    # The import rule, every form.
    for label, src, what in (
            ("plain", b"from chtypes._ocifetch._channel import active\n", "from_chtypes._ocifetch._channel_import_active"),
            ("relative, aliased", b"from ._channel import active as current\n", "from_._channel_import_active_as_current"),
            ("parenthesized, several names", b"from ._channel import (\n    Channel,\n    active,\n)\n",
             "from_._channel_import_active"),
            ("several names on one line", b"from ._channel import Channel, active\n", "from_._channel_import_active"),
            ("a backslash continuation", b"from ._channel import Channel, \\\n    active\n", "from_._channel_import_active"),
            ("a star import", b"from ._channel import *\n", "from_._channel_import_*"),
            ("a kept reference", b"from . import _channel\n_active = _channel.active\n", "_channel.active_kept_uncalled"),
            ("a kept reference through an alias", b"from chtypes._ocifetch import _channel as _ch\nf = _ch.active\n",
             "_channel.active_kept_uncalled"),
    ):
        P.append(Plant(f"import: {label}", "wheel", {"chtypes/_ocifetch/zz.py": src}, src, "FAIL",
                       (f" import {what} -",), ("import",)))
    P.append(Plant("import: a file Python cannot parse", "sdist", {"chtypes-0.0.0/src/chtypes/bad.py": b"def (:\n"},
                   b"def (:", "REFUSED", ("cannot be parsed as Python",), ("import",)))
    # Go: which files count.
    for label, content, needle, exp, names, guards in (
            ("Go: a darwin-only file holding the key", b"//go:build darwin\n\npackage p\n\nconst k = \"" + th.encode() + b"\"\n",
             th.encode(), "FAIL", (f"p/zz.go:5 key hex {kt}",), ("go-union",)),
            ("Go: a linked-only file holding the key", b"//go:build chtypes_linked && linux\n\npackage p\n\nconst k = \"" + th.encode() + b"\"\n",
             th.encode(), "FAIL", (f"p/zz.go:5 key hex {kt}",), ("go-union",)),
            ("Go: a windows-only file holding the key", b"//go:build windows\n\npackage p\n\nconst k = \"" + th.encode() + b"\"\n",
             th.encode(), "FAIL", (f"p/zz.go:5 key hex {kt}",), ()),
            # Only a build that sets a tag of its own compiles this file: the
            # listing names it on no port, and the walk reads it (as does the
            # rule that reads a listed package's folder).
            ("Go: a file only a tag no port sets compiles, holding the key",
             b"//go:build chtypes_extra\n\npackage p\n\nconst k = \"" + th.encode() + b"\"\n",
             th.encode(), "FAIL", (f"p/zz.go:5 key hex {kt}",), ()),
            ("Go: a test-seams file holding the key passes", b"//go:build chtypes_testseams\n\npackage p\n\nconst k2 = \"" + th.encode() + b"\"\n",
             th.encode(), "PASS", ("p/seams.go, p/zz.go",), ()),
    ):
        P.append(Plant(label, "go", {"p/zz.go": content}, needle, exp, names, guards))
    # A whole package only that tag compiles: no listing names its folder, so
    # the walk alone reads it.
    P.append(Plant("Go: a package only a tag no port sets compiles, holding the key", "go",
                   {"internal/extra/e.go": b"//go:build chtypes_extra\n\npackage extra\n\nconst k = \""
                                           + th.encode() + b"\"\n"},
                   th.encode(), "FAIL", (f"internal/extra/e.go:5 key hex {kt}",), ("go-walk",)))
    # A file only a `-race` build compiles, embedding a file: no listing
    # names either, so the .go file FAILs by name, whatever it embeds.
    P.append(Plant("Go: a file only a race build compiles, embedding a file", "go",
                   {"p/zz_race.go": b"//go:build race\n\npackage p\n\nimport _ \"embed\"\n\n//go:embed zz.bin\nvar zz []byte\n",
                    "p/zz.bin": b"no key here\n"},
                   b"//go:build race", "FAIL", ("p/zz_race.go go-file not-compiled-by-any-listing -",),
                   ("go-unlisted",)))
    # The same inside a package in a folder the walk skips (`_fixtures/`),
    # which a shipped file imports: the folder of every listed package is
    # read, so a file there that only a race build compiles is read too, and
    # FAILs by name.
    fx_uses = {"p/uses.go": b"package p\n\nimport \"example.com/selftest/_fixtures\"\n\nvar _ = fixtures.K\n",
               "_fixtures/keys.go": b"package fixtures\n\nconst K = 1\n"}
    P.append(Plant("Go: a race-only file holding the key, in a `_fixtures` package a shipped file imports", "go",
                   dict(fx_uses, **{"_fixtures/zz_race.go": b"//go:build race\n\npackage fixtures\n\nconst R = \""
                                                           + th.encode() + b"\"\n"}),
                   th.encode(), "FAIL", (f"_fixtures/zz_race.go:5 key hex {kt}",
                                         "_fixtures/zz_race.go go-file not-compiled-by-any-listing -"),
                   ("go-listed-dirs",)))
    P.append(Plant("Go: a race-only file embedding a file, in a `_fixtures` package a shipped file imports", "go",
                   dict(fx_uses, **{"_fixtures/zz_race.go": b"//go:build race\n\npackage fixtures\n\nimport _ \"embed\"\n\n"
                                                           b"//go:embed k.hex\nvar k string\n",
                                    "_fixtures/k.hex": th.encode() + b"\n"}),
                   b"//go:embed k.hex", "FAIL", ("_fixtures/zz_race.go go-file not-compiled-by-any-listing -",),
                   ("go-listed-dirs",)))
    # A file whose //go:build line is exactly `ignore` is exempt: not read,
    # not flagged, named in the census. Any other form is read and, if no
    # listing compiles it, flagged: `ignore || linux` (linux compiles it),
    # `ignore || chtypes_extra` (nothing does), `ignore` inside a /* */
    # comment above a `race` constraint (only a race build does), `tools`.
    # And `ignore` inside a /* */ comment below `// +build chtypes_extra` and
    # a blank line (only a build with that tag does): its one //go:build-
    # shaped line is `ignore`, so only the rule that every line before the
    # package clause is blank or a `//` comment keeps it from the exemption.
    P.append(Plant("Go: a file whose //go:build line is exactly `ignore`, holding a switch, passes", "go",
                   {"p/gen.go": b"// A generator.\n//go:build ignore\n\npackage main\n\n// see UseDevChannelForTests\n"},
                   b"UseDevChannelForTests", "PASS",
                   ("census: go 1 files whose //go:build line is exactly `ignore` (no build compiles them), exempt, "
                    "not read: p/gen.go", "census: go 0 non-test files no listing compiles", " 0 hits"),
                   ("go-ignore-exempt",)))
    for label, line, names in (
            ("`ignore || linux`", b"//go:build ignore || linux\n", (f"p/zz.go:5 key hex {kt}",)),
            ("`ignore || chtypes_extra`", b"//go:build ignore || chtypes_extra\n",
             (f"p/zz.go:5 key hex {kt}", "p/zz.go go-file not-compiled-by-any-listing -")),
            ("`ignore` in a /* */ comment above `race`", b"/*\n//go:build ignore\n*/\n//go:build race\n",
             (f"p/zz.go:8 key hex {kt}", "p/zz.go go-file not-compiled-by-any-listing -")),
            ("`ignore` in a /* */ comment below `// +build chtypes_extra`",
             b"// +build chtypes_extra\n\n/*\n//go:build ignore\n*/\n",
             (f"p/zz.go:9 key hex {kt}", "p/zz.go go-file not-compiled-by-any-listing -")),
    ):
        P.append(Plant(f"Go: a file under {label} holding the key", "go",
                       {"p/zz.go": line + b"\npackage p\n\nconst k = \"" + th.encode() + b"\"\n"},
                       th.encode(), "FAIL", names, ()))
    P.append(Plant("Go: a file under `//go:build tools`", "go", {"tools.go": b"//go:build tools\n\npackage tools\n"},
                   b"//go:build tools", "FAIL", ("tools.go go-file not-compiled-by-any-listing -",), ("go-unlisted",)))
    # A file only a darwin build embeds: no walk reads a .txt, so only the
    # darwin listing names it.
    P.append(Plant("Go: a file embedded only on darwin holding the key", "go",
                   {"p/zz.go": b"//go:build darwin\n\npackage p\n\nimport _ \"embed\"\n\n//go:embed zz.txt\nvar zz string\n",
                    "p/zz.txt": th.encode() + b"\n"},
                   th.encode(), "FAIL", (f"p/zz.txt:1 key hex {kt}",), ("go-union",)))
    # A seam is a file whose own //go:build line requires the tag: one the tag
    # merely enables is read like any other. Under `|| windows` the windows
    # listing compiles it too; under `|| chtypes_extra` only the seams-tagged
    # listing does, and the seam rule alone decides.
    for label, expr, guards in (
            ("Go: a file under `chtypes_testseams || windows` holding a switch", b"windows", ()),
            ("Go: a file under `chtypes_testseams || chtypes_extra` holding a switch", b"chtypes_extra",
             ("go-seam-expr",)),
    ):
        P.append(Plant(label, "go", {"p/zz.go": b"//go:build chtypes_testseams || " + expr
                                                + b"\n\npackage p\n\n// see UseDevChannelForTests\n"},
                       b"UseDevChannelForTests", "FAIL", ("p/zz.go:5 switch UseDevChannelForTests -",), guards))
    # A file the seams tag merely enables, importing a package in a folder the
    # walk skips: the tagged listing compiles both, so both are read. Under
    # `|| windows`, and under a tag no platform sets (only the tagged listing
    # compiles that one; its package's folder is read as well, so two rules
    # read `_fixtures/keys.go`).
    fixtures = {"_fixtures/keys.go": b"package fixtures\n\nconst K = \"" + th.encode() + b"\"\n"}
    for label, expr, guards in (
            ("Go: a `_fixtures` package only a `chtypes_testseams || windows` file imports", b"windows", ()),
            ("Go: a `_fixtures` package only a `chtypes_testseams || chtypes_extra` file imports", b"chtypes_extra", ()),
    ):
        P.append(Plant(label, "go", dict(fixtures, **{
            "p/zz.go": b"//go:build chtypes_testseams || " + expr + b"\n\npackage p\n\n"
                       b"import \"example.com/selftest/_fixtures\"\n\nvar _ = fixtures.K\n"}),
            th.encode(), "FAIL", (f"_fixtures/keys.go:3 key hex {kt}",), guards))
    # What only such a file embeds: no walk reads a .txt, so only the tagged
    # listing names it.
    P.append(Plant("Go: a file embedded only by a `chtypes_testseams || chtypes_extra` file, holding the key", "go",
                   {"p/zz.go": b"//go:build chtypes_testseams || chtypes_extra\n\npackage p\n\nimport _ \"embed\"\n\n"
                               b"//go:embed zz.txt\nvar zz string\n",
                    "p/zz.txt": th.encode() + b"\n"},
                   th.encode(), "FAIL", (f"p/zz.txt:1 key hex {kt}",), ("go-tag-read",)))
    P.append(Plant("Go: a conjunction with the test-seams tag passes", "go",
                   {"p/zz.go": b"//go:build linux && (chtypes_testseams && !windows)\n\npackage p\n\n"
                               b"// see UseDevChannelForTests\n"},
                   b"UseDevChannelForTests", "PASS", ("p/seams.go, p/zz.go",), ()))
    # A whole package that only windows compiles: the windows listing names it,
    # and the walk finds it too.
    P.append(Plant("Go: a windows-only package holding a switch", "go",
                   {"internal/winonly/w.go": b"//go:build windows\n\npackage winonly\n\n// see UseDevChannelForTests\n"},
                   b"UseDevChannelForTests", "FAIL", ("internal/winonly/w.go:5 switch UseDevChannelForTests -",), ()))
    # What only a port off the floor compiles, and that the walk does not
    # read: a file it embeds, and a package in a folder the walk skips that
    # only its files import.
    win_imports = b"package p\n\nimport \"example.com/selftest/%s\"\n\nvar _ = keys.K\n"
    keys_go = b"package keys\n\nconst K = \"" + th.encode() + b"\"\n"
    for label, files, member in (
            ("Go: a windows-only file embedding a file that holds the key",
             {"p/zz_windows.go": b"package p\n\nimport _ \"embed\"\n\n//go:embed zz.hex\nvar zz string\n",
              "p/zz.hex": th.encode() + b"\n"}, "p/zz.hex:1"),
            ("Go: a windows-only package embedding a file that holds the key",
             {"internal/winonly/w.go": b"//go:build windows\n\npackage winonly\n\nimport _ \"embed\"\n\n"
                                       b"//go:embed k.json\nvar K string\n",
              "internal/winonly/k.json": b'{"k": "' + th.encode() + b'"}\n'}, "internal/winonly/k.json:1"),
            ("Go: a `_fixtures` package only a windows-only file imports",
             {"_fixtures/keys.go": keys_go, "p/zz_windows.go": win_imports % b"_fixtures"}, "_fixtures/keys.go:3"),
            ("Go: a testdata package only a windows-only file imports",
             {"p/testdata/keys/keys.go": keys_go, "p/zz_windows.go": win_imports % b"p/testdata/keys"},
             "p/testdata/keys/keys.go:3"),
    ):
        P.append(Plant(label, "go", files, th.encode(), "FAIL", (f"{member} key hex {kt}",), ("go-ports",)))
    # On a port where one package cannot load, the others are still read.
    P.append(Plant("Go: a port off the floor where one package cannot load still has the others read", "go",
                   {"p/zz_windows.go": b"package p\n\nimport _ \"embed\"\n\n//go:embed zz.hex\nvar zz string\n",
                    "p/zz.hex": th.encode() + b"\n", "r/r.go": b"package r\n", "r/r_windows.go": b"package q\n"},
                   th.encode(), "FAIL", (f"p/zz.hex:1 key hex {kt}",), ("go-list-e",)))
    # A port off the floor where the module cannot load (a package it needs
    # has no file for windows) is counted, not refused.
    P.append(Plant("Go: a port off the floor that does not list cleanly passes, counted", "go",
                   {"q/q.go": b"//go:build !windows\n\npackage q\n\nconst Q = 1\n",
                    "p/uses.go": b"package p\n\nimport \"example.com/selftest/q\"\n\nvar _ = q.Q\n"},
                   b"//go:build !windows", "PASS",
                   (", 6 not clean (windows/386 tags=[] 2 errors, windows/386 tags=[chtypes_linked] 2 errors, ",), ()))
    # What the walk skips, as `./...` does: testdata/, `_` and `.` folders, and
    # a nested module. Each holds a switch name, and the run passes.
    skipped = b"package q\n\n// see UseDevChannelForTests\n"
    P.append(Plant("Go: testdata, `_` and `.` folders and a nested module are not read", "go",
                   {"p/testdata/q.go": skipped, "_tools/q.go": skipped, ".cache/q.go": skipped,
                    "nested/go.mod": b"module example.com/nested\n\ngo 1.21\n", "nested/q.go": skipped},
                   b"UseDevChannelForTests", "PASS", ("census: go 0 non-test files no listing compiles",
                                                      "census: go nested modules in the tree: nested; imported by the "
                                                      "module's packages, so read: none", " 0 hits"), ()))
    # A nested module that a shipped file imports: a consumer compiles it, so
    # its packages are read; one whose files lie outside the tree is refused.
    # Both rules read these two: the module is replaced by a folder, and its
    # path lies under the module's.
    nested_mod = (b"module example.com/selftest\n\ngo 1.21\n\nrequire example.com/selftest/fixtures v0.0.0\n\n"
                  b"replace example.com/selftest/fixtures => ")
    uses = {"p/uses.go": b"package p\n\nimport \"example.com/selftest/fixtures\"\n\nvar UsesK = fixtures.K\n"}
    fixture_mod = {"fixtures/go.mod": b"module example.com/selftest/fixtures\n\ngo 1.21\n",
                   "fixtures/keys.go": b"package fixtures\n\nconst K = \"" + th.encode() + b"\"\n"}
    P.append(Plant("Go: a nested module a shipped file imports holding the key", "go",
                   dict(uses, **fixture_mod, **{"go.mod": nested_mod + b"./fixtures\n"}),
                   th.encode(), "FAIL", (f"fixtures/keys.go:3 key hex {kt}",
                                         "census: go nested modules in the tree: fixtures; imported by the module's "
                                         "packages, so read: example.com/selftest/fixtures"), ()))
    P.append(Plant("Go: a nested module a shipped file imports, outside the tree", "go",
                   dict(uses, **{"go.mod": nested_mod + b"../fixtures-out\n"}),
                   b"../fixtures-out", "REFUSED", ("fixtures-out/keys.go lies outside",), ("go-outside",),
                   outside={"fixtures-out/" + k.split("/", 1)[1]: v for k, v in fixture_mod.items()}))
    # A `/v2` module's nested module, at the path a consumer fetches it by
    # (`<path less /v2>/fixtures`), replaced by its folder: both rules read it.
    v2_mod = b"module example.com/selftest/v2\n\ngo 1.21\n\nrequire example.com/selftest/fixtures v0.0.0\n"
    P.append(Plant("Go: a /v2 module's nested module, at the path a consumer fetches it by, holding the key", "go",
                   dict(uses, **fixture_mod,
                        **{"go.mod": v2_mod + b"\nreplace example.com/selftest/fixtures => ./fixtures\n"}),
                   th.encode(), "FAIL", (f"fixtures/keys.go:3 key hex {kt}",
                                         "packages, so read: example.com/selftest/fixtures"), ()))
    # The same module replaced by a clean copy in another folder, while its
    # own folder holds the key: a consumer ignores the replace and fetches
    # ./fixtures, so the run is refused. Replaced by a link to its own folder,
    # another spelling of the same folder, it is read and FAILs on the key.
    v2_replace = v2_mod + b"\nreplace example.com/selftest/fixtures => "
    P.append(Plant("Go: a /v2 module's nested module replaced by a clean copy, its own folder holding the key", "go",
                   dict(uses, **fixture_mod, **{"go.mod": v2_replace + b"./_clean\n",
                                                "_clean/go.mod": fixture_mod["fixtures/go.mod"],
                                                "_clean/keys.go": b"package fixtures\n\nconst K = \"clean\"\n"}),
                   b"=> ./_clean", "REFUSED",
                   ("the nested module example.com/selftest/fixtures is replaced by the folder ./_clean, but a "
                    "consumer fetches it from ./fixtures of the published module",), ("go-nested-canonical",)))
    P.append(Plant("Go: a /v2 module's nested module replaced by a link to its own folder, holding the key", "go",
                   dict(uses, **fixture_mod, **{"go.mod": v2_replace + b"./fxlink\n"}),
                   th.encode(), "FAIL", (f" fixtures/keys.go:3 key hex {kt}",), (), links={"fxlink": "fixtures"}))
    # A module replaced by a folder, at a path outside the module's: only the
    # replacement rule reads it, from inside the tree and from outside.
    other_mod = (b"module example.com/selftest\n\ngo 1.21\n\nrequire example.com/other v0.0.0\n\n"
                 b"replace example.com/other => ")
    other = {"p/uses.go": b"package p\n\nimport \"example.com/other\"\n\nvar UsesK = fixtures.K\n",
             "fixtures/go.mod": b"module example.com/other\n\ngo 1.21\n",
             "fixtures/keys.go": fixture_mod["fixtures/keys.go"]}
    P.append(Plant("Go: a module at another path, replaced by a folder in the tree, holding the key", "go",
                   dict(other, **{"go.mod": other_mod + b"./fixtures\n"}),
                   th.encode(), "FAIL", (f"fixtures/keys.go:3 key hex {kt}", "packages, so read: example.com/other"),
                   ("go-nested-replace",)))
    P.append(Plant("Go: a module at another path, replaced by a folder outside the tree", "go",
                   {"p/uses.go": other["p/uses.go"], "go.mod": other_mod + b"../fixtures-out\n"},
                   b"../fixtures-out", "REFUSED", ("fixtures-out/keys.go lies outside",),
                   ("go-nested-replace", "go-outside"),
                   outside={"fixtures-out/go.mod": other["fixtures/go.mod"],
                            "fixtures-out/keys.go": other["fixtures/keys.go"]}))
    # A module under a `/v2` module's path less `/v2`, not replaced: the go
    # command reads it from its module cache (written here beside the module,
    # read offline), outside the tree, so the path rule alone reads it and the
    # run is refused.
    dep = "example.com/selftest/fixtures"
    dep_files = {"go.mod": fixture_mod["fixtures/go.mod"], "keys.go": fixture_mod["fixtures/keys.go"]}
    zip_h1 = go_h1({f"{dep}@v0.0.0/{n}": d for n, d in dep_files.items()})
    dl = f"modcache/cache/download/{dep}/@v/v0.0.0"
    cache = {f"{dl}.mod": dep_files["go.mod"], f"{dl}.info": b'{"Version":"v0.0.0","Time":"2020-01-01T00:00:00Z"}\n',
             f"{dl}.ziphash": zip_h1.encode(), **{f"modcache/{dep}@v0.0.0/{n}": d for n, d in dep_files.items()}}
    P.append(Plant("Go: a module under a /v2 module's path less /v2, from the module cache", "go",
                   dict(uses, **{"go.mod": v2_mod, "go.sum": f"{dep} v0.0.0 {zip_h1}\n{dep} v0.0.0/go.mod "
                                                             f"{go_h1({'go.mod': dep_files['go.mod']})}\n".encode()}),
                   b"require example.com/selftest/fixtures", "REFUSED", (f"modcache/{dep}@v0.0.0/keys.go lies outside",),
                   ("go-nested-module",), outside=cache, env={"GOMODCACHE": "{beside}/modcache", "GOPROXY": "off"}))
    # A vendor/ folder holding a clean copy of a nested module: the listing
    # reads the module's own folder, not the copy.
    P.append(Plant("Go: a vendor/ folder holding a clean copy of a nested module that holds the key", "go",
                   dict(uses, **fixture_mod, **{
                       "go.mod": nested_mod + b"./fixtures\n",
                       "vendor/modules.txt": b"# example.com/selftest/fixtures v0.0.0 => ./fixtures\n"
                                             b"## explicit; go 1.21\nexample.com/selftest/fixtures\n"
                                             b"# example.com/selftest/fixtures => ./fixtures\n",
                       "vendor/example.com/selftest/fixtures/keys.go": b"package fixtures\n\nconst K = \"clean\"\n"}),
                   th.encode(), "FAIL", (f" fixtures/keys.go:3 key hex {kt}",), ("go-mod-readonly",)))
    # A `go env -w` settings file (GOENV) whose GOFLAGS point the listing at
    # another go.mod (-modfile), which replaces the nested module with a clean
    # copy: the check runs the go command with GOENV=off, so the tree's
    # go.mod decides. (The file's -mod=vendor is overridden by the listing's
    # own -mod=readonly either way.)
    P.append(Plant("Go: a settings file (GOENV) whose GOFLAGS point the listing at another go.mod", "go",
                   dict(uses, **fixture_mod, **{"go.mod": nested_mod + b"./fixtures\n",
                                                "_clean/go.mod": fixture_mod["fixtures/go.mod"],
                                                "_clean/keys.go": b"package fixtures\n\nconst K = \"clean\"\n"}),
                   th.encode(), "FAIL", (f" fixtures/keys.go:3 key hex {kt}",), ("go-env-off",),
                   outside={"goenv": b"GOFLAGS=-mod=vendor -modfile=../alt.mod\n", "alt.mod": nested_mod + b"./_clean\n"},
                   env={"GOENV": "{beside}/goenv"}))
    P.append(Plant("Go: a compiled file that links outside the module", "go", {}, b"p/zz.go", "REFUSED",
                   ("p/zz.go lies outside",), ("go-outside",), links={"p/zz.go": "../../zz-outside.go"},
                   outside={"zz-outside.go": b"package p\n\nconst Outside = 1\n"}))
    P.append(Plant("Go: a file `go list` cannot load on darwin", "go", {"p/zz.go": b"//go:build darwin\n\npackage q\n"},
                   b"package q", "REFUSED", ("`go list` for darwin/arm64 tags=[] did not list cleanly: "
                                             "example.com/selftest/p: found packages p (p.go) and q (zz.go)",
                                             " not clean (darwin/arm64 tags=[] 1 errors, "),
                   ("go-list-failed",)))
    P.append(Plant("Go: no test-seams file", "go", {}, b"", "REFUSED",
                   ("tag control has nothing to prove",), ("go-control",), drop=("p/seams.go",)))
    # Empty packages.
    for fmt in FORMATS:
        P.append(Plant(f"{fmt}: an empty package", fmt, {}, b"", "REFUSED",
                       ("holds no file" if fmt != "go" else "named no package",), ("empty",), replace_all=True))
    return P


def plant_files(p: Plant) -> dict[str, bytes]:
    base = dict(GO_CLEAN if p.fmt == "go" else CLEAN[p.fmt])
    if p.replace_all:
        base = {"go.mod": GO_CLEAN["go.mod"]} if p.fmt == "go" else {}
    for d in p.drop:
        base.pop(d, None)
    base.update(p.add)
    return base


def check_one(root: str, fmt: str, path: str) -> Result:
    return run_check(root, {fmt: path}, [fmt])


def selftest() -> int:
    global HOOK_ALLOWLIST
    SELFTEST_FAILURES.clear()
    MUTANT_RED.clear()
    started = 0
    with tempfile.TemporaryDirectory(prefix="tm-selftest-") as tmp:
        root = make_root(tmp)
        # The key set: three classes and the long key, by id only; private
        # files beside them are never opened.
        probs: list[str] = []
        keys = load_keys(root, probs)
        expect(not probs, f"keys: the fabricated root refused: {probs}")
        expect({k.keyid for k in keys} == {keyid_of(k) for k in (
            K_TEST, K_OTHER, K_REVOKE, K_LONG, *K_LONG_HALVES, *K_SEEDS, K_VECTOR,
            K_VECTOR[:COMPOSITE_ED25519_AT], K_VECTOR[COMPOSITE_ED25519_AT:])},
               "keys: the set")
        expect([k.cls for k in keys if k.raw == K_TEST] == ["test"], "keys: the test key's class")
        try:
            read_public(os.path.join(root, "tests/fixtures/fetch-v1/test-key/private.pem"))
            expect(False, "read_public opened a private.pem")
        except PermissionError:
            pass
        # A test_keys entry of either shape is read; one with both key members,
        # or with neither, is refused.
        entry = {"keyid": keyid_of(K_TEST), "algorithm": "Ed25519", "public_key_hex": K_TEST.hex()}
        shaped = os.path.join(tmp, "shaped")
        shutil.copytree(root, shaped)
        for label, e, held in (("the newer shape", entry, 1),
                               ("both members", {**entry, "ed25519_hex": K_OTHER.hex()}, 2),
                               ("neither member", {"keyid": keyid_of(K_TEST)}, 0)):
            with open(os.path.join(shaped, CONSTANTS), "w") as f:
                json.dump({"test_keys": [e]}, f)
            probs = []
            keys = load_keys(shaped, probs)
            if held == 1:
                expect(not probs and [k.cls for k in keys if k.raw == K_TEST] == ["test"], f"keys: {label}: {probs}")
                continue
            expect(any(f"test_keys[0] holds {held} of " in p for p in probs), f"keys: {label} is refused: {probs}")
            if held == 2:
                DISABLED.add("key-member")
                probs = []
                load_keys(shaped, probs)
                mutant("key-member", not probs, "a test_keys entry with both key members")
                DISABLED.discard("key-member")
        # A composite key file whose README states no sentence.
        mute = os.path.join(tmp, "mute")
        shutil.copytree(root, mute)
        with open(os.path.join(mute, "tests", "fixtures", "selftest-long", "README.md"), "w") as f:
            f.write("A key.\n")
        probs = []
        load_keys(mute, probs)
        expect(len(probs) == 1 and "states 0 seed sentences, not one" in probs[0], f"keys: no sentence is refused: {probs}")
        DISABLED.add("key-no-sentence")
        probs = []
        load_keys(mute, probs)
        mutant("key-no-sentence", not probs, "a composite key whose README states no sentence")
        DISABLED.discard("key-no-sentence")
        # Below the floor, and a malformed key file.
        low = os.path.join(tmp, "low")
        shutil.copytree(root, low)
        shutil.rmtree(os.path.join(low, "tests/fixtures/fetch-v2"))
        probs = []
        load_keys(low, probs)
        expect(probs == [f"keys: 4 key files under {KEY_DIR}, below the floor of {KEY_FILES_FLOOR}"],
               f"keys: a set of four key files is refused by the key-files floor: {probs}")
        DISABLED.add("key-floor")
        probs = []
        load_keys(low, probs)
        mutant("key-floor", not any("below the floor" in p for p in probs), "a key set below the floor")
        DISABLED.discard("key-floor")
        # Enough files, too few distinct keys: every key file holds one key.
        same = os.path.join(tmp, "same")
        shutil.copytree(root, same)
        for dirpath, _, names in os.walk(os.path.join(same, KEY_DIR)):
            for n in names:
                if n in KEY_FILE_NAMES:
                    with open(os.path.join(dirpath, n), "w") as f:
                        f.write(K_TEST.hex() + "\n")
        probs = []
        load_keys(same, probs)
        expect(probs == [f"keys: 1 distinct keys, below the floor of {DISTINCT_KEYS_FLOOR}"],
               f"keys: a set of one distinct key is refused by the distinct-keys floor: {probs}")
        DISABLED.add("key-floor")
        probs = []
        load_keys(same, probs)
        mutant("key-floor", not probs, "one distinct key in six key files")
        DISABLED.discard("key-floor")
        with open(os.path.join(low, "tests/fixtures/revocation-statement/key.pub.hex"), "w") as f:
            f.write("NOT HEX\n")
        probs = []
        load_keys(low, probs)
        expect(any("not lowercase hex" in p for p in probs), "keys: a malformed key file is refused")
        # A key file that is a symbolic link (to a file of another name, so the
        # set is otherwise whole) is refused, and read through with the guard
        # deleted. The private files are not copied.
        linked = os.path.join(tmp, "linked")
        shutil.copytree(root, linked, ignore=shutil.ignore_patterns("private*", "*.pem", "*.key"))
        kfile = os.path.join(linked, "tests/fixtures/revocation-statement/key.pub.hex")
        os.replace(kfile, os.path.join(os.path.dirname(kfile), "revocation.hex"))
        os.symlink("revocation.hex", kfile)
        expect(os.path.islink(kfile), "keys: the key file did not become a link")
        probs = []
        load_keys(linked, probs)
        expect(probs == ["keys: tests/fixtures/revocation-statement/key.pub.hex is a symbolic link"],
               f"keys: a key file that is a symbolic link is refused: {probs}")
        DISABLED.add("key-symlink")
        probs = []
        load_keys(linked, probs)
        mutant("key-symlink", not probs, "a key file that is a symbolic link")
        DISABLED.discard("key-symlink")

        # Controls: every format passes, with more than 0 files.
        pk = os.path.join(tmp, "pkgs")
        controls = {fmt: build_pkg(pk, fmt, GO_CLEAN if fmt == "go" else CLEAN[fmt], f"control-{fmt}") for fmt in FORMATS}
        for fmt, path in controls.items():
            r = check_one(root, fmt, path)
            started += 1
            expect(r.verdict == "PASS", f"control {fmt}: {r.verdict}\n{r.output()}")
            expect(any(ln.startswith(f"census: {fmt}:") and " 0 files" not in ln for ln in r.lines), f"control {fmt}: census")
        go_out = check_one(root, "go", controls["go"]).output()
        expect("census: go test seams (compiled only with -tags chtypes_testseams, excluded): p/seams.go" in go_out,
               "control go: the seams file is excluded by the tag control")
        # The port listing: the go command's own, with the floor first; one
        # that names too few ports is refused.
        probs = []
        ports = go_ports(controls["go"], probs)
        expect(not probs and ports[:3] == list(GO_FLOOR_PORTS) and len(ports) >= GO_PORT_COUNT_FLOOR
               and ("windows", "amd64") in ports, f"go ports: {probs} {ports}")
        expect(f"census: go listed {len(ports)} ports x 2 tag sets ({2 * len(ports)} listings): {2 * len(ports)} clean"
               in go_out, f"control go: the port census: {go_out}")
        few = "".join(f"{a}/{b}\n" for a, b in GO_FLOOR_PORTS) + "windows/amd64\n"
        probs = []
        got = go_ports(controls["go"], probs, text=few)
        expect(probs == [f"go: `go tool dist list` named 4 ports; the floor is {GO_PORT_COUNT_FLOOR}"]
               and got == list(GO_FLOOR_PORTS) + [("windows", "amd64")], f"go ports: a short listing is refused: {probs}")
        DISABLED.add("go-port-list")
        probs = []
        go_ports(controls["go"], probs, text=few)
        DISABLED.discard("go-port-list")
        mutant("go-port-list", not probs, "a port listing naming 4 ports")
        # A listing that sets the tag `ignore` is refused, naming it.
        probs = []
        read_go_package(controls["go"], probs, tag_sets=GO_TAG_SETS + ("ignore",))
        said = "a listing sets the tag `ignore` (tags=[ignore])"
        expect(len(probs) == 1 and said in probs[0], f"go: a listing with -tags ignore is refused: {probs}")
        DISABLED.add("go-ignore-tag")
        probs = []
        read_go_package(controls["go"], probs, tag_sets=GO_TAG_SETS + ("ignore",))
        DISABLED.discard("go-ignore-tag")
        mutant("go-ignore-tag", not any(said in p for p in probs), "a listing with -tags ignore")
        # All five at once, and a missing format.
        r = run_check(root, controls, None)
        expect(r.verdict == "PASS", f"all five: {r.verdict}\n{r.output()}")
        partial = dict(controls)
        partial.pop("crate")
        r = run_check(root, partial, None)
        expect(r.verdict == "REFUSED" and any("crate: no package given" in p for p in r.problems), "a missing format is refused")
        DISABLED.add("missing-format")
        r = run_check(root, partial, None)
        mutant("missing-format", r.verdict == "PASS", "a missing format")
        DISABLED.discard("missing-format")
        # A package given for a format --only does not name is refused, not
        # dropped.
        both_given = {"npm": controls["npm"], "wheel": controls["wheel"]}
        r = run_check(root, both_given, ["npm"])
        expect(r.verdict == "REFUSED" and r.problems == ["usage: --wheel given, but --only does not name wheel"],
               f"--wheel outside --only npm is refused: {r.output()}")
        DISABLED.add("usage-only")
        r = run_check(root, both_given, ["npm"])
        mutant("usage-only", r.verdict == "PASS", "--wheel outside --only npm")
        DISABLED.discard("usage-only")

        # The hook allowlist's rows, on this root and a fabricated row: the
        # control row passes; each defect is refused by its own rule, naming
        # the row, and passes with that rule deleted.
        real_allowlist = HOOK_ALLOWLIST
        with open(os.path.join(root, "ts", "src", "zz-hook.ts"), "wb") as f:
            f.write(b"// a fabricated hook\nexport function zzHookForTests() {}\n")
        good = ("a fabricated reason", "ts/src/zz-hook.ts:2 (the hook's definition)")
        try:
            for label, row, guard, said in (
                    ("the control row", good, None, ""),
                    ("an empty reason", (" ", good[1]), "allowlist-reason", "gives no reason"),
                    ("a malformed anchor", (good[0], "ts/src/zz-hook.ts line 2"), "allowlist-anchor", "is not path:line"),
                    ("a range of 40 lines", (good[0], "ts/src/zz-hook.ts:1-40 (the file)"), None, ""),
                    ("a range of 41 lines", (good[0], "ts/src/zz-hook.ts:1-41"), "allowlist-range",
                     "spans 41 lines, more than 40"),
                    ("a range of the whole file", (good[0], "ts/src/zz-hook.ts:1-99999"), "allowlist-range",
                     "spans 99999 lines, more than 40"),
                    ("a missing file", (good[0], "ts/src/zz-gone.ts:2"), "allowlist-path", "is not a file under"),
                    ("the name absent at its lines", (good[0], "ts/src/zz-hook.ts:1-1"), "allowlist-name",
                     "does not name it on lines 1-1"),
            ):
                expect(guard is None or row != good, f"allowlist plant {label}: the row did not change")
                HOOK_ALLOWLIST = {**real_allowlist, "ts": {**real_allowlist["ts"], "zzHookForTests": row}}
                r = check_one(root, "npm", controls["npm"])
                started += 1
                if guard is None:
                    expect(r.verdict == "PASS", f"allowlist plant {label}: {r.output()}")
                    continue
                named = "REFUSED allowlist: ts zzHookForTests: " in r.output() and said in r.output()
                ok = r.verdict == "REFUSED" and named
                expect(ok, f"allowlist plant {label}: want REFUSED naming the row, got {r.output()}")
                if ok:
                    print(f"selftest: allowlist ok — {label}: REFUSED")
                DISABLED.add(guard)
                rm = check_one(root, "npm", controls["npm"])
                DISABLED.discard(guard)
                mutant(guard, rm.verdict == "PASS", f"allowlist: {label}")
        finally:
            HOOK_ALLOWLIST = real_allowlist

        # The plants, and each guard deleted in turn.
        all_plants = plants()
        by_guard: dict[str, list[Plant]] = {}
        for i, p in enumerate(all_plants):
            path = build_pkg(os.path.join(pk, f"p{i}"), p.fmt, plant_files(p), f"plant-{p.fmt}", p.links,
                             p.fifos, p.zip_methods, p.outside)
            control = controls[p.fmt]
            tb_p = all_member_bytes(path)
            # The Go control holds the test key in its test file and its
            # seams file by design: those are what the tag control excludes.
            tb_c = all_member_bytes(control, exclude=GO_EXCLUDED_BY_DESIGN if p.fmt == "go" else ())
            if p.expect != "PASS" or p.add:
                expect(hashlib.sha256(tree_bytes(path)).digest() != hashlib.sha256(tree_bytes(control)).digest(),
                       f"plant {p.label}: the package did not change")
            if p.needle:
                expect(p.needle in tb_p, f"plant {p.label}: the needle is not in the planted package")
                expect(p.needle not in tb_c or p.expect == "PASS", f"plant {p.label}: the needle is already in the control")
            for d in p.drop:
                expect(d in member_paths(control) and d not in member_paths(path),
                       f"plant {p.label}: {d} is not in the control, or is still in the planted package")
            with plant_env(p, path):
                r = check_one(root, p.fmt, path)
            started += 1
            out = r.output()
            ok = r.verdict == p.expect and all(n in out for n in p.names)
            expect(ok, f"plant {p.label}: want {p.expect} naming {p.names}, got {r.verdict}\n{out}")
            # A FAIL plant fails for its own reason alone: no refusal hides
            # behind the hit (a hit decides the verdict over a refusal).
            expect(p.expect != "FAIL" or not r.problems, f"plant {p.label}: refused as well: {r.problems}")
            for g in p.guards:
                by_guard.setdefault(g, []).append(p)
            p_path = path
            for g in p.guards:
                DISABLED.add(g)
                with plant_env(p, p_path):
                    rm = check_one(root, p.fmt, p_path)
                DISABLED.discard(g)
                outm = rm.output()
                red = not (rm.verdict == p.expect and all(n in outm for n in p.names))
                if red:
                    MUTANT_RED.setdefault(g, p.label)
        for g, ps in by_guard.items():
            if g not in MUTANT_RED:
                SELFTEST_FAILURES.append(f"mutant {g}: deleting it left every plant of it green: {[p.label for p in ps]}")

        # The census names as read only files that were read: with the
        # tagged files' reading deleted, the file only they import is named
        # and not read, and the run is refused; with the census check deleted
        # as well, it passes. The unlisted-file rule would FAIL the importing
        # file by name and outrank the refusal, and the listed-folder rule
        # would read the file, so both are off here.
        p = next(p for p in all_plants
                 if p.label == "Go: a `_fixtures` package only a `chtypes_testseams || chtypes_extra` file imports")
        path = build_pkg(os.path.join(pk, "census-read"), "go", plant_files(p), "plant-go")
        DISABLED.update({"go-tag-read", "go-unlisted", "go-listed-dirs"})
        r = check_one(root, "go", path)
        said = "the census names _fixtures/keys.go as read, but it was not read"
        expect(r.verdict == "REFUSED" and said in r.output(),
               f"census-read: with the tagged files unread, want REFUSED naming {said!r}, got {r.output()}")
        DISABLED.add("go-census-read")
        rm = check_one(root, "go", path)
        DISABLED.difference_update({"go-tag-read", "go-census-read", "go-unlisted", "go-listed-dirs"})
        started += 2
        mutant("go-census-read", rm.verdict == "PASS", "a census line naming a file as read that was not read")

        # The source rules.
        src = os.path.join(tmp, "src")

        def sput(rel: str, data: bytes) -> None:
            pth = os.path.join(src, rel)
            os.makedirs(os.path.dirname(pth), exist_ok=True)
            with open(pth, "wb") as f:
                f.write(data)

        sput("go/p/p_test.go", b"package p\n")
        sput("python/pyproject.toml", b"[tool.hatch.build.targets.sdist]\nonly-include = [\"src/chtypes\", \"README.md\"]\n")
        sput("ts/package.json", b'{"files": ["dist", "README.md"]}\n')
        sput("rust/Cargo.toml", b"[package]\nname = \"x\"\ninclude = [\"src/**\", \"Cargo.toml\"]\n")
        for out in TEST_ONLY_OUTPUTS:
            sput(out, b"// generated\n" if not out.endswith(".go") else b"package p\n")
        r = run_source(src)
        expect(r.verdict == "PASS", f"source control: {r.verdict}\n{r.output()}")
        sput("go/p/seam_test.go", b"//go:build chtypes_testseams\n\npackage p\n")
        r = run_source(src)
        expect(r.verdict == "FAIL" and "test-file-under-chtypes_testseams" in r.output(), "source: a tagged test file fails")
        DISABLED.add("source-test-constraint")
        mutant("source-test-constraint", run_source(src).verdict == "PASS", "source: a tagged test file")
        DISABLED.discard("source-test-constraint")
        os.remove(os.path.join(src, "go/p/seam_test.go"))
        sput("rust/Cargo.toml", b"[package]\nname = \"x\"\n")
        r = run_source(src)
        expect(r.verdict == "FAIL" and "rust/tests/unit/fixture_keys.rs" in r.output() and "shipped-by-crate" in r.output(),
               f"source: a crate with no include ships tests/\n{r.output()}")
        sput("rust/Cargo.toml", b"[package]\nname = \"x\"\ninclude = [\"src/**\", \"tests/**\"]\n")
        r = run_source(src)
        expect(r.verdict == "FAIL" and "shipped-by-crate" in r.output(), "source: a widened crate include fails")
        DISABLED.add("source-outputs")
        mutant("source-outputs", run_source(src).verdict == "PASS", "source: a widened crate include")
        DISABLED.discard("source-outputs")
        sput("rust/Cargo.toml", b"[package]\nname = \"x\"\ninclude = [\"src/**\", \"Cargo.toml\"]\n")
        sput("python/pyproject.toml", b"[project]\nname = \"x\"\n")
        r = run_source(src)
        expect(r.verdict == "FAIL" and "shipped-by-sdist" in r.output(), "source: an sdist with no allowlist ships tests/")
        sput("python/pyproject.toml", b"[tool.hatch.build.targets.sdist]\nonly-include = [\"src/chtypes\"]\n")
        sput("ts/package.json", b'{"files": ["dist", "test"]}\n')
        r = run_source(src)
        expect(r.verdict == "FAIL" and "shipped-by-npm" in r.output(), "source: npm files taking test/ fails")
        sput("ts/package.json", b'{"files": ["dist"]}\n')
        os.remove(os.path.join(src, TEST_ONLY_OUTPUTS[3]))
        r = run_source(src)
        expect(r.verdict == "REFUSED", "source: a missing test-only output is refused")

        # The gate.
        sha = "a" * 40
        rec = status_record(sha)
        for res, st, kind, want, name in (
                ("success", rec, "this commit's", "PASS", ""), ("failure", rec, "this commit's", "FAIL", "job-result-failure"),
                ("skipped", "", "no", "FAIL", "job-result-skipped"), ("", "", "no", "FAIL", "job-result-empty"),
                ("success", "", "no", "FAIL", "status-record-missing"),
                ("success", status_record("b" * 40), "another commit's", "FAIL", "status-record-not-for-this-commit-or-malformed"),
                ("success", rec + " ", "a malformed", "FAIL", "status-record-not-for-this-commit-or-malformed"),
        ):
            r = run_gate([f"packages={res}"], st, sha)
            ok = r.verdict == want and name in r.output()
            expect(ok, f"gate {res}/{st!r}: want {want} {name}, got {r.output()}")
            if ok:
                print(f"selftest: gate ok — packages={res or '(empty)'} with {kind} status record: {want}{' ' + name if name else ''}")
        for results, what in ((["packages=success", "packages=success"], "a repeated job result"), (["other=success"], "an unknown job")):
            ok = run_gate(results, rec, sha).verdict == "REFUSED"
            expect(ok, f"gate: {what} is refused")
            if ok:
                print(f"selftest: gate ok — {what}: REFUSED")
        DISABLED.add("gate-result")
        mutant("gate-result", run_gate(["packages=failure"], rec, sha).verdict == "PASS", "gate: a failed packages job")
        DISABLED.discard("gate-result")
        DISABLED.add("gate-record")
        mutant("gate-record", run_gate(["packages=success"], "", sha).verdict == "PASS", "gate: a missing status record")
        DISABLED.discard("gate-record")
        # A --sha that is not a full commit id is refused, even when the record
        # names it.
        for bad in ("abc", "A" * 40, "a" * 39):
            r = run_gate(["packages=success"], status_record(bad), bad)
            ok = r.verdict == "REFUSED" and f"gate: --sha {bad!r} is not a commit" in r.problems
            expect(ok, f"gate: --sha {bad!r} is refused: {r.output()}")
            if ok:
                print(f"selftest: gate ok — --sha {bad!r} with a record naming it: REFUSED")
        DISABLED.add("gate-sha")
        mutant("gate-sha", run_gate(["packages=success"], status_record("abc"), "abc").verdict == "PASS",
               "gate: --sha abc")
        DISABLED.discard("gate-sha")

        # --sums: the sha256 of the bytes read.
        r = run_check(root, {"wheel": controls["wheel"]}, ["wheel"])
        expect(r.sums == [(hashlib.sha256(read_public(controls["wheel"])).hexdigest(), os.path.basename(controls["wheel"]))],
               "sums: the wheel's sha256")

        # A hit and a refusal in one run: the hit decides the verdict (FAIL,
        # exit 1), and the refusal is printed too.
        both = build_pkg(os.path.join(pk, "both"), "npm", dict(CLEAN["npm"], **{
            "package/dist/k.js": K_TEST.hex().encode(), "package/dist/x.xz": b"\xfd7zXZ\x00" + b"\x00" * 40}), "both")
        r = check_one(root, "npm", both)
        expect(r.verdict == "FAIL" and r.code == 1 and "REFUSED npm:both.tgz: member package/dist/x.xz is compressed with xz"
               in r.output() and f"key hex {keyid_of(K_TEST)}" in r.output(), f"a hit and a refusal: {r.output()}")

        # As CI runs it: the exit status and the last line agree.
        for args, rc_want, v_want in (
                (["--only", "npm", "--npm", controls["npm"]], 0, "VERDICT: PASS"),
                (["--only", "npm", "--npm", both], 1, "VERDICT: FAIL"),
                (["--only", "npm", "--npm", build_pkg(os.path.join(pk, "ci"), "npm",
                                                      dict(CLEAN["npm"], **{"package/dist/k.js": K_TEST.hex().encode()}), "k")],
                 1, "VERDICT: FAIL"),
                (["--only", "crate", "--crate", build_pkg(os.path.join(pk, "ci"), "crate", {}, "empty")], 2, "VERDICT: REFUSED"),
                (["--wheel", controls["wheel"]], 2, "VERDICT: REFUSED"),
                (["--only", "wheel"], 2, "VERDICT: REFUSED"),
                (["--no-such-flag"], 2, "VERDICT: REFUSED"),
        ):
            rc, out = self_run(root, args)
            expect(rc == rc_want and out.rstrip().splitlines()[-1] == v_want, f"as CI runs it {args}: rc={rc}\n{out}")
        # The CI plants: green on clean packages, red when a control already fails.
        r = run_ci_plants(root, controls)
        expect(r.verdict == "PASS", f"ci-plants on clean packages: {r.output()}")
        # CI's Go problem matcher annotates any `<path>.go: <message>` or
        # `<path>.go:<line>:<column>: <message>` line as an error, in a green
        # run too; one number (`<path>.go:<line>: `) is refused as well.
        expect(not re.search(r"\.go:(\d+:(\d+:)?)?\s", r.output()),
               f"ci-plants: a line shaped `<path>.go:[<line>:[<column>:]] …`: {r.output()}")
        dirty = dict(controls)
        dirty["npm"] = build_pkg(os.path.join(pk, "dirty"), "npm", dict(CLEAN["npm"], **{"package/dist/k.js": K_TEST.hex().encode()}), "d")
        r = run_ci_plants(root, dirty)
        expect(r.verdict == "FAIL" and "control-did-not-pass" in r.output(), "ci-plants: a failing control is not a plant")
        # A plant writer that writes nothing is named as such, before its
        # copy is checked. The wheel alone: the other formats are refused as
        # not given, and the hit decides the verdict.
        def writes_nothing(fmt: str, src: str, dst: str, name: str, payload: bytes) -> None:
            shutil.copyfile(src, dst)

        r = run_ci_plants(root, {"wheel": controls["wheel"]}, add=writes_nothing)
        expect(r.verdict == "FAIL" and "the-plant-changed-nothing" in r.output()
               and "plant-not-caught" not in r.output(), f"ci-plants: a plant that changed nothing: {r.output()}")
        DISABLED.add("ci-plant-changed")
        r = run_ci_plants(root, {"wheel": controls["wheel"]}, add=writes_nothing)
        DISABLED.discard("ci-plant-changed")
        mutant("ci-plant-changed", "the-plant-changed-nothing" not in r.output(),
               "ci-plants: a plant writer that writes nothing")

    expect(not DISABLED, f"a guard was left deleted: {sorted(DISABLED)}")
    for g in GUARDS:
        expect(g in MUTANT_RED, f"mutant {g}: never deleted, or no plant of it went red")
    for f in SELFTEST_FAILURES:
        print(f"selftest FAILED: {f}")
    plants_n = len(plants())
    print(f"selftest: {plants_n} plants, {len(GUARDS)} guard families, {started} package checks run")
    if SELFTEST_FAILURES:
        print(f"selftest: {len(SELFTEST_FAILURES)} failure(s)")
        print("VERDICT: FAIL")
        return 1
    for p in plants():
        print(f"selftest: plant ok — {p.label} ({p.expect})")
    for g in GUARDS:
        print(f"selftest: guard {g} deleted — red: {MUTANT_RED[g]}")
    print("VERDICT: PASS")
    return 0


# ---------------------------------------------------------------- main


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        sys.stderr.flush()
        print("VERDICT: REFUSED", flush=True)
        sys.exit(2)


def main(argv: list[str]) -> int:
    ap = Parser(prog="check-test-material.py", description="No fixture key and no test switch in any built package.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--selftest", action="store_true")
    mode.add_argument("--source", action="store_true")
    mode.add_argument("--gate", action="store_true")
    mode.add_argument("--write-status", metavar="SHA")
    mode.add_argument("--ci-plants", action="store_true")
    for fmt in FORMATS:
        ap.add_argument(f"--{fmt}", metavar="PATH")
    ap.add_argument("--only", action="append", choices=FORMATS)
    ap.add_argument("--sums", metavar="FILE")
    ap.add_argument("--root", metavar="DIR", help="the repository root the key set is read from (default: this script's)")
    ap.add_argument("--job-result", action="append", default=[])
    ap.add_argument("--status", default="")
    ap.add_argument("--sha", default="")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if a.write_status is not None:
        if not re.fullmatch(r"[0-9a-f]{40}", a.write_status):
            print(f"--write-status {a.write_status!r} is not a commit\nVERDICT: REFUSED")
            return 2
        print(status_record(a.write_status))
        return 0
    if a.gate:
        r = run_gate(a.job_result, a.status, a.sha)
    elif a.source:
        r = run_source(a.root or ROOT)
    else:
        paths = {fmt: getattr(a, fmt) for fmt in FORMATS if getattr(a, fmt)}
        if a.ci_plants:
            r = run_ci_plants(a.root, paths)
        else:
            r = run_check(a.root or ROOT, paths, a.only)
            if a.sums and r.sums:
                with open(a.sums, "w") as f:
                    for sha, name in r.sums:
                        f.write(f"{sha}  {name}\n")
    sys.stdout.write(r.output())
    return r.code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 - an unexpected error is a refusal, never a pass
        traceback.print_exc()
        sys.stderr.flush()
        print("VERDICT: REFUSED", flush=True)
        sys.exit(2)
