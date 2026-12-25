#!/usr/bin/env python3
r"""scripts/fetch-v1/gen-constants.py — one constants source, generated into
all four bindings plus the guide (the v1 fetch-layer plan's §3.1).

spec/fetch-v1/constants.json is the only place any of these values is
hand-written. Every binding reads its own generated file instead of
re-typing a media type, a key id or a retry number, so the four fetchers
cannot drift on the wire contract the way four independent implementations
otherwise would. This script is Python stdlib only, deliberately: it must
run in the `v1-constants` CI job with nothing but a checkout.

    scripts/fetch-v1/gen-constants.py --write      regenerate every output in place
    scripts/fetch-v1/gen-constants.py --check       regenerate into memory and diff
                                                     against what is on disk; exits 1
                                                     on any drift
    scripts/fetch-v1/gen-constants.py --selftest    prove --check actually catches
                                                     drift, on a throwaway copy —
                                                     never the real tree

OUTPUTS. Four binding constant files, each carrying a `GENERATED ... DO NOT
EDIT` header naming spec/fetch-v1/constants.json's own sha256, plus a table
between markers in docs/guides/fetch-v1.md:

    go/internal/ocifetch/constants_gen.go
    python/src/chtypes/_ocifetch/_constants.py
    ts/src/ocifetch/constants.gen.ts
    rust/src/ocifetch/constants.rs
    docs/guides/fetch-v1.md (between <!-- BEGIN/END GENERATED: fetch-v1 constants -->)

and the code vocabulary's own files, go/chtypes/codes_gen.go (Go's public
package) and python/src/chtypes/_codes.py (imported by both `chtypes.errors`
and the fetch layer, which cannot import each other). These are the shipped
outputs: what a consumer's build compiles or a package carries.

The fixture test keys (`test_keys`) are in none of them. They are generated
into the test-only outputs, beside the suites that read them, in files no
consumer's build compiles and no package carries:

    go/internal/ocifetch/testkeys_gen_test.go   (package ocifetch)
    go/cmd/chtypes/testkeys_gen_test.go         (package main: a _test.go file
                                                  is visible to its own
                                                  package's tests only)
    python/tests/_fixture_keys.py
    ts/test/support/fixture-keys.gen.ts
    rust/tests/unit/fixture_keys.rs             (a module of constants.rs
                                                  under cfg(test) alone:
                                                  RUST_TEST_LINK)

Each keeps the names the shipped files used (Go TestKey and TestKeys, Python
and TypeScript TEST_KEYS, Rust TestKey and TEST_KEYS), so a test in the same
package reads them as before. The error codes
(`errors`) are generated as named constants in every binding: Go `Code…`
(ocifetch's and the public package's `ErrorCode`), Python `CODE_…`, TypeScript
`CODE_…` and the `ErrorCode` union, Rust `code::…`. Each binding's public code
constants are these (docs/reference/bindings-v1.md §4, the codes; public
issue #500), so no binding types a code's spelling by hand.

WHAT THE CHECKS ARE FOR. They catch accidents:

  - a committed fixture key copied into a default trust list or into the dev
    channel;
  - a fixture key, of any class (a test key or an untrusted one), or its key
    id, written into a shipped output, in any case, inside a longer run or
    split over literals or lines: the test keys are generated into the
    test-only outputs, and a shipped output holds none (the class rule);
  - a test-only output that carries anything beyond its header line and its
    test-key table: another declaration, a default trust table, a known
    answer, another run of 64 or more hex digits, or a fixture key or key id
    outside its table;
  - constants.rs reaching the test keys other than by its one cfg(test) link
    (RUST_TEST_LINK), or not at all;
  - a renderer bug that writes a wrong key into a table, or a value into a
    comment;
  - a constants value that would change the meaning of the generated code;
  - a key of any default trust list (DEFAULT_LISTS: the v1 contract's and one
    per generation-2 channel) added or changed without the independent pins
    changing too: PINNED_RELEASE_KEY_IDS and its two siblings below, and each
    binding's own run-time test of the trust its fetch layer uses by default;
  - a key of another algorithm than its channel's, or of another length than
    its algorithm's, or named by another id than its own, or of small order;
  - the composite known answer's public key, its ML-DSA half, its Ed25519 half
    or the id of one of them in a default trust list, in a binding's channel
    file, or anywhere in a generated file but on the known answer's own lines:
    its private key is published, so anyone can sign for it. A committed
    composite fixture key is looked for by the same parts;
  - a key in a binding's channel file that dev_v2.keys does not list.

Not covered:

  - a renderer change that also changes the pinned id set and the bindings'
    run-time tests in the same change (the pull request process's job);
  - a deliberate edit of this script's tables (OUTPUT_RELPATHS,
    TEST_OUTPUT_RELPATHS, RUST_TEST_LINK, FIXTURE_KEYS, the class rule's
    functions) or of its CI job: the pull request process's job, and the
    script is a protected path;
  - trust assembled in ways the run-time tests do not exercise;
  - whether a test-only output is really left out of every build and package
    (a Go file whose name does not end _test.go, a package's file list):
    the built-package check's job, as is anything else it will hold later;
  - a fixture key in an encoding other than hex (base64, a byte array) in a
    generated file: the built-package check reads those; the renderers here
    write keys as hex only;
  - a trust list the bindings build at run time out of the known answer's key,
    which ships because each binding checks itself against it: the rule for it
    (published_key_problems) reads the files, and each binding's run-time test
    of its default trust does the rest.

VALIDATION. The source is read strictly with scripts/fetch-v1/schema_check.py's
reader (bytes that are not UTF-8, a byte order mark, a raw control character in
a string, NaN, Infinity, a key that appears twice in one object and a lone
surrogate are refused, never read as Python's json module reads them) and
validated against spec/fetch-v1/schema/constants.schema.json with its
validator, on every `--write` and `--check`, so a value the schema refuses
never reaches a generated file. Nothing is read or written through a symbolic
link: every path component from the repository root down to each file this
script reads or writes, and to each module it loads (schema_check.py,
vendor-vectors.py), is checked first. The repository root is taken from the
script's own path as it was run, never resolved, so a link at scripts/ or
scripts/fetch-v1/ is one of those components, not a way to another tree.

RENDERED VALUES. Whatever the schema in the same tree says, every value of the
source must pass this script's own rule for it (RENDERED, a closed tree: an
unknown member is refused) before anything is rendered: an environment
variable name is ^[A-Z][A-Z0-9_]*$, a media type ^[a-z0-9.+/-]+$, a
predicate type an https URL of the same characters, a key exactly 64 and a key
id exactly 16 lowercase hex digits, an error code
^CHTYPES_[A-Z0-9]+(_[A-Z0-9]+)*$, a number a non-negative int or finite float
and never a boolean, and every other string printable ASCII with at least one
character that is not a space, without
` " ' \ < > | $ { } — but for the two spelling regexes, which need \ | $,
the cache root template, which needs $ { }, and the two shared texts with slots
(`texts`), which need { } and hold exactly their own slots, each once. Each language then has one
escaper (go_literal, py_literal, ts_literal, rust_literal) that is right for
any string, and the guide writes every string as a code span the value cannot
close (md_code). No value of the source is ever written into a comment:
comments carry constant names or fixed text.

INVARIANTS. Beyond the schema, this script also asserts a structural invariant
no JSON Schema keyword expresses: no
`test_keys` entry's key id may ever appear in a default trust list
(DEFAULT_LISTS: `trust.release_keys`, `dev_v2.keys`, `prod_v2.keys`) — a test
key must never be part of the trust a build ships with. Each channel names its
one signature algorithm, and every key it trusts by default is of that
algorithm and exactly as long as its public keys, in lowercase hex. Every key
id is the first 16 hex of sha256 over the key's bytes (`trust.keyid_algorithm`,
sha256-first16hex), and no key id, no key and no half of a composite key,
compared as bytes, may appear twice, within a list or across all of them, so a
test key cannot reach a default trust list under another id, another spelling
or inside a composite key. The key ids derived from each default list's keys
must also be exactly its pin (PINNED_RELEASE_KEY_IDS, PINNED_DEV_V2_KEY_IDS,
PINNED_PROD_V2_KEY_IDS), in order: a pin kept here, not in the source, so a key
added, removed or changed in the source alone is refused by name. That check
runs on every `--write` and `--check`, not only on the selftest's own
fabricated violation.

So does the signature algorithm table's own arithmetic (`signature_algorithms`,
docs/guides/fetch-v1.md §4): the table is closed (an algorithm or a
member this script does not render is refused), the composite's sizes are the
sums of its parts', its prefix is 32 bytes of ASCII, its label is ASCII, its
context is hex of at most 255 bytes, and its known answer has the table's sizes
and equals the vendored RFC 10073 vector
(tests/fixtures/signature-v2/vectors/rfc10073-mldsa65-ed25519.json) byte for
byte. Every size, the prefix, the label and the pre-hash must also be the
values RFC 8032, FIPS 204 and RFC 10073 publish (PUBLISHED below), and the
context must be empty, because the known answer is RFC 10073's signature under
the empty context: a table that stays self-consistent but moves a size from one
part to the other, or names another label, is refused. The vendored vector
must carry the sha256 scripts/signature-v2/vendor-vectors.py pins for it, so
the vector and the known answer cannot change together. A missing vendored
file is a failure, never a skip. This script cannot verify that signature:
Python's standard library has no ML-DSA and no Ed25519. Each binding's own
tests do.

The shared texts (`texts`) are the sentences every binding prints word for word.
None may name an environment variable of the source, since none allows an
unsigned artifact, and the refusal of a pinned install may not offer to allow
one at all.

The committed fixture keys are read too: FIXTURE_KEYS names every file under
tests/fixtures whose name ends `.hex` and that holds a key (64 hex digits, in
either case), as a test key or an untrusted key; a key file it does not name is
refused, as is a named one that is missing or cannot be read, a symbolic link
under tests/fixtures unless it is relative and stays there (what it leads to is
read in its own place), and a file or symbolic link under tests/ whose name says
private key (`private*` or `*.pem`, in either case; never opened) beside no
public key it names. Most of their private keys are committed beside them, so
none of them, compared as bytes, may be anywhere in the source outside
`test_keys`: not in a default trust list nor in any other member, and not as a
half of a composite key there; nor in the four hand-written channel files
(CHANNEL_RELPATHS), read as every hex digit in the file in order,
so a key inside a longer run, split over adjacent string literals or over lines
is found too. `test_keys` lists exactly
the keys FIXTURE_KEYS names as test keys, and never an untrusted one (the key
the untrusted-signer cases are signed with, and the revocation-statement
table's).

The generated files are read back as well: each default trust table a
generated file carries (ReleaseKeys or RELEASE_KEYS in each binding, the
default trust table in the guide; and the two generation-2 channels' lists in
each binding, CHANNEL_TABLES) is sliced from its exact opener to its exact
closer, and must hold exactly the source's keys, entry by entry (an empty list
is one exact line), and
each test-only output's test-key table, sliced the same way, exactly
`test_keys`. So that nothing outside those tables adds trust, each generated
file (the guide: its block) names a default trust list, in either case, on
its fixed lines only (RELEASE_LIST_LINES, CHANNEL_TABLES); runs nothing at init (Go: no `func
init`) and binds each constant once, from literals (Python). Then by class.
A shipped output (the six above and the guide's block) holds no fixture key
of any class, nor its key id, anywhere: every hex digit in it is read in
order, so a key inside a longer run, split over literals or over lines, or
with a separator between its bytes, is found (shipped_key_problems, the rule
the channel files get), and constants.rs holds RUST_TEST_LINK's lines exactly
once; it holds a run of 64 or more hex digits only in its default trust
table, on its header line as the source's sha256, or as the known answer's own
value on its own line (HEADER_LINES, KNOWN_ANSWER_LINES, KNOWN_ANSWER_BLOCKS).
A test-only output holds its header line and its test-key table and nothing
else: it declares that table alone (DECLARED), no fixture key or key id is
outside it, and a run of 64 or more hex digits is in it or on the header line
only. A generated Python file must be
read by Python as UTF-8 (tokenize.detect_encoding on its bytes: no coding
cookie naming another encoding, no byte order mark), the encoding every check
here reads it in. And every literal of each generated code file reads back
equal to the member of the source it is rendered from: each file is read as
the small subset of its language the renderers write (Go, TypeScript and Rust
by a reader here, Python by ast), every constant it declares is named in that
language's table (DECLARED) beside the member it comes from, and each string is
read back by the reader of the escaper that wrote it (_go_read, _ts_read,
_rust_read, ast.literal_eval), so a renderer that writes another member's value,
another environment variable's name, or a declaration the table does not name,
is refused. The guide's block is held by the byte compare and its trust table
read-back only. A renderer that writes otherwise is refused by `--write` and
`--check` even though both run that renderer.

`--check` compares bytes, so a line-ending change in a generated file is
drift, and `--write` refuses, writing nothing, wherever `--check` would refuse
the source or the guide's markers, and wherever `--check` would refuse the
tree it is about to write: every check `--check` makes is made on the rendered
bytes before any is written. Both refuse a path `--write` writes that is there
but is not a regular file (a folder, say), and a folder on the way to one that
is not a folder. `--write` writes each file to a temporary file beside it and
renames them all into place only once every one is written; stopped part way,
by a failure or an interrupt, it leaves no temporary file behind and no folder
it made that holds nothing. A folder is recorded before it is made, and the
cleanup also removes every file beside a planned path that is named as this
script names its temporary files, so an interrupt between making a temporary
file or a folder and recording it leaves nothing either.

SELFTEST. Every refusal above is planted on a copy and must draw its own
message from `--check` and from `--write` (which must write nothing); a read
that fails is planted by replacing the reader, since chmod does not stop root,
and the pin by two ids, to prove their order is compared; `--write` is stopped
part way at each stage, by a failure and by an interrupt; hostile strings are
rendered by each escaper and read back (Python by ast, TypeScript by `node`,
which must be on PATH; Go and Rust against fixed literals and a reader of their
literal grammar, not compiled here); every value is replaced by a canary to
prove none reaches a comment (a line of its own, a line inside a comment or a
docstring that spans lines, or the comment after code) or leaves a literal or
a code span, and renderers that write a value into a comment are planted to
prove that run names each one; and the script itself is run on a planted copy,
as CI runs it (and through a symbolic link at scripts/), and must exit
non-zero with its verdict line. Each renderer that goes wrong must change its
output (a plant that changes nothing proves nothing), and the class rule's
plants are run again with each of its rules deleted in turn (_mutants): each
plant that rule is for must then go red.
"""

from __future__ import annotations

import argparse
import ast
import base64
import binascii
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path
from typing import Any

# The script's path as it was run, never resolved: resolving would follow a
# symbolic link at scripts/ or scripts/fetch-v1/ to wherever it points, and every
# link check below would then walk that other folder, not this tree.
SCRIPT_PATH = Path(os.path.abspath(__file__))
ROOT = SCRIPT_PATH.parent.parent.parent
SOURCE_RELPATH = "spec/fetch-v1/constants.json"
GUIDE_RELPATH = "docs/guides/fetch-v1.md"

# The shipped outputs: files a consumer's build compiles or a package carries.
# None holds a fixture key (of any class, nor its key id), and every run of 64
# or more hex digits in one is a release-table entry, its header's source
# sha256 or a known-answer line.
OUTPUT_RELPATHS: dict[str, str] = {
    "go": "go/internal/ocifetch/constants_gen.go",
    "python": "python/src/chtypes/_ocifetch/_constants.py",
    "ts": "ts/src/ocifetch/constants.gen.ts",
    "rust": "rust/src/ocifetch/constants.rs",
    "go_public": "go/chtypes/codes_gen.go",
    "python_codes": "python/src/chtypes/_codes.py",
}

# The test-only outputs: the fixture test keys (`test_keys`), each beside the
# suites that read it, in a file no consumer's build compiles and no package
# carries: Go `_test.go` files (in the two packages whose tests name the key),
# Python's and TypeScript's own test folders, and Rust's tests/, which
# constants.rs reaches under cfg(test) alone (RUST_TEST_LINK). Each holds
# exactly its header line and its test-key table.
TEST_OUTPUT_RELPATHS: dict[str, str] = {
    "go": "go/internal/ocifetch/testkeys_gen_test.go",
    "go_cmd": "go/cmd/chtypes/testkeys_gen_test.go",
    "python": "python/tests/_fixture_keys.py",
    "ts": "ts/test/support/fixture-keys.gen.ts",
    "rust": "rust/tests/unit/fixture_keys.rs",
}

# The one way constants.rs reaches its test-only key table: under cfg(test)
# alone, by its path from constants.rs's own folder (a `#[path]` outside an
# inline module resolves from the declaring file's folder, so the integration
# tests that recompile src/ocifetch through `#[path]` find it too). The glob
# re-export allows unused_imports: a test target that names no test key (the
# binary's, and the suites that recompile src/ocifetch without one) would warn
# otherwise, and clippy runs with -D warnings. Fixed text, never the renderer's
# own: the read-back requires exactly these lines once, in this order, and
# reads every other line of the file.
RUST_TEST_LINK: tuple[str, ...] = (
    "#[cfg(test)]",
    f'#[path = "{os.path.relpath(TEST_OUTPUT_RELPATHS["rust"], os.path.dirname(OUTPUT_RELPATHS["rust"]))}"]',
    "mod fixture_keys;",
    "#[cfg(test)]",
    "#[allow(unused_imports)]",
    "pub use fixture_keys::*;",
)

GUIDE_BEGIN = "<!-- BEGIN GENERATED: fetch-v1 constants -->"
GUIDE_END = "<!-- END GENERATED: fetch-v1 constants -->"


# ------------------------------------------------------------------ loading


def first_link(root: Path, relpath: str) -> str | None:
    """The first of root/<relpath>'s path components below root, the last one
    included, that is a symbolic link, as a path relative to root; or None.
    The walk schema_check.py's linked_component makes, written out here
    because a module is checked before it is loaded."""
    here = root
    for part in Path(relpath).parts:
        here = here / part
        if here.is_symlink():
            return here.relative_to(root).as_posix()
    return None


def _load_sibling(relpath: str) -> Any:
    """A script of this repository's scripts/ folder, loaded as a module. No
    component from the repository root down to it, the file included, may be a
    symbolic link: a module that is not a plain file in the tree is never run."""
    linked = first_link(ROOT, f"scripts/{relpath}")
    if linked:
        raise SystemExit(f"gen-constants: {linked} is a symbolic link on the way to scripts/{relpath}; a module this "
                         "script loads is a plain file in the tree, so it was not loaded")
    path = ROOT / "scripts" / relpath
    try:
        spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - without it nothing here can be checked
        raise SystemExit(f"gen-constants: scripts/{relpath} cannot be loaded: {type(exc).__name__}: {exc}")
    return module


# The strict JSON reader and the schema validator, and the vendored vector's pin.
SCHEMA_CHECK = _load_sibling("fetch-v1/schema_check.py")
VENDOR_VECTORS = _load_sibling("signature-v2/vendor-vectors.py")
SCHEMA_NAME = "constants.schema.json"


class SourceRefused(Exception):
    """The constants source cannot be read as JSON this script accepts."""


def load_constants(root: Path) -> tuple[dict[str, Any], str]:
    """Parse root/spec/fetch-v1/constants.json strictly and return (data,
    sha256-hex of its exact bytes) — the hash generated files name in their
    header. The bytes must be strict UTF-8 (never replaced), and
    schema_check.py's reader refuses a byte order mark, a raw control
    character in a string and a lone surrogate in any string or key."""
    path = root / SOURCE_RELPATH
    try:
        raw = path.read_bytes()
        data = SCHEMA_CHECK.load_json(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise SourceRefused(f"{SOURCE_RELPATH} is not JSON this script reads: {type(exc).__name__}: {exc}")
    return data, hashlib.sha256(raw).hexdigest()


def schema_problems(data: Any, root: Path) -> list[str]:
    """The source against root's constants.schema.json, with schema_check.py's
    validator: [] or the one refusal."""
    try:
        schema = SCHEMA_CHECK.load_schema(SCHEMA_NAME, root)
    except SystemExit as exc:
        return [f"{SCHEMA_NAME} cannot be used: {exc}"]
    try:
        SCHEMA_CHECK.validate(data, schema, schema)
    except SCHEMA_CHECK.SchemaError as exc:
        return [f"{SOURCE_RELPATH} does not match {SCHEMA_NAME}: {exc.message} (at {exc.path})"]
    return []


# The signature algorithm table (docs/guides/fetch-v1.md §4) is closed:
# these are the algorithms this script renders, each with exactly these
# members. Rendering follows the source's order; an algorithm or a member that
# is not here is refused, as the schema refuses it.
ED25519 = "Ed25519"
COMPOSITE = "MLDSA65-Ed25519-SHA512"
SIGNATURE_ALGORITHM_MEMBERS: dict[str, tuple[str, ...]] = {
    ED25519: ("public_key_bytes", "signature_bytes", "refused_public_keys_hex"),
    COMPOSITE: (
        "public_key_bytes",
        "signature_bytes",
        "prefix",
        "label",
        "prehash",
        "context_hex",
        "mldsa_public_key_bytes",
        "mldsa_signature_bytes",
        "known_answer",
    ),
}
PREHASHES = ("sha512",)

# The values the standards publish for these algorithms, with where each comes
# from. The table must carry exactly these: a self-consistent table can still
# move a size from one part to the other, or name another prefix or label, and
# the known answer is only held to the table's sizes. The context must be empty
# because the known answer is RFC 10073's `s`, its signature under the empty
# context.
PUBLISHED: dict[str, dict[str, tuple[Any, str]]] = {
    ED25519: {
        "public_key_bytes": (32, "RFC 8032's Ed25519 public key size"),
        "signature_bytes": (64, "RFC 8032's Ed25519 signature size"),
    },
    COMPOSITE: {
        "public_key_bytes": (1984, "RFC 10073's public key size for this algorithm"),
        "signature_bytes": (3373, "RFC 10073's signature size for this algorithm"),
        "prefix": ("CompositeAlgorithmSignatures2025", "RFC 10073's prefix"),
        "label": ("COMPSIG-MLDSA65-Ed25519-SHA512", "RFC 10073's label for this algorithm"),
        "prehash": ("sha512", "RFC 10073's pre-hash for this algorithm"),
        "context_hex": ("", "the empty context, under which the known answer, RFC 10073's `s`, is signed"),
        "mldsa_public_key_bytes": (1952, "FIPS 204's ML-DSA-65 public key size"),
        "mldsa_signature_bytes": (3309, "FIPS 204's ML-DSA-65 signature size"),
    },
}

# The composite's known answer: RFC 10073's own test vector for the algorithm,
# under the empty context. Each value must equal the named member of the
# vendored file, decoded from base64 (`m` is the file's own; `pk` and `s` are
# the test's whose tcId is VECTOR_TCID).
VECTOR_RELPATH = "tests/fixtures/signature-v2/vectors/rfc10073-mldsa65-ed25519.json"
VECTOR_TCID = "id-MLDSA65-Ed25519-SHA512"
KNOWN_ANSWER_SOURCE: dict[str, str] = {"public_key_hex": "pk", "message_hex": "m", "signature_hex": "s"}
# The one member that is computed, not copied: the last 32 bytes of the known
# signature, its Ed25519 half's S, plus the order L of the Ed25519 group, both
# little-endian. RFC 8032 refuses an S of L or more, so the known signature with
# these bytes at its end must not verify.
KNOWN_ANSWER_HIGH_S = "high_s_hex"
KNOWN_ANSWER_MEMBERS = (*KNOWN_ANSWER_SOURCE, KNOWN_ANSWER_HIGH_S)
ED25519_P = 2**255 - 19
ED25519_L = 2**252 + 27742317777372353535851937790883648493


def small_order_keys() -> list[str]:
    """The Ed25519 public keys no trust list may hold, sorted, as lowercase hex:
    every 32-byte string that names one of the 8 points of small order, the 6
    non-canonical ones (y not reduced, or the sign of x = 0 set) included. Anyone
    can sign for such a key.
    Worked out here from the curve, -x^2 + y^2 = 1 + d x^2 y^2: the points of
    order 1, 2 and 4 have y = 1, -1 and 0, and the double of one of order 8 has
    y = 0, so d y^4 + 2 y^2 = 1 there."""
    p = ED25519_P
    d = -121665 * pow(121666, -1, p) % p

    def roots(n: int) -> list[int]:
        r = pow(n, (p + 3) // 8, p)
        r = r if (r * r - n) % p == 0 else r * pow(2, (p - 1) // 4, p) % p
        return [r, p - r] if (r * r - n) % p == 0 else []

    ys = [1, p - 1, 0, *(y for r in roots(1 + d) for y in roots((r - 1) * pow(d, -1, p) % p))]
    return sorted((y | sign << 255).to_bytes(32, "little").hex()
                  for reduced in ys for y in (reduced, reduced + p) if y < 2**255 for sign in (0, 1))


SMALL_ORDER_KEYS = small_order_keys()


def _is_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_printable_ascii(value: Any) -> bool:
    return isinstance(value, str) and all(0x20 <= ord(c) <= 0x7E for c in value)


def _is_lower_hex(value: Any) -> bool:
    """Lowercase hex of whole bytes; the empty string is zero bytes."""
    return isinstance(value, str) and len(value) % 2 == 0 and all(c in "0123456789abcdef" for c in value)


def _short(value: Any) -> str:
    """repr(value), shortened so that a refusal never prints a whole key."""
    text = repr(value)
    return text if len(text) <= 80 else f"{text[:40]}… ({len(text)} characters)"


def load_known_answer_vector(root: Path) -> tuple[dict[str, bytes] | None, list[str]]:
    """The vendored RFC 10073 vector under root, as ({known-answer member:
    bytes}, problems) or (None, problems). Absent, unreadable, malformed and a
    sha256 other than the one vendor-vectors.py pins are all failures: the
    known answer is never left unchecked, nor held to a vector that changed
    with it."""
    path = root / VECTOR_RELPATH
    if not path.is_file():
        return None, [
            f"{VECTOR_RELPATH} is missing, so signature_algorithms.{COMPOSITE}.known_answer cannot be "
            "checked against it: a failure, never a skip"
        ]
    problems: list[str] = []
    try:
        raw = path.read_bytes()
        pinned = VENDOR_VECTORS.REDUCED_SHA256[path.name]
        if hashlib.sha256(raw).hexdigest() != pinned:
            problems.append(
                f"{VECTOR_RELPATH} has sha256 {hashlib.sha256(raw).hexdigest()}, not the {pinned} pinned in "
                "scripts/signature-v2/vendor-vectors.py"
            )
        doc = json.loads(raw.decode("utf-8"))
        tests = [t for t in doc["tests"] if t["tcId"] == VECTOR_TCID]
        if len(tests) != 1:
            return None, problems + [f"{VECTOR_RELPATH} holds {len(tests)} tests whose tcId is {VECTOR_TCID!r}, not one"]
        encoded = {"pk": tests[0]["pk"], "m": doc["m"], "s": tests[0]["s"]}
        return {
            member: base64.b64decode(encoded[source], validate=True)
            for member, source in KNOWN_ANSWER_SOURCE.items()
        }, problems
    except (OSError, ValueError, KeyError, TypeError, binascii.Error) as exc:
        return None, problems + [
            f"{VECTOR_RELPATH} cannot be read as the RFC 10073 vector: {type(exc).__name__}: {exc}"
        ]


def validate_signature_algorithms(data: dict[str, Any], root: Path) -> list[str]:
    """Every way `signature_algorithms` is internally wrong. A message names the
    member it refuses by its path in the source."""
    where = "signature_algorithms"
    table = data.get(where)
    if not isinstance(table, dict) or set(table) != set(SIGNATURE_ALGORITHM_MEMBERS):
        names = sorted(table) if isinstance(table, dict) else table
        return [f"{where} names {names}; the closed table is exactly {sorted(SIGNATURE_ALGORITHM_MEMBERS)}"]
    problems: list[str] = []
    for name, members in SIGNATURE_ALGORITHM_MEMBERS.items():
        entry = table[name]
        if not isinstance(entry, dict) or set(entry) != set(members):
            have = sorted(entry) if isinstance(entry, dict) else entry
            problems.append(f"{where}.{name} has members {have}; this script renders exactly {sorted(members)}")
    if problems:
        return problems
    for name, members in SIGNATURE_ALGORITHM_MEMBERS.items():
        for member in members:
            if member.endswith("_bytes") and not _is_size(table[name][member]):
                problems.append(f"{where}.{name}.{member} is {table[name][member]!r}, not a positive integer")
    if problems:
        return problems
    for name, published in PUBLISHED.items():
        for member, (want, source) in published.items():
            have = table[name][member]
            if type(have) is not type(want) or have != want:
                problems.append(f"{where}.{name}.{member} must be {want!r} ({source}), not {_short(have)}")

    refused = table[ED25519]["refused_public_keys_hex"]
    if refused != SMALL_ORDER_KEYS:
        problems.append(
            f"{where}.{ED25519}.refused_public_keys_hex is {_short(refused)}, not the {len(SMALL_ORDER_KEYS)} encodings "
            "of a point of small order, sorted"
        )

    ed, comp = table[ED25519], table[COMPOSITE]
    c = f"{where}.{COMPOSITE}"
    # A composite key is the ML-DSA key then the Ed25519 key, and a composite
    # signature the ML-DSA signature then the Ed25519 one: each size is a sum.
    for whole, part in (("public_key_bytes", "mldsa_public_key_bytes"), ("signature_bytes", "mldsa_signature_bytes")):
        want = comp[part] + ed[whole]
        if comp[whole] != want:
            problems.append(
                f"{c}.{whole} is {comp[whole]}, not {c}.{part} + {where}.{ED25519}.{whole} "
                f"({comp[part]} + {ed[whole]} = {want})"
            )
    if not _is_printable_ascii(comp["prefix"]) or len(comp["prefix"]) != 32:
        problems.append(f"{c}.prefix is {_short(comp['prefix'])}, not 32 bytes of printable ASCII")
    if not _is_printable_ascii(comp["label"]) or not 1 <= len(comp["label"]) <= 255:
        problems.append(
            f"{c}.label is {_short(comp['label'])}, not 1 to 255 bytes of printable ASCII (it is also the "
            "ML-DSA part's context, which holds at most 255 bytes)"
        )
    if comp["prehash"] not in PREHASHES:
        problems.append(f"{c}.prehash is {_short(comp['prehash'])}; this script knows {list(PREHASHES)}")
    if not _is_lower_hex(comp["context_hex"]) or len(comp["context_hex"]) > 2 * 255:
        problems.append(f"{c}.context_hex is {_short(comp['context_hex'])}, not lowercase hex of at most 255 bytes")

    # The known answer. This script CANNOT verify the signature (the standard
    # library has no ML-DSA and no Ed25519), so it holds the three values to
    # the table's sizes and to the vendored vector, byte for byte. That the
    # signature verifies under these constants is each binding's own test.
    k = f"{c}.known_answer"
    answer = comp["known_answer"]
    if not isinstance(answer, dict) or set(answer) != set(KNOWN_ANSWER_MEMBERS):
        have = sorted(answer) if isinstance(answer, dict) else answer
        return problems + [f"{k} has members {have}; exactly {sorted(KNOWN_ANSWER_MEMBERS)}"]
    malformed = [m for m in KNOWN_ANSWER_MEMBERS if not _is_lower_hex(answer[m]) or not answer[m]]
    if malformed:
        return problems + [f"{k}.{m} is {_short(answer[m])}, not lowercase hex of one or more whole bytes" for m in malformed]
    for member, size in (("public_key_hex", "public_key_bytes"), ("signature_hex", "signature_bytes")):
        if len(answer[member]) // 2 != comp[size]:
            problems.append(f"{k}.{member} is {len(answer[member]) // 2} bytes, not {c}.{size} ({comp[size]})")
    high_s = int.from_bytes(bytes.fromhex(answer["signature_hex"])[-32:], "little") + ED25519_L
    if answer[KNOWN_ANSWER_HIGH_S] != high_s.to_bytes(33, "little").hex().removesuffix("00"):
        problems.append(f"{k}.{KNOWN_ANSWER_HIGH_S} is not the last 32 bytes of {k}.signature_hex plus the order of the "
                        "Ed25519 group")
    vector, vector_problems = load_known_answer_vector(root)
    problems += vector_problems
    if vector is None:
        return problems
    for member, source in KNOWN_ANSWER_SOURCE.items():
        if bytes.fromhex(answer[member]) != vector[member]:
            problems.append(
                f"{k}.{member} is not `{source}` of {VECTOR_RELPATH} (sha256 "
                f"{hashlib.sha256(bytes.fromhex(answer[member])).hexdigest()[:16]}…, the file's is "
                f"{hashlib.sha256(vector[member]).hexdigest()[:16]}…)"
            )
    return problems


def validate(data: dict[str, Any], root: Path) -> list[str]:
    """The JSON Schema and the structural invariants beyond it. `root` is the
    tree the schema, the vendored known-answer vector and the committed fixture
    keys are read from; nothing else is read, so --selftest can drive this with
    a fabricated violation."""
    problems = schema_problems(data, root)
    # Whatever the schema in the tree says, every value is one this script
    # renders safely in four languages and in Markdown.
    problems += rendered_value_problems(data)
    if not isinstance(data, dict):
        return problems
    test_keys = [k for k in data.get("test_keys", []) if isinstance(k, dict)]
    trust = data.get("trust") if isinstance(data.get("trust"), dict) else {}
    test_keyids = {k.get("keyid") for k in test_keys}
    for path, _ in DEFAULT_LISTS:
        overlap = sorted(test_keyids & {k.get("keyid") for k in _entries(data, path) if isinstance(k, dict)})
        if overlap:
            problems.append(
                f"test key id(s) {overlap} appear in {path} — a test key must never be "
                "in the default trust list"
            )
    for k in test_keys:
        if k.get("trusted_by_default") is not False:
            problems.append(f"test key {k.get('keyid')!r} does not have trusted_by_default: false")
        digits = 2 * PUBLISHED[COMPOSITE]["public_key_bytes"][0]
        if "algorithm" in k and (k["algorithm"] != COMPOSITE or len(str(k.get("public_key_hex"))) != digits):
            problems.append(f"test key {k.get('keyid')!r} names an algorithm and is no {COMPOSITE} key: an Ed25519 test "
                            "key is an entry with ed25519_hex")
    problems.extend(validate_key_ids(data, trust))
    problems.extend(validate_algorithms(data))
    problems.extend(pinned_key_problems(data))
    problems.extend(validate_fixture_keys(data, root))
    problems.extend(validate_signature_algorithms(data, root))
    problems.extend(validate_texts(data))
    return problems


def validate_texts(data: dict[str, Any]) -> list[str]:
    """What the shared texts may not say. None names an environment variable:
    none allows an unsigned artifact, so a text that names one sends its reader
    to a setting that does nothing. The refusal of a pinned install names no
    way to allow unsigned artifacts either, because none applies to a pin."""
    texts = data.get("texts")
    if not isinstance(texts, dict):
        return []
    env = data.get("env")
    names = [name for name in env.values() if isinstance(name, str)] if isinstance(env, dict) else []
    problems = [
        f"texts.{member} names the environment variable {name}, and no shared text may name one"
        for member, text in texts.items() for name in names if isinstance(text, str) and name in text
    ]
    if "unsigned" in str(texts.get("pinned_bundle_not_verified", "")):
        problems.append("texts.pinned_bundle_not_verified says `unsigned`: nothing allows an unsigned pinned install")
    if "--allow-unsigned" not in str(texts.get("hint_allow_unsigned", "")):
        problems.append("texts.hint_allow_unsigned does not name --allow-unsigned")
    unknown = str(texts.get("trust_unknown_algorithm", ""))
    if not unknown.endswith(f" {', '.join(SIGNATURE_ALGORITHM_MEMBERS)}"):
        problems.append("texts.trust_unknown_algorithm does not end with every signature algorithm's name, in order")
    for member in ("trust_list_file", "trust_no_default"):
        if "--trusted-keys" not in str(texts.get(member, "")):
            problems.append(f"texts.{member} does not name --trusted-keys")
    return problems


KEYID_ALGORITHM = "sha256-first16hex"

# The default trust lists, and the member of an entry that holds its key: the v1
# contract's, and one per generation-2 channel. test_keys is no default list.
DEFAULT_LISTS: tuple[tuple[str, str], ...] = (
    ("trust.release_keys", "ed25519_hex"), ("dev_v2.keys", "public_key_hex"), ("prod_v2.keys", "public_key_hex"),
)
# Their keys' ids, pinned here and not in the source: the ids derived from each
# list's keys must be exactly these, in this order. A key added, removed or
# changed in the source alone is refused; changing one is a change to this pin
# too, and to each binding's run-time test of the trust its fetch layer uses by
# default, which pins the same ids by hand.
PINNED_RELEASE_KEY_IDS: tuple[str, ...] = ("deb275922dbff76e",)
PINNED_DEV_V2_KEY_IDS: tuple[str, ...] = ("824345f9bcf8e5bf",)
PINNED_PROD_V2_KEY_IDS: tuple[str, ...] = ()


def key_id(key: bytes) -> str:
    """KEYID_ALGORITHM: the first 16 hex of sha256 over the raw key."""
    return hashlib.sha256(key).hexdigest()[:16]


def key_parts(key: bytes) -> list[tuple[str, bytes]]:
    """(what it is, its bytes) for a raw public key and, if it is as long as a
    composite one, for its two halves: a key is refused, and searched for, by
    each of them."""
    parts = [("", key)]
    if len(key) == PUBLISHED[COMPOSITE]["public_key_bytes"][0]:
        cut = PUBLISHED[COMPOSITE]["mldsa_public_key_bytes"][0]
        parts += [("the ML-DSA half of ", key[:cut]), ("the Ed25519 half of ", key[cut:])]
    return parts


def _raw_key(value: Any) -> bytes | None:
    """The bytes of a public key of either algorithm written as hex, in either
    case, or None."""
    if isinstance(value, str) and ANY_CASE_PUBLIC_KEY_HEX.fullmatch(value):
        return bytes.fromhex(value)
    return None


def known_answer_key(data: Any) -> bytes | None:
    """The composite known answer's public key: its private key is published
    beside it (RFC 10073), so anyone can sign for it."""
    try:
        return _raw_key(data["signature_algorithms"][COMPOSITE]["known_answer"]["public_key_hex"])
    except (KeyError, TypeError):
        return None


def _entries(data: Any, path: str) -> list[Any]:
    """The list at `path`, or [] where the source has none."""
    node = data
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, list) else []


def pinned_key_problems(data: dict[str, Any]) -> list[str]:
    """Each default trust list against its pin: [] or one refusal per list.
    Each id is derived from its key's bytes, never read from the entry's own
    keyid; a value that is no key derives no id."""
    problems: list[str] = []
    pins = (("PINNED_RELEASE_KEY_IDS", PINNED_RELEASE_KEY_IDS), ("PINNED_DEV_V2_KEY_IDS", PINNED_DEV_V2_KEY_IDS),
            ("PINNED_PROD_V2_KEY_IDS", PINNED_PROD_V2_KEY_IDS))
    for (path, member), (pin, pinned) in zip(DEFAULT_LISTS, pins, strict=True):
        keys = [_raw_key(entry.get(member) if isinstance(entry, dict) else None) for entry in _entries(data, path)]
        derived = [key_id(key) if key is not None else "(no key)" for key in keys]
        if tuple(derived) != pinned:
            problems.append(f"{path}' key ids, derived from their keys, are {derived}, not {pin} {list(pinned)}: a key "
                            "of a default trust list is added, removed or changed only with this script's pin and each "
                            "binding's run-time test of its default trust changed with it")
    return problems


def validate_algorithms(data: dict[str, Any]) -> list[str]:
    """One signature algorithm per default trust list. The v1 contract's is
    Ed25519. A generation-2 channel names its own, and each key its channel
    trusts is of that algorithm and of that algorithm's length."""
    problems: list[str] = []
    trust = data.get("trust")
    v1 = trust.get("signature_algorithm") if isinstance(trust, dict) else None
    if v1 != ED25519:
        problems.append(f"trust.signature_algorithm is {_short(v1)}; the v1 contract verifies {ED25519!r}")
    for channel in ("dev_v2", "prod_v2"):
        section = data.get(channel)
        if not isinstance(section, dict):
            continue  # the schema refuses it
        algorithm = section.get("signature_algorithm")
        if algorithm not in SIGNATURE_ALGORITHM_MEMBERS:
            problems.append(f"{channel}.signature_algorithm is {_short(algorithm)}, not one of "
                            f"{list(SIGNATURE_ALGORITHM_MEMBERS)}")
            continue
        size = PUBLISHED[algorithm]["public_key_bytes"][0]
        for i, entry in enumerate(_entries(data, f"{channel}.keys")):
            if not isinstance(entry, dict):
                continue
            at = f"{channel}.keys[{i}]"
            if entry.get("algorithm") != algorithm:
                problems.append(f"{at}.algorithm is {_short(entry.get('algorithm'))}, not {algorithm!r}, the one "
                                f"algorithm {channel} verifies")
            key = entry.get("public_key_hex")
            if not (isinstance(key, str) and re.fullmatch(r"[0-9a-f]*", key) and len(key) == 2 * size):
                problems.append(f"{at}.public_key_hex is {_short(key)}, not exactly {2 * size} lowercase hex digits "
                                f"({size} raw bytes, an {algorithm} public key)")
    return problems


def test_key_member(entry: dict[str, Any]) -> str:
    """The member of a `test_keys` entry that holds its key: `ed25519_hex`, or
    `public_key_hex` in an entry that names its algorithm."""
    return "public_key_hex" if "algorithm" in entry else "ed25519_hex"


def ed25519_test_keys(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The `test_keys` entries the test-only outputs hold: the Ed25519 ones. A
    composite test key is read from its corpus's own test-key/public.hex."""
    return [k for k in data["test_keys"] if test_key_member(k) == "ed25519_hex"]


def validate_key_ids(data: dict[str, Any], trust: dict[str, Any]) -> list[str]:
    """Every key of a default trust list and every test key is named by the
    first 16 hex of sha256 over its raw key, and no key id, no key and no half
    of a composite key appears twice, within one list or across all of them: a
    test key must not reach a default trust list under another id, a channel's
    key not another channel's, and no key be listed again under a second id.
    Nor is any of them the composite known answer's key, by its bytes, by
    either half or by its id."""
    problems: list[str] = []
    algorithm = trust.get("keyid_algorithm")
    if algorithm != KEYID_ALGORITHM:
        problems.append(f"trust.keyid_algorithm is {_short(algorithm)}; this script derives key ids as {KEYID_ALGORITHM!r}")
    answer = known_answer_key(data)
    published = {part: what for what, part in key_parts(answer)} if answer is not None else {}
    published_ids = {key_id(part): what for part, what in published.items()}
    ids: dict[str, str] = {}
    keys: dict[bytes, str] = {}
    for where, member in (*DEFAULT_LISTS, ("test_keys", "")):
        for i, entry in enumerate(_entries(data, where)):
            if not isinstance(entry, dict):
                continue  # the schema refuses it
            if where == "test_keys":
                member = test_key_member(entry)
            at = f"{where}[{i}]"
            keyid, key = entry.get("keyid"), entry.get(member)
            # Whatever the schema in this tree says: a key is exactly 64
            # lowercase hex digits, and it is compared, and named, by its bytes.
            # A generation-2 channel's key has its own algorithm's length
            # (validate_algorithms).
            if member == "ed25519_hex" and not (isinstance(key, str) and KEY_HEX.fullmatch(key)):
                problems.append(f"{at}.{member} is {_short(key)}, not exactly 64 lowercase hex digits (32 raw bytes)")
            key_bytes = _raw_key(key)
            if key_bytes is not None:
                if key_bytes[-32:].hex() in SMALL_ORDER_KEYS:
                    problems.append(f"{at}.{member} is a key of small order: anyone can sign for it")
                want = key_id(key_bytes)
                if keyid != want:
                    problems.append(f"{at}.keyid is {_short(keyid)}, not {want!r}, the first 16 hex of sha256 over its key")
                parts = key_parts(key_bytes)
                for what, part in parts:
                    if part in keys and keys[part] != at:
                        problems.append(f"{at}.{member} is also {keys[part]}'s key" if not what else
                                        f"{what}{at}.{member} is also in {keys[part]}")
                    if part in published:
                        problems.append(f"{what}{at}.{member} is {published[part]}the known answer's public key, whose "
                                        "private key is published: anyone can sign for it")
                for _, part in parts:
                    keys.setdefault(part, at)
            if isinstance(keyid, str):
                if keyid in ids:
                    problems.append(f"{at}.keyid {keyid!r} is also {ids[keyid]}'s")
                if keyid in published_ids:
                    problems.append(f"{at}.keyid {keyid!r} is the id of {published_ids[keyid]}the known answer's public "
                                    "key, whose private key is published")
                ids.setdefault(keyid, at)
    return problems


KEY_HEX = re.compile(r"[0-9a-f]{64}")
ANY_CASE_KEY_HEX = re.compile(r"[0-9a-fA-F]{64}")
ANY_CASE_PUBLIC_KEY_HEX = re.compile(r"[0-9a-fA-F]{64}|[0-9a-fA-F]{3968}")

# The committed fixture keys. Each one signs fixtures, and for most the
# private half is committed beside it (this script never opens a private key
# file: it knows them by name only), so no fixture key may ever be in a default
# trust list, nor be a channel's hand-written key. Every file under
# FIXTURE_ROOT whose name ends `.hex` and that holds a key (a run of exactly 64
# hex digits, in either case) must be named here, and every file named here
# must be there and readable: a fixture key this script cannot read is a
# failure, never a skip. Every file under PRIVATE_KEY_ROOT whose name starts
# `private` or ends `.pem` must sit beside a public key named here.
# A test key is one `test_keys` lists, and `test_keys` lists exactly the test
# keys. An untrusted key is in no list of the constants: the fetch corpora's
# other-key signs the untrusted-signer cases (the `untrusted-key` case and its
# kin), and revocation-statement/key.pub.hex signs the revocation-statement
# table, which the delivery side generates with a key of its own whose private
# half is not in this repository; each binding's revocation tests trust it
# explicitly, case by case, and nothing trusts it by default.
FIXTURE_ROOT = "tests/fixtures"
PRIVATE_KEY_ROOT = "tests"
TEST_KEY = "test"
UNTRUSTED_KEY = "untrusted"
FIXTURE_KEYS: dict[str, str] = {
    "tests/fixtures/fetch-v1/test-key/public.hex": TEST_KEY,
    "tests/fixtures/fetch-v1/other-key/public.hex": UNTRUSTED_KEY,
    "tests/fixtures/fetch-v2/test-key/public.hex": TEST_KEY,
    "tests/fixtures/fetch-v2/other-key/public.hex": UNTRUSTED_KEY,
    "tests/fixtures/revocation-statement/key.pub.hex": UNTRUSTED_KEY,
}
FIXTURE_KEY_TEXT = re.compile(r"(?:[0-9a-f]{64}|[0-9a-f]{3968})\n?")
# A key in a file's bytes: exactly 64 hex digits, or a composite key's 3968, in
# either case, inside no longer run.
KEY_IN_BYTES = re.compile(rb"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{3968})(?![0-9a-fA-F])")

# Each binding's channel table is written by hand, outside the constants: each
# file is read, no fixture key, no part of the known answer's public key and no
# id of either may be among its hex digits read in order (hex_digits), and the
# only keys it may spell out are dev_v2.keys'.
CHANNEL_RELPATHS = (
    "go/internal/ocifetch/channel.go",
    "python/src/chtypes/_ocifetch/_channel.py",
    "ts/src/ocifetch/channel.ts",
    "rust/src/ocifetch/channel.rs",
)


def _read_bytes(path: Path) -> bytes:
    """Every file read for a key is read here; the selftest replaces it to
    plant a read that fails."""
    return path.read_bytes()


def _is_private_key_name(name: str) -> bool:
    """A file name that says private key: it starts `private` or ends `.pem`.
    Such a file is never opened."""
    lower = name.lower()
    return lower.startswith("private") or lower.endswith(".pem")


def _walk(root: Path, top: str) -> tuple[list[str], list[str]]:
    """(every file, every symbolic link) under root/top, as paths relative to
    root, without following a link."""
    files: list[str] = []
    links: list[str] = []
    base = root / top
    if base.is_symlink() or not base.is_dir():
        return files, links
    for here, folders, names in os.walk(base):
        folders.sort()
        names.sort()
        for name in folders + names:
            path = Path(here) / name
            relpath = path.relative_to(root).as_posix()
            if path.is_symlink():
                links.append(relpath)
            elif name in names:
                files.append(relpath)
    return files, links


def _stays_in_fixtures(root: Path, relpath: str) -> bool:
    """Whether the symbolic link at relpath is relative and leads, through any
    others, to a place under FIXTURE_ROOT: what is there, if anything, _walk
    reaches itself."""
    link = root / relpath
    fixtures = (root / FIXTURE_ROOT).resolve()
    try:
        if os.path.isabs(os.readlink(link)):
            return False
        try:
            place = link.resolve(strict=True)
        except FileNotFoundError:  # and not a loop, which leads to no place
            place = link.resolve()
        return fixtures in place.parents
    except (OSError, RuntimeError):
        return False


def read_fixture_keys(root: Path) -> tuple[dict[str, bytes], list[str]]:
    """({relpath: the key's bytes} for every FIXTURE_KEYS file, problems). A
    `.hex` file under FIXTURE_ROOT that holds a key FIXTURE_KEYS does not name
    is a problem, and so is one that cannot be read, a symbolic link under
    FIXTURE_ROOT that does not stay there (_stays_in_fixtures), a private key file (by its name) beside no named public key,
    and a named file that is not there, is not a regular file, cannot be read,
    or is not one line of exactly 64 lowercase hex digits, or 3968 for a
    composite key."""
    problems: list[str] = []
    files, links = _walk(root, PRIVATE_KEY_ROOT)
    key_folders = {Path(relpath).parent.as_posix() for relpath in FIXTURE_KEYS}
    for relpath in links:
        if relpath.startswith(f"{FIXTURE_ROOT}/") and not _stays_in_fixtures(root, relpath):
            problems.append(f"{relpath} is a symbolic link under {FIXTURE_ROOT} that is not a relative one to a "
                            "place there; a fixture key could be behind it, so it is a failure, never a skip")
    for relpath in files + links:
        name = Path(relpath).name
        if _is_private_key_name(name):
            if Path(relpath).parent.as_posix() not in key_folders:
                problems.append(
                    f"{relpath} is a private key file by its name (never opened) beside no public key FIXTURE_KEYS "
                    "names: FIXTURE_KEYS must name its public key, as a test key or as an untrusted key"
                )
            continue
        if relpath in FIXTURE_KEYS or relpath in links or not relpath.startswith(f"{FIXTURE_ROOT}/"):
            continue
        if not name.lower().endswith(".hex"):
            continue
        if not (root / relpath).is_file():
            problems.append(f"{relpath} is not a regular file, so whether it holds a key is unknown: a failure, never "
                            "a skip")
            continue
        try:
            raw = _read_bytes(root / relpath)
        except OSError as exc:
            problems.append(f"{relpath} cannot be read, so whether it holds a key is unknown: {type(exc).__name__}: "
                            f"{exc}: a failure, never a skip")
            continue
        if KEY_IN_BYTES.search(raw):
            problems.append(
                f"{relpath} is a committed fixture key this script does not know: FIXTURE_KEYS must name it, as a "
                "test key (which test_keys then lists) or as an untrusted key (which no list in the constants holds)"
            )
    keys: dict[str, bytes] = {}
    for relpath in FIXTURE_KEYS:
        path = root / relpath
        if not path.exists() and not path.is_symlink():
            problems.append(f"{relpath} is missing, so the committed fixture keys cannot all be checked: a failure, "
                            "never a skip")
            continue
        if path.is_symlink() or not path.is_file():
            problems.append(f"{relpath} is not a regular file, so its key cannot be read: a failure, never a skip")
            continue
        try:
            raw = _read_bytes(path)
        except OSError as exc:
            problems.append(f"{relpath} cannot be read: {type(exc).__name__}: {exc}: a failure, never a skip")
            continue
        if not FIXTURE_KEY_TEXT.fullmatch(raw.decode("ascii", "replace")):
            problems.append(f"{relpath} is not one line of exactly 64 lowercase hex digits, or 3968 for a composite "
                            "key: a failure, never a skip")
            continue
        keys[relpath] = bytes.fromhex(raw.decode("ascii").strip())
    return keys, problems


def keys_outside_test_keys(data: Any, where: str = "") -> list[tuple[str, bytes]]:
    """(path, the key's bytes) for every string of the source outside
    `test_keys` that is as long as a public key of either algorithm, in hex of
    either case: every key a default trust list holds (DEFAULT_LISTS), and any
    a later member adds."""
    if isinstance(data, dict):
        found: list[tuple[str, bytes]] = []
        for name, value in data.items():
            if not where and name == "test_keys":
                continue
            found += keys_outside_test_keys(value, f"{where}.{name}" if where else str(name))
        return found
    if isinstance(data, list):
        return [k for i, item in enumerate(data) for k in keys_outside_test_keys(item, f"{where}[{i}]")]
    key = _raw_key(data)
    return [] if key is None else [(where, key)]


def fixture_keys_by_key(fixture: dict[str, bytes]) -> dict[bytes, list[str]]:
    """{a key's bytes: every FIXTURE_KEYS file that holds it}, and of a
    composite key each half's bytes too, named as that half of the file's."""
    named: dict[bytes, list[str]] = {}
    for relpath, key in fixture.items():
        for what, part in key_parts(key):
            named.setdefault(part, []).append(f"{what}{relpath}")
    return named


def known_answer_parts(data: Any) -> dict[bytes, list[str]]:
    """The composite known answer's public key and its two halves, named as
    fixture_keys_by_key names a fixture's."""
    key = known_answer_key(data)
    return {} if key is None else {part: [f"{what}the known answer's public key"] for what, part in key_parts(key)}


def hex_digits(lines: list[str], skip: Any = None) -> tuple[str, list[int]]:
    """Every hex digit of `lines`, lowercased and in order, and the index of
    the line each one is on, the lines in `skip` left out: the file with every
    other character removed, so a key inside a longer run, or split over
    adjacent string literals or over lines, reads as one run of digits."""
    digits: list[str] = []
    at: list[int] = []
    for i, line in enumerate(lines):
        if skip is not None and i in skip:
            continue
        for ch in line.lower():
            if ch in "0123456789abcdef":
                digits.append(ch)
                at.append(i)
    return "".join(digits), at


def channel_key_problems(root: Path, named: dict[bytes, list[str]], published: dict[bytes, list[str]],
                         dev: list[bytes]) -> list[str]:
    """Each channel file against every fixture key and the known answer's
    public key, whole, by halves and by key id: the file's hex digits are read
    in order across every line (hex_digits, the flattening the generated files
    are read with too), so a key inside a longer run, split over adjacent
    string literals or over lines, in either case, is found; one refusal per
    place, naming the line its first digit is on. And every run of 64 or more
    hex digits on one line is a dev_v2 key. A channel file that is missing, is
    not a regular file or cannot be read is a failure, never a skip."""
    problems: list[str] = []
    for relpath in CHANNEL_RELPATHS:
        path = root / relpath
        if not path.exists() and not path.is_symlink():
            problems.append(f"{relpath} is missing, so its hand-written key cannot be held against the fixture keys: "
                            "a failure, never a skip")
            continue
        if path.is_symlink() or not path.is_file():
            problems.append(f"{relpath} is not a regular file, so its hand-written key cannot be read: a failure, "
                            "never a skip")
            continue
        try:
            raw = _read_bytes(path)
        except OSError as exc:
            problems.append(f"{relpath} cannot be read: {type(exc).__name__}: {exc}: a failure, never a skip")
            continue
        # Byte for byte: a byte that is not ASCII is never a hex digit.
        lines = raw.decode("latin-1").split("\n")
        for what, i in _needle_places(lines, None, fixture_needles(named) + published_needles(published)):
            problems.append(f"{relpath} line {i + 1} holds {what}: a channel's hand-written key is never a fixture key "
                            "nor the known answer's")
        for i, line in enumerate(lines):
            for run in HEX_RUN.findall(line):
                if run not in {key.hex() for key in dev}:
                    problems.append(f"{relpath} line {i + 1} holds {_hex_run_label(run)} that is no key of dev_v2.keys: "
                                    "a channel's key comes from the constants")
    return problems


def validate_fixture_keys(data: dict[str, Any], root: Path) -> list[str]:
    """The committed fixture keys against the source, compared as bytes: none
    is anywhere outside `test_keys`, whole or as a half of a composite key;
    `test_keys` holds exactly the test keys, each test-key file's key among
    them; and no untrusted key is in it. Nor is any of them a channel's
    hand-written key (CHANNEL_RELPATHS)."""
    fixture, problems = read_fixture_keys(root)
    named = fixture_keys_by_key(fixture)
    for where, key in keys_outside_test_keys(data):
        for what, part in key_parts(key):
            if part in named:
                problems.append(
                    f"{what}{where} is the committed fixture key {' and '.join(named[part])}, which signs fixtures: no "
                    "fixture key may be in a default trust list"
                )
    dev = [key for entry in _entries(data, "dev_v2.keys") if isinstance(entry, dict)
           and (key := _raw_key(entry.get("public_key_hex"))) is not None]
    problems += channel_key_problems(root, named, known_answer_parts(data), dev)
    test_fixture = {key for relpath, key in fixture.items() if FIXTURE_KEYS[relpath] == TEST_KEY}
    listed: set[bytes] = set()
    entries = data.get("test_keys")
    for i, entry in enumerate(entries if isinstance(entries, list) else []):
        member = test_key_member(entry) if isinstance(entry, dict) else ""
        key_bytes = _raw_key(entry.get(member)) if member else None
        if key_bytes is None:
            continue  # the rules refuse it
        listed.add(key_bytes)
        untrusted = [relpath for relpath in named.get(key_bytes, []) if FIXTURE_KEYS[relpath] == UNTRUSTED_KEY]
        if untrusted:
            problems.append(
                f"test_keys[{i}].{member} is the committed untrusted fixture key {' and '.join(untrusted)}: no list "
                "in the constants may hold an untrusted key"
            )
        elif key_bytes not in test_fixture:
            problems.append(
                f"test_keys[{i}].{member} is no committed test-key fixture's key: test_keys lists exactly the keys "
                "FIXTURE_KEYS names as test keys"
            )
    for relpath, key in fixture.items():
        if FIXTURE_KEYS[relpath] == TEST_KEY and key not in listed:
            problems.append(f"{relpath}'s key is not in test_keys: test_keys lists exactly the keys FIXTURE_KEYS "
                            "names as test keys")
    return problems


# ------------------------------------------------------------------ what may be rendered
#
# Every value of the source is rendered into code in four languages and into
# Markdown, so this script holds each one to a rule of its own, whatever the
# schema in the same tree says. The rules are a closed tree: an object has
# exactly the members named here, a list's items and a map's keys and values
# each have a rule, and a leaf the tree does not name is refused. A string
# rule allows printable ASCII only, so no line terminator, no control
# character, no surrogate and nothing outside ASCII is ever rendered; on top of
# that the default rule refuses every character that ends or opens something
# in one of the outputs (` " ' \\ < > | $ { }). Five fields need a few of
# them, named in their rule: the two spelling regexes (\\ | $), the cache
# root template, a shell path template (${ }), and the two shared texts a
# binding fills in, whose braces are their own slots' and no others'. Numbers are integers or finite
# numbers, never booleans, and never negative.

TEXT_REFUSED = frozenset("`\"'\\<>|${}")


def _text_rule(allowed: str = "") -> tuple[Any, str]:
    """Printable ASCII without the refused characters, and at least one
    character that is not a space: a code span holds no run of spaces alone
    (md_code), so the guide could not write one."""
    refused = TEXT_REFUSED - set(allowed)
    shown = " ".join(sorted(refused))
    what = f"non-empty printable ASCII without {shown}, and not only spaces"

    def ok(value: Any) -> bool:
        return (isinstance(value, str) and bool(value.strip(" "))
                and all(0x20 <= ord(c) <= 0x7E and c not in refused for c in value))

    return ok, what


def _slot_rule(*slots: str) -> tuple[Any, str]:
    """A text with slots: `{name}`, each of `slots` exactly once, and no other
    brace. Without them it is a TEXT."""
    plain, _ = _text_rule()
    names = " ".join(f"{{{slot}}}" for slot in slots)

    def ok(value: Any) -> bool:
        if not isinstance(value, str) or any(value.count(f"{{{slot}}}") != 1 for slot in slots):
            return False
        for slot in slots:
            value = value.replace(f"{{{slot}}}", "x")
        return plain(value)

    return ok, f"printable ASCII with the slots {names}, each once, and no other brace"


def _pattern_rule(pattern: str, what: str) -> tuple[Any, str]:
    compiled = re.compile(pattern, re.ASCII)
    return (lambda value: isinstance(value, str) and compiled.fullmatch(value) is not None), f"{what} ({pattern})"


TEXT = _text_rule()
REGEX_TEXT = _text_rule("\\|$")
TEMPLATE_TEXT = _text_rule("${}")
VARIABLE_TEXT = _slot_rule("name")
ENTRY_TEXT = _slot_rule("entry", "request", "platform")
WHERE_TEXT = _slot_rule("where")
WHERE_N_TEXT = _slot_rule("where", "n")
WRONG_ALGORITHM_TEXT = _slot_rule("where", "n", "got", "want")
WRONG_LENGTH_TEXT = _slot_rule("where", "n", "got", "algorithm", "want")
LIMIT_TEXT = _slot_rule("where", "limit")
UNAVAILABLE_TEXT = _slot_rule("algorithm", "missing", "fix")
REPLACED_TEXT = _slot_rule("n", "source", "keyids")
ENV_NAME = _pattern_rule(r"[A-Z][A-Z0-9_]*", "an environment variable name")
MEDIA_TYPE = _pattern_rule(r"[a-z0-9.+/-]+", "a media type")
PREDICATE_TYPE = _pattern_rule(r"https://[a-z0-9.+/-]+", "an https URL")
HEX = _pattern_rule(r"(?:[0-9a-f]{2})*", "lowercase hex of whole bytes")
SOME_HEX = _pattern_rule(r"(?:[0-9a-f]{2})+", "lowercase hex of one or more whole bytes")
KEY = _pattern_rule(r"[0-9a-f]{64}", "exactly 64 lowercase hex digits")
PUBLIC_KEY = _pattern_rule(r"[0-9a-f]{64}|[0-9a-f]{3968}", "exactly 64 or 3968 lowercase hex digits")
ALGORITHM = _pattern_rule("|".join(SIGNATURE_ALGORITHM_MEMBERS), "a signature algorithm's name")
KEY_ID = _pattern_rule(r"[0-9a-f]{16}", "exactly 16 lowercase hex digits")
ERROR_CODE = _pattern_rule(r"CHTYPES_[A-Z0-9]+(?:_[A-Z0-9]+)*", "an error code")
COUNT = (lambda v: type(v) is int and v >= 0), "a non-negative integer"
NUMBER = (lambda v: type(v) in (int, float) and math.isfinite(v) and v >= 0), "a non-negative finite number"
BOOLEAN = (lambda v: type(v) is bool), "true or false"


def _obj(**members: Any) -> tuple[str, dict[str, Any]]:
    return ("object", members)


def _named(members: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """An object whose member names are not Python identifiers."""
    return ("object", members)


def _list(item: Any) -> tuple[str, Any]:
    return ("list", item)


def _map(key: tuple[Any, str], value: Any) -> tuple[str, Any, Any]:
    return ("map", key, value)


MEDIA_TYPE_MEMBERS = (
    "index", "manifest", "empty_config", "config", "layer", "bundle", "artifact_type", "goldens_artifact_type",
    "fixtures_artifact_type", "channel_artifact_type", "revocation_artifact_type",
)
TRUST_ENTRY = _obj(keyid=KEY_ID, algorithm=ALGORITHM, public_key_hex=PUBLIC_KEY)
RENDERED = _obj(
    schema=COUNT,
    abi_generation=COUNT,
    registry=_obj(default_bases=_list(TEXT), env_bases=ENV_NAME, base_separator=TEXT, allowed_schemes=_list(TEXT),
                  fixtures_repository_suffix=TEXT),
    env=_obj(cache=ENV_NAME, token=ENV_NAME, trusted_keys=ENV_NAME, allow_unsigned=ENV_NAME, autofetch=ENV_NAME,
             target=ENV_NAME, strict_cache=ENV_NAME, retired=_list(ENV_NAME)),
    spelling=_obj(regex=REGEX_TEXT, refuse_hint_regex=REGEX_TEXT),
    platforms=_list(_obj(key=TEXT, os=TEXT, architecture=TEXT)),
    media_types=_named({member: MEDIA_TYPE for member in MEDIA_TYPE_MEMBERS}),
    dsse=_obj(payload_type=MEDIA_TYPE, max_signatures=COUNT),
    # https://in-toto.io/Statement/v1: an upper-case S, so plain text.
    statement_type=TEXT,
    predicate_types=_obj(artifact=PREDICATE_TYPE, goldens=PREDICATE_TYPE, fixtures=PREDICATE_TYPE,
                         channel=PREDICATE_TYPE, revocation=PREDICATE_TYPE),
    signature_algorithms=_named({
        ED25519: _obj(public_key_bytes=COUNT, signature_bytes=COUNT, refused_public_keys_hex=_list(KEY)),
        COMPOSITE: _obj(public_key_bytes=COUNT, signature_bytes=COUNT, prefix=TEXT, label=TEXT, prehash=TEXT,
                        context_hex=HEX, mldsa_public_key_bytes=COUNT, mldsa_signature_bytes=COUNT,
                        known_answer=_obj(public_key_hex=SOME_HEX, message_hex=SOME_HEX, signature_hex=SOME_HEX,
                                          high_s_hex=KEY)),
    }),
    trust=_obj(signature_algorithm=ALGORITHM, release_keys=_list(_obj(keyid=KEY_ID, ed25519_hex=KEY)), keyid_algorithm=TEXT),
    test_keys=_list(("either", "algorithm",
                     _obj(keyid=KEY_ID, algorithm=ALGORITHM, public_key_hex=PUBLIC_KEY, trusted_by_default=BOOLEAN),
                     _obj(keyid=KEY_ID, ed25519_hex=KEY, trusted_by_default=BOOLEAN))),
    retry=_obj(attempts=COUNT, first_wait_s=NUMBER, multiplier=NUMBER, retry_statuses=_list(COUNT),
               retry_after_statuses=_list(COUNT), retry_after_over_budget=TEXT, digest_404=TEXT, tag_404=TEXT,
               retired_statuses=_list(COUNT),
               transport_classes=_obj(retried=_list(TEXT), not_retried=_list(TEXT)), dns_wait_s=NUMBER, dns_total_s=NUMBER),
    timeouts=_obj(connect_s=NUMBER, idle_read_s=NUMBER, revocation_check_s=NUMBER, revocation_retry_s=NUMBER),
    limits=_obj(manifest_bytes=COUNT, bundle_bytes=COUNT, tags_list_bytes=COUNT, layout_index_bytes=COUNT,
                max_referrers=COUNT, max_redirects=COUNT, max_unpacked_bytes=COUNT, zstd_window_log_max=COUNT,
                retired_body_bytes=COUNT, retired_message_code_points=COUNT,
                gone_field_bytes=COUNT, gone_advisories=COUNT, anonymous_token_bytes=COUNT, goldens_bytes=COUNT),
    cache=_obj(root_template=TEMPLATE_TEXT, system_dirs=_list(TEXT), unpacked_dir=TEXT, verified_record=TEXT,
               revocation_record=TEXT, annotation_prefix=TEXT),
    dev_v2=_obj(signature_algorithm=ALGORITHM, keys=_list(TRUST_ENTRY)),
    prod_v2=_obj(name=TEXT, abi_generation=COUNT, record_schema=COUNT, cache_leaf=TEXT, default_bases=_list(TEXT),
                 system_dirs=_list(TEXT), signature_algorithm=ALGORITHM, keys=_list(TRUST_ENTRY)),
    trusted_keys_file=_obj(schema=COUNT, max_bytes=COUNT),
    lock=_obj(schema=COUNT, default_file=TEXT),
    autofetch=_obj(unpublished_memo_s=NUMBER),
    texts=_obj(warning_unsigned=TEXT, warning_variable_not_read=VARIABLE_TEXT, hint_allow_unsigned=TEXT,
               pinned_bundle_not_verified=TEXT, entry_no_signer=TEXT, entry_unknown_signer=TEXT,
               entry_both_signers=TEXT, entry_not_used=ENTRY_TEXT,
               trust_list_option=TEXT, trust_list_file=TEXT, trust_unknown_algorithm=WHERE_N_TEXT,
               trust_wrong_algorithm=WRONG_ALGORITHM_TEXT, trust_not_hex=WHERE_N_TEXT,
               trust_wrong_length=WRONG_LENGTH_TEXT, trust_small_order=WHERE_N_TEXT, trust_wrong_keyid=WHERE_N_TEXT,
               trust_file_unreadable=WHERE_TEXT, trust_file_too_large=LIMIT_TEXT, trust_file_malformed=WHERE_TEXT,
               trust_file_wrong_shape=WHERE_TEXT, trust_file_no_keys=WHERE_TEXT, trust_no_default=TEXT,
               algorithm_unavailable=UNAVAILABLE_TEXT, warning_trust_replaced=REPLACED_TEXT),
    errors=_map(ERROR_CODE, COUNT),
)


def rendered_value_problems(data: Any, rule: Any = RENDERED, where: str = "") -> list[str]:
    """Every value of `data` that this script would render but its rule
    refuses, and every member the closed rule tree does not name, as
    '<path> ...'. [] means every value may be rendered."""
    at = where or "the source"
    if rule[0] == "object":
        members = rule[1]
        if not isinstance(data, dict) or set(data) != set(members):
            have = sorted(data) if isinstance(data, dict) else _short(data)
            return [f"{at} has members {_short(have)}; gen-constants renders exactly {sorted(members)}"]
        problems: list[str] = []
        for name, sub in members.items():
            problems += rendered_value_problems(data[name], sub, f"{where}.{name}" if where else name)
        return problems
    if rule[0] == "either":
        # The first rule for an object that has the member, else the second.
        return rendered_value_problems(data, rule[2 if isinstance(data, dict) and rule[1] in data else 3], where)
    if rule[0] == "list":
        if not isinstance(data, list):
            return [f"{at} is {_short(data)}, not a list"]
        problems = []
        for i, item in enumerate(data):
            problems += rendered_value_problems(item, rule[1], f"{where}[{i}]")
        return problems
    if rule[0] == "map":
        if not isinstance(data, dict):
            return [f"{at} is {_short(data)}, not an object"]
        (key_ok, key_what), value_rule = rule[1], rule[2]
        problems = []
        for key, value in data.items():
            if not key_ok(key):
                problems.append(f"{at} has the member name {_short(key)}; gen-constants renders one only as {key_what}")
            else:
                problems += rendered_value_problems(value, value_rule, f"{where}.{key}")
        return problems
    ok, what = rule
    if not ok(data):
        return [f"{at} is {_short(data)}; gen-constants renders it only as {what}"]
    return []


# ------------------------------------------------------------------ renderers
#
# Each renderer is a pure function of (data, source_sha) -> file text. Field
# order follows spec/fetch-v1/constants.json's own key order throughout, so a
# diff of the generated output tracks a diff of the source.

GENERATED_NOTICE = "spec/fetch-v1/constants.json"


# One escaper per output language. Each one is correct for ANY string, not
# only for what the rules above let through: printable ASCII but the quote and
# the backslash is written as itself, and every other character as the
# language's own escape, so a literal is always one line of ASCII. The
# selftest reads hostile strings back through each language's grammar.


def _printable(ch: str) -> bool:
    return 0x20 <= ord(ch) <= 0x7E


def go_literal(s: str) -> str:
    """A Go string literal for `s`: a raw literal (`...`) when `s` is printable
    ASCII without a backtick, which is true of every regex and URL here, so a
    backslash stays a backslash; otherwise an interpreted literal with \\uXXXX
    and \\UXXXXXXXX escapes. A lone surrogate has no Go literal: refused."""
    if not isinstance(s, str):
        raise TypeError(f"a Go string literal of {_short(s)}")
    if all(_printable(ch) and ch != "`" for ch in s):
        return f"`{s}`"
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch in '"\\':
            out.append("\\" + ch)
        elif _printable(ch):
            out.append(ch)
        elif 0xD800 <= o <= 0xDFFF:
            raise ValueError(f"U+{o:04X} is a lone surrogate, which no Go string literal holds")
        elif o <= 0xFFFF:
            out.append(f"\\u{o:04x}")
        else:
            out.append(f"\\U{o:08x}")
    out.append('"')
    return "".join(out)


def py_literal(s: str) -> str:
    """A Python double-quoted string literal for `s`, with \\xXX, \\uXXXX and
    \\UXXXXXXXX escapes (never json.dumps, whose \\uD83D\\uDE00 is two code
    points in Python). Double quotes are `ruff format`'s style."""
    if not isinstance(s, str):
        raise TypeError(f"a Python string literal of {_short(s)}")
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch in '"\\':
            out.append("\\" + ch)
        elif _printable(ch):
            out.append(ch)
        elif o <= 0xFF:
            out.append(f"\\x{o:02x}")
        elif o <= 0xFFFF:
            out.append(f"\\u{o:04x}")
        else:
            out.append(f"\\U{o:08x}")
    out.append('"')
    return "".join(out)


def ts_literal(s: str) -> str:
    """A TypeScript double-quoted string literal for `s`: a JavaScript string
    is UTF-16 code units, so every unit that is not printable ASCII is written
    \\uXXXX (an astral character as its surrogate pair, a lone surrogate as
    itself)."""
    if not isinstance(s, str):
        raise TypeError(f"a TypeScript string literal of {_short(s)}")
    units = s.encode("utf-16-be", "surrogatepass")
    out = ['"']
    for i in range(0, len(units), 2):
        u = int.from_bytes(units[i : i + 2], "big")
        ch = chr(u)
        if ch in '"\\':
            out.append("\\" + ch)
        elif 0x20 <= u <= 0x7E:
            out.append(ch)
        else:
            out.append(f"\\u{u:04x}")
    out.append('"')
    return "".join(out)


def rust_literal(s: str) -> str:
    """A Rust string literal for `s`, with \\u{...} escapes (Rust has no
    \\uXXXX, and its \\x stops at 0x7F). A lone surrogate is not a Rust char:
    refused."""
    if not isinstance(s, str):
        raise TypeError(f"a Rust string literal of {_short(s)}")
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch in '"\\':
            out.append("\\" + ch)
        elif _printable(ch):
            out.append(ch)
        elif 0xD800 <= o <= 0xDFFF:
            raise ValueError(f"U+{o:04X} is a lone surrogate, which no Rust string literal holds")
        else:
            out.append(f"\\u{{{o:x}}}")
    out.append('"')
    return "".join(out)


def md_code(s: str) -> str:
    """`s` as a Markdown code span it cannot close: the fence is one backtick
    longer than the longest run of backticks in `s`, padded with a space when
    `s` starts or ends with a backtick or a space (CommonMark strips one space
    from each end). A value that would leave the span or the table row it sits
    in (a line terminator, any control character, a `|`) is refused, and so
    are the empty string and a run of spaces, which no code span holds."""
    if not isinstance(s, str):
        raise TypeError(f"a Markdown code span of {_short(s)}")
    if not s.strip(" "):
        raise ValueError(f"{_short(s)} is empty or only spaces, which no code span holds")
    bad = [ch for ch in s if ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "|\u0085\u2028\u2029"]
    if bad:
        raise ValueError(f"{_short(s)} holds {_short(bad[0])}, which would leave a code span or a table row")
    longest = max((len(run) for run in re.findall("`+", s)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if s[0] in "` " or s[-1] in "` " else ""
    return f"{fence}{pad}{s}{pad}{fence}"


def md_number(value: Any) -> str:
    """A number as the guide's prose writes it; anything but an int or a
    finite float (a bool, a string) is refused."""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise TypeError(f"a number in the guide of {_short(value)}")
    return str(value)


def _count(value: Any) -> str:
    """A non-negative integer as code writes it; anything else is refused."""
    if not COUNT[0](value):
        raise TypeError(f"an integer of {_short(value)}")
    return str(value)


def _bool_word(value: Any, true: str, false: str) -> str:
    if type(value) is not bool:
        raise TypeError(f"a boolean of {_short(value)}")
    return true if value else false


_go_string = go_literal


def code_suffix(code: str) -> str:
    """`CHTYPES_ARTIFACT_MISSING` -> `ARTIFACT_MISSING`: a code's constant name
    in Python and TypeScript (after `CODE_`) and in Rust's `code` module. The
    code is part of an identifier, so it must be an ERROR_CODE."""
    if not ERROR_CODE[0](code):
        raise ValueError(f"error code {_short(code)} is not {ERROR_CODE[1]}")
    return code.removeprefix("CHTYPES_")


def code_pascal(code: str) -> str:
    """`CHTYPES_ARTIFACT_MISSING` -> `ArtifactMissing`: a Go code constant is
    `Code` followed by this."""
    return "".join(p.capitalize() for p in code_suffix(code).split("_"))


def sigalg_go(name: str) -> str:
    """`MLDSA65-Ed25519-SHA512` -> `MLDSA65Ed25519SHA512`: an algorithm's part of
    a Go identifier."""
    return own_name(name).replace("-", "")


def sigalg_upper(name: str) -> str:
    """`MLDSA65-Ed25519-SHA512` -> `MLDSA65_ED25519_SHA512`: an algorithm's part
    of a Python, TypeScript or Rust constant's name."""
    return own_name(name).replace("-", "_").upper()


# A member's part of a Go identifier; every other binding uses the member's own
# name in upper case, after the algorithm's.
_GO_SIGALG_MEMBER: dict[str, str] = {
    "public_key_bytes": "PublicKeyBytes",
    "refused_public_keys_hex": "RefusedPublicKeysHex",
    "signature_bytes": "SignatureBytes",
    "prefix": "Prefix",
    "label": "Label",
    "prehash": "Prehash",
    "context_hex": "ContextHex",
    "mldsa_public_key_bytes": "MLDSAPublicKeyBytes",
    "mldsa_signature_bytes": "MLDSASignatureBytes",
}
_GO_KNOWN_ANSWER_MEMBER: dict[str, str] = {
    "public_key_hex": "KnownAnswerPublicKeyHex",
    "message_hex": "KnownAnswerMessageHex",
    "signature_hex": "KnownAnswerSignatureHex",
    "high_s_hex": "KnownAnswerHighSHex",
}


def own_name(name: str) -> str:
    """The script's own spelling of an algorithm `name` from the source (a
    key of SIGNATURE_ALGORITHM_MEMBERS), for a comment or an identifier: no
    source text reaches a comment. Anything else is refused."""
    for own in SIGNATURE_ALGORITHM_MEMBERS:
        if own == name:
            return own
    raise ValueError(f"{_short(name)} is not an algorithm this script renders")


def known_answer_comment(name: str) -> list[str]:
    """The comment above an algorithm's known answer, without a comment marker."""
    return [
        f"The known answer of {own_name(name)}: a public key, a message and a",
        "signature that verify under the constants above (RFC 10073's own vector,",
        "empty context), and that signature's last 32 bytes, its S, plus the order of",
        "the Ed25519 group: with those at its end it must not verify.",
    ]


REFUSED_KEYS_COMMENT = (
    "The Ed25519 public keys no trust list may hold: every encoding of a point of",
    "small order. Anyone can sign for one.",
)


def sigalg_scalars(entry: dict[str, Any]) -> list[tuple[str, Any]]:
    """An algorithm's scalar members, in the source's order (everything but
    its known answer and its refused keys). A member name is part of an identifier, so it must be
    one this script renders."""
    members = {m for ms in SIGNATURE_ALGORITHM_MEMBERS.values() for m in ms}
    for member in entry:
        if member not in members:
            raise ValueError(f"{_short(member)} is not a signature algorithm member this script renders")
    return [(member, value) for member, value in entry.items()
            if member not in ("known_answer", "refused_public_keys_hex")]


def _go_aligned(pairs: list[tuple[str, str]]) -> list[str]:
    """One gofmt alignment group of a const block: `\tName = value`, the `=`
    in one column."""
    width = max(len(name) for name, _ in pairs)
    return [f"\t{name.ljust(width)} = {value}" for name, value in pairs]


def text_go(member: str) -> str:
    """A shared text's Go name: warning_unsigned is TextWarningUnsigned."""
    return "Text" + "".join(part.capitalize() for part in member.split("_"))


def text_upper(member: str) -> str:
    """A shared text's name in the other three: TEXT_WARNING_UNSIGNED."""
    return f"TEXT_{member.upper()}"


def _go_signature_algorithm_consts(data: dict[str, Any]) -> list[str]:
    """The signature algorithms' part of the Go const block: the names, each
    algorithm's scalar members, then each known answer, one alignment group
    apiece and a blank line after each."""
    table = data["signature_algorithms"]
    lines: list[str] = []
    lines.append("\t// The signature algorithms (docs/guides/fetch-v1.md §4): each one's name,")
    lines.append("\t// wherever an algorithm is spelled.")
    lines.extend(_go_aligned([(f"SignatureAlgorithm{sigalg_go(name)}", _go_string(name)) for name in table]))
    lines.append("")
    for name, entry in table.items():
        if "known_answer" in entry:
            lines.append(f"\t// {own_name(name)}: the raw sizes of a whole public key and a whole")
            lines.append("\t// signature, and what the message both parts sign is built from.")
        else:
            lines.append(f"\t// {own_name(name)}: the raw sizes of a whole public key and a whole signature.")
        pairs = []
        for member, value in sigalg_scalars(entry):
            rendered = _go_string(value) if isinstance(value, str) else str(value)
            pairs.append((f"{sigalg_go(name)}{_GO_SIGALG_MEMBER[member]}", rendered))
        lines.extend(_go_aligned(pairs))
        lines.append("")
    for name, entry in table.items():
        if "known_answer" not in entry:
            continue
        lines.extend(f"\t// {line}" for line in known_answer_comment(name))
        lines.extend(
            _go_aligned(
                [
                    (f"{sigalg_go(name)}{_GO_KNOWN_ANSWER_MEMBER[member]}", _go_string(value))
                    for member, value in entry["known_answer"].items()
                ]
            )
        )
        lines.append("")
    return lines


def _go_trust_entries(name: str, keys: list[dict[str, Any]]) -> list[str]:
    """A default trust list's declaration; gofmt writes an empty one on one line."""
    if not keys:
        return [f"var {name} = []TrustEntry{{}}"]
    return [f"var {name} = []TrustEntry{{", *(
        f"\t{{KeyID: {_go_string(k['keyid'])}, Algorithm: {_go_string(k['algorithm'])}, "
        f"PublicKeyHex: {_go_string(k['public_key_hex'])}}}," for k in keys), "}"]


def _go_code_consts(data: dict[str, Any]) -> list[str]:
    """The `const ( CodeX ErrorCode = "CHTYPES_X" … )` block, gofmt-aligned,
    in the source's order."""
    names = [f"Code{code_pascal(code)}" for code in data["errors"]]
    width = max(len(n) for n in names) if names else 0
    lines = ["const ("]
    for name, code in zip(names, data["errors"]):
        lines.append(f"\t{name.ljust(width)} ErrorCode = {_go_string(code)}")
    lines.append(")")
    return lines


def render_go_public(data: dict[str, Any], sha: str) -> str:
    """go/chtypes/codes_gen.go: the public package's code vocabulary, a type
    of its own (not an alias of the fetch layer's, whose methods are the CLI's)."""
    lines: list[str] = []
    lines.append("// Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"// {GENERATED_NOTICE} (sha256:{sha}). DO NOT EDIT.")
    lines.append("")
    lines.append("package chtypes")
    lines.append("")
    lines.append("// ErrorCode is one of the shared artifact codes (docs/guides/fetch-v1.md")
    lines.append("// section 8): the Code every *ArtifactError carries.")
    lines.append("type ErrorCode string")
    lines.append("")
    lines.append("// The shared artifact codes, one per entry of the fetch constants' errors, in")
    lines.append("// their order (docs/reference/bindings-v1.md section 4, the codes).")
    lines.extend(_go_code_consts(data))
    lines.append("")
    return "\n".join(lines)


def render_go(data: dict[str, Any], sha: str) -> str:
    reg = data["registry"]
    env = data["env"]
    spelling = data["spelling"]
    mt = data["media_types"]
    dsse = data["dsse"]
    pt = data["predicate_types"]
    trust = data["trust"]
    retry = data["retry"]
    timeouts = data["timeouts"]
    limits = data["limits"]
    cache = data["cache"]
    lock = data["lock"]
    autofetch = data["autofetch"]

    lines: list[str] = []
    lines.append(f"// Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"// {GENERATED_NOTICE} (sha256:{sha}). DO NOT EDIT.")
    lines.append("")
    lines.append("package ocifetch")
    lines.append("")
    lines.append("const (")
    lines.append(f"\tSchemaVersion = {data['schema']}")
    lines.append(f"\tABIGeneration = {data['abi_generation']}")
    lines.append("")
    lines.append(f"\tEnvBasesName         = {_go_string(reg['env_bases'])}")
    lines.append(f"\tBaseSeparator        = {_go_string(reg['base_separator'])}")
    lines.append(f"\tFixturesRepoSuffix   = {_go_string(reg['fixtures_repository_suffix'])}")
    lines.append(f"\tEnvCacheName         = {_go_string(env['cache'])}")
    lines.append(f"\tEnvTokenName         = {_go_string(env['token'])}")
    lines.append(f"\tEnvTrustedKeysName   = {_go_string(env['trusted_keys'])}")
    lines.append(f"\tEnvAllowUnsignedName = {_go_string(env['allow_unsigned'])}")
    lines.append(f"\tEnvAutofetchName     = {_go_string(env['autofetch'])}")
    lines.append(f"\tEnvTargetName        = {_go_string(env['target'])}")
    lines.append(f"\tEnvCacheStrictName   = {_go_string(env['strict_cache'])}")
    lines.append("")
    lines.append(f"\tSpellingRegex           = {_go_string(spelling['regex'])}")
    lines.append(f"\tSpellingRefuseHintRegex = {_go_string(spelling['refuse_hint_regex'])}")
    lines.append("")
    lines.append(f"\tMediaTypeIndex       = {_go_string(mt['index'])}")
    lines.append(f"\tMediaTypeManifest    = {_go_string(mt['manifest'])}")
    lines.append(f"\tMediaTypeEmptyConfig = {_go_string(mt['empty_config'])}")
    lines.append(f"\tMediaTypeConfig      = {_go_string(mt['config'])}")
    lines.append(f"\tMediaTypeLayer       = {_go_string(mt['layer'])}")
    lines.append(f"\tMediaTypeBundle      = {_go_string(mt['bundle'])}")
    lines.append(f"\tArtifactType         = {_go_string(mt['artifact_type'])}")
    lines.append(f"\tGoldensArtifactType  = {_go_string(mt['goldens_artifact_type'])}")
    lines.append(f"\tFixturesArtifactType = {_go_string(mt['fixtures_artifact_type'])}")
    lines.append(f"\tChannelArtifactType  = {_go_string(mt['channel_artifact_type'])}")
    lines.append("")
    lines.append(f"\tDSSEPayloadType   = {_go_string(dsse['payload_type'])}")
    lines.append(f"\tDSSEMaxSignatures = {dsse['max_signatures']}")
    lines.append("")
    lines.append(f"\tStatementType = {_go_string(data['statement_type'])}")
    lines.append("")
    lines.append(f"\tPredicateTypeArtifact = {_go_string(pt['artifact'])}")
    lines.append(f"\tPredicateTypeGoldens  = {_go_string(pt['goldens'])}")
    lines.append(f"\tPredicateTypeFixtures = {_go_string(pt['fixtures'])}")
    lines.append(f"\tPredicateTypeChannel  = {_go_string(pt['channel'])}")
    lines.append("")
    # The build-level revocation values (docs/guides/fetch-v1.md, "Build-level
    # revocation"), one gofmt alignment group of their own.
    rev_consts = [
        ("RevocationArtifactType", _go_string(mt["revocation_artifact_type"])),
        ("PredicateTypeRevocation", _go_string(pt["revocation"])),
        ("RevocationCheckSeconds", str(float(timeouts["revocation_check_s"]))),
        ("RevocationRetrySeconds", str(float(timeouts["revocation_retry_s"]))),
        ("CacheRevocationRecord", _go_string(cache["revocation_record"])),
    ]
    rev_w = max(len(n) for n, _ in rev_consts)
    for n, v in rev_consts:
        lines.append(f"\t{n.ljust(rev_w)} = {v}")
    lines.append("")
    lines.extend(_go_signature_algorithm_consts(data))
    lines.append(f"\tKeyIDAlgorithm = {_go_string(trust['keyid_algorithm'])}")
    lines.append("")
    lines.append(f"\tRetryAttempts         = {retry['attempts']}")
    lines.append(f"\tRetryFirstWaitSeconds = {float(retry['first_wait_s'])}")
    lines.append(f"\tRetryMultiplier       = {float(retry['multiplier'])}")
    lines.append(f"\tRetryAfterOverBudget  = {_go_string(retry['retry_after_over_budget'])}")
    lines.append(f"\tDigest404Policy       = {_go_string(retry['digest_404'])}")
    lines.append(f"\tTag404Policy          = {_go_string(retry['tag_404'])}")
    lines.append(f"\tDNSWaitSeconds        = {float(retry['dns_wait_s'])}")
    lines.append(f"\tDNSTotalSeconds       = {float(retry['dns_total_s'])}")
    lines.append("")
    lines.append(f"\tConnectTimeoutSeconds  = {float(timeouts['connect_s'])}")
    lines.append(f"\tIdleReadTimeoutSeconds = {float(timeouts['idle_read_s'])}")
    lines.append("")
    lines.append(f"\tManifestMaxBytes    = {limits['manifest_bytes']}")
    lines.append(f"\tBundleMaxBytes      = {limits['bundle_bytes']}")
    lines.append(f"\tTagsListMaxBytes    = {limits['tags_list_bytes']}")
    lines.append(f"\tLayoutIndexMaxBytes = {limits['layout_index_bytes']}")
    lines.append(f"\tMaxReferrers        = {limits['max_referrers']}")
    lines.append(f"\tMaxRedirects        = {limits['max_redirects']}")
    lines.append(f"\tMaxUnpackedBytes    = {limits['max_unpacked_bytes']}")
    lines.append(f"\tZstdWindowLogMax    = {limits['zstd_window_log_max']}")
    lines.append("")
    lines.append(f"\tRetiredBodyMaxBytes         = {limits['retired_body_bytes']}")
    lines.append(f"\tRetiredMessageMaxCodePoints = {limits['retired_message_code_points']}")
    lines.append(f"\tGoneFieldMaxBytes           = {limits['gone_field_bytes']}")
    lines.append(f"\tGoneAdvisoriesMax           = {limits['gone_advisories']}")
    lines.append(f"\tAnonymousTokenMaxBytes      = {limits['anonymous_token_bytes']}")
    lines.append(f"\tGoldensMaxBytes             = {limits['goldens_bytes']}")
    lines.append("")
    lines.append(f"\tCacheRootTemplate     = {_go_string(cache['root_template'])}")
    lines.append(f"\tCacheUnpackedDir      = {_go_string(cache['unpacked_dir'])}")
    lines.append(f"\tCacheVerifiedRecord   = {_go_string(cache['verified_record'])}")
    lines.append(f"\tCacheAnnotationPrefix = {_go_string(cache['annotation_prefix'])}")
    lines.append("")
    lines.append(f"\tLockSchema      = {lock['schema']}")
    lines.append(f"\tLockDefaultFile = {_go_string(lock['default_file'])}")
    lines.append("")
    lines.append(f"\tAutofetchUnpublishedMemoSeconds = {float(autofetch['unpublished_memo_s'])}")
    lines.append(")")
    lines.append("")
    lines.append("// The texts every binding prints word for word (docs/guides/fetch-v1.md §4). A")
    lines.append("// name in braces is a slot: replace it, braces and all.")
    lines.append("const (")
    lines.extend(_go_aligned([(text_go(member), _go_string(text)) for member, text in data["texts"].items()]))
    lines.append(")")
    lines.append("")
    lines.append("// EnvRetired lists environment variables retired at v1; when one is set,")
    lines.append("// a fetch produces exactly one loud warning and otherwise ignores it.")
    go_list = ", ".join(_go_string(v) for v in env["retired"])
    lines.append(f"var EnvRetired = []string{{{go_list}}}")
    lines.append("")
    lines.append("// DefaultBases is the ordered, fallback base URL list used when the")
    lines.append("// environment variable EnvBasesName names is unset.")
    go_list = ", ".join(_go_string(v) for v in reg["default_bases"])
    lines.append(f"var DefaultBases = []string{{{go_list}}}")
    lines.append("")
    lines.append("// AllowedSchemes is the set of URL schemes a configured base may use.")
    go_list = ", ".join(_go_string(v) for v in reg["allowed_schemes"])
    lines.append(f"var AllowedSchemes = []string{{{go_list}}}")
    lines.append("")
    lines.append("// Platform is one entry of the Platforms table.")
    lines.append("type Platform struct {")
    lines.append("\tKey          string")
    lines.append("\tOS           string")
    lines.append("\tArchitecture string")
    lines.append("}")
    lines.append("")
    lines.append("// Platforms is the v1 platform set (layout-v2 spec §0, A18): darwin-amd64 is")
    lines.append("// not built.")
    lines.append("var Platforms = []Platform{")
    for p in data["platforms"]:
        lines.append(
            f"\t{{Key: {_go_string(p['key'])}, OS: {_go_string(p['os'])}, "
            f"Architecture: {_go_string(p['architecture'])}}},"
        )
    lines.append("}")
    lines.append("")
    lines.append("// SignatureAlgorithm is one entry of SignatureAlgorithms: an algorithm's name and")
    lines.append("// the raw sizes of a whole public key and a whole signature.")
    lines.append("type SignatureAlgorithm struct {")
    lines.append("\tName           string")
    lines.append("\tPublicKeyBytes int")
    lines.append("\tSignatureBytes int")
    lines.append("}")
    lines.append("")
    lines.append("// SignatureAlgorithms is the closed table of signature algorithms")
    lines.append("// (docs/guides/fetch-v1.md §4), in the source's order.")
    lines.append("var SignatureAlgorithms = []SignatureAlgorithm{")
    for name, entry in data["signature_algorithms"].items():
        lines.append(
            f"\t{{Name: {_go_string(name)}, PublicKeyBytes: {entry['public_key_bytes']}, "
            f"SignatureBytes: {entry['signature_bytes']}}},"
        )
    lines.append("}")
    lines.append("")
    lines.append(f"// {ED25519}RefusedPublicKeysHex holds the Ed25519 public keys no trust list may")
    lines.append("// hold: every encoding of a point of small order. Anyone can sign for one.")
    lines.append(f"var {ED25519}RefusedPublicKeysHex = []string{{")
    lines.extend(f"\t{_go_string(key)}," for key in data["signature_algorithms"][ED25519]["refused_public_keys_hex"])
    lines.append("}")
    lines.append("")
    lines.append("// ReleaseKey is one trusted ed25519 public key, raw 32 bytes as lowercase hex.")
    lines.append("type ReleaseKey struct {")
    lines.append("\tKeyID      string")
    lines.append("\tEd25519Hex string")
    lines.append("}")
    lines.append("")
    lines.append("// ReleaseKeys is the v1 contract's default trust list")
    lines.append("// (layout-v2 spec §0/§4.2, D8).")
    lines.append("var ReleaseKeys = []ReleaseKey{")
    for k in trust["release_keys"]:
        lines.append(f"\t{{KeyID: {_go_string(k['keyid'])}, Ed25519Hex: {_go_string(k['ed25519_hex'])}}},")
    lines.append("}")
    lines.append("")
    lines.append("// TrustEntry is one public key a generation-2 channel trusts: its key id, its")
    lines.append("// signature algorithm (SignatureAlgorithms) and the raw key as lowercase hex.")
    lines.append("type TrustEntry struct {")
    lines.append("\tKeyID        string")
    lines.append("\tAlgorithm    string")
    lines.append("\tPublicKeyHex string")
    lines.append("}")
    lines.append("")
    lines.append("// RetryStatuses is the set of HTTP statuses that trigger a retry.")
    go_list = ", ".join(str(v) for v in retry["retry_statuses"])
    lines.append(f"var RetryStatuses = []int{{{go_list}}}")
    lines.append("")
    lines.append("// RetryAfterStatuses is the subset of RetryStatuses whose Retry-After header")
    lines.append("// (either the delta-seconds or the HTTP-date form) is honored.")
    go_list = ", ".join(str(v) for v in retry["retry_after_statuses"])
    lines.append(f"var RetryAfterStatuses = []int{{{go_list}}}")
    lines.append("")
    lines.append("// RetiredStatuses mean a retired repository: permanent, so never retried and")
    lines.append("// never a reason to try the next base (CHTYPES_SOURCE_RETIRED).")
    go_list = ", ".join(str(v) for v in retry["retired_statuses"])
    lines.append(f"var RetiredStatuses = []int{{{go_list}}}")
    lines.append("")
    lines.append("// RetriedTransportClasses are the transport failures asked for again on the")
    lines.append("// same base (dns by DNSWaitSeconds and DNSTotalSeconds instead of the table);")
    lines.append("// NotRetriedTransportClasses go straight to the next base.")
    go_list = ", ".join(_go_string(v) for v in retry["transport_classes"]["retried"])
    lines.append(f"var RetriedTransportClasses = []string{{{go_list}}}")
    go_list = ", ".join(_go_string(v) for v in retry["transport_classes"]["not_retried"])
    lines.append("")
    lines.append(f"var NotRetriedTransportClasses = []string{{{go_list}}}")
    lines.append("")
    lines.append("// SystemCacheDirs are read-only system directories searched after the user cache.")
    go_list = ", ".join(_go_string(v) for v in cache["system_dirs"])
    lines.append(f"var SystemCacheDirs = []string{{{go_list}}}")
    lines.append("")
    lines.append("// The one signature algorithm the v1 contract and the development channel each")
    lines.append("// verify, and the --trusted-keys file's schema number and size limit.")
    lines.append("const (")
    lines.extend(_go_aligned([
        ("TrustSignatureAlgorithm", _go_string(trust["signature_algorithm"])),
        ("DevV2SignatureAlgorithm", _go_string(data["dev_v2"]["signature_algorithm"])),
        ("TrustedKeysFileSchema", str(data["trusted_keys_file"]["schema"])),
        ("TrustedKeysFileMaxBytes", str(data["trusted_keys_file"]["max_bytes"])),
    ]))
    lines.append(")")
    lines.append("")
    lines.append("// DevV2Keys is the development channel's default trust list, each key of its one algorithm.")
    lines.extend(_go_trust_entries("DevV2Keys", data["dev_v2"]["keys"]))
    lines.append("")
    pv2 = data["prod_v2"]
    lines.append("// The production generation-2 channel (docs/guides/fetch-v1.md, \"Generation 2 after the lock\"):")
    lines.append("// the v1 contract with v2 values. Built, not yet the default.")
    lines.append("const (")
    pv2_consts = [
        ("ProdV2Name", _go_string(pv2["name"])),
        ("ProdV2ABIGeneration", str(pv2["abi_generation"])),
        ("ProdV2RecordSchema", str(pv2["record_schema"])),
        ("ProdV2CacheDir", _go_string(pv2["cache_leaf"])),
        ("ProdV2SignatureAlgorithm", _go_string(pv2["signature_algorithm"])),
    ]
    pv2_w = max(len(n) for n, _ in pv2_consts)
    for n, v in pv2_consts:
        lines.append(f"\t{n.ljust(pv2_w)} = {v}")
    lines.append(")")
    lines.append("")
    lines.append(f"var ProdV2Bases = []string{{{', '.join(_go_string(v) for v in pv2['default_bases'])}}}")
    lines.append(f"var ProdV2SystemDirs = []string{{{', '.join(_go_string(v) for v in pv2['system_dirs'])}}}")
    lines.append("")
    lines.append("// ProdV2Keys is the production channel's default trust list, each key of its one algorithm.")
    lines.extend(_go_trust_entries("ProdV2Keys", pv2["keys"]))
    lines.append("")
    lines.append("// ErrorExitCodes maps each shared error code to its process exit status")
    lines.append("// (docs/guides/fetch-v1.md §8). The six v0 codes carry v0's own real, measured")
    lines.append("// mapping (go/chtypes/fetch_errors.go ExitCode; Python, TypeScript and Rust")
    lines.append("// agree); the four new v1-only codes are assigned here, not inherited.")
    lines.append("var ErrorExitCodes = map[string]int{")
    key_w = max(len(f"{_go_string(code)}:") for code in data["errors"]) if data["errors"] else 0
    for code, exit_code in data["errors"].items():
        key = f"{_go_string(code)}:"
        lines.append(f"\t{key.ljust(key_w)} {exit_code},")
    lines.append("}")
    lines.append("")
    lines.append("// The shared error codes, one per entry of ErrorExitCodes, in its order.")
    lines.extend(_go_code_consts(data))
    lines.append("")
    return "\n".join(lines)


def _go_test_keys(data: dict[str, Any], sha: str, package: str) -> str:
    """A test-only Go file of package `package`: its header and the fixture
    test keys' table, nothing else. A `_test.go` file is compiled into its
    package's own tests only, never into a build of the module."""
    lines: list[str] = []
    lines.append("// Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"// {GENERATED_NOTICE} (sha256:{sha}). DO NOT EDIT.")
    lines.append("")
    lines.append(f"package {package}")
    lines.append("")
    lines.append("// TestKey is a fixture-only ed25519 public key, never in the default trust list.")
    lines.append("type TestKey struct {")
    field_names = ["KeyID", "Ed25519Hex", "TrustedByDefault"]
    field_types = ["string", "string", "bool"]
    field_w = max(len(n) for n in field_names)
    for n, t in zip(field_names, field_types):
        lines.append(f"\t{n.ljust(field_w)} {t}")
    lines.append("}")
    lines.append("")
    lines.append("// TestKeys are the fixture-generator's signing keys (tests/fixtures/fetch-v1/")
    lines.append("// test-key/). A conformance case trusts one only by explicitly naming it.")
    lines.append("var TestKeys = []TestKey{")
    for k in ed25519_test_keys(data):
        lines.append(
            f"\t{{KeyID: {_go_string(k['keyid'])}, Ed25519Hex: {_go_string(k['ed25519_hex'])}, "
            f"TrustedByDefault: {_bool_word(k['trusted_by_default'], 'true', 'false')}}},"
        )
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def render_go_test_keys(data: dict[str, Any], sha: str) -> str:
    """go/internal/ocifetch/testkeys_gen_test.go: the fetch layer's own tests."""
    return _go_test_keys(data, sha, "ocifetch")


def render_go_cmd_test_keys(data: dict[str, Any], sha: str) -> str:
    """go/cmd/chtypes/testkeys_gen_test.go: the command line's tests, which
    cannot see another package's `_test.go` files."""
    return _go_test_keys(data, sha, "main")


def _py_str(s: str) -> str:
    """py_literal: always double-quoted, the default `ruff format` quote style
    this repository uses, so the generated file is already format-clean and
    `ruff format --check` never re-touches it."""
    return py_literal(s)


def _py_tuple(reprs: list[str]) -> str:
    """A Python tuple literal from already-stringified elements, ruff-format-
    stable: a single element keeps its required trailing comma (`(x,)`); two
    or more never carry one, because a trailing comma there is ruff's (and
    Black's) "magic trailing comma" and forces one-element-per-line
    expansion, which would make --check's output disagree with what
    `ruff format` produces."""
    if len(reprs) == 1:
        return f"({reprs[0]},)"
    return f"({', '.join(reprs)})"


PY_LINE_LENGTH = 100  # python/pyproject.toml [tool.ruff] line-length
PY_HEX_CHUNK = 64


def _py_str_assign(name: str, value: str) -> list[str]:
    """`NAME: Final[str] = "value"`, laid out as `ruff format` leaves it: on one
    line when that fits, else alone inside parentheses when that fits, else as
    adjacent literals of PY_HEX_CHUNK characters, one per line (a key or a
    signature in hex is far past any line length, and E501 is on)."""
    head = f"{name}: Final[str] ="
    if len(f"{head} {_py_str(value)}") <= PY_LINE_LENGTH:
        return [f"{head} {_py_str(value)}"]
    if len(f"    {_py_str(value)}") <= PY_LINE_LENGTH:
        return [f"{head} (", f"    {_py_str(value)}", ")"]
    chunks = [value[i : i + PY_HEX_CHUNK] for i in range(0, len(value), PY_HEX_CHUNK)]
    return [f"{head} (", *(f"    {_py_str(chunk)}" for chunk in chunks), ")"]


def _py_text_assign(name: str, value: str) -> list[str]:
    """_py_str_assign for a sentence: past one line, adjacent literals broken
    after a space, so a word can still be searched for."""
    if len(f"    {_py_str(value)}") <= PY_LINE_LENGTH:
        return _py_str_assign(name, value)
    pieces, piece = [], ""
    for word in re.findall(r"[^ ]* ?", value):
        if piece and len(f"    {_py_str(piece + word)}") > PY_LINE_LENGTH:
            pieces.append(piece)
            piece = ""
        piece += word
    pieces.append(piece)
    return [f"{name}: Final[str] = (", *(f"    {_py_str(piece)}" for piece in pieces), ")"]


def _py_signature_algorithms(data: dict[str, Any]) -> list[str]:
    table = data["signature_algorithms"]
    lines: list[str] = []
    lines.append("# The signature algorithms (docs/guides/fetch-v1.md §4): each one's name, the")
    lines.append("# raw sizes of a whole public key and a whole signature, and for the composite")
    lines.append("# what the message both parts sign is built from.")
    for name in table:
        lines.append(f"SIGNATURE_ALGORITHM_{sigalg_upper(name)}: Final[str] = {_py_str(name)}")
    for name, entry in table.items():
        for member, value in sigalg_scalars(entry):
            const = f"{sigalg_upper(name)}_{member.upper()}"
            if isinstance(value, str):
                lines.extend(_py_str_assign(const, value))
            else:
                lines.append(f"{const}: Final[int] = {value}")
    lines.append("SIGNATURE_ALGORITHMS: Final[tuple[dict[str, object], ...]] = (")
    for name, entry in table.items():
        lines.append(
            f'    {{"name": {_py_str(name)}, "public_key_bytes": {entry["public_key_bytes"]}, '
            f'"signature_bytes": {entry["signature_bytes"]}}},'
        )
    lines.append(")")
    lines.extend(f"# {line}" for line in REFUSED_KEYS_COMMENT)
    lines.append("ED25519_REFUSED_PUBLIC_KEYS_HEX: Final[tuple[str, ...]] = (")
    lines.extend(f"    {_py_str(key)}," for key in table[ED25519]["refused_public_keys_hex"])
    lines.append(")")
    for name, entry in table.items():
        if "known_answer" not in entry:
            continue
        lines.extend(f"# {line}" for line in known_answer_comment(name))
        for member, value in entry["known_answer"].items():
            lines.extend(_py_str_assign(f"{sigalg_upper(name)}_KNOWN_ANSWER_{member.upper()}", value))
    lines.append("")
    return lines


def _py_trust_entries(name: str, keys: list[dict[str, Any]]) -> list[str]:
    """A default trust list's declaration. A composite key is one literal: its
    line is past any length, so it alone carries the lint's exception."""
    if not keys:
        return [f"{name}: Final[tuple[dict[str, str], ...]] = ()"]
    lines = [f"{name}: Final[tuple[dict[str, str], ...]] = ("]
    for k in keys:
        key_line = f'        "public_key_hex": {_py_str(k["public_key_hex"])},'
        if len(key_line) > PY_LINE_LENGTH:
            key_line += "  # noqa: E501"
        lines += ["    {", f'        "keyid": {_py_str(k["keyid"])},', f'        "algorithm": {_py_str(k["algorithm"])},',
                  key_line, "    },"]
    return [*lines, ")"]


def render_python(data: dict[str, Any], sha: str) -> str:
    reg = data["registry"]
    env = data["env"]
    spelling = data["spelling"]
    mt = data["media_types"]
    dsse = data["dsse"]
    pt = data["predicate_types"]
    trust = data["trust"]
    retry = data["retry"]
    timeouts = data["timeouts"]
    limits = data["limits"]
    cache = data["cache"]
    lock = data["lock"]
    autofetch = data["autofetch"]

    lines: list[str] = []
    lines.append("# Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"# {GENERATED_NOTICE}. DO NOT EDIT.")
    lines.append(f"# Source sha256: {sha}")
    lines.append('"""The v1 fetch constants, generated: see docs/guides/fetch-v1.md."""')
    lines.append("")
    lines.append("from __future__ import annotations")
    lines.append("")
    lines.append("from typing import Final")
    lines.append("")
    lines.append(f"SCHEMA_VERSION: Final[int] = {data['schema']}")
    lines.append(f"ABI_GENERATION: Final[int] = {data['abi_generation']}")
    lines.append("")
    lines.append(f"ENV_BASES_NAME: Final[str] = {_py_str(reg['env_bases'])}")
    lines.append(f"BASE_SEPARATOR: Final[str] = {_py_str(reg['base_separator'])}")
    lines.append(f"FIXTURES_REPO_SUFFIX: Final[str] = {_py_str(reg['fixtures_repository_suffix'])}")
    default_bases = _py_tuple([_py_str(v) for v in reg["default_bases"]])
    lines.append(f"DEFAULT_BASES: Final[tuple[str, ...]] = {default_bases}")
    allowed_schemes = _py_tuple([_py_str(v) for v in reg["allowed_schemes"]])
    lines.append(f"ALLOWED_SCHEMES: Final[tuple[str, ...]] = {allowed_schemes}")
    lines.append("")
    lines.append(f"ENV_CACHE_NAME: Final[str] = {_py_str(env['cache'])}")
    lines.append(f"ENV_TOKEN_NAME: Final[str] = {_py_str(env['token'])}")
    lines.append(f"ENV_TRUSTED_KEYS_NAME: Final[str] = {_py_str(env['trusted_keys'])}")
    lines.append(f"ENV_ALLOW_UNSIGNED_NAME: Final[str] = {_py_str(env['allow_unsigned'])}")
    lines.append(f"ENV_AUTOFETCH_NAME: Final[str] = {_py_str(env['autofetch'])}")
    lines.append(f"ENV_TARGET_NAME: Final[str] = {_py_str(env['target'])}")
    lines.append(f"ENV_CACHE_STRICT_NAME: Final[str] = {_py_str(env['strict_cache'])}")
    env_retired = _py_tuple([_py_str(v) for v in env["retired"]])
    lines.append(f"ENV_RETIRED: Final[tuple[str, ...]] = {env_retired}")
    lines.append("")
    lines.append(f"SPELLING_REGEX: Final[str] = (\n    {_py_str(spelling['regex'])}\n)")
    lines.append(f"SPELLING_REFUSE_HINT_REGEX: Final[str] = {_py_str(spelling['refuse_hint_regex'])}")
    lines.append("")
    lines.append("PLATFORMS: Final[tuple[dict[str, str], ...]] = (")
    for p in data["platforms"]:
        lines.append(
            f"    {{\"key\": {_py_str(p['key'])}, \"os\": {_py_str(p['os'])}, "
            f"\"architecture\": {_py_str(p['architecture'])}}},"
        )
    lines.append(")")
    lines.append("")
    lines.append(f"MEDIA_TYPE_INDEX: Final[str] = {_py_str(mt['index'])}")
    lines.append(f"MEDIA_TYPE_MANIFEST: Final[str] = {_py_str(mt['manifest'])}")
    lines.append(f"MEDIA_TYPE_EMPTY_CONFIG: Final[str] = {_py_str(mt['empty_config'])}")
    lines.append(f"MEDIA_TYPE_CONFIG: Final[str] = {_py_str(mt['config'])}")
    lines.append(f"MEDIA_TYPE_LAYER: Final[str] = {_py_str(mt['layer'])}")
    lines.append(f"MEDIA_TYPE_BUNDLE: Final[str] = {_py_str(mt['bundle'])}")
    lines.append(f"ARTIFACT_TYPE: Final[str] = {_py_str(mt['artifact_type'])}")
    lines.append(f"GOLDENS_ARTIFACT_TYPE: Final[str] = {_py_str(mt['goldens_artifact_type'])}")
    lines.append(f"FIXTURES_ARTIFACT_TYPE: Final[str] = {_py_str(mt['fixtures_artifact_type'])}")
    lines.append(f"CHANNEL_ARTIFACT_TYPE: Final[str] = {_py_str(mt['channel_artifact_type'])}")
    lines.append(f"REVOCATION_ARTIFACT_TYPE: Final[str] = {_py_str(mt['revocation_artifact_type'])}")
    lines.append("")
    lines.append(f"DSSE_PAYLOAD_TYPE: Final[str] = {_py_str(dsse['payload_type'])}")
    lines.append(f"DSSE_MAX_SIGNATURES: Final[int] = {dsse['max_signatures']}")
    lines.append("")
    lines.append(f"STATEMENT_TYPE: Final[str] = {_py_str(data['statement_type'])}")
    lines.append("")
    lines.append(f"PREDICATE_TYPE_ARTIFACT: Final[str] = {_py_str(pt['artifact'])}")
    lines.append(f"PREDICATE_TYPE_GOLDENS: Final[str] = {_py_str(pt['goldens'])}")
    lines.append(f"PREDICATE_TYPE_FIXTURES: Final[str] = {_py_str(pt['fixtures'])}")
    lines.append(f"PREDICATE_TYPE_CHANNEL: Final[str] = {_py_str(pt['channel'])}")
    lines.append(f"PREDICATE_TYPE_REVOCATION: Final[str] = {_py_str(pt['revocation'])}")
    lines.append("")
    lines.extend(_py_signature_algorithms(data))
    lines.append(f"KEYID_ALGORITHM: Final[str] = {_py_str(trust['keyid_algorithm'])}")
    lines.append(f"TRUST_SIGNATURE_ALGORITHM: Final[str] = {_py_str(trust['signature_algorithm'])}")
    lines.append("RELEASE_KEYS: Final[tuple[dict[str, str], ...]] = (")
    for k in trust["release_keys"]:
        lines.append("    {")
        lines.append(f'        "keyid": {_py_str(k["keyid"])},')
        lines.append(f'        "ed25519_hex": {_py_str(k["ed25519_hex"])},')
        lines.append("    },")
    lines.append(")")
    lines.append("")
    lines.append(f"RETRY_ATTEMPTS: Final[int] = {retry['attempts']}")
    lines.append(f"RETRY_FIRST_WAIT_S: Final[float] = {float(retry['first_wait_s'])}")
    lines.append(f"RETRY_MULTIPLIER: Final[float] = {float(retry['multiplier'])}")
    retry_statuses = _py_tuple([str(v) for v in retry["retry_statuses"]])
    lines.append(f"RETRY_STATUSES: Final[tuple[int, ...]] = {retry_statuses}")
    retry_after_statuses = _py_tuple([str(v) for v in retry["retry_after_statuses"]])
    lines.append(f"RETRY_AFTER_STATUSES: Final[tuple[int, ...]] = {retry_after_statuses}")
    lines.append(f"RETRY_AFTER_OVER_BUDGET: Final[str] = {_py_str(retry['retry_after_over_budget'])}")
    lines.append(f"DIGEST_404_POLICY: Final[str] = {_py_str(retry['digest_404'])}")
    lines.append(f"TAG_404_POLICY: Final[str] = {_py_str(retry['tag_404'])}")
    retired_statuses = _py_tuple([str(v) for v in retry["retired_statuses"]])
    lines.append(f"RETIRED_STATUSES: Final[tuple[int, ...]] = {retired_statuses}")
    for name, key in (("RETRIED_TRANSPORT_CLASSES", "retried"), ("NOT_RETRIED_TRANSPORT_CLASSES", "not_retried")):
        lines.append(f"{name}: Final[tuple[str, ...]] = (")
        lines.extend(f"    {_py_str(v)}," for v in retry["transport_classes"][key])
        lines.append(")")
    lines.append(f"DNS_WAIT_S: Final[float] = {float(retry['dns_wait_s'])}")
    lines.append(f"DNS_TOTAL_S: Final[float] = {float(retry['dns_total_s'])}")
    lines.append("")
    lines.append(f"CONNECT_TIMEOUT_S: Final[float] = {float(timeouts['connect_s'])}")
    lines.append(f"IDLE_READ_TIMEOUT_S: Final[float] = {float(timeouts['idle_read_s'])}")
    lines.append(f"REVOCATION_CHECK_S: Final[float] = {float(timeouts['revocation_check_s'])}")
    lines.append(f"REVOCATION_RETRY_S: Final[float] = {float(timeouts['revocation_retry_s'])}")
    lines.append("")
    lines.append(f"MANIFEST_MAX_BYTES: Final[int] = {limits['manifest_bytes']}")
    lines.append(f"BUNDLE_MAX_BYTES: Final[int] = {limits['bundle_bytes']}")
    lines.append(f"TAGS_LIST_MAX_BYTES: Final[int] = {limits['tags_list_bytes']}")
    lines.append(f"LAYOUT_INDEX_MAX_BYTES: Final[int] = {limits['layout_index_bytes']}")
    lines.append(f"MAX_REFERRERS: Final[int] = {limits['max_referrers']}")
    lines.append(f"MAX_REDIRECTS: Final[int] = {limits['max_redirects']}")
    lines.append(f"MAX_UNPACKED_BYTES: Final[int] = {limits['max_unpacked_bytes']}")
    lines.append(f"ZSTD_WINDOW_LOG_MAX: Final[int] = {limits['zstd_window_log_max']}")
    lines.append(f"RETIRED_BODY_MAX_BYTES: Final[int] = {limits['retired_body_bytes']}")
    lines.append(f"RETIRED_MESSAGE_MAX_CODE_POINTS: Final[int] = {limits['retired_message_code_points']}")
    lines.append(f"GONE_FIELD_MAX_BYTES: Final[int] = {limits['gone_field_bytes']}")
    lines.append(f"GONE_ADVISORIES_MAX: Final[int] = {limits['gone_advisories']}")
    lines.append(f"ANONYMOUS_TOKEN_MAX_BYTES: Final[int] = {limits['anonymous_token_bytes']}")
    lines.append(f"GOLDENS_MAX_BYTES: Final[int] = {limits['goldens_bytes']}")
    lines.append("")
    lines.append(f"CACHE_ROOT_TEMPLATE: Final[str] = {_py_str(cache['root_template'])}")
    system_cache_dirs = _py_tuple([_py_str(v) for v in cache["system_dirs"]])
    lines.append(f"SYSTEM_CACHE_DIRS: Final[tuple[str, ...]] = {system_cache_dirs}")
    pv2 = data["prod_v2"]
    lines.append(f"PROD_V2_NAME: Final[str] = {_py_str(pv2['name'])}")
    lines.append(f"PROD_V2_ABI_GENERATION: Final[int] = {pv2['abi_generation']}")
    lines.append(f"PROD_V2_RECORD_SCHEMA: Final[int] = {pv2['record_schema']}")
    lines.append(f"PROD_V2_CACHE_DIR: Final[str] = {_py_str(pv2['cache_leaf'])}")
    lines.append(f"PROD_V2_BASES: Final[tuple[str, ...]] = {_py_tuple([_py_str(v) for v in pv2['default_bases']])}")
    lines.append(f"PROD_V2_SYSTEM_DIRS: Final[tuple[str, ...]] = {_py_tuple([_py_str(v) for v in pv2['system_dirs']])}")
    lines.append("# Each generation-2 channel's one signature algorithm and its default trust list:")
    lines.append("# a key's id, its algorithm and the raw public key as lowercase hex.")
    lines.append(f"PROD_V2_SIGNATURE_ALGORITHM: Final[str] = {_py_str(pv2['signature_algorithm'])}")
    lines.extend(_py_trust_entries("PROD_V2_KEYS", pv2["keys"]))
    lines.append("")
    lines.append(f"DEV_V2_SIGNATURE_ALGORITHM: Final[str] = {_py_str(data['dev_v2']['signature_algorithm'])}")
    lines.extend(_py_trust_entries("DEV_V2_KEYS", data["dev_v2"]["keys"]))
    lines.append("")
    lines.append("# The --trusted-keys file's schema number and size limit.")
    lines.append(f"TRUSTED_KEYS_FILE_SCHEMA: Final[int] = {data['trusted_keys_file']['schema']}")
    lines.append(f"TRUSTED_KEYS_FILE_MAX_BYTES: Final[int] = {data['trusted_keys_file']['max_bytes']}")
    lines.append("")
    lines.append(f"CACHE_UNPACKED_DIR: Final[str] = {_py_str(cache['unpacked_dir'])}")
    lines.append(f"CACHE_VERIFIED_RECORD: Final[str] = {_py_str(cache['verified_record'])}")
    lines.append(f"CACHE_REVOCATION_RECORD: Final[str] = {_py_str(cache['revocation_record'])}")
    lines.append(f"CACHE_ANNOTATION_PREFIX: Final[str] = {_py_str(cache['annotation_prefix'])}")
    lines.append("")
    lines.append(f"LOCK_SCHEMA: Final[int] = {lock['schema']}")
    lines.append(f"LOCK_DEFAULT_FILE: Final[str] = {_py_str(lock['default_file'])}")
    lines.append("")
    lines.append(f"AUTOFETCH_UNPUBLISHED_MEMO_S: Final[float] = {float(autofetch['unpublished_memo_s'])}")
    lines.append("")
    lines.append("# The texts every binding prints word for word (docs/guides/fetch-v1.md §4). A")
    lines.append("# name in braces is a slot: replace it, braces and all.")
    for member, text in data["texts"].items():
        lines.extend(_py_text_assign(text_upper(member), text))
    lines.append("")
    lines.append("# docs/guides/fetch-v1.md §8: the six v0 codes carry v0's own real, measured")
    lines.append("# mapping (python/src/chtypes/__main__.py _EXIT_FOR_CODE; Go, TypeScript and")
    lines.append("# Rust agree); the four new v1-only codes are assigned here, not inherited.")
    lines.append("ERROR_EXIT_CODES: Final[dict[str, int]] = {")
    for code, exit_code in data["errors"].items():
        lines.append(f"    {_py_str(code)}: {exit_code},")
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def render_python_codes(data: dict[str, Any], sha: str) -> str:
    """python/src/chtypes/_codes.py: the error codes alone, in a module of its
    own so that `chtypes.errors` (which every other module imports) and the
    fetch layer can both import them without importing each other."""
    lines: list[str] = []
    lines.append("# Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"# {GENERATED_NOTICE}. DO NOT EDIT.")
    lines.append(f"# Source sha256: {sha}")
    lines.append('"""The shared error codes (docs/guides/fetch-v1.md §8), one per entry of the')
    lines.append("fetch constants' `errors`, in their order. `chtypes.errors` re-exports them")
    lines.append('(docs/reference/bindings-v1.md §4, the codes)."""')
    lines.append("")
    lines.append("from __future__ import annotations")
    lines.append("")
    lines.append("from typing import Final")
    lines.append("")
    for code in data["errors"]:
        lines.append(f"CODE_{code_suffix(code)}: Final[str] = {_py_str(code)}")
    lines.append("")
    return "\n".join(lines)


def render_python_test_keys(data: dict[str, Any], sha: str) -> str:
    """python/tests/_fixture_keys.py: the fixture test keys, beside the suite
    (tests/ is on the suite's import path); no package carries tests/."""
    lines: list[str] = []
    lines.append("# Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"# {GENERATED_NOTICE}. DO NOT EDIT.")
    lines.append(f"# Source sha256: {sha}")
    lines.append('"""The fixture test keys, generated, for this suite alone: no package carries them."""')
    lines.append("")
    lines.append("from __future__ import annotations")
    lines.append("")
    lines.append("from typing import Final")
    lines.append("")
    lines.append("# Fixture-only keys. A conformance case trusts one only by explicitly naming")
    lines.append("# it; TRUSTED_BY_DEFAULT is always False and never consulted for real trust.")
    lines.append("TEST_KEYS: Final[tuple[dict[str, object], ...]] = (")
    for k in ed25519_test_keys(data):
        lines.append("    {")
        lines.append(f'        "keyid": {_py_str(k["keyid"])},')
        lines.append(f'        "ed25519_hex": {_py_str(k["ed25519_hex"])},')
        lines.append(f'        "trusted_by_default": {_bool_word(k["trusted_by_default"], "True", "False")},')
        lines.append("    },")
    lines.append(")")
    lines.append("")
    return "\n".join(lines)


def render_python_init() -> str:
    return (
        '"""The private v1 OCI + zstd fetch layer (docs/guides/fetch-v1.md).\n\n'
        "Not part of this package's public API: every name here is subject to change\n"
        "without notice until the v1 switch. `_constants` is generated; the fetch\n"
        'logic lives in sibling modules added by the Python v1 lane.\n"""\n\n'
        "from __future__ import annotations\n"
    )


def render_ts(data: dict[str, Any], sha: str) -> str:
    reg = data["registry"]
    env = data["env"]
    spelling = data["spelling"]
    mt = data["media_types"]
    dsse = data["dsse"]
    pt = data["predicate_types"]
    trust = data["trust"]
    retry = data["retry"]
    timeouts = data["timeouts"]
    limits = data["limits"]
    cache = data["cache"]
    lock = data["lock"]
    autofetch = data["autofetch"]

    def arr(xs: list[str]) -> str:
        return "[" + ", ".join(ts_literal(x) for x in xs) + "]"

    def nums(xs: list[int]) -> str:
        return "[" + ", ".join(str(x) for x in xs) + "]"

    lines: list[str] = []
    lines.append("// Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"// {GENERATED_NOTICE} (sha256:{sha}). DO NOT EDIT.")
    lines.append("")
    lines.append("export const SCHEMA_VERSION = " + str(data["schema"]) + " as const;")
    lines.append("export const ABI_GENERATION = " + str(data["abi_generation"]) + " as const;")
    lines.append("")
    lines.append(f"export const ENV_BASES_NAME = {ts_literal(reg['env_bases'])} as const;")
    lines.append(f"export const BASE_SEPARATOR = {ts_literal(reg['base_separator'])} as const;")
    lines.append(f"export const FIXTURES_REPO_SUFFIX = {ts_literal(reg['fixtures_repository_suffix'])} as const;")
    lines.append(f"export const DEFAULT_BASES = {arr(reg['default_bases'])} as const;")
    lines.append(f"export const ALLOWED_SCHEMES = {arr(reg['allowed_schemes'])} as const;")
    lines.append("")
    lines.append(f"export const ENV_CACHE_NAME = {ts_literal(env['cache'])} as const;")
    lines.append(f"export const ENV_TOKEN_NAME = {ts_literal(env['token'])} as const;")
    lines.append(f"export const ENV_TRUSTED_KEYS_NAME = {ts_literal(env['trusted_keys'])} as const;")
    lines.append(f"export const ENV_ALLOW_UNSIGNED_NAME = {ts_literal(env['allow_unsigned'])} as const;")
    lines.append(f"export const ENV_AUTOFETCH_NAME = {ts_literal(env['autofetch'])} as const;")
    lines.append(f"export const ENV_TARGET_NAME = {ts_literal(env['target'])} as const;")
    lines.append(f"export const ENV_CACHE_STRICT_NAME = {ts_literal(env['strict_cache'])} as const;")
    lines.append(f"export const ENV_RETIRED = {arr(env['retired'])} as const;")
    lines.append("")
    lines.append(f"export const SPELLING_REGEX = {ts_literal(spelling['regex'])} as const;")
    lines.append(f"export const SPELLING_REFUSE_HINT_REGEX = {ts_literal(spelling['refuse_hint_regex'])} as const;")
    lines.append("")
    lines.append("export const PLATFORMS = [")
    for p in data["platforms"]:
        lines.append(
            f"  {{ key: {ts_literal(p['key'])}, os: {ts_literal(p['os'])}, "
            f"architecture: {ts_literal(p['architecture'])} }},"
        )
    lines.append("] as const;")
    lines.append("")
    lines.append(f"export const MEDIA_TYPE_INDEX = {ts_literal(mt['index'])} as const;")
    lines.append(f"export const MEDIA_TYPE_MANIFEST = {ts_literal(mt['manifest'])} as const;")
    lines.append(f"export const MEDIA_TYPE_EMPTY_CONFIG = {ts_literal(mt['empty_config'])} as const;")
    lines.append(f"export const MEDIA_TYPE_CONFIG = {ts_literal(mt['config'])} as const;")
    lines.append(f"export const MEDIA_TYPE_LAYER = {ts_literal(mt['layer'])} as const;")
    lines.append(f"export const MEDIA_TYPE_BUNDLE = {ts_literal(mt['bundle'])} as const;")
    lines.append(f"export const ARTIFACT_TYPE = {ts_literal(mt['artifact_type'])} as const;")
    lines.append(f"export const GOLDENS_ARTIFACT_TYPE = {ts_literal(mt['goldens_artifact_type'])} as const;")
    lines.append(f"export const FIXTURES_ARTIFACT_TYPE = {ts_literal(mt['fixtures_artifact_type'])} as const;")
    lines.append(f"export const CHANNEL_ARTIFACT_TYPE = {ts_literal(mt['channel_artifact_type'])} as const;")
    lines.append(f"export const REVOCATION_ARTIFACT_TYPE = {ts_literal(mt['revocation_artifact_type'])} as const;")
    lines.append("")
    lines.append(f"export const DSSE_PAYLOAD_TYPE = {ts_literal(dsse['payload_type'])} as const;")
    lines.append(f"export const DSSE_MAX_SIGNATURES = {dsse['max_signatures']} as const;")
    lines.append("")
    lines.append(f"export const STATEMENT_TYPE = {ts_literal(data['statement_type'])} as const;")
    lines.append("")
    lines.append(f"export const PREDICATE_TYPE_ARTIFACT = {ts_literal(pt['artifact'])} as const;")
    lines.append(f"export const PREDICATE_TYPE_GOLDENS = {ts_literal(pt['goldens'])} as const;")
    lines.append(f"export const PREDICATE_TYPE_FIXTURES = {ts_literal(pt['fixtures'])} as const;")
    lines.append(f"export const PREDICATE_TYPE_CHANNEL = {ts_literal(pt['channel'])} as const;")
    lines.append(f"export const PREDICATE_TYPE_REVOCATION = {ts_literal(pt['revocation'])} as const;")
    lines.append("")
    sigalgs = data["signature_algorithms"]
    lines.append("// The signature algorithms (docs/guides/fetch-v1.md §4): each one's name, the")
    lines.append("// raw sizes of a whole public key and a whole signature, and for the composite")
    lines.append("// what the message both parts sign is built from.")
    for name in sigalgs:
        lines.append(f"export const SIGNATURE_ALGORITHM_{sigalg_upper(name)} = {ts_literal(name)} as const;")
    for name, entry in sigalgs.items():
        for member, value in sigalg_scalars(entry):
            rendered = ts_literal(value) if isinstance(value, str) else _count(value)
            lines.append(f"export const {sigalg_upper(name)}_{member.upper()} = {rendered} as const;")
    lines.append("export const SIGNATURE_ALGORITHMS = [")
    for name, entry in sigalgs.items():
        lines.append(
            f"  {{ name: {ts_literal(name)}, publicKeyBytes: {entry['public_key_bytes']}, "
            f"signatureBytes: {entry['signature_bytes']} }},"
        )
    lines.append("] as const;")
    lines.extend(f"// {line}" for line in REFUSED_KEYS_COMMENT)
    lines.append("export const ED25519_REFUSED_PUBLIC_KEYS_HEX = [")
    lines.extend(f"  {ts_literal(key)}," for key in sigalgs[ED25519]["refused_public_keys_hex"])
    lines.append("] as const;")
    lines.append("/** A signature algorithm's name: one of `SIGNATURE_ALGORITHMS`. */")
    lines.append("export type SignatureAlgorithmName =")
    for i, name in enumerate(sigalgs):
        lines.append(f"  | {ts_literal(name)}{';' if i == len(sigalgs) - 1 else ''}")
    for name, entry in sigalgs.items():
        if "known_answer" not in entry:
            continue
        lines.extend(f"// {line}" for line in known_answer_comment(name))
        for member, value in entry["known_answer"].items():
            lines.append(
                f"export const {sigalg_upper(name)}_KNOWN_ANSWER_{member.upper()} = {ts_literal(value)} as const;"
            )
    lines.append("")
    lines.append(f"export const KEYID_ALGORITHM = {ts_literal(trust['keyid_algorithm'])} as const;")
    lines.append(f"export const TRUST_SIGNATURE_ALGORITHM: SignatureAlgorithmName = {ts_literal(trust['signature_algorithm'])};")
    lines.append("export const RELEASE_KEYS = [")
    for k in trust["release_keys"]:
        lines.append(f"  {{ keyid: {ts_literal(k['keyid'])}, ed25519Hex: {ts_literal(k['ed25519_hex'])} }},")
    lines.append("] as const;")
    lines.append("")
    lines.append(f"export const RETRY_ATTEMPTS = {retry['attempts']} as const;")
    lines.append(f"export const RETRY_FIRST_WAIT_S = {float(retry['first_wait_s'])} as const;")
    lines.append(f"export const RETRY_MULTIPLIER = {float(retry['multiplier'])} as const;")
    lines.append(f"export const RETRY_STATUSES = {nums(retry['retry_statuses'])};")
    lines.append(f"export const RETRY_AFTER_STATUSES = {nums(retry['retry_after_statuses'])};")
    lines.append(f"export const RETRY_AFTER_OVER_BUDGET = {ts_literal(retry['retry_after_over_budget'])} as const;")
    lines.append(f"export const DIGEST_404_POLICY = {ts_literal(retry['digest_404'])} as const;")
    lines.append(f"export const TAG_404_POLICY = {ts_literal(retry['tag_404'])} as const;")
    lines.append(f"export const RETIRED_STATUSES = {nums(retry['retired_statuses'])};")
    for name, key in (("RETRIED_TRANSPORT_CLASSES", "retried"), ("NOT_RETRIED_TRANSPORT_CLASSES", "not_retried")):
        members = ", ".join(ts_literal(v) for v in retry["transport_classes"][key])
        lines.append(f"export const {name} = [{members}] as const;")
    lines.append(f"export const DNS_WAIT_S = {float(retry['dns_wait_s'])} as const;")
    lines.append(f"export const DNS_TOTAL_S = {float(retry['dns_total_s'])} as const;")
    lines.append("")
    lines.append(f"export const CONNECT_TIMEOUT_S = {float(timeouts['connect_s'])} as const;")
    lines.append(f"export const IDLE_READ_TIMEOUT_S = {float(timeouts['idle_read_s'])} as const;")
    lines.append(f"export const REVOCATION_CHECK_S = {float(timeouts['revocation_check_s'])} as const;")
    lines.append(f"export const REVOCATION_RETRY_S = {float(timeouts['revocation_retry_s'])} as const;")
    lines.append("")
    lines.append(f"export const MANIFEST_MAX_BYTES = {limits['manifest_bytes']} as const;")
    lines.append(f"export const BUNDLE_MAX_BYTES = {limits['bundle_bytes']} as const;")
    lines.append(f"export const TAGS_LIST_MAX_BYTES = {limits['tags_list_bytes']} as const;")
    lines.append(f"export const LAYOUT_INDEX_MAX_BYTES = {limits['layout_index_bytes']} as const;")
    lines.append(f"export const MAX_REFERRERS = {limits['max_referrers']} as const;")
    lines.append(f"export const MAX_REDIRECTS = {limits['max_redirects']} as const;")
    lines.append(f"export const MAX_UNPACKED_BYTES = {limits['max_unpacked_bytes']} as const;")
    lines.append(f"export const ZSTD_WINDOW_LOG_MAX = {limits['zstd_window_log_max']} as const;")
    lines.append(f"export const RETIRED_BODY_MAX_BYTES = {limits['retired_body_bytes']} as const;")
    lines.append(f"export const RETIRED_MESSAGE_MAX_CODE_POINTS = {limits['retired_message_code_points']} as const;")
    lines.append(f"export const GONE_FIELD_MAX_BYTES = {limits['gone_field_bytes']} as const;")
    lines.append(f"export const GONE_ADVISORIES_MAX = {limits['gone_advisories']} as const;")
    lines.append(f"export const ANONYMOUS_TOKEN_MAX_BYTES = {limits['anonymous_token_bytes']} as const;")
    lines.append(f"export const GOLDENS_MAX_BYTES = {limits['goldens_bytes']} as const;")
    lines.append("")
    # A plain double-quoted string, deliberately NOT a template literal: the
    # value contains literal `${...}` shell-expansion syntax (a shell path
    # template, never interpolated by this language), and a backtick string
    # would try to evaluate it as a JS expression. biome's
    # noTemplateCurlyInString is a false positive here, suppressed inline.
    lines.append("// biome-ignore lint/suspicious/noTemplateCurlyInString: a shell path template, not JS")
    lines.append(f"export const CACHE_ROOT_TEMPLATE = {ts_literal(cache['root_template'])} as const;")
    lines.append(f"export const SYSTEM_CACHE_DIRS = {arr(cache['system_dirs'])} as const;")
    pv2 = data["prod_v2"]
    lines.append(f"export const PROD_V2_NAME = {ts_literal(pv2['name'])} as const;")
    lines.append(f"export const PROD_V2_ABI_GENERATION = {pv2['abi_generation']} as const;")
    lines.append(f"export const PROD_V2_RECORD_SCHEMA = {pv2['record_schema']} as const;")
    lines.append(f"export const PROD_V2_CACHE_DIR = {ts_literal(pv2['cache_leaf'])} as const;")
    lines.append(f"export const PROD_V2_BASES = {arr(pv2['default_bases'])} as const;")
    lines.append(f"export const PROD_V2_SYSTEM_DIRS = {arr(pv2['system_dirs'])} as const;")
    lines.append("/** One public key a generation-2 channel trusts: its key id, its algorithm and the raw key as lowercase hex. */")
    lines.append("export interface TrustEntry {")
    lines.append("  readonly keyid: string;")
    lines.append("  readonly algorithm: SignatureAlgorithmName;")
    lines.append("  readonly publicKeyHex: string;")
    lines.append("}")
    lines.append("// Each generation-2 channel's one signature algorithm and its default trust list.")
    lines.append(f"export const PROD_V2_SIGNATURE_ALGORITHM: SignatureAlgorithmName = {ts_literal(pv2['signature_algorithm'])};")
    lines.extend(_ts_trust_entries("PROD_V2_KEYS", pv2["keys"]))
    lines.append("")
    dv2 = data["dev_v2"]
    lines.append(f"export const DEV_V2_SIGNATURE_ALGORITHM: SignatureAlgorithmName = {ts_literal(dv2['signature_algorithm'])};")
    lines.extend(_ts_trust_entries("DEV_V2_KEYS", dv2["keys"]))
    lines.append("")
    lines.append("// The --trusted-keys file's schema number and size limit.")
    lines.append(f"export const TRUSTED_KEYS_FILE_SCHEMA = {data['trusted_keys_file']['schema']} as const;")
    lines.append(f"export const TRUSTED_KEYS_FILE_MAX_BYTES = {data['trusted_keys_file']['max_bytes']} as const;")
    lines.append("")
    lines.append(f"export const CACHE_UNPACKED_DIR = {ts_literal(cache['unpacked_dir'])} as const;")
    lines.append(f"export const CACHE_VERIFIED_RECORD = {ts_literal(cache['verified_record'])} as const;")
    lines.append(f"export const CACHE_REVOCATION_RECORD = {ts_literal(cache['revocation_record'])} as const;")
    lines.append(f"export const CACHE_ANNOTATION_PREFIX = {ts_literal(cache['annotation_prefix'])} as const;")
    lines.append("")
    lines.append(f"export const LOCK_SCHEMA = {lock['schema']} as const;")
    lines.append(f"export const LOCK_DEFAULT_FILE = {ts_literal(lock['default_file'])} as const;")
    lines.append("")
    lines.append(f"export const AUTOFETCH_UNPUBLISHED_MEMO_S = {float(autofetch['unpublished_memo_s'])} as const;")
    lines.append("")
    lines.append("// The texts every binding prints word for word (docs/guides/fetch-v1.md §4). A")
    lines.append("// name in braces is a slot: replace it, braces and all.")
    for member, text in data["texts"].items():
        lines.append(f"export const {text_upper(member)} = {ts_literal(text)} as const;")
    lines.append("")
    lines.append("// docs/guides/fetch-v1.md §8: the six v0 codes carry v0's own real, measured")
    lines.append("// mapping (ts/src/cli.ts EXIT / errorToExitCode; Go, Python and Rust agree);")
    lines.append("// the four new v1-only codes are assigned here, not inherited.")
    lines.append("export const ERROR_EXIT_CODES: Readonly<Record<string, number>> = {")
    for code, exit_code in data["errors"].items():
        lines.append(f"  {ts_literal(code)}: {exit_code},")
    lines.append("};")
    lines.append("")
    lines.append("/** One of the shared error codes (docs/guides/fetch-v1.md §8): the `code` of every `ArtifactError`. */")
    lines.append("export type ErrorCode =")
    codes = list(data["errors"])
    for i, code in enumerate(codes):
        lines.append(f"  | {ts_literal(code)}{';' if i == len(codes) - 1 else ''}")
    lines.append("")
    lines.append("// The shared error codes, one per entry of ERROR_EXIT_CODES, in its order.")
    for code in codes:
        lines.append(f"export const CODE_{code_suffix(code)} = {ts_literal(code)} satisfies ErrorCode;")
    lines.append("")
    return "\n".join(lines)


def _ts_trust_entries(name: str, keys: list[dict[str, Any]]) -> list[str]:
    """A default trust list's declaration."""
    if not keys:
        return [f"export const {name}: readonly TrustEntry[] = [];"]
    return [f"export const {name}: readonly TrustEntry[] = [", *(
        f"  {{ keyid: {ts_literal(k['keyid'])}, algorithm: {ts_literal(k['algorithm'])}, "
        f"publicKeyHex: {ts_literal(k['public_key_hex'])} }}," for k in keys), "];"]


def render_ts_test_keys(data: dict[str, Any], sha: str) -> str:
    """ts/test/support/fixture-keys.gen.ts: the fixture test keys, beside the
    suite; the build compiles src/ only, and the package carries dist/."""
    lines: list[str] = []
    lines.append("// Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"// {GENERATED_NOTICE} (sha256:{sha}). DO NOT EDIT.")
    lines.append("")
    lines.append("// Fixture-only keys. A conformance case trusts one only by explicitly naming")
    lines.append("// it; trustedByDefault is always false and never consulted for real trust.")
    lines.append("export const TEST_KEYS = [")
    for k in ed25519_test_keys(data):
        lines.append(
            f"  {{ keyid: {ts_literal(k['keyid'])}, ed25519Hex: {ts_literal(k['ed25519_hex'])}, "
            f"trustedByDefault: {_bool_word(k['trusted_by_default'], 'true', 'false')} }},"
        )
    lines.append("] as const;")
    lines.append("")
    return "\n".join(lines)


def render_rust(data: dict[str, Any], sha: str) -> str:
    reg = data["registry"]
    env = data["env"]
    spelling = data["spelling"]
    mt = data["media_types"]
    dsse = data["dsse"]
    pt = data["predicate_types"]
    trust = data["trust"]
    retry = data["retry"]
    timeouts = data["timeouts"]
    limits = data["limits"]
    cache = data["cache"]
    lock = data["lock"]
    autofetch = data["autofetch"]

    rs_str = rust_literal

    def rs_arr(xs: list[str]) -> str:
        return "&[" + ", ".join(rs_str(x) for x in xs) + "]"

    lines: list[str] = []
    lines.append("// Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"// {GENERATED_NOTICE} (sha256:{sha}). DO NOT EDIT.")
    lines.append("")
    lines.append(f"pub const SCHEMA_VERSION: u32 = {data['schema']};")
    lines.append(f"pub const ABI_GENERATION: u32 = {data['abi_generation']};")
    lines.append("")
    lines.append(f"pub const ENV_BASES_NAME: &str = {rs_str(reg['env_bases'])};")
    lines.append(f"pub const BASE_SEPARATOR: &str = {rs_str(reg['base_separator'])};")
    lines.append(f"pub const FIXTURES_REPO_SUFFIX: &str = {rs_str(reg['fixtures_repository_suffix'])};")
    lines.append(f"pub const DEFAULT_BASES: &[&str] = {rs_arr(reg['default_bases'])};")
    lines.append(f"pub const ALLOWED_SCHEMES: &[&str] = {rs_arr(reg['allowed_schemes'])};")
    lines.append("")
    lines.append(f"pub const ENV_CACHE_NAME: &str = {rs_str(env['cache'])};")
    lines.append(f"pub const ENV_TOKEN_NAME: &str = {rs_str(env['token'])};")
    lines.append(f"pub const ENV_TRUSTED_KEYS_NAME: &str = {rs_str(env['trusted_keys'])};")
    lines.append(f"pub const ENV_ALLOW_UNSIGNED_NAME: &str = {rs_str(env['allow_unsigned'])};")
    lines.append(f"pub const ENV_AUTOFETCH_NAME: &str = {rs_str(env['autofetch'])};")
    lines.append(f"pub const ENV_TARGET_NAME: &str = {rs_str(env['target'])};")
    lines.append(f"pub const ENV_CACHE_STRICT_NAME: &str = {rs_str(env['strict_cache'])};")
    lines.append(f"pub const ENV_RETIRED: &[&str] = {rs_arr(env['retired'])};")
    lines.append("")
    lines.append(f"pub const SPELLING_REGEX: &str =\n    {rs_str(spelling['regex'])};")
    lines.append(f"pub const SPELLING_REFUSE_HINT_REGEX: &str = {rs_str(spelling['refuse_hint_regex'])};")
    lines.append("")
    lines.append("/// One entry of PLATFORMS.")
    lines.append("pub struct Platform {")
    lines.append("    pub key: &'static str,")
    lines.append("    pub os: &'static str,")
    lines.append("    pub architecture: &'static str,")
    lines.append("}")
    lines.append("")
    lines.append("/// The v1 platform set (layout-v2 spec §0, A18): darwin-amd64 is not built.")
    lines.append("pub const PLATFORMS: &[Platform] = &[")
    for p in data["platforms"]:
        lines.append(
            f"    Platform {{ key: {rs_str(p['key'])}, os: {rs_str(p['os'])}, "
            f"architecture: {rs_str(p['architecture'])} }},"
        )
    lines.append("];")
    lines.append("")
    lines.append(f"pub const MEDIA_TYPE_INDEX: &str = {rs_str(mt['index'])};")
    lines.append(f"pub const MEDIA_TYPE_MANIFEST: &str = {rs_str(mt['manifest'])};")
    lines.append(f"pub const MEDIA_TYPE_EMPTY_CONFIG: &str = {rs_str(mt['empty_config'])};")
    lines.append(f"pub const MEDIA_TYPE_CONFIG: &str = {rs_str(mt['config'])};")
    lines.append(f"pub const MEDIA_TYPE_LAYER: &str = {rs_str(mt['layer'])};")
    lines.append(f"pub const MEDIA_TYPE_BUNDLE: &str = {rs_str(mt['bundle'])};")
    lines.append(f"pub const ARTIFACT_TYPE: &str = {rs_str(mt['artifact_type'])};")
    lines.append(f"pub const GOLDENS_ARTIFACT_TYPE: &str = {rs_str(mt['goldens_artifact_type'])};")
    lines.append(f"pub const FIXTURES_ARTIFACT_TYPE: &str = {rs_str(mt['fixtures_artifact_type'])};")
    lines.append(f"pub const CHANNEL_ARTIFACT_TYPE: &str = {rs_str(mt['channel_artifact_type'])};")
    lines.append(f"pub const REVOCATION_ARTIFACT_TYPE: &str = {rs_str(mt['revocation_artifact_type'])};")
    lines.append("")
    lines.append(f"pub const DSSE_PAYLOAD_TYPE: &str = {rs_str(dsse['payload_type'])};")
    lines.append(f"pub const DSSE_MAX_SIGNATURES: u32 = {dsse['max_signatures']};")
    lines.append("")
    lines.append(f"pub const STATEMENT_TYPE: &str = {rs_str(data['statement_type'])};")
    lines.append("")
    lines.append(f"pub const PREDICATE_TYPE_ARTIFACT: &str = {rs_str(pt['artifact'])};")
    lines.append(f"pub const PREDICATE_TYPE_GOLDENS: &str = {rs_str(pt['goldens'])};")
    lines.append(f"pub const PREDICATE_TYPE_FIXTURES: &str =\n    {rs_str(pt['fixtures'])};")
    lines.append(f"pub const PREDICATE_TYPE_CHANNEL: &str = {rs_str(pt['channel'])};")
    lines.append(f"pub const PREDICATE_TYPE_REVOCATION: &str = {rs_str(pt['revocation'])};")
    lines.append("")
    sigalgs = data["signature_algorithms"]
    lines.append("// The signature algorithms (docs/guides/fetch-v1.md §4): each one's name, the")
    lines.append("// raw sizes of a whole public key and a whole signature, and for the composite")
    lines.append("// what the message both parts sign is built from.")
    for name in sigalgs:
        lines.append(f"pub const SIGNATURE_ALGORITHM_{sigalg_upper(name)}: &str = {rs_str(name)};")
    for name, entry in sigalgs.items():
        for member, value in sigalg_scalars(entry):
            const = f"{sigalg_upper(name)}_{member.upper()}"
            if isinstance(value, str):
                lines.append(f"pub const {const}: &str = {rs_str(value)};")
            else:
                lines.append(f"pub const {const}: usize = {value};")
    lines.append("")
    lines.append("/// One entry of SIGNATURE_ALGORITHMS: an algorithm's name and the raw sizes of")
    lines.append("/// a whole public key and a whole signature.")
    lines.append("pub struct SignatureAlgorithm {")
    lines.append("    pub name: &'static str,")
    lines.append("    pub public_key_bytes: usize,")
    lines.append("    pub signature_bytes: usize,")
    lines.append("}")
    lines.append("")
    lines.append("/// The closed table of signature algorithms (docs/guides/fetch-v1.md §4), in")
    lines.append("/// the source's order.")
    lines.append("pub const SIGNATURE_ALGORITHMS: &[SignatureAlgorithm] = &[")
    for name, entry in sigalgs.items():
        lines.append(
            f"    SignatureAlgorithm {{ name: {rs_str(name)}, public_key_bytes: {entry['public_key_bytes']}, "
            f"signature_bytes: {entry['signature_bytes']} }},"
        )
    lines.append("];")
    lines.append("")
    lines.extend(f"/// {line}" for line in REFUSED_KEYS_COMMENT)
    lines.append("pub const ED25519_REFUSED_PUBLIC_KEYS_HEX: &[&str] = &[")
    lines.extend(f"    {rs_str(key)}," for key in sigalgs[ED25519]["refused_public_keys_hex"])
    lines.append("];")
    for name, entry in sigalgs.items():
        if "known_answer" not in entry:
            continue
        lines.append("")
        lines.extend(f"// {line}" for line in known_answer_comment(name))
        for member, value in entry["known_answer"].items():
            lines.append(f"pub const {sigalg_upper(name)}_KNOWN_ANSWER_{member.upper()}: &str = {rs_str(value)};")
    lines.append("")
    lines.append(f"pub const KEYID_ALGORITHM: &str = {rs_str(trust['keyid_algorithm'])};")
    lines.append("")
    lines.append("/// One trusted ed25519 public key, raw 32 bytes as lowercase hex.")
    lines.append("pub struct ReleaseKey {")
    lines.append("    pub keyid: &'static str,")
    lines.append("    pub ed25519_hex: &'static str,")
    lines.append("}")
    lines.append("")
    lines.append("/// The v1 contract's default trust list (layout-v2 spec §0/§4.2, D8).")
    lines.append("pub const RELEASE_KEYS: &[ReleaseKey] = &[")
    for k in trust["release_keys"]:
        lines.append(f"    ReleaseKey {{ keyid: {rs_str(k['keyid'])}, ed25519_hex: {rs_str(k['ed25519_hex'])} }},")
    lines.append("];")
    lines.append("")
    lines.append("// The fixture keys are generated beside the tests, not here: only a test")
    lines.append("// build compiles them.")
    lines.extend(RUST_TEST_LINK)
    lines.append("")
    lines.append(f"pub const RETRY_ATTEMPTS: u32 = {retry['attempts']};")
    lines.append(f"pub const RETRY_FIRST_WAIT_S: f64 = {float(retry['first_wait_s'])};")
    lines.append(f"pub const RETRY_MULTIPLIER: f64 = {float(retry['multiplier'])};")
    go_list = ", ".join(str(v) for v in retry["retry_statuses"])
    lines.append(f"pub const RETRY_STATUSES: &[u16] = &[{go_list}];")
    go_list = ", ".join(str(v) for v in retry["retry_after_statuses"])
    lines.append(f"pub const RETRY_AFTER_STATUSES: &[u16] = &[{go_list}];")
    lines.append(f"pub const RETRY_AFTER_OVER_BUDGET: &str = {rs_str(retry['retry_after_over_budget'])};")
    lines.append(f"pub const DIGEST_404_POLICY: &str = {rs_str(retry['digest_404'])};")
    lines.append(f"pub const TAG_404_POLICY: &str = {rs_str(retry['tag_404'])};")
    go_list = ", ".join(str(v) for v in retry["retired_statuses"])
    lines.append(f"pub const RETIRED_STATUSES: &[u16] = &[{go_list}];")
    for name, key in (("RETRIED_TRANSPORT_CLASSES", "retried"), ("NOT_RETRIED_TRANSPORT_CLASSES", "not_retried")):
        lines.append(f"pub const {name}: &[&str] = &[")
        lines.extend(f"    {rs_str(v)}," for v in retry["transport_classes"][key])
        lines.append("];")
    lines.append(f"pub const DNS_WAIT_S: f64 = {float(retry['dns_wait_s'])};")
    lines.append(f"pub const DNS_TOTAL_S: f64 = {float(retry['dns_total_s'])};")
    lines.append("")
    lines.append(f"pub const CONNECT_TIMEOUT_S: f64 = {float(timeouts['connect_s'])};")
    lines.append(f"pub const IDLE_READ_TIMEOUT_S: f64 = {float(timeouts['idle_read_s'])};")
    lines.append(f"pub const REVOCATION_CHECK_S: f64 = {float(timeouts['revocation_check_s'])};")
    lines.append(f"pub const REVOCATION_RETRY_S: f64 = {float(timeouts['revocation_retry_s'])};")
    lines.append("")
    lines.append(f"pub const MANIFEST_MAX_BYTES: u64 = {limits['manifest_bytes']};")
    lines.append(f"pub const BUNDLE_MAX_BYTES: u64 = {limits['bundle_bytes']};")
    lines.append(f"pub const TAGS_LIST_MAX_BYTES: u64 = {limits['tags_list_bytes']};")
    lines.append(f"pub const LAYOUT_INDEX_MAX_BYTES: u64 = {limits['layout_index_bytes']};")
    lines.append(f"pub const MAX_REFERRERS: u32 = {limits['max_referrers']};")
    lines.append(f"pub const MAX_REDIRECTS: u32 = {limits['max_redirects']};")
    lines.append(f"pub const MAX_UNPACKED_BYTES: u64 = {limits['max_unpacked_bytes']};")
    lines.append(f"pub const ZSTD_WINDOW_LOG_MAX: u32 = {limits['zstd_window_log_max']};")
    lines.append(f"pub const RETIRED_BODY_MAX_BYTES: u64 = {limits['retired_body_bytes']};")
    lines.append(f"pub const RETIRED_MESSAGE_MAX_CODE_POINTS: u32 = {limits['retired_message_code_points']};")
    lines.append(f"pub const GONE_FIELD_MAX_BYTES: usize = {limits['gone_field_bytes']};")
    lines.append(f"pub const GONE_ADVISORIES_MAX: usize = {limits['gone_advisories']};")
    lines.append(f"pub const ANONYMOUS_TOKEN_MAX_BYTES: usize = {limits['anonymous_token_bytes']};")
    lines.append(f"pub const GOLDENS_MAX_BYTES: u64 = {limits['goldens_bytes']};")
    lines.append("")
    lines.append(f"pub const CACHE_ROOT_TEMPLATE: &str = {rs_str(cache['root_template'])};")
    lines.append(f"pub const SYSTEM_CACHE_DIRS: &[&str] = {rs_arr(cache['system_dirs'])};")
    pv2 = data["prod_v2"]
    lines.append(f"pub const PROD_V2_NAME: &str = {rs_str(pv2['name'])};")
    lines.append(f"pub const PROD_V2_ABI_GENERATION: u32 = {pv2['abi_generation']};")
    lines.append(f"pub const PROD_V2_RECORD_SCHEMA: u32 = {pv2['record_schema']};")
    lines.append(f"pub const PROD_V2_CACHE_DIR: &str = {rs_str(pv2['cache_leaf'])};")
    lines.append(f"pub const PROD_V2_BASES: &[&str] = {rs_arr(pv2['default_bases'])};")
    lines.append(f"pub const PROD_V2_SYSTEM_DIRS: &[&str] = {rs_arr(pv2['system_dirs'])};")
    lines.append("")
    lines.append("/// One public key a generation-2 channel trusts: its key id, its signature")
    lines.append("/// algorithm and the raw key as lowercase hex.")
    lines.append("pub struct TrustEntry {")
    lines.append("    pub keyid: &'static str,")
    lines.append("    pub algorithm: &'static str,")
    lines.append("    pub public_key_hex: &'static str,")
    lines.append("}")
    lines.append("")
    lines.append("// The one signature algorithm the v1 contract and each generation-2 channel")
    lines.append("// verify, and each generation-2 channel's default trust list.")
    lines.append(f"pub const TRUST_SIGNATURE_ALGORITHM: &str = {rs_str(trust['signature_algorithm'])};")
    lines.append(f"pub const PROD_V2_SIGNATURE_ALGORITHM: &str = {rs_str(pv2['signature_algorithm'])};")
    lines.extend(_rust_trust_entries("PROD_V2_KEYS", pv2["keys"]))
    lines.append("")
    lines.append(f"pub const DEV_V2_SIGNATURE_ALGORITHM: &str = {rs_str(data['dev_v2']['signature_algorithm'])};")
    lines.extend(_rust_trust_entries("DEV_V2_KEYS", data["dev_v2"]["keys"]))
    lines.append("")
    lines.append("// The --trusted-keys file's schema number and size limit.")
    lines.append(f"pub const TRUSTED_KEYS_FILE_SCHEMA: u64 = {data['trusted_keys_file']['schema']};")
    lines.append(f"pub const TRUSTED_KEYS_FILE_MAX_BYTES: u64 = {data['trusted_keys_file']['max_bytes']};")
    lines.append("")
    lines.append(f"pub const CACHE_UNPACKED_DIR: &str = {rs_str(cache['unpacked_dir'])};")
    lines.append(f"pub const CACHE_VERIFIED_RECORD: &str = {rs_str(cache['verified_record'])};")
    lines.append(f"pub const CACHE_REVOCATION_RECORD: &str = {rs_str(cache['revocation_record'])};")
    lines.append(f"pub const CACHE_ANNOTATION_PREFIX: &str = {rs_str(cache['annotation_prefix'])};")
    lines.append("")
    lines.append(f"pub const LOCK_SCHEMA: u32 = {lock['schema']};")
    lines.append(f"pub const LOCK_DEFAULT_FILE: &str = {rs_str(lock['default_file'])};")
    lines.append("")
    lines.append(f"pub const AUTOFETCH_UNPUBLISHED_MEMO_S: f64 = {float(autofetch['unpublished_memo_s'])};")
    lines.append("")
    lines.append("// The texts every binding prints word for word (docs/guides/fetch-v1.md §4). A")
    lines.append("// name in braces is a slot: replace it, braces and all.")
    for member, text in data["texts"].items():
        lines.append(f"pub const {text_upper(member)}: &str = {rs_str(text)};")
    lines.append("")
    lines.append("/// One (error code, exit status) pair (docs/guides/fetch-v1.md §8).")
    lines.append("pub struct ErrorExitCode {")
    lines.append("    pub code: &'static str,")
    lines.append("    pub exit_code: u8,")
    lines.append("}")
    lines.append("")
    lines.append("/// The six v0 codes carry v0's own real, measured mapping (rust/src/main.rs")
    lines.append("/// exit_code_for; Go, Python and TypeScript agree); the four new v1-only")
    lines.append("/// codes are assigned here, not inherited.")
    lines.append("pub const ERROR_EXIT_CODES: &[ErrorExitCode] = &[")
    for code, exit_code in data["errors"].items():
        lines.append(f"    ErrorExitCode {{ code: {rs_str(code)}, exit_code: {exit_code} }},")
    lines.append("];")
    lines.append("")
    lines.append("/// The shared error codes (`docs/guides/fetch-v1.md` §8), one per entry of")
    lines.append("/// `ERROR_EXIT_CODES`, in its order: what `Error::code` returns for an artifact")
    lines.append("/// or fetch error. The crate re-exports this module as `chtypes::code`.")
    lines.append("pub mod code {")
    for code in data["errors"]:
        lines.append("    /// A shared error code: `CHTYPES_` and then this constant's name.")
        lines.append(f"    pub const {code_suffix(code)}: &str = {rs_str(code)};")
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def _rust_trust_entries(name: str, keys: list[dict[str, Any]]) -> list[str]:
    """A default trust list's declaration."""
    if not keys:
        return [f"pub const {name}: &[TrustEntry] = &[];"]
    return [f"pub const {name}: &[TrustEntry] = &[", *(
        f"    TrustEntry {{ keyid: {rust_literal(k['keyid'])}, algorithm: {rust_literal(k['algorithm'])}, "
        f"public_key_hex: {rust_literal(k['public_key_hex'])} }}," for k in keys), "];"]


def render_rust_test_keys(data: dict[str, Any], sha: str) -> str:
    """rust/tests/unit/fixture_keys.rs: the fixture test keys, a module of
    constants.rs under cfg(test) alone (RUST_TEST_LINK), and of any test that
    declares it itself."""
    rs_str = rust_literal
    lines: list[str] = []
    lines.append("// Code generated by scripts/fetch-v1/gen-constants.py from")
    lines.append(f"// {GENERATED_NOTICE} (sha256:{sha}). DO NOT EDIT.")
    lines.append("")
    lines.append("/// A fixture-only ed25519 public key, never in the default trust list.")
    lines.append("pub struct TestKey {")
    lines.append("    pub keyid: &'static str,")
    lines.append("    pub ed25519_hex: &'static str,")
    lines.append("    pub trusted_by_default: bool,")
    lines.append("}")
    lines.append("")
    lines.append("/// Fixture-generator signing keys (tests/fixtures/fetch-v1/test-key/). A")
    lines.append("/// conformance case trusts one only by explicitly naming it.")
    lines.append("pub const TEST_KEYS: &[TestKey] = &[")
    for k in ed25519_test_keys(data):
        lines.append(
            f"    TestKey {{ keyid: {rs_str(k['keyid'])}, ed25519_hex: {rs_str(k['ed25519_hex'])}, "
            f"trusted_by_default: {_bool_word(k['trusted_by_default'], 'true', 'false')} }},"
        )
    lines.append("];")
    lines.append("")
    return "\n".join(lines)


def _md_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """A GitHub-flavored markdown table, column-padded exactly the way
    `dprint fmt` (markdown plugin) reformats one — so the generated block
    this feeds and the `prose` CI job's dprint check can never fight each
    other, the same discipline scripts/policy-merge-check.py's
    protected_globs_guide_block() follows for CONTRIBUTING.md. Each column's
    width is the longest cell in it, including the header."""
    widths = [max(len(c) for c in col) for col in zip(headers, *rows, strict=True)]

    def fmt_row(cells: list[str]) -> str:
        return "| " + " | ".join(cell.ljust(w) for cell, w in zip(cells, widths, strict=True)) + " |"

    out = [fmt_row(headers), "| " + " | ".join("-" * w for w in widths) + " |"]
    out.extend(fmt_row(row) for row in rows)
    return out


def _md_trust(channel: dict[str, Any]) -> str:
    """A channel's one algorithm and the ids of the keys it trusts by default:
    a composite key is too long to read, and the constants hold it."""
    ids = ", ".join(md_code(k["keyid"]) for k in channel["keys"])
    return (f"signature algorithm {md_code(own_name(channel['signature_algorithm']))}, "
            + (f"trusted key id(s) {ids}" if ids else "no trusted key yet"))


def render_guide_block(data: dict[str, Any], sha: str) -> str:
    """The exact text between GUIDE_BEGIN/GUIDE_END in docs/guides/fetch-v1.md:
    a human-readable table, never hand-typed (the same discipline
    scripts/policy-merge-check.py's CONTRIBUTING.md block follows). Every
    string from the source is a code span it cannot close (md_code), and every
    number is written by md_number, which takes nothing but a number."""
    code, num = md_code, md_number
    lines = [GUIDE_BEGIN, ""]
    lines.append(
        f"Generated from `{SOURCE_RELPATH}` (sha256:`{sha}`) by `scripts/fetch-v1/gen-constants.py`; "
        "do not hand-edit between the markers. Covers this guide's §7 and §8, plus a quick reference "
        "for the media types, predicate types and default trust key introduced in earlier sections."
    )
    lines.append("")
    lines.append("## Reference")
    lines.append("")
    lines.append(f"- schema {code(num(data['schema']))} · ABI generation {code(num(data['abi_generation']))}")
    lines.append(f"- default base(s): {', '.join(code(b) for b in data['registry']['default_bases'])}")
    pv2 = data["prod_v2"]
    lines.append(
        f"- production generation-2 channel {code(pv2['name'])}: ABI {code(num(pv2['abi_generation']))}, record "
        f"schema {code(num(pv2['record_schema']))}, cache leaf {code(pv2['cache_leaf'])}, base(s) "
        f"{', '.join(code(b) for b in pv2['default_bases'])}, system dirs "
        f"{', '.join(code(d) for d in pv2['system_dirs'])}, {_md_trust(pv2)}"
    )
    lines.append(f"- development channel: {_md_trust(data['dev_v2'])}")
    lines.append(
        f"- the file `--trusted-keys` names: schema {code(num(data['trusted_keys_file']['schema']))}, at most "
        f"{num(data['trusted_keys_file']['max_bytes'])} bytes"
    )
    platform_keys = ", ".join(code(p["key"]) for p in data["platforms"])
    lines.append(f"- platforms: {platform_keys}")
    lines.append("")
    lines.extend(
        _md_table(
            ["media type / artifactType", "value"],
            [[code(key), code(value)] for key, value in data["media_types"].items()],
        )
    )
    lines.append("")
    lines.extend(
        _md_table(
            ["predicateType", "value"],
            [[code(key), code(value)] for key, value in data["predicate_types"].items()],
        )
    )
    lines.append("")
    sigalgs = data["signature_algorithms"]
    lines.extend(
        _md_table(
            ["signature algorithm", "public key bytes", "signature bytes"],
            [[code(own_name(name)), num(e["public_key_bytes"]), num(e["signature_bytes"])] for name, e in sigalgs.items()],
        )
    )
    lines.append("")
    comp = sigalgs[COMPOSITE]
    answer = comp["known_answer"]
    context = f"{code(comp['context_hex'])} (hex)" if comp["context_hex"] else "empty"
    lines.append(
        f"{code(COMPOSITE)} is built from the prefix {code(comp['prefix'])}, the label {code(comp['label'])}, the "
        f"pre-hash {code(comp['prehash'])} and the context, which is {context}. Its ML-DSA-65 part comes first: "
        f"{num(comp['mldsa_public_key_bytes'])} bytes of the public key and {num(comp['mldsa_signature_bytes'])} of the "
        f"signature. Its known answer (`known_answer`) is a public key of {num(len(answer['public_key_hex']) // 2)} "
        f"bytes, a message of {num(len(answer['message_hex']) // 2)} and a signature of "
        f"{num(len(answer['signature_hex']) // 2)}, each equal to RFC 10073's own vector in `{VECTOR_RELPATH}`."
    )
    lines.append("")
    lines.append(
        f"No trust list may hold an Ed25519 public key of small order, alone or as the Ed25519 half of a composite key: "
        f"anyone can sign for one. The source lists the {num(len(sigalgs[ED25519]['refused_public_keys_hex']))} encodings "
        "(`refused_public_keys_hex`), the non-canonical ones included."
    )
    lines.append("")
    lines.extend(
        _md_table(
            ["default trust of the v1 contract (release key)", "key id"],
            [[code(k["ed25519_hex"]), code(k["keyid"])] for k in data["trust"]["release_keys"]],
        )
    )
    lines.append("")
    lines.append(
        f"Key id algorithm: {code(data['trust']['keyid_algorithm'])} — the first 16 hex characters of "
        "sha256 over the raw public key (`go/internal/ocifetch/dsse.go` `keyIDFor`, unchanged from v0)."
    )
    lines.append("")
    lines.append("## 7. The retry table")
    lines.append("")
    lines.append(
        f"{num(data['retry']['attempts'])} attempts, first wait {num(data['retry']['first_wait_s'])}s, "
        f"×{num(data['retry']['multiplier'])} each time; retry on "
        f"{', '.join(num(s) for s in data['retry']['retry_statuses'])}; honor `Retry-After` on "
        f"{', '.join(num(s) for s in data['retry']['retry_after_statuses'])}; a `Retry-After` past the "
        "remaining budget is refused rather than shortened, and the refusal names the value. A `Retry-After` is a "
        "whole number of seconds in digits alone, or an HTTP date. A number too large to hold is past the budget. "
        "Anything else (`-5`, `+5`, `1e3`, an empty value) is ignored, and the table's own wait is used. "
        "A date has a year of four digits, a day that its month has and a time of day that a clock shows; one with "
        "other numbers (`99 Jan`, `99:99:99`) is no date, whatever they would add up to. It is read against the "
        "answer's own `Date`, or against the client's clock when the answer has none that can be read. One that is "
        "already past is a wait of 0 seconds, and one past the budget is refused like a number. After a first "
        "attempt the budget is the sum of the table's waits, one after each attempt but the last. "
        "No value of either header makes a call fail in any other way. The `retry-after-*` cases (§10) hold every "
        "binding to this."
    )
    lines.append("")
    lines.append(f"A digest 404: {code(data['retry']['digest_404'])}. A tag 404: {code(data['retry']['tag_404'])}.")
    lines.append("")
    lines.append(
        "A transport failure while reading a response body (a body shorter than its Content-Length, a reset, "
        "a TLS close) is retried like a 5xx, and once the retry table is spent it is `CHTYPES_SOURCE_UNREACHABLE`. "
        "A chunked body cut off before its terminating zero-length chunk is the same failure. "
        "Only an oversize body is `CHTYPES_ARTIFACT_CORRUPT`, and it is never retried. The `body-cut-off-*` cases "
        "(§10) hold every binding to this."
    )
    lines.append("")
    classes = data["retry"]["transport_classes"]
    lines.append(
        f"Every transport failure has one class. {', '.join(code(c) for c in classes['retried'])}: asked for again on the "
        f"same base, by the retry table (`dns` by its own limit, below). {', '.join(code(c) for c in classes['not_retried'])}: not asked for again on "
        "that base. All of them are `CHTYPES_SOURCE_UNREACHABLE`, and the next base is always tried. "
        "`refused` is a port nothing listens on; `tls` is a handshake that failed for another reason than the "
        "certificate, and `certificate` one that does not verify, the server's or that of a proxy whose own address is `https://`; `connect-timeout` and `read-timeout` are the two limits "
        "of `timeouts`; `reset` is a connection closed or a body cut off before its end; `protocol` is an answer that is "
        "not HTTP; `proxy` is a proxy that refused or failed; `other` is anything else."
    )
    lines.append("")
    lines.append(
        "`dns` is a host name that does not resolve, and it does not follow the retry table. Every other base is tried "
        "first, with no wait. Only when each of them ended in a transport failure too (an HTTP status, a `404` included, "
        "is an answer) are the bases whose host did not resolve tried again, in order: after a wait of "
        f"{num(data['retry']['dns_wait_s'])} second (`retry.dns_wait_s`), at most "
        f"{num(int(data['retry']['dns_total_s'] / data['retry']['dns_wait_s']))} times, and only while less than "
        f"{num(data['retry']['dns_total_s'])} seconds (`retry.dns_total_s`) have passed since the first such failure, read "
        "before each wait. That is one limit for the whole call, not one for each request. The message names the host "
        "that could not be resolved. The `dns-*` cases (§10) hold every binding to this."
    )
    lines.append("")
    lines.append(
        "**A body is the bytes that were sent.** A client asks for no content coding and undoes none: a limit and a "
        "digest count the bytes on the wire, whatever `Content-Encoding` says.\n\n"
        "**No body is read past its limit.** A layer, of a build or of a signed fixture, is read no further than the "
        "size its descriptor states, and so is a goldens document. A goldens "
        f"descriptor that states more than {num(data['limits']['goldens_bytes'])} bytes (`limits.goldens_bytes`) is refused "
        "before its document is requested. A client reads one byte more, and no further, to learn "
        "whether the body goes on. A body that "
        "goes on is an oversize body: `CHTYPES_ARTIFACT_CORRUPT`, at once, without waiting for its end. The "
        "`*-body-one-byte-over`, `*-body-without-end` and `goldens-declared-size-over-limit` cases (§10) hold every "
        "binding to this."
    )
    lines.append("")
    retired = ", ".join(num(s) for s in data["retry"]["retired_statuses"])
    lines.append(
        f"A {retired}, from the origin the request started at: permanent, a retired repository. It is never retried and never a reason "
        "to try the next base, and it is `CHTYPES_SOURCE_RETIRED`, carrying the registry's own message from at "
        f"most {num(data['limits']['retired_body_bytes'])} bytes of the body, cut to "
        f"{num(data['limits']['gone_field_bytes'])} bytes at a character boundary (§2, \"A retired repository\"). Under "
        "generation 2, one whose body's `errors[0].detail.revoked` is an object is `CHTYPES_ARTIFACT_REVOKED` "
        "instead, and just as permanent (\"Build-level revocation\")."
    )
    lines.append("")
    lines.append(
        "The revocation check of a build that is already installed (\"Build-level revocation\") never uses this "
        "table: it makes one attempt per base, with no backoff, and the whole check has one deadline of "
        f"{num(data['timeouts']['revocation_check_s'])} seconds. The bases of a check that ran into it are not asked "
        f"again for {num(data['timeouts']['revocation_retry_s'])} seconds, unless the check is required "
        "(\"What a process keeps of a check\")."
    )
    lines.append("")
    lines.append("## 8. Errors")
    lines.append("")
    lines.extend(
        _md_table(
            ["shared text", "every binding prints it word for word; a name in braces is filled in"],
            [[code(member), code(text)] for member, text in data["texts"].items()],
        )
    )
    lines.append("")
    lines.extend(
        _md_table(
            ["error code", "exit status"],
            [[code(name), num(exit_code)] for name, exit_code in data["errors"].items()],
        )
    )
    lines.append("")
    lines.append(
        "The six codes above the line in `spec/fetch-v1/constants.json` carry v0's own real, measured exit "
        "status (every binding's CLI agreed on 2026-10-01: the four \"verification failed\" codes all exit "
        "1, `CHTYPES_ARTIFACT_UNPUBLISHED` exits 4, `CHTYPES_SOURCE_UNREACHABLE` exits 3). The new v1-only "
        "codes have no v0 precedent and are assigned here: the first four by lane 0A, "
        "`CHTYPES_CACHE_UNUSABLE` by public issue #486, `CHTYPES_SOURCE_RETIRED` by public issue #571 and "
        "`CHTYPES_ARTIFACT_REVOKED` by public issue #625:"
    )
    lines.append("")
    lines.append(
        "- `CHTYPES_SOURCE_UNAUTHORIZED` and `CHTYPES_SOURCE_FORBIDDEN` — the fetch layer, a 401 or 403 "
        "from a source (§2, §5.1 of this guide)."
    )
    lines.append(
        "- `CHTYPES_SOURCE_INCOMPATIBLE` — the fetch layer, an unrecognized manifest or layer media type "
        "during resolve (§3)."
    )
    lines.append(
        "- `CHTYPES_ARTIFACT_INCOMPATIBLE` — the **FFI/loader layer**, never the fetch layer: a wrong "
        "`chs_abi_version`, an `abi_fingerprint` mismatch against the loaded library, a described symbol "
        "the library does not export, or a glibc floor the host does not meet (§9, the seam). It is "
        "reserved here, ahead of that lane landing, so the shared error vocabulary and exit-code table stay "
        "in one place while the ABI v1 design is still in flux. No v1 fetch-layer conformance case raises "
        "it — the fetch layer \"never dlopens, checks glibc, or reads `chs_*` symbols\" (§1.3 of the v1 "
        "fetch-layer plan)."
    )
    lines.append(
        "- `CHTYPES_CACHE_UNUSABLE` — the fetch layer, a cache directory or entry it could not read or "
        "write, or that strict mode refuses: it names the path and a reason (§1, the cache faults). It is "
        "the one code for the local filesystem, never the network's `CHTYPES_SOURCE_UNREACHABLE`, so a "
        "retry loop never retries a permission error."
    )
    lines.append(
        "- `CHTYPES_SOURCE_RETIRED` — the fetch layer, a `410 Gone` from a source: a retired repository, "
        "which is permanent, so the request is never retried and never sent to the next base (§2, \"A "
        "retired repository\"; §7). Its message names the URL the request started at and carries the registry's own "
        "message, made safe to print. Assigned by public issue #571."
    )
    lines.append(
        "- `CHTYPES_ARTIFACT_REVOKED` — the fetch layer, generation 2 only: a build that a verified, signed "
        "revocation refuses, whether found in its referrers listing or stored in its cache entry, or a `410 "
        "Gone` whose body says the tag is revoked (\"Build-level revocation\"). Its message names the advisory, "
        "made safe to print. Never `CHTYPES_ARTIFACT_PINNED`, `CHTYPES_ARTIFACT_UNTRUSTED` or "
        "`CHTYPES_SOURCE_RETIRED`. Assigned by public issue #625."
    )
    lines.append("")
    lines.append(GUIDE_END)
    return "\n".join(lines)


# ------------------------------------------------------------------ check / write


def render_all(data: dict[str, Any], sha: str) -> dict[str, str]:
    """Every generated file but the guide, as text: the shipped outputs, then
    the test-only ones. Refuses (ValueError) a source holding any value the
    rendered-value rules refuse, so no renderer ever sees one, whichever caller
    skipped validate()."""
    refused = rendered_value_problems(data)
    if refused:
        raise ValueError("the renderers refuse the source: " + "; ".join(refused))
    return {
        OUTPUT_RELPATHS["go"]: render_go(data, sha),
        OUTPUT_RELPATHS["python"]: render_python(data, sha),
        OUTPUT_RELPATHS["ts"]: render_ts(data, sha),
        OUTPUT_RELPATHS["rust"]: render_rust(data, sha),
        OUTPUT_RELPATHS["go_public"]: render_go_public(data, sha),
        OUTPUT_RELPATHS["python_codes"]: render_python_codes(data, sha),
        TEST_OUTPUT_RELPATHS["go"]: render_go_test_keys(data, sha),
        TEST_OUTPUT_RELPATHS["go_cmd"]: render_go_cmd_test_keys(data, sha),
        TEST_OUTPUT_RELPATHS["python"]: render_python_test_keys(data, sha),
        TEST_OUTPUT_RELPATHS["ts"]: render_ts_test_keys(data, sha),
        TEST_OUTPUT_RELPATHS["rust"]: render_rust_test_keys(data, sha),
    }


GUIDE_PROBLEM = (
    f"{GUIDE_RELPATH} is missing or does not carry exactly one {GUIDE_BEGIN!r} and one {GUIDE_END!r}, "
    "in that order"
)


def guide_text_with_block(text: str, block: str) -> str | None:
    """`text` with its generated block replaced by `block`, or None if `text`
    does not carry exactly one pair of markers, in order."""
    if text.count(GUIDE_BEGIN) != 1 or text.count(GUIDE_END) != 1:
        return None
    start = text.find(GUIDE_BEGIN)
    end = text.find(GUIDE_END)
    if end < start:
        return None
    end += len(GUIDE_END)
    return text[:start] + block + text[end:]


def _guide_text(raw: bytes | None) -> str | None:
    """The guide's bytes as text, or None if there is no guide or it is not
    UTF-8. Read without newline translation."""
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def guide_with_block(root: Path, block: str) -> str | None:
    """root's docs/guides/fetch-v1.md with its generated block replaced by
    `block`, or None if the guide does not exist, is not UTF-8, or does not
    carry exactly one pair of markers."""
    text = _guide_text(_read_file(root / GUIDE_RELPATH))
    return None if text is None else guide_text_with_block(text, block)


SCHEMA_RELPATH = f"spec/fetch-v1/schema/{SCHEMA_NAME}"
INIT_RELPATH = "python/src/chtypes/_ocifetch/__init__.py"
# Every path --write writes: each one is absent or a regular file, and every
# folder on the way to it is a folder, before anything is written.
WRITTEN_RELPATHS = (*OUTPUT_RELPATHS.values(), *TEST_OUTPUT_RELPATHS.values(), GUIDE_RELPATH, INIT_RELPATH)
# What a consumer's build compiles or a package carries, of what this script
# writes (the guide: its generated block), and what only the suites read.
SHIPPED_RELPATHS = (*OUTPUT_RELPATHS.values(), GUIDE_RELPATH)
TEST_ONLY_RELPATHS = tuple(TEST_OUTPUT_RELPATHS.values())
# Every path this script reads or writes, each checked for a symbolic link at
# every component from the repository root down before anything is read.
TOUCHED_RELPATHS = (SOURCE_RELPATH, SCHEMA_RELPATH, VECTOR_RELPATH, *FIXTURE_KEYS, *CHANNEL_RELPATHS,
                    *WRITTEN_RELPATHS)


def link_problems(root: Path) -> list[str]:
    """One problem per path this script reads or writes that a symbolic link
    stands on the way to, from root down, the last component included."""
    problems = []
    for relpath in TOUCHED_RELPATHS:
        linked = SCHEMA_CHECK.linked_component(root, relpath)
        if linked:
            problems.append(f"{linked} is a symbolic link on the way to {relpath}; every folder from the repository "
                            "root down, and every file this script reads or writes, is plain")
    return problems


def _kind(mode: int) -> str:
    return "a folder" if stat.S_ISDIR(mode) else "a symbolic link" if stat.S_ISLNK(mode) else "not a regular file"


def target_problems(root: Path) -> list[str]:
    """One problem per path --write writes that is there but is not a regular
    file, and per folder on the way to one that is there but is not a folder.
    --write would fail part way through on it, so --check and --write both
    refuse it before anything is written."""
    problems = []
    for relpath in WRITTEN_RELPATHS:
        here = root
        parts = Path(relpath).parts
        for i, part in enumerate(parts):
            here = here / part
            if not os.path.lexists(here):
                break
            mode = os.lstat(here).st_mode
            if i == len(parts) - 1 and not stat.S_ISREG(mode):
                problems.append(f"{relpath} is {_kind(mode)}, not a regular file; --write replaces regular files only, "
                                "so it writes nothing")
            elif i < len(parts) - 1 and not stat.S_ISDIR(mode):
                problems.append(f"{here.relative_to(root).as_posix()} is not a folder, on the way to {relpath}; "
                                "--write writes nothing")
                break
    return problems


def _read_file(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _refusals(root: Path) -> tuple[list[str], Any, str]:
    """(what --check and --write both refuse in the source, data, sha).
    Nothing is read through a symbolic link, and nothing is rendered when the
    source is refused."""
    problems = link_problems(root)
    if problems:
        return problems, None, ""
    problems = target_problems(root)
    if problems:
        return problems, None, ""
    try:
        data, sha = load_constants(root)
    except SourceRefused as exc:
        return [str(exc)], None, ""
    return validate(data, root), data, sha


class TrustTable:
    """A default trust list as one generated file writes it: its exact opening
    line(s), the exact line that closes it (None: the blank line that ends a
    Markdown table), and the exact lines of one entry, which between them
    capture `keyid` and `key`."""

    def __init__(self, opener: tuple[str, ...], closer: str | None, *entry: str) -> None:
        self.opener, self.closer, self.entry = opener, closer, tuple(re.compile(line) for line in entry)


_KEYID_RE, _KEY_RE = "(?P<keyid>[0-9a-f]{16})", "(?P<key>[0-9a-f]{64})"
# Fixed text, never the renderers' own, so the check reads what a renderer
# wrote: a renderer that writes another key into the table, or the table in
# another shape, is refused even when --write and --check run that renderer.
TRUST_TABLES: dict[str, TrustTable] = {
    OUTPUT_RELPATHS["go"]: TrustTable(
        ("var ReleaseKeys = []ReleaseKey{",), "}", rf"\t\{{KeyID: `{_KEYID_RE}`, Ed25519Hex: `{_KEY_RE}`\}},"),
    OUTPUT_RELPATHS["python"]: TrustTable(
        ("RELEASE_KEYS: Final[tuple[dict[str, str], ...]] = (",), ")",
        r"    \{", rf'        "keyid": "{_KEYID_RE}",', rf'        "ed25519_hex": "{_KEY_RE}",', r"    \},"),
    OUTPUT_RELPATHS["ts"]: TrustTable(
        ("export const RELEASE_KEYS = [",), "] as const;", rf'  \{{ keyid: "{_KEYID_RE}", ed25519Hex: "{_KEY_RE}" \}},'),
    OUTPUT_RELPATHS["rust"]: TrustTable(
        ("pub const RELEASE_KEYS: &[ReleaseKey] = &[",), "];",
        rf'    ReleaseKey \{{ keyid: "{_KEYID_RE}", ed25519_hex: "{_KEY_RE}" \}},'),
    GUIDE_RELPATH: TrustTable(
        ("| default trust of the v1 contract (release key)" + " " * 20 + " | key id" + " " * 12 + " |", "| " + "-" * 66 + " | " + "-" * 18 + " |"),
        None, rf"\| `{_KEY_RE}` \| `{_KEYID_RE}` \|"),
}
HEX_RUN = re.compile(r"[0-9a-fA-F]{64,}")
_ALG_RE = "[A-Za-z0-9-]+"  # its value is the read-back's (DECLARED)
_ANY_KEY_RE = "(?P<key>[0-9a-f]{64}|[0-9a-f]{3968})"


class ChannelTable:
    """A generation-2 channel's default trust list as one generated file
    writes it: a TrustTable, or, for an empty list, one exact line."""

    def __init__(self, path: str, empty: str, table: TrustTable, comment: str | None = None) -> None:
        self.path, self.empty, self.table, self.comment = path, empty, table, comment

    def naming_lines(self, keys: list[Any]) -> list[str]:
        """The lines that name the list: Go's comment, and the declaration's first."""
        return [*([self.comment] if self.comment else []), self.table.opener[0] if keys else self.empty]


def _channel_tables(go_name: str, name: str, path: str, channel: str) -> dict[str, ChannelTable]:
    return {
        OUTPUT_RELPATHS["go"]: ChannelTable(path, f"var {go_name} = []TrustEntry{{}}", TrustTable(
            (f"var {go_name} = []TrustEntry{{",), "}",
            rf"\t\{{KeyID: `{_KEYID_RE}`, Algorithm: `{_ALG_RE}`, PublicKeyHex: `{_ANY_KEY_RE}`\}},"),
            f"// {go_name} is the {channel} channel's default trust list, each key of its one algorithm."),
        OUTPUT_RELPATHS["python"]: ChannelTable(path, f"{name}: Final[tuple[dict[str, str], ...]] = ()", TrustTable(
            (f"{name}: Final[tuple[dict[str, str], ...]] = (",), ")",
            r"    \{", rf'        "keyid": "{_KEYID_RE}",', rf'        "algorithm": "{_ALG_RE}",',
            rf'        "public_key_hex": "{_ANY_KEY_RE}",(?:  # noqa: E501)?', r"    \},")),
        OUTPUT_RELPATHS["ts"]: ChannelTable(path, f"export const {name}: readonly TrustEntry[] = [];", TrustTable(
            (f"export const {name}: readonly TrustEntry[] = [",), "];",
            rf'  \{{ keyid: "{_KEYID_RE}", algorithm: "{_ALG_RE}", publicKeyHex: "{_ANY_KEY_RE}" \}},')),
        OUTPUT_RELPATHS["rust"]: ChannelTable(path, f"pub const {name}: &[TrustEntry] = &[];", TrustTable(
            (f"pub const {name}: &[TrustEntry] = &[",), "];",
            rf'    TrustEntry \{{ keyid: "{_KEYID_RE}", algorithm: "{_ALG_RE}", public_key_hex: "{_ANY_KEY_RE}" \}},')),
    }


# In each file, in the order it declares them.
CHANNEL_TABLES: dict[str, tuple[ChannelTable, ...]] = {
    relpath: ((dev, prod) if relpath == OUTPUT_RELPATHS["go"] else (prod, dev))
    for (relpath, dev), prod in zip(_channel_tables("DevV2Keys", "DEV_V2_KEYS", "dev_v2.keys", "development").items(),
                                    _channel_tables("ProdV2Keys", "PROD_V2_KEYS", "prod_v2.keys", "production").values(), strict=True)
}


def _key_names(keys: set[str]) -> list[str]:
    """Keys by their derived key id, so a refusal never prints a whole key."""
    return sorted(key_id(bytes.fromhex(k)) if ANY_CASE_PUBLIC_KEY_HEX.fullmatch(k) else f"a run of {len(k)} hex digits"
                  for k in keys)


def _key_table(lines: list[str], table: TrustTable, keys: list[tuple[str, str]], what: str,
               listed: str) -> tuple[list[str], range | None]:
    """The key table `table` in `lines` against `keys`, the source's (key id,
    key) pairs, which `listed` names: ([] or the one refusal, the indices of
    the lines from its opener to its closer, or None when it cannot be sliced).
    The table runs from its opener, which is there exactly once, to the first
    blank line after it; its closer is that run's last line and is there once;
    the runs of 64 or more hex digits in it, compared in either case, are
    exactly the keys; every other line belongs to one entry of the exact shape;
    and its entries are the keys, in order."""
    n = len(table.opener)
    starts = [i for i in range(len(lines) - n + 1) if tuple(lines[i : i + n]) == table.opener]
    if len(starts) != 1:
        return [f"{what}: its opener {table.opener[0]!r} is there {len(starts)} times, not once"], None
    first = starts[0] + n
    end = next((i for i in range(first, len(lines)) if lines[i] == ""), len(lines))
    body = lines[first:end]
    if table.closer is not None:
        closers = body.count(table.closer)
        if closers != 1 or body[-1:] != [table.closer]:
            return [f"{what}: its closer {table.closer!r} is there {closers} times before the first blank line after "
                    "its opener, not once as that run's last line"], None
        body = body[:-1]
    span = range(starts[0], end)
    found = {run.lower() for run in HEX_RUN.findall("\n".join(body))}
    want = {key.lower() for _, key in keys}
    if found != want:
        return [f"{what} holds the keys whose ids are {_key_names(found)}, not {listed} {_key_names(want)}"], span
    pairs: list[tuple[str, str]] = []
    for i in range(0, len(body), len(table.entry)):
        captured: dict[str, str] = {}
        lines_of_entry = body[i : i + len(table.entry)]
        if len(lines_of_entry) != len(table.entry):
            return [f"{what} ends inside an entry: {_short(lines_of_entry[0])}"], span
        for pattern, line in zip(table.entry, lines_of_entry, strict=True):
            entry = pattern.fullmatch(line)
            if entry is None:
                return [f"{what} holds a line that is not one entry's: {_short(line)}"], span
            captured.update(entry.groupdict())
        pairs.append((captured["keyid"], captured["key"]))
    if pairs != keys:
        return [f"{what}'s entries are not {listed} (key id, key) pairs, in order"], span
    return [], span


def _pairs(keys: Any) -> list[tuple[str, str]]:
    return [(k["keyid"], k["ed25519_hex"]) for k in keys]


def _channel_pairs(data: dict[str, Any], table: ChannelTable) -> list[tuple[str, str]]:
    return [(k["keyid"], k["public_key_hex"]) for k in _member(data, table.path)]


def channel_table(relpath: str, lines: list[str], data: dict[str, Any], table: ChannelTable) -> tuple[list[str], range | None]:
    """One generation-2 channel's default trust list in a generated file
    against the source's: ([] or the one refusal, the lines it is on, or None)."""
    what, keys = f"{relpath}'s default trust table of {table.path}", _channel_pairs(data, table)
    if keys:
        return _key_table(lines, table.table, keys, what, f"{table.path}'")
    places = [i for i, line in enumerate(lines) if line == table.empty]
    if len(places) != 1 or table.table.opener[0] in lines:
        return [f"{what} is not the one line {table.empty!r}: {table.path} is empty"], None
    return [], range(places[0], places[0] + 1)


def trust_table_problems(relpath: str, raw: bytes, release_keys: list[dict[str, Any]]) -> list[str]:
    """relpath's default trust table against trust.release_keys: [] or the one
    refusal (_key_table says what is checked)."""
    what = f"{relpath}'s default trust table"
    try:
        lines = raw.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return [f"{what} cannot be read: the file is not UTF-8"]
    return _key_table(lines, TRUST_TABLES[relpath], _pairs(release_keys), what, "trust.release_keys'")[0]


# Each binding's test-key table, read back the way its default trust table is:
# fixed text, never the renderers' own. test_keys is always trusted_by_default
# false, so each entry spells false.
_GO_TEST_TABLE = TrustTable(
    ("var TestKeys = []TestKey{",), "}",
    rf"\t\{{KeyID: `{_KEYID_RE}`, Ed25519Hex: `{_KEY_RE}`, TrustedByDefault: false\}},")
# Only a test-only output has one, and only there do its lines hold a key: a
# shipped output's every run of hex digits is a release-table entry, its
# header's source sha256 or a known-answer line, and no fixture key is in it.
TEST_TABLES: dict[str, TrustTable] = {
    TEST_OUTPUT_RELPATHS["go"]: _GO_TEST_TABLE,
    TEST_OUTPUT_RELPATHS["go_cmd"]: _GO_TEST_TABLE,
    TEST_OUTPUT_RELPATHS["python"]: TrustTable(
        ("TEST_KEYS: Final[tuple[dict[str, object], ...]] = (",), ")",
        r"    \{", rf'        "keyid": "{_KEYID_RE}",', rf'        "ed25519_hex": "{_KEY_RE}",',
        r'        "trusted_by_default": False,', r"    \},"),
    TEST_OUTPUT_RELPATHS["ts"]: TrustTable(
        ("export const TEST_KEYS = [",), "] as const;",
        rf'  \{{ keyid: "{_KEYID_RE}", ed25519Hex: "{_KEY_RE}", trustedByDefault: false \}},'),
    TEST_OUTPUT_RELPATHS["rust"]: TrustTable(
        ("pub const TEST_KEYS: &[TestKey] = &[",), "];",
        rf'    TestKey \{{ keyid: "{_KEYID_RE}", ed25519_hex: "{_KEY_RE}", trusted_by_default: false \}},'),
}

# Every line of a generated file (of the guide, its generated block) that names
# a default trust list, in either case, exactly and in order: the v1 contract's
# declaration, in Go the comment that names it, and then each generation-2
# channel's the same way (CHANNEL_TABLES). Any other line that
# names it (code that appends to it, rebinds it or copies it, a second table, a
# table in a comment or a string with a live one beside it) is refused.
RELEASE_LIST_NAME = re.compile(r"(?:release|dev_?v2|prod_?v2)_?keys", re.IGNORECASE)
RELEASE_LIST_LINES: dict[str, tuple[str, ...]] = {
    OUTPUT_RELPATHS["go"]: (
        "// ReleaseKeys is the v1 contract's default trust list",
        "var ReleaseKeys = []ReleaseKey{",
    ),
    OUTPUT_RELPATHS["python"]: ("RELEASE_KEYS: Final[tuple[dict[str, str], ...]] = (",),
    OUTPUT_RELPATHS["ts"]: ("export const RELEASE_KEYS = [",),
    OUTPUT_RELPATHS["rust"]: ("pub const RELEASE_KEYS: &[ReleaseKey] = &[",),
    OUTPUT_RELPATHS["go_public"]: (),
    OUTPUT_RELPATHS["python_codes"]: (),
    GUIDE_RELPATH: (),
    **{relpath: () for relpath in TEST_OUTPUT_RELPATHS.values()},
}

# The only places a generated file may hold a run of 64 or more hex digits,
# in either case, besides its default trust table and its test-key table: the
# source's own sha256 on its header line (the line at that index, exactly), and
# the composite's known answer, each value on its own exact line (Python: its
# own parenthesized block of lowercase literals) and equal to its source member,
# signature_algorithms["MLDSA65-Ed25519-SHA512"].known_answer.<member>, and the
# refused Ed25519 keys (REFUSED_KEY_LINES). Any other run is refused, whatever
# it holds.
_CODE_HEADER = "// spec/fetch-v1/constants.json (sha256:{sha}). DO NOT EDIT."
_PY_HEADER = "# Source sha256: {sha}"
HEADER_LINES: dict[str, tuple[int, str]] = {
    OUTPUT_RELPATHS["go"]: (1, _CODE_HEADER),
    OUTPUT_RELPATHS["python"]: (2, _PY_HEADER),
    OUTPUT_RELPATHS["ts"]: (1, _CODE_HEADER),
    OUTPUT_RELPATHS["rust"]: (1, _CODE_HEADER),
    OUTPUT_RELPATHS["go_public"]: (1, _CODE_HEADER),
    OUTPUT_RELPATHS["python_codes"]: (2, _PY_HEADER),
    TEST_OUTPUT_RELPATHS["go"]: (1, _CODE_HEADER),
    TEST_OUTPUT_RELPATHS["go_cmd"]: (1, _CODE_HEADER),
    TEST_OUTPUT_RELPATHS["python"]: (2, _PY_HEADER),
    TEST_OUTPUT_RELPATHS["ts"]: (1, _CODE_HEADER),
    TEST_OUTPUT_RELPATHS["rust"]: (1, _CODE_HEADER),
    # Counted from the block's BEGIN marker.
    GUIDE_RELPATH: (2, "Generated from `spec/fetch-v1/constants.json` (sha256:`{sha}`) by "
                       "`scripts/fetch-v1/gen-constants.py`; do not hand-edit between the markers. Covers this guide's "
                       "§7 and §8, plus a quick reference for the media types, predicate types and default trust key "
                       "introduced in earlier sections."),
}
KNOWN_ANSWER_LINES: dict[str, dict[str, str]] = {
    OUTPUT_RELPATHS["go"]: {
        "public_key_hex": "\tMLDSA65Ed25519SHA512KnownAnswerPublicKeyHex = `{hex}`",
        "message_hex": "\tMLDSA65Ed25519SHA512KnownAnswerMessageHex   = `{hex}`",
        "signature_hex": "\tMLDSA65Ed25519SHA512KnownAnswerSignatureHex = `{hex}`",
        "high_s_hex": "\tMLDSA65Ed25519SHA512KnownAnswerHighSHex     = `{hex}`",
    },
    OUTPUT_RELPATHS["ts"]: {
        "public_key_hex": 'export const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX = "{hex}" as const;',
        "message_hex": 'export const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX = "{hex}" as const;',
        "signature_hex": 'export const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX = "{hex}" as const;',
        "high_s_hex": 'export const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX = "{hex}" as const;',
    },
    OUTPUT_RELPATHS["rust"]: {
        "public_key_hex": 'pub const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX: &str = "{hex}";',
        "message_hex": 'pub const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX: &str = "{hex}";',
        "signature_hex": 'pub const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX: &str = "{hex}";',
        "high_s_hex": 'pub const MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX: &str = "{hex}";',
    },
}
# Python's: this opening line, then one or more lines of one lowercase hex
# literal each, then ")"; the literals joined are the member's value.
KNOWN_ANSWER_BLOCKS: dict[str, dict[str, str]] = {
    OUTPUT_RELPATHS["python"]: {
        "public_key_hex": "MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX: Final[str] = (",
        "message_hex": "MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX: Final[str] = (",
        "signature_hex": "MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX: Final[str] = (",
        "high_s_hex": "MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX: Final[str] = (",
    },
}
# The refused Ed25519 keys (signature_algorithms["Ed25519"].refused_public_keys_hex),
# each alone on its line; that the lines are that list and nothing else is the
# read-back's (DECLARED).
REFUSED_KEY_LINES: dict[str, str] = {
    OUTPUT_RELPATHS["go"]: "\t`{hex}`,",
    OUTPUT_RELPATHS["python"]: '    "{hex}",',
    OUTPUT_RELPATHS["ts"]: '  "{hex}",',
    OUTPUT_RELPATHS["rust"]: '    "{hex}",',
}
_PY_HEX_CHUNK_LINE = re.compile(r'    "([0-9a-f]+)"')
GO_OUTPUTS = (OUTPUT_RELPATHS["go"], OUTPUT_RELPATHS["go_public"], TEST_OUTPUT_RELPATHS["go"],
              TEST_OUTPUT_RELPATHS["go_cmd"])
PYTHON_OUTPUTS = (OUTPUT_RELPATHS["python"], OUTPUT_RELPATHS["python_codes"], TEST_OUTPUT_RELPATHS["python"])
# `func`, then whitespace or comments, then `init`: a package initializer.
GO_INIT = re.compile(r"\bfunc(?:\s|/\*.*?\*/|//[^\n]*\n)+init\b", re.DOTALL)


def _shown(line: str) -> str:
    """A line for a refusal: every run of 64 or more hex digits replaced by its
    length, so a refusal never prints a whole key."""
    return _short(HEX_RUN.sub(lambda m: f"<{len(m.group())} hex digits>", line))


def _hex_run_label(run: str) -> str:
    if len(run) == 64:
        return f"a 64-hex-digit run (key id {_key_names({run})[0]})"
    return f"a {len(run)}-hex-digit run"


def release_name_problems(relpath: str, lines: list[str], offset: int, data: dict[str, Any]) -> list[str]:
    """The lines that name a default trust list, in either case, against
    RELEASE_LIST_LINES[relpath] and the first line of each of its
    CHANNEL_TABLES: [] or the one refusal, naming the lines."""
    want = [*RELEASE_LIST_LINES[relpath],
            *(line for table in CHANNEL_TABLES.get(relpath, ()) for line in table.naming_lines(_channel_pairs(data, table)))]
    have = [(i, line) for i, line in enumerate(lines) if RELEASE_LIST_NAME.search(line)]
    if [line for _, line in have] == want:
        return []
    left, extra = list(want), []
    for i, line in have:
        if line in left:
            left.remove(line)
        else:
            extra.append(i + 1 + offset)
    why = []
    if extra:
        why.append(f"line(s) {extra} are not among them")
    if left:
        why.append(f"{len(left)} of them are not there")
    return [f"{relpath} names the default trust list on lines other than its {len(want)} fixed one(s): "
            f"{'; '.join(why or ['they are in another order'])}"]


def fixture_needles(named: dict[bytes, list[str]]) -> list[tuple[str, str]]:
    """(hex digits, what they are) for every committed fixture key, whatever
    its class: the key, each half of a composite one, and the id of each (the
    first 16 hex of sha256 over it, trust.keyid_algorithm), so a renderer that
    writes only an id is found too."""
    needles: list[tuple[str, str]] = []
    for key, relpaths in named.items():
        files = " and ".join(relpaths)
        needles.append((key.hex(), f"the committed fixture key {files}"))
        needles.append((key_id(key), f"the key id of the committed fixture key {files}"))
    return needles


def published_needles(published: dict[bytes, list[str]]) -> list[tuple[str, str]]:
    """fixture_needles, for the known answer's public key (known_answer_parts)."""
    return [needle for part, names in published.items()
            for needle in ((part.hex(), names[0]), (key_id(part), f"the key id of {names[0]}"))]


def _needle_places(lines: list[str], skip: Any, needles: list[tuple[str, str]]) -> list[tuple[str, int]]:
    """(what, the index of the line its first digit is on) for every place one
    of `needles` is among the hex digits of `lines` read in order, the lines in
    `skip` left out (hex_digits): in either case, inside a longer run, or split
    over literals or over lines."""
    flat, at = hex_digits(lines, skip)
    places = []
    for needle, what in needles:
        start = flat.find(needle)
        while start != -1:
            places.append((what, at[start]))
            start = flat.find(needle, start + 1)
    return places


def fixture_hex_problems(relpath: str, lines: list[str], offset: int, test_span: range | None,
                         named: dict[bytes, list[str]]) -> list[str]:
    """A test-only output: no fixture key, nor a fixture key's id, anywhere
    outside its test-key table (_needle_places). One refusal per place, naming
    the line its first digit is on."""
    return [f"{relpath} holds {what} on line {i + 1 + offset}, outside its test-key table: a generated file writes a "
            "fixture key there only" for what, i in _needle_places(lines, test_span, fixture_needles(named))]


def shipped_key_problems(relpath: str, lines: list[str], offset: int, named: dict[bytes, list[str]]) -> list[str]:
    """A shipped output (SHIPPED_RELPATHS; the guide, its generated block):
    no fixture key of any class, nor its key id, anywhere in it, read as the
    channel files are (every hex digit in order, no line left out). The test
    keys are generated into the test-only outputs instead. One refusal per
    place, naming the line its first digit is on."""
    return [f"{relpath} is a shipped output and holds {what} on line {i + 1 + offset}: a shipped output holds no "
            "fixture key of any class, nor its key id (the test keys are generated into the test-only outputs)"
            for what, i in _needle_places(lines, None, fixture_needles(named))]


def published_key_problems(relpath: str, lines: list[str], offset: int, data: dict[str, Any]) -> list[str]:
    """The known answer's public key is on its own lines of a generated file
    (known_answer_span) and nowhere else: not whole, not by either half, not by
    the id of one, a default trust list included. Anyone can sign for it."""
    return [f"{relpath} holds {what} on line {i + 1 + offset}, outside the known answer's own lines: its private key is "
            "published, so nothing may trust it" for what, i in
            _needle_places(lines, known_answer_span(relpath, lines, data), published_needles(known_answer_parts(data)))]


def go_init_problems(relpath: str, text: str) -> list[str]:
    """A generated Go file declares; it runs nothing at init."""
    return [f"{relpath} declares func init on line {text.count(chr(10), 0, m.start()) + 1}: a generated file declares "
            "constants and runs nothing" for m in GO_INIT.finditer(text)]


_PY_IMPORTS = {("__future__", "annotations"), ("typing", "Final")}
_PY_ANNOTATION_NODES = (ast.Name, ast.Subscript, ast.Tuple, ast.Constant, ast.Load)
_PY_VALUE_NODES = (ast.Constant, ast.Tuple, ast.Dict, ast.Load)


def _py_declaration(stmt: ast.stmt, first: bool) -> bool:
    """The module's docstring, one of its two imports, or `NAME: annotation =
    literal`, the literal made of constants, tuples and dicts only."""
    if first and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
        return True
    if isinstance(stmt, ast.ImportFrom):
        return stmt.level == 0 and len(stmt.names) == 1 and stmt.names[0].asname is None and (
            (stmt.module, stmt.names[0].name) in _PY_IMPORTS)
    if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.simple == 1
            and stmt.value is not None):
        return False
    if not all(isinstance(node, _PY_ANNOTATION_NODES) for node in ast.walk(stmt.annotation)):
        return False
    for node in ast.walk(stmt.value):
        if not isinstance(node, _PY_VALUE_NODES):
            return False
        if isinstance(node, ast.Constant) and type(node.value) not in (str, int, float, bool):
            return False
    return True


def python_declaration_problems(relpath: str, text: str) -> list[str]:
    """A generated Python file binds each name once and holds nothing but its
    docstring, its two imports and declarations of one new constant from
    literals: no later line rebinds a constant, by name or otherwise."""
    try:
        module = ast.parse(text)
    except SyntaxError as exc:
        return [f"{relpath} is not Python: {exc.msg} on line {exc.lineno}"]
    lines = text.split("\n")
    problems: list[str] = []
    bound: dict[str, int] = {}
    for index, stmt in enumerate(module.body):
        names: list[tuple[str, int]] = []
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names.append((node.id, node.lineno))
            elif isinstance(node, ast.alias):
                names.append(((node.asname or node.name).split(".")[0], stmt.lineno))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append((node.name, node.lineno))
        for name, line in names:
            if name in bound:
                problems.append(f"{relpath} binds {name} again on line {line} (line {bound[name]} binds it first): a "
                                "generated constant is bound once")
            else:
                bound[name] = line
        if not _py_declaration(stmt, index == 0):
            problems.append(f"{relpath} holds a statement that is not a declaration of one new constant from literals "
                            f"on line {stmt.lineno}: {_shown(lines[stmt.lineno - 1])}")
    return problems


def python_encoding_problems(relpath: str, raw: bytes) -> list[str]:
    """A generated Python file is read by Python as UTF-8: tokenize's own
    detection on its bytes (a coding cookie on its first two lines, a byte
    order mark) must say exactly utf-8, the encoding every check here reads it
    in. A cookie naming utf-7, say, makes Python read a line every check here
    reads as a comment as code."""
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    except SyntaxError as exc:
        return [f"{relpath} declares a source encoding Python refuses: {exc}"]
    if encoding != "utf-8":
        return [f"{relpath} is read by Python as {encoding!r}, not 'utf-8' (a coding cookie or a byte order mark): "
                "every check here reads it as UTF-8"]
    return []


def _python_block_lines(lines: list[str], opener: str, value: str) -> set[int]:
    """The lines of each block that opens with `opener`, holds one or more
    lowercase hex literals alone on their lines and closes with ")", whose
    literals joined are `value`."""
    claimed: set[int] = set()
    for i, line in enumerate(lines):
        if line != opener:
            continue
        j, chunks = i + 1, []
        while j < len(lines) and (chunk := _PY_HEX_CHUNK_LINE.fullmatch(lines[j])):
            chunks.append(chunk.group(1))
            j += 1
        if chunks and j < len(lines) and lines[j] == ")" and "".join(chunks) == value:
            claimed.update(range(i, j + 1))
    return claimed


def known_answer_span(relpath: str, lines: list[str], data: dict[str, Any]) -> set[int]:
    """The lines of a generated file that hold a member of the composite's
    known answer, each on its own exact line (Python: in its own block)."""
    table = data.get("signature_algorithms")
    entry = table.get(COMPOSITE) if isinstance(table, dict) else None
    answer = entry.get("known_answer") if isinstance(entry, dict) else None
    answer = answer if isinstance(answer, dict) else {}
    claimed: set[int] = set()
    for member, form in KNOWN_ANSWER_LINES.get(relpath, {}).items():
        if isinstance(answer.get(member), str):
            want = form.replace("{hex}", answer[member])
            claimed.update(i for i, line in enumerate(lines) if line == want)
    for member, opener in KNOWN_ANSWER_BLOCKS.get(relpath, {}).items():
        if isinstance(answer.get(member), str):
            claimed.update(_python_block_lines(lines, opener, answer[member]))
    return claimed


def hex_run_problems(relpath: str, lines: list[str], offset: int, spans: tuple[range | None, ...],
                     data: dict[str, Any], sha: str) -> list[str]:
    """Every run of 64 or more hex digits, in either case, is in one of the
    file's key tables, on its header line naming the source's sha256, or on a
    known answer's own line equal to its source member, or is a refused key on a
    line of its own; one refusal per run that is anywhere else. The tables say which by class: a shipped output's
    key table is its default trust table (TRUST_TABLES) and it may hold the
    known answer (KNOWN_ANSWER_LINES, KNOWN_ANSWER_BLOCKS); a test-only
    output's is its test-key table (TEST_TABLES), and nothing else."""
    claimed: set[int] = set()
    for span in spans:
        if span is not None:
            claimed.update(span)
    if relpath in HEADER_LINES:
        at, form = HEADER_LINES[relpath]
        if at < len(lines) and lines[at] == form.replace("{sha}", sha):
            claimed.add(at)
    claimed |= known_answer_span(relpath, lines, data)
    if relpath in REFUSED_KEY_LINES:
        refused = {REFUSED_KEY_LINES[relpath].replace("{hex}", key) for key in SMALL_ORDER_KEYS}
        claimed.update(i for i, line in enumerate(lines) if line in refused)
    return [f"{relpath} holds {_hex_run_label(run)} on line {i + 1 + offset}, outside its key tables, its header's "
            f"source sha256 and its known answer's own lines: {_shown(line)}"
            for i, line in enumerate(lines) if i not in claimed for run in HEX_RUN.findall(line)]


# ------------------------------------------------------------------ every literal, read back
#
# Each generated code file is read as the small subset of its language the
# renderers write: Go, TypeScript and Rust by the tokenizer and readers below,
# Python by ast. Every string is read by the reader of the escaper that wrote
# it (_go_read, _ts_read, _rust_read; Python's own ast.literal_eval), every
# constant it declares must be one DECLARED names for that file, and its value
# must equal the member of the source it is rendered from. These tables are
# written here, beside the renderers and apart from them: a renderer that
# writes another member's value, another environment variable's name, or a
# declaration no table names, is refused even though --write and --check both
# run it. Names are the binding's API, so a table derives an algorithm's or a
# code's constant name with the renderers' own helpers; values never are.


class Unread(ValueError):
    """A generated file holds what the read-back does not read."""


_TOKEN_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_TOKEN_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TOKEN_PUNCT = frozenset("()[]{},:;=&<>|")


def _code_tokens(text: str, language: str) -> list[tuple[str, Any, int]]:
    """(kind, value, line) for each token of a generated Go, TypeScript or
    Rust file: "str" (the value its language's reader reads), "num" (an int,
    or a float when it has a point or an exponent), "id" (an identifier, or in
    Rust a lifetime), "p" (one character of _TOKEN_PUNCT). Spaces and comments
    are dropped; anything else raises Unread."""
    reader = {"go": _go_read, "ts": _ts_read, "rust": _rust_read}[language]
    tokens: list[tuple[str, Any, int]] = []
    i, line, n = 0, 1, len(text)
    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
        elif c in " \t":
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise Unread(f"line {line}: a block comment that does not end")
            line += text.count("\n", i, end)
            i = end + 2
        elif c == '"' or (c == "`" and language == "go"):
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if c == '"' and text[j] == "\\" else 1
            if j >= n:
                raise Unread(f"line {line}: a string literal that does not end")
            try:
                tokens.append(("str", reader(text[i : j + 1]), line))
            except ValueError as exc:
                raise Unread(f"line {line}: {exc}") from None
            line += text.count("\n", i, j)
            i = j + 1
        elif c == "'" and language == "rust" and (m := _TOKEN_IDENT.match(text, i + 1)) and text[m.end():m.end() + 1] != "'":
            tokens.append(("id", "'" + m.group(), line))
            i = m.end()
        elif m := _TOKEN_NUMBER.match(text, i):
            number = m.group()
            tokens.append(("num", float(number) if any(ch in number for ch in ".eE") else int(number), line))
            i = m.end()
        elif m := _TOKEN_IDENT.match(text, i):
            tokens.append(("id", m.group(), line))
            i = m.end()
        elif c in _TOKEN_PUNCT:
            tokens.append(("p", c, line))
            i += 1
        else:
            raise Unread(f"line {line}: {c!r} is not part of what the renderers write")
    return tokens


class _Cursor:
    """A walk over _code_tokens' tokens."""

    def __init__(self, tokens: list[tuple[str, Any, int]]) -> None:
        self.tokens, self.i = tokens, 0

    def peek(self, ahead: int = 0) -> tuple[str, Any, int]:
        at = self.i + ahead
        if at < len(self.tokens):
            return self.tokens[at]
        return ("end", None, self.tokens[-1][2] if self.tokens else 1)

    def done(self) -> bool:
        return self.i >= len(self.tokens)

    def at(self, kind: str, value: Any = None, ahead: int = 0) -> bool:
        token = self.peek(ahead)
        return token[0] == kind and (value is None or token[1] == value)

    def take(self, kind: str, value: Any = None) -> tuple[str, Any, int]:
        token = self.peek()
        if token[0] != kind or (value is not None and token[1] != value):
            raise Unread(f"line {token[2]}: {value if value is not None else kind} where it holds {token[1]!r}")
        self.i += 1
        return token

    def literal(self) -> Any:
        token = self.peek()
        if token[0] in ("str", "num"):
            self.i += 1
            return token[1]
        if token[0] == "id" and token[1] in ("true", "false"):
            self.i += 1
            return token[1] == "true"
        raise Unread(f"line {token[2]}: a literal where it holds {token[1]!r}")

    def items(self, close: str, item: Any) -> list[Any]:
        """item(), separated by commas, a trailing one allowed, up to `close`."""
        out = []
        while not self.at("p", close):
            out.append(item())
            if not self.at("p", close):
                self.take("p", ",")
        self.take("p", close)
        return out

    def fields(self, close: str, value: Any, string_keys: bool = False) -> dict[Any, Any]:
        """`key: value()` pairs, separated by commas, a trailing one allowed, up
        to `close`; a key is an identifier (or a string, with string_keys) and
        is there once."""
        out: dict[Any, Any] = {}

        def field() -> None:
            token = self.peek()
            if string_keys and token[0] == "str":
                key = self.literal()
            else:
                key = self.take("id")[1]
            if key in out:
                raise Unread(f"line {token[2]}: the key {key!r} twice")
            self.take("p", ":")
            out[key] = value()

        self.items(close, field)
        return out

    def skip_type(self, until: str) -> None:
        """A type: identifiers, lifetimes and the punctuation of a type, up to
        `until`, which is left to read. No literal is part of a type."""
        while not self.at("p", until):
            token = self.peek()
            if token[0] == "id" or (token[0] == "p" and token[1] in "&[]<>,|"):
                self.i += 1
            else:
                raise Unread(f"line {token[2]}: {token[1]!r} inside a type")


def _declare(out: dict[str, tuple[Any, int]], name: str, value: Any, line: int) -> None:
    if name in out:
        raise Unread(f"line {line}: {name} is declared twice (line {out[name][1]} first)")
    out[name] = (value, line)


def _go_declarations(text: str) -> dict[str, tuple[Any, int]]:
    """{name: (value, line)} for every constant and variable a generated Go
    file declares: `const ( Name [Type] = literal ... )`, `var Name =
    []T{literal or {Field: literal, ...}, ...}`, `var Name = map[K]V{literal:
    literal, ...}`; and `type Name struct {Field Type ...}` or `type Name Type`,
    which declare no value. Anything else raises Unread."""
    c = _Cursor(_code_tokens(text, "go"))
    c.take("id", "package")
    c.take("id")
    out: dict[str, tuple[Any, int]] = {}
    while not c.done():
        keyword = c.take("id")
        if keyword[1] == "const":
            c.take("p", "(")
            while not c.at("p", ")"):
                name = c.take("id")
                if c.at("id"):
                    c.take("id")
                c.take("p", "=")
                _declare(out, name[1], c.literal(), name[2])
            c.take("p", ")")
        elif keyword[1] == "var":
            name = c.take("id")
            c.take("p", "=")
            if c.at("id", "map"):
                c.take("id", "map")
                c.take("p", "[")
                c.take("id")
                c.take("p", "]")
                c.take("id")
                c.take("p", "{")
                _declare(out, name[1], c.fields("}", c.literal, string_keys=True), name[2])
            else:
                c.take("p", "[")
                c.take("p", "]")
                c.take("id")
                c.take("p", "{")

                def element() -> Any:
                    if c.at("p", "{"):
                        c.take("p", "{")
                        return c.fields("}", c.literal)
                    return c.literal()

                _declare(out, name[1], c.items("}", element), name[2])
        elif keyword[1] == "type":
            c.take("id")
            if c.at("id", "struct"):
                c.take("id", "struct")
                c.take("p", "{")
                while not c.at("p", "}"):
                    c.take("id")
                    c.take("id")
                c.take("p", "}")
            else:
                c.take("id")
        else:
            raise Unread(f"line {keyword[2]}: {keyword[1]!r} is not a declaration the renderers write")
    return out


def _ts_value(c: _Cursor) -> Any:
    if c.at("p", "["):
        c.take("p", "[")
        return c.items("]", lambda: _ts_value(c))
    if c.at("p", "{"):
        c.take("p", "{")
        return c.fields("}", lambda: _ts_value(c), string_keys=True)
    return c.literal()


def _ts_declarations(text: str) -> dict[str, tuple[Any, int]]:
    """{name: (value, line)} for every `export const NAME[: Type] = value [as
    const | satisfies Type];` (a value: a literal, an array of values, an
    object of `key: value`) and every `export type Name = | "a" | "b";` (its
    value: the strings, in order); and `export interface Name { readonly field:
    Type; ... }`, which declares no value. Anything else raises Unread."""
    c = _Cursor(_code_tokens(text, "ts"))
    out: dict[str, tuple[Any, int]] = {}
    while not c.done():
        c.take("id", "export")
        keyword = c.take("id")
        name = c.take("id")
        if keyword[1] == "interface":
            c.take("p", "{")
            while not c.at("p", "}"):
                c.take("id", "readonly")
                c.take("id")
                c.take("p", ":")
                c.take("id")
                c.take("p", ";")
            c.take("p", "}")
            continue
        if keyword[1] == "const":
            if c.at("p", ":"):
                c.take("p", ":")
                c.skip_type("=")
            c.take("p", "=")
            value = _ts_value(c)
            if c.at("id", "as"):
                c.take("id", "as")
                c.take("id", "const")
            elif c.at("id", "satisfies"):
                c.take("id", "satisfies")
                c.take("id")
        elif keyword[1] == "type":
            c.take("p", "=")
            value = []
            if c.at("p", "|"):
                c.take("p", "|")
            value.append(c.take("str")[1])
            while c.at("p", "|"):
                c.take("p", "|")
                value.append(c.take("str")[1])
        else:
            raise Unread(f"line {keyword[2]}: {keyword[1]!r} is not a declaration the renderers write")
        c.take("p", ";")
        _declare(out, name[1], value, name[2])
    return out


def _rust_value(c: _Cursor) -> Any:
    if c.at("p", "&"):
        c.take("p", "&")
        c.take("p", "[")
        return c.items("]", lambda: _rust_value(c))
    if c.at("id") and c.at("p", "{", ahead=1):
        c.take("id")
        c.take("p", "{")
        return c.fields("}", lambda: _rust_value(c))
    return c.literal()


def _rust_declarations(text: str) -> dict[str, tuple[Any, int]]:
    """{name: (value, line)} for every `pub const NAME: Type = value;` (a
    value: a literal, `&[value, ...]`, or `Struct { field: value, ... }`),
    inside `pub mod name { ... }` named `name::NAME`; and `pub struct Name {
    pub field: Type, ... }`, which declares no value. Anything else raises
    Unread."""
    c = _Cursor(_code_tokens(text, "rust"))
    out: dict[str, tuple[Any, int]] = {}

    def items(prefix: str, inside: bool) -> None:
        while not (c.done() or (inside and c.at("p", "}"))):
            c.take("id", "pub")
            keyword = c.take("id")
            name = c.take("id")
            if keyword[1] == "const":
                c.take("p", ":")
                c.skip_type("=")
                c.take("p", "=")
                value = _rust_value(c)
                c.take("p", ";")
                _declare(out, prefix + name[1], value, name[2])
            elif keyword[1] == "struct":
                c.take("p", "{")
                while not c.at("p", "}"):
                    c.take("id", "pub")
                    c.take("id")
                    c.take("p", ":")
                    c.skip_type(",")
                    c.take("p", ",")
                c.take("p", "}")
            elif keyword[1] == "mod":
                c.take("p", "{")
                items(f"{prefix}{name[1]}::", True)
                c.take("p", "}")
            else:
                raise Unread(f"line {keyword[2]}: {keyword[1]!r} is not a declaration the renderers write")

    items("", False)
    return out


def _rust_test_link_at(lines: list[str]) -> list[int]:
    """The index of the first line of each place RUST_TEST_LINK's lines stand
    together, in order."""
    n = len(RUST_TEST_LINK)
    return [i for i in range(len(lines) - n + 1) if tuple(lines[i : i + n]) == RUST_TEST_LINK]


def _rust_shipped_declarations(text: str) -> dict[str, tuple[Any, int]]:
    """constants.rs read as _rust_declarations reads it, but for the first
    place RUST_TEST_LINK's lines stand together, which declare no value and
    are blanked (so every other line keeps its number). A second copy, or any
    other attribute, is read and raises Unread."""
    lines = text.split("\n")
    places = _rust_test_link_at(lines)
    if places:
        at = places[0]
        lines[at : at + len(RUST_TEST_LINK)] = [""] * len(RUST_TEST_LINK)
    return _rust_declarations("\n".join(lines))


def rust_test_link_problems(relpath: str, lines: list[str]) -> list[str]:
    """constants.rs reaches its test-only key table exactly once, by
    RUST_TEST_LINK's fixed lines (under cfg(test) alone, by that path): [] or
    the one refusal."""
    places = _rust_test_link_at(lines)
    if len(places) == 1:
        return []
    return [f"{relpath} holds the cfg(test) link to {TEST_OUTPUT_RELPATHS['rust']} (RUST_TEST_LINK's "
            f"{len(RUST_TEST_LINK)} lines, together, in order) {len(places)} times, not once"]


def _python_declarations(text: str) -> dict[str, tuple[Any, int]]:
    """{name: (value, line)} for every `NAME: annotation = literal` of a
    generated Python file, read by ast.literal_eval; the other statements are
    python_declaration_problems' to refuse."""
    try:
        module = ast.parse(text)
    except SyntaxError as exc:
        raise Unread(f"it is not Python: {exc.msg} on line {exc.lineno}") from None
    out: dict[str, tuple[Any, int]] = {}
    for stmt in module.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            try:
                value = ast.literal_eval(stmt.value)
            except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
                raise Unread(f"line {stmt.lineno}: {stmt.target.id} is not a literal: {exc}") from None
            _declare(out, stmt.target.id, value, stmt.lineno)
    return out


def _plain(value: Any) -> Any:
    """A read-back value with tuples as lists, for comparison."""
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _same(a: Any, b: Any) -> bool:
    """Equal, of the same type at every level (True is not 1, 1 is not 1.0),
    and an object's keys in the same order."""
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return list(a) == list(b) and all(_same(a[k], b[k]) for k in a)
    return a == b


def _value_shown(value: Any) -> str:
    """A value for a refusal: every run of 64 or more hex digits replaced by its
    length, so a refusal never prints a whole key, and shortened."""
    text = HEX_RUN.sub(lambda m: f"<{len(m.group())} hex digits>", repr(value))
    return text if len(text) <= 120 else f"{text[:100]}… ({len(text)} characters)"


def _member(data: dict[str, Any], path: str) -> Any:
    node: Any = data
    for part in path.split("."):
        node = node[part]
    return node


# (source member, Go name, the Python, TypeScript and Rust name, float): every
# scalar and list of scalars each binding renders under its own name. With
# float, every binding writes the member as a float.
SCALARS: tuple[tuple[str, str, str, bool], ...] = (
    ("schema", "SchemaVersion", "SCHEMA_VERSION", False),
    ("abi_generation", "ABIGeneration", "ABI_GENERATION", False),
    ("registry.env_bases", "EnvBasesName", "ENV_BASES_NAME", False),
    ("registry.base_separator", "BaseSeparator", "BASE_SEPARATOR", False),
    ("registry.fixtures_repository_suffix", "FixturesRepoSuffix", "FIXTURES_REPO_SUFFIX", False),
    ("registry.default_bases", "DefaultBases", "DEFAULT_BASES", False),
    ("registry.allowed_schemes", "AllowedSchemes", "ALLOWED_SCHEMES", False),
    ("env.cache", "EnvCacheName", "ENV_CACHE_NAME", False),
    ("env.token", "EnvTokenName", "ENV_TOKEN_NAME", False),
    ("env.trusted_keys", "EnvTrustedKeysName", "ENV_TRUSTED_KEYS_NAME", False),
    ("env.allow_unsigned", "EnvAllowUnsignedName", "ENV_ALLOW_UNSIGNED_NAME", False),
    ("env.autofetch", "EnvAutofetchName", "ENV_AUTOFETCH_NAME", False),
    ("env.target", "EnvTargetName", "ENV_TARGET_NAME", False),
    ("env.strict_cache", "EnvCacheStrictName", "ENV_CACHE_STRICT_NAME", False),
    ("env.retired", "EnvRetired", "ENV_RETIRED", False),
    ("spelling.regex", "SpellingRegex", "SPELLING_REGEX", False),
    ("spelling.refuse_hint_regex", "SpellingRefuseHintRegex", "SPELLING_REFUSE_HINT_REGEX", False),
    ("media_types.index", "MediaTypeIndex", "MEDIA_TYPE_INDEX", False),
    ("media_types.manifest", "MediaTypeManifest", "MEDIA_TYPE_MANIFEST", False),
    ("media_types.empty_config", "MediaTypeEmptyConfig", "MEDIA_TYPE_EMPTY_CONFIG", False),
    ("media_types.config", "MediaTypeConfig", "MEDIA_TYPE_CONFIG", False),
    ("media_types.layer", "MediaTypeLayer", "MEDIA_TYPE_LAYER", False),
    ("media_types.bundle", "MediaTypeBundle", "MEDIA_TYPE_BUNDLE", False),
    ("media_types.artifact_type", "ArtifactType", "ARTIFACT_TYPE", False),
    ("media_types.goldens_artifact_type", "GoldensArtifactType", "GOLDENS_ARTIFACT_TYPE", False),
    ("media_types.fixtures_artifact_type", "FixturesArtifactType", "FIXTURES_ARTIFACT_TYPE", False),
    ("media_types.channel_artifact_type", "ChannelArtifactType", "CHANNEL_ARTIFACT_TYPE", False),
    ("media_types.revocation_artifact_type", "RevocationArtifactType", "REVOCATION_ARTIFACT_TYPE", False),
    ("dsse.payload_type", "DSSEPayloadType", "DSSE_PAYLOAD_TYPE", False),
    ("dsse.max_signatures", "DSSEMaxSignatures", "DSSE_MAX_SIGNATURES", False),
    ("statement_type", "StatementType", "STATEMENT_TYPE", False),
    ("predicate_types.artifact", "PredicateTypeArtifact", "PREDICATE_TYPE_ARTIFACT", False),
    ("predicate_types.goldens", "PredicateTypeGoldens", "PREDICATE_TYPE_GOLDENS", False),
    ("predicate_types.fixtures", "PredicateTypeFixtures", "PREDICATE_TYPE_FIXTURES", False),
    ("predicate_types.channel", "PredicateTypeChannel", "PREDICATE_TYPE_CHANNEL", False),
    ("predicate_types.revocation", "PredicateTypeRevocation", "PREDICATE_TYPE_REVOCATION", False),
    ("trust.signature_algorithm", "TrustSignatureAlgorithm", "TRUST_SIGNATURE_ALGORITHM", False),
    ("trust.keyid_algorithm", "KeyIDAlgorithm", "KEYID_ALGORITHM", False),
    ("retry.attempts", "RetryAttempts", "RETRY_ATTEMPTS", False),
    ("retry.first_wait_s", "RetryFirstWaitSeconds", "RETRY_FIRST_WAIT_S", True),
    ("retry.multiplier", "RetryMultiplier", "RETRY_MULTIPLIER", True),
    ("retry.retry_statuses", "RetryStatuses", "RETRY_STATUSES", False),
    ("retry.retry_after_statuses", "RetryAfterStatuses", "RETRY_AFTER_STATUSES", False),
    ("retry.retry_after_over_budget", "RetryAfterOverBudget", "RETRY_AFTER_OVER_BUDGET", False),
    ("retry.digest_404", "Digest404Policy", "DIGEST_404_POLICY", False),
    ("retry.tag_404", "Tag404Policy", "TAG_404_POLICY", False),
    ("retry.retired_statuses", "RetiredStatuses", "RETIRED_STATUSES", False),
    ("retry.transport_classes.retried", "RetriedTransportClasses", "RETRIED_TRANSPORT_CLASSES", False),
    ("retry.transport_classes.not_retried", "NotRetriedTransportClasses", "NOT_RETRIED_TRANSPORT_CLASSES", False),
    ("retry.dns_wait_s", "DNSWaitSeconds", "DNS_WAIT_S", True),
    ("retry.dns_total_s", "DNSTotalSeconds", "DNS_TOTAL_S", True),
    ("timeouts.connect_s", "ConnectTimeoutSeconds", "CONNECT_TIMEOUT_S", True),
    ("timeouts.idle_read_s", "IdleReadTimeoutSeconds", "IDLE_READ_TIMEOUT_S", True),
    ("timeouts.revocation_check_s", "RevocationCheckSeconds", "REVOCATION_CHECK_S", True),
    ("timeouts.revocation_retry_s", "RevocationRetrySeconds", "REVOCATION_RETRY_S", True),
    ("limits.manifest_bytes", "ManifestMaxBytes", "MANIFEST_MAX_BYTES", False),
    ("limits.bundle_bytes", "BundleMaxBytes", "BUNDLE_MAX_BYTES", False),
    ("limits.tags_list_bytes", "TagsListMaxBytes", "TAGS_LIST_MAX_BYTES", False),
    ("limits.layout_index_bytes", "LayoutIndexMaxBytes", "LAYOUT_INDEX_MAX_BYTES", False),
    ("limits.max_referrers", "MaxReferrers", "MAX_REFERRERS", False),
    ("limits.max_redirects", "MaxRedirects", "MAX_REDIRECTS", False),
    ("limits.max_unpacked_bytes", "MaxUnpackedBytes", "MAX_UNPACKED_BYTES", False),
    ("limits.zstd_window_log_max", "ZstdWindowLogMax", "ZSTD_WINDOW_LOG_MAX", False),
    ("limits.retired_body_bytes", "RetiredBodyMaxBytes", "RETIRED_BODY_MAX_BYTES", False),
    ("limits.retired_message_code_points", "RetiredMessageMaxCodePoints", "RETIRED_MESSAGE_MAX_CODE_POINTS", False),
    ("limits.gone_field_bytes", "GoneFieldMaxBytes", "GONE_FIELD_MAX_BYTES", False),
    ("limits.gone_advisories", "GoneAdvisoriesMax", "GONE_ADVISORIES_MAX", False),
    ("limits.anonymous_token_bytes", "AnonymousTokenMaxBytes", "ANONYMOUS_TOKEN_MAX_BYTES", False),
    ("limits.goldens_bytes", "GoldensMaxBytes", "GOLDENS_MAX_BYTES", False),
    ("cache.root_template", "CacheRootTemplate", "CACHE_ROOT_TEMPLATE", False),
    ("cache.system_dirs", "SystemCacheDirs", "SYSTEM_CACHE_DIRS", False),
    ("cache.unpacked_dir", "CacheUnpackedDir", "CACHE_UNPACKED_DIR", False),
    ("cache.verified_record", "CacheVerifiedRecord", "CACHE_VERIFIED_RECORD", False),
    ("cache.revocation_record", "CacheRevocationRecord", "CACHE_REVOCATION_RECORD", False),
    ("cache.annotation_prefix", "CacheAnnotationPrefix", "CACHE_ANNOTATION_PREFIX", False),
    ("prod_v2.name", "ProdV2Name", "PROD_V2_NAME", False),
    ("prod_v2.abi_generation", "ProdV2ABIGeneration", "PROD_V2_ABI_GENERATION", False),
    ("prod_v2.record_schema", "ProdV2RecordSchema", "PROD_V2_RECORD_SCHEMA", False),
    ("prod_v2.cache_leaf", "ProdV2CacheDir", "PROD_V2_CACHE_DIR", False),
    ("prod_v2.default_bases", "ProdV2Bases", "PROD_V2_BASES", False),
    ("prod_v2.system_dirs", "ProdV2SystemDirs", "PROD_V2_SYSTEM_DIRS", False),
    ("prod_v2.signature_algorithm", "ProdV2SignatureAlgorithm", "PROD_V2_SIGNATURE_ALGORITHM", False),
    ("dev_v2.signature_algorithm", "DevV2SignatureAlgorithm", "DEV_V2_SIGNATURE_ALGORITHM", False),
    ("trusted_keys_file.schema", "TrustedKeysFileSchema", "TRUSTED_KEYS_FILE_SCHEMA", False),
    ("trusted_keys_file.max_bytes", "TrustedKeysFileMaxBytes", "TRUSTED_KEYS_FILE_MAX_BYTES", False),
    ("lock.schema", "LockSchema", "LOCK_SCHEMA", False),
    ("lock.default_file", "LockDefaultFile", "LOCK_DEFAULT_FILE", False),
    ("autofetch.unpublished_memo_s", "AutofetchUnpublishedMemoSeconds", "AUTOFETCH_UNPUBLISHED_MEMO_S", True),
)

# Each table's fields, per binding, in the order each entry writes them, beside
# the source member's own: (Go, Python, TypeScript, Rust).
_TRUST_ENTRY_FIELDS = (("keyid", "KeyID", "keyid", "keyid", "keyid"),
                       ("algorithm", "Algorithm", "algorithm", "algorithm", "algorithm"),
                       ("public_key_hex", "PublicKeyHex", "public_key_hex", "publicKeyHex", "public_key_hex"))
TABLE_FIELDS: dict[str, tuple[tuple[str, str, str, str, str], ...]] = {
    "dev_v2.keys": _TRUST_ENTRY_FIELDS,
    "prod_v2.keys": _TRUST_ENTRY_FIELDS,
    "platforms": (("key", "Key", "key", "key", "key"), ("os", "OS", "os", "os", "os"),
                  ("architecture", "Architecture", "architecture", "architecture", "architecture")),
    "trust.release_keys": (("keyid", "KeyID", "keyid", "keyid", "keyid"),
                           ("ed25519_hex", "Ed25519Hex", "ed25519_hex", "ed25519Hex", "ed25519_hex")),
}
# The test-key table's, declared by the test-only outputs alone (DECLARED).
TEST_TABLE_FIELDS: dict[str, tuple[tuple[str, str, str, str, str], ...]] = {
    "test_keys": (("keyid", "KeyID", "keyid", "keyid", "keyid"),
                  ("ed25519_hex", "Ed25519Hex", "ed25519_hex", "ed25519Hex", "ed25519_hex"),
                  ("trusted_by_default", "TrustedByDefault", "trusted_by_default", "trustedByDefault",
                   "trusted_by_default")),
}
TABLE_NAMES: dict[str, tuple[str, str]] = {
    "platforms": ("Platforms", "PLATFORMS"),
    "trust.release_keys": ("ReleaseKeys", "RELEASE_KEYS"),
    "dev_v2.keys": ("DevV2Keys", "DEV_V2_KEYS"),
    "prod_v2.keys": ("ProdV2Keys", "PROD_V2_KEYS"),
    "test_keys": ("TestKeys", "TEST_KEYS"),
}
_LANGUAGES = ("go", "python", "ts", "rust")


def _declared_bindings(data: dict[str, Any], language: str) -> dict[str, tuple[str, Any]]:
    """{name: (the source member, the value)} for every constant the fetch
    layer's generated file in `language` declares."""
    upper = language != "go"
    column = _LANGUAGES.index(language) + 1
    want: dict[str, tuple[str, Any]] = {}
    for path, go_name, name, as_float in SCALARS:
        value = _member(data, path)
        want[name if upper else go_name] = (path, float(value) if as_float else value)
    want.update(_declared_tables(data, language, TABLE_FIELDS))
    table = data["signature_algorithms"]
    for algorithm, entry in table.items():
        where = f"signature_algorithms.{algorithm}"
        if upper:
            want[f"SIGNATURE_ALGORITHM_{sigalg_upper(algorithm)}"] = (f"{where} (its name)", algorithm)
        else:
            want[f"SignatureAlgorithm{sigalg_go(algorithm)}"] = (f"{where} (its name)", algorithm)
        for member, value in entry.items():
            if member == "known_answer":
                for part, hex_value in value.items():
                    name = (f"{sigalg_upper(algorithm)}_KNOWN_ANSWER_{part.upper()}" if upper
                            else f"{sigalg_go(algorithm)}{_GO_KNOWN_ANSWER_MEMBER[part]}")
                    want[name] = (f"{where}.known_answer.{part}", hex_value)
            else:
                name = f"{sigalg_upper(algorithm)}_{member.upper()}" if upper else f"{sigalg_go(algorithm)}{_GO_SIGALG_MEMBER[member]}"
                want[name] = (f"{where}.{member}", value)
    sizes = {"go": ("Name", "PublicKeyBytes", "SignatureBytes"), "python": ("name", "public_key_bytes", "signature_bytes"),
             "ts": ("name", "publicKeyBytes", "signatureBytes"), "rust": ("name", "public_key_bytes", "signature_bytes")}
    n, pk, sig = sizes[language]
    want["SIGNATURE_ALGORITHMS" if upper else "SignatureAlgorithms"] = (
        "signature_algorithms", [{n: a, pk: e["public_key_bytes"], sig: e["signature_bytes"]} for a, e in table.items()])
    if language == "ts":
        want["SignatureAlgorithmName"] = ("signature_algorithms (the names)", list(table))
    for member, text in data["texts"].items():
        want[text_upper(member) if upper else text_go(member)] = (f"texts.{member}", text)
    errors = data["errors"]
    if language == "rust":
        want["ERROR_EXIT_CODES"] = ("errors", [{"code": code, "exit_code": status} for code, status in errors.items()])
    else:
        want["ERROR_EXIT_CODES" if upper else "ErrorExitCodes"] = ("errors", dict(errors))
    if language != "python":
        want.update(_declared_codes(data, language))
    if language == "ts":
        want["ErrorCode"] = ("errors (the codes)", list(errors))
    return want


def _declared_tables(data: dict[str, Any], language: str, tables: dict[str, Any]) -> dict[str, tuple[str, Any]]:
    """{name: (the source member, the rows)} for each table of `tables`, as
    the file in `language` declares it."""
    upper = language != "go"
    column = _LANGUAGES.index(language) + 1
    return {TABLE_NAMES[path][1 if upper else 0]: (path, [{field[column]: entry[field[0]] for field in fields}
                                                          for entry in (ed25519_test_keys(data) if path == "test_keys"
                                                                        else _member(data, path))])
            for path, fields in tables.items()}


def _declared_test_keys(data: dict[str, Any], language: str) -> dict[str, tuple[str, Any]]:
    """{name: (member, rows)} for a test-only output: its test-key table, and
    nothing else."""
    return _declared_tables(data, language, TEST_TABLE_FIELDS)


def _declared_codes(data: dict[str, Any], language: str) -> dict[str, tuple[str, Any]]:
    """{name: (the member, the code)} for each error code's own constant."""
    name = {"go": lambda code: f"Code{code_pascal(code)}", "python": lambda code: f"CODE_{code_suffix(code)}",
            "ts": lambda code: f"CODE_{code_suffix(code)}", "rust": lambda code: f"code::{code_suffix(code)}"}[language]
    return {name(code): (f"errors.{code} (its name)", code) for code in data["errors"]}


DECLARED: dict[str, tuple[Any, Any]] = {
    # relpath: (the reader, {name: (member, value)} from the source)
    OUTPUT_RELPATHS["go"]: (_go_declarations, lambda data: _declared_bindings(data, "go")),
    OUTPUT_RELPATHS["python"]: (_python_declarations, lambda data: _declared_bindings(data, "python")),
    OUTPUT_RELPATHS["ts"]: (_ts_declarations, lambda data: _declared_bindings(data, "ts")),
    OUTPUT_RELPATHS["rust"]: (_rust_shipped_declarations, lambda data: _declared_bindings(data, "rust")),
    OUTPUT_RELPATHS["go_public"]: (_go_declarations, lambda data: _declared_codes(data, "go")),
    OUTPUT_RELPATHS["python_codes"]: (_python_declarations, lambda data: _declared_codes(data, "python")),
    # The test keys (`test_keys`), in the test-only outputs and nowhere else:
    # each declares its test-key table and nothing more.
    TEST_OUTPUT_RELPATHS["go"]: (_go_declarations, lambda data: _declared_test_keys(data, "go")),
    TEST_OUTPUT_RELPATHS["go_cmd"]: (_go_declarations, lambda data: _declared_test_keys(data, "go")),
    TEST_OUTPUT_RELPATHS["python"]: (_python_declarations, lambda data: _declared_test_keys(data, "python")),
    TEST_OUTPUT_RELPATHS["ts"]: (_ts_declarations, lambda data: _declared_test_keys(data, "ts")),
    TEST_OUTPUT_RELPATHS["rust"]: (_rust_declarations, lambda data: _declared_test_keys(data, "rust")),
}


def declared_value_problems(relpath: str, text: str, data: dict[str, Any]) -> list[str]:
    """relpath read back as the subset of its language the renderers write:
    every constant it declares is one DECLARED names for it, each is there,
    and each one's value equals the member of the source it is rendered from.
    [] or one refusal per constant."""
    reader, wanted = DECLARED[relpath]
    try:
        have = reader(text)
    except Unread as exc:
        return [f"{relpath} cannot be read back as the code the renderers write: {exc}"]
    want = wanted(data)
    problems = []
    for name, (value, line) in have.items():
        if name not in want:
            problems.append(f"{relpath}'s {name}, on line {line}, is a constant no member of the source is rendered "
                            "as: the read-back table (DECLARED) does not name it")
        elif not _same(_plain(value), want[name][1]):
            problems.append(f"{relpath}'s {name}, on line {line}, reads back as {_value_shown(value)}, not "
                            f"{want[name][0]}: {_value_shown(want[name][1])}, the member it is rendered from")
    problems += [f"{relpath} does not declare {name} ({path})" for name, (path, _) in want.items() if name not in have]
    return problems


def output_problems(relpath: str, raw: bytes, data: dict[str, Any], sha: str, named: dict[bytes, list[str]]) -> list[str]:
    """A generated file read back for what a renderer could add outside the
    tables the trust table check reads (for the guide, its generated block):
    only the fixed lines name the default trust list; Go runs nothing at init
    and Python binds each constant once from literals; and every run of 64 or
    more hex digits is where one may be. By its class: a shipped output
    (SHIPPED_RELPATHS) holds no fixture key of any class, nor its key id,
    anywhere (shipped_key_problems), and constants.rs reaches the test keys by
    RUST_TEST_LINK alone; a test-only output (TEST_ONLY_RELPATHS) holds its
    header line, its test-key table, exactly test_keys, and nothing else: it
    declares that table alone (DECLARED), no fixture key or key id is outside
    it, and no other run of hex digits is in it."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return [f"{relpath} cannot be read back: it is not UTF-8"]
    lines, offset = text.split("\n"), 0
    if relpath == GUIDE_RELPATH:
        begin = [i for i, line in enumerate(lines) if GUIDE_BEGIN in line]
        end = [i for i, line in enumerate(lines) if GUIDE_END in line]
        if len(begin) != 1 or len(end) != 1 or end[0] < begin[0]:
            return []  # GUIDE_PROBLEM says so
        offset, lines = begin[0], lines[begin[0] : end[0] + 1]
    problems: list[str] = []
    release_span = test_span = None
    if relpath in TRUST_TABLES:
        release_span = _key_table(lines, TRUST_TABLES[relpath], _pairs(data["trust"]["release_keys"]), "", "")[1]
    if relpath in TEST_TABLES:
        found, test_span = _key_table(lines, TEST_TABLES[relpath], _pairs(ed25519_test_keys(data)),
                                      f"{relpath}'s test-key table", "test_keys'")
        problems += found
    channel_spans = []
    for table in CHANNEL_TABLES.get(relpath, ()):
        found, span = channel_table(relpath, lines, data, table)
        problems += found
        channel_spans.append(span)
    problems += release_name_problems(relpath, lines, offset, data)
    if relpath in TEST_ONLY_RELPATHS:
        problems += fixture_hex_problems(relpath, lines, offset, test_span, named)
    else:
        problems += shipped_key_problems(relpath, lines, offset, named)
    problems += published_key_problems(relpath, lines, offset, data)
    if relpath == OUTPUT_RELPATHS["rust"]:
        problems += rust_test_link_problems(relpath, lines)
    if relpath in GO_OUTPUTS:
        problems += go_init_problems(relpath, text)
    if relpath in PYTHON_OUTPUTS:
        problems += python_encoding_problems(relpath, raw)
        problems += python_declaration_problems(relpath, text)
    if relpath in DECLARED:
        problems += declared_value_problems(relpath, text, data)
    problems += hex_run_problems(relpath, lines, offset, (release_span, *channel_spans, test_span), data, sha)
    return problems


def tree_problems(data: dict[str, Any], sha: str, read: Any, fixture: dict[str, bytes]) -> list[str]:
    """Every way the tree that read(relpath) -> bytes or None gives disagrees
    with regenerating from `data`, byte for byte, or holds what no generated
    file may hold: what --check refuses once the source passes. --write runs it
    on the tree it is about to write, first. `fixture` is the committed fixture
    keys, as read_fixture_keys reads them."""
    problems: list[str] = []
    rendered = render_all(data, sha)
    for relpath, text in rendered.items():
        have = read(relpath)
        if have is None:
            problems.append(f"{relpath} does not exist; run --write")
        elif have != text.encode("utf-8"):
            problems.append(f"{relpath} disagrees with a fresh regeneration; run --write")
    guide = read(GUIDE_RELPATH)
    text = _guide_text(guide)
    new_guide = None if text is None else guide_text_with_block(text, render_guide_block(data, sha))
    if new_guide is None:
        problems.append(GUIDE_PROBLEM)
    elif guide != new_guide.encode("utf-8"):
        problems.append(f"{GUIDE_RELPATH}'s generated block disagrees with a fresh regeneration; run --write")
    # The renderers themselves, not only the source: each default trust table
    # a generated file carries holds exactly the source's release keys, read
    # back from the bytes, so a renderer that writes a test key there is
    # refused by --write and by --check even though both run that renderer.
    for relpath in TRUST_TABLES:
        have = read(relpath)
        if have is not None:
            problems += trust_table_problems(relpath, have, data["trust"]["release_keys"])
    # And what a renderer could write outside those tables.
    named = fixture_keys_by_key(fixture)
    for relpath in (*rendered, GUIDE_RELPATH):
        have = read(relpath)
        if have is not None:
            problems += output_problems(relpath, have, data, sha, named)
    return problems


def check_tree(root: Path) -> list[str]:
    """Every way root's generated outputs disagree with regenerating from
    root's own spec/fetch-v1/constants.json, byte for byte, or hold what no
    generated file may hold. [] means everything agrees."""
    problems, data, sha = _refusals(root)
    if problems:
        return problems
    fixture, _ = read_fixture_keys(root)
    return tree_problems(data, sha, lambda relpath: _read_file(root / relpath), fixture)


WRITE_WOULD_FAIL = "--write would leave a tree that --check refuses, so it wrote nothing: "


def _write_temporary(fd: int, raw: bytes) -> None:
    """Write `raw` to the open temporary file `fd` and close it. The selftest
    replaces it to plant a write that fails or is interrupted."""
    with os.fdopen(fd, "wb") as out:
        out.write(raw)


# Every temporary file --write makes is named .<the file's name>.<random>.gen-constants,
# beside the file it becomes.
TEMPORARY_SUFFIX = ".gen-constants"


def _make_folders(root: Path, relpath: str, made: list[Path]) -> None:
    """Make every folder on the way to root/<relpath> that is not there, from
    root down, appending each to `made` BEFORE it is made: an interrupt as a
    folder is made still finds it recorded. A folder os.mkdir failed to make
    is taken off again."""
    here = root
    for part in Path(relpath).parent.parts:
        here = here / part
        if not os.path.lexists(here):
            made.append(here)
            try:
                os.mkdir(here)
            except OSError:
                made.pop()
                raise


def _is_temporary_of(name: str, relpath: str) -> bool:
    """Whether a file name beside relpath is one of this script's temporary
    files for it (TEMPORARY_SUFFIX)."""
    prefix = f".{Path(relpath).name}."
    return (name.startswith(prefix) and name.endswith(TEMPORARY_SUFFIX)
            and len(name) > len(prefix) + len(TEMPORARY_SUFFIX))


def _discard(root: Path, planned: list[str], temporary: dict[str, Path], renamed: list[str],
             made: list[Path]) -> None:
    """After a --write that did not finish, for whatever reason: remove every
    temporary file not renamed into place, and every regular file beside a
    planned path that is named as this script names its temporary files for
    it (one made and not yet recorded: an interrupt as tempfile.mkstemp
    returned), then every folder it made that is empty again, the deepest
    first. Nothing else is removed."""
    for relpath, name in temporary.items():
        if relpath not in renamed:
            try:
                name.unlink(missing_ok=True)
            except OSError:
                pass
    for relpath in planned:
        folder = (root / relpath).parent
        try:
            names = os.listdir(folder)
        except OSError:
            continue  # not there, or not a folder: nothing of ours is in it
        for name in names:
            if not _is_temporary_of(name, relpath):
                continue
            try:
                if stat.S_ISREG(os.lstat(folder / name).st_mode):
                    os.unlink(folder / name)
            except OSError:
                pass
    for folder in reversed(made):
        try:
            os.rmdir(folder)
        except OSError:
            pass  # not empty: a file was renamed into it


def write_tree(root: Path) -> None:
    """Regenerate every output and the guide's block in place. Refuses, and
    writes nothing, wherever --check refuses the source or the guide, and
    wherever --check would refuse the tree it is about to write: every check
    --check runs is run on the rendered bytes first. Each file is written to a
    temporary file beside it, and only when every one is written are they all
    renamed into place; every path written is absent or a regular file, and
    every folder on the way a folder, before anything is written. If it stops
    part way, by a failure or an interrupt, no temporary file is left behind,
    nor any folder it made that holds nothing."""
    problems, data, sha = _refusals(root)
    if problems:
        raise SystemExit("\n".join(f"gen-constants: {p}" for p in problems))
    text = _guide_text(_read_file(root / GUIDE_RELPATH))
    new_guide = None if text is None else guide_text_with_block(text, render_guide_block(data, sha))
    if new_guide is None:
        raise SystemExit(f"gen-constants: {GUIDE_PROBLEM}")
    planned = {relpath: text.encode("utf-8") for relpath, text in render_all(data, sha).items()}
    planned[GUIDE_RELPATH] = new_guide.encode("utf-8")
    fixture, _ = read_fixture_keys(root)
    after = tree_problems(data, sha, planned.get, fixture)
    if after:
        raise SystemExit("\n".join(f"gen-constants: {WRITE_WOULD_FAIL}{p}" for p in after))
    if not (root / INIT_RELPATH).exists():
        planned[INIT_RELPATH] = render_python_init().encode("utf-8")
    temporary: dict[str, Path] = {}
    renamed: list[str] = []
    made: list[Path] = []
    finished = False
    try:
        try:
            for relpath, raw in planned.items():
                path = root / relpath
                _make_folders(root, relpath, made)
                mode = stat.S_IMODE(os.stat(path).st_mode) if path.exists() else 0o644
                fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=TEMPORARY_SUFFIX, dir=path.parent)
                temporary[relpath] = Path(name)
                _write_temporary(fd, raw)
                os.chmod(name, mode)
        except OSError as exc:
            raise SystemExit(f"gen-constants: a file could not be written beside {relpath}, so none was renamed into "
                             f"place: {type(exc).__name__}: {exc}")
        try:
            for relpath, name in temporary.items():
                os.replace(name, root / relpath)
                renamed.append(relpath)
        except OSError as exc:
            raise SystemExit(f"gen-constants: renaming into {relpath} failed after {renamed or 'nothing'} had been "
                             f"renamed into place: {type(exc).__name__}: {exc}")
        finished = True
    finally:
        if not finished:
            _discard(root, list(planned), temporary, renamed, made)


# ------------------------------------------------------------------ selftest


def _copy_tree_for_selftest(tmp: Path) -> None:
    """Populate tmp with the real spec/fetch-v1/constants.json, its schema, the
    real docs/guides/fetch-v1.md (for its markers and surrounding prose), the
    vendored known-answer vector, the committed fixture keys' public key files
    (never anything else of theirs), the four channel files, and then a FRESH,
    consistent regeneration
    of every binding output and the guide's block — exactly what `--write`
    would produce from the real source today. Never touches the real tree;
    everything happens under tmp, which is emptied first."""
    for child in list(tmp.iterdir()):
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for relpath in (SOURCE_RELPATH, SCHEMA_RELPATH, VECTOR_RELPATH, GUIDE_RELPATH, *FIXTURE_KEYS, *CHANNEL_RELPATHS):
        (tmp / relpath).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relpath, tmp / relpath)
    write_tree(tmp)


def _flip_hex_digit(text: str, index: int) -> str:
    """`text` with the hex digit at `index` replaced by another one."""
    return text[:index] + ("1" if text[index] == "0" else "0") + text[index + 1 :]


def _source_plant(mutate: Any) -> Any:
    """A plant that rewrites the copy's constants source through `mutate`."""

    def apply(tmp: Path) -> None:
        path = tmp / SOURCE_RELPATH
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    return apply


def _text_plant(relpath: str, edit: Any) -> Any:
    """A plant that rewrites one file of the copy, as text, through `edit`."""

    def apply(tmp: Path) -> None:
        path = tmp / relpath
        path.write_bytes(edit(path.read_bytes().decode("utf-8")).encode("utf-8"))

    return apply


def _other(want: Any) -> Any:
    """A value of the same type as `want` that is not `want`."""
    if isinstance(want, int):
        return want + 1
    return want[:-1] + ("A" if want[-1:] != "A" else "B") if want else "00"


def _sigalg_plants() -> list[tuple[str, Any, str, str]]:
    """(name, plant, the start of the refusal it must draw, a text that refusal
    must contain). Every refusal validate() and the source and guide reading
    can make has at least one plant here; each goes through --check and
    --write."""
    c = f"signature_algorithms.{COMPOSITE}"

    def comp_set(member: str, value: Any) -> Any:
        def mutate(data: dict[str, Any]) -> None:
            data["signature_algorithms"][COMPOSITE][member] = value

        return _source_plant(mutate)

    def comp_edit(member: str, edit: Any) -> Any:
        def mutate(data: dict[str, Any]) -> None:
            data["signature_algorithms"][COMPOSITE][member] = edit(data["signature_algorithms"][COMPOSITE][member])

        return _source_plant(mutate)

    def answer_edit(member: str, edit: Any) -> Any:
        def mutate(data: dict[str, Any]) -> None:
            answer = data["signature_algorithms"][COMPOSITE]["known_answer"]
            answer[member] = edit(answer[member])

        return _source_plant(mutate)

    def published_set(name: str, member: str, value: Any) -> Any:
        def mutate(data: dict[str, Any]) -> None:
            data["signature_algorithms"][name][member] = value

        return _source_plant(mutate)

    def add_algorithm(data: dict[str, Any]) -> None:
        data["signature_algorithms"]["Ed448"] = {"public_key_bytes": 57, "signature_bytes": 114}

    def add_member(data: dict[str, Any]) -> None:
        data["signature_algorithms"][ED25519]["hash"] = "sha512"

    def zero_size(data: dict[str, Any]) -> None:
        data["signature_algorithms"][ED25519]["signature_bytes"] = 0

    def drop_answer_member(data: dict[str, Any]) -> None:
        del data["signature_algorithms"][COMPOSITE]["known_answer"]["message_hex"]

    def split_moved(data: dict[str, Any]) -> None:
        # Both sums still hold: only the published sizes catch it.
        table = data["signature_algorithms"]
        table[ED25519]["public_key_bytes"] += 1
        table[COMPOSITE]["mldsa_public_key_bytes"] -= 1

    def test_key_released(data: dict[str, Any]) -> None:
        data["trust"]["release_keys"].append(
            {"keyid": data["test_keys"][0]["keyid"], "ed25519_hex": data["test_keys"][0]["ed25519_hex"]}
        )

    def test_key_trusted(data: dict[str, Any]) -> None:
        data["test_keys"][0]["trusted_by_default"] = True

    def schema_true(data: dict[str, Any]) -> None:
        data["schema"] = True

    def remove_vector(tmp: Path) -> None:
        (tmp / VECTOR_RELPATH).unlink()

    def empty_vector_tests(tmp: Path) -> None:
        path = tmp / VECTOR_RELPATH
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["tests"] = []
        path.write_text(json.dumps(doc), encoding="utf-8")

    def vector_with_answer(tmp: Path) -> None:
        # The vendored vector and the known answer changed together, as one
        # consistent pair: only the vector's pinned sha256 catches it.
        path = tmp / VECTOR_RELPATH
        raw = path.read_text(encoding="utf-8")
        doc = json.loads(raw)
        pk = bytearray(base64.b64decode(doc["tests"][0]["pk"]))
        pk[1000] ^= 0x01
        path.write_text(raw.replace(doc["tests"][0]["pk"], base64.b64encode(bytes(pk)).decode("ascii")), encoding="utf-8")
        _source_plant(lambda data: data["signature_algorithms"][COMPOSITE]["known_answer"].update(
            public_key_hex=bytes(pk).hex()))(tmp)

    def remove_guide(tmp: Path) -> None:
        (tmp / GUIDE_RELPATH).unlink()

    def remove_schema(tmp: Path) -> None:
        (tmp / SCHEMA_RELPATH).unlink()

    def refused_edit(edit: Any) -> Any:
        def mutate(data: dict[str, Any]) -> None:
            entry = data["signature_algorithms"][ED25519]
            entry["refused_public_keys_hex"] = edit(entry["refused_public_keys_hex"])

        return _source_plant(mutate)

    k = f"{c}.known_answer"
    refused_problem = f"signature_algorithms.{ED25519}.refused_public_keys_hex is "
    plants: list[tuple[str, Any, str, str]] = [
        ("an unlisted algorithm", _source_plant(add_algorithm), "signature_algorithms names ", ""),
        ("an unlisted member", _source_plant(add_member), f"signature_algorithms.{ED25519} has members ",
         "this script renders exactly"),
        ("an unlisted member, by the rule", _source_plant(add_member), f"signature_algorithms.{ED25519} has members ",
         "gen-constants renders exactly"),
        ("a size of zero", _source_plant(zero_size), f"signature_algorithms.{ED25519}.signature_bytes is 0", ""),
        (
            "the public key sizes do not add up",
            comp_edit("mldsa_public_key_bytes", lambda n: n - 1),
            f"{c}.public_key_bytes is ",
            f"not {c}.mldsa_public_key_bytes + ",
        ),
        (
            "the signature sizes do not add up",
            comp_edit("mldsa_signature_bytes", lambda n: n + 1),
            f"{c}.signature_bytes is ",
            f"not {c}.mldsa_signature_bytes + ",
        ),
        ("a size moved from one part to the other", _source_plant(split_moved),
         f"signature_algorithms.{ED25519}.public_key_bytes must be 32", ""),
        ("a prefix of 31 bytes", comp_edit("prefix", lambda s: s[:-1]), f"{c}.prefix is ", "not 32 bytes"),
        ("a prefix that is not ASCII", comp_edit("prefix", lambda s: "Ç" + s[1:]), f"{c}.prefix is ", "not 32 bytes"),
        ("a label that is not ASCII", comp_edit("label", lambda s: s.replace("COMPSIG", "CÖMPSIG")), f"{c}.label is ", ""),
        ("a label of 256 bytes", comp_set("label", "A" * 256), f"{c}.label is ", ""),
        ("an unknown pre-hash", comp_set("prehash", "sha256"), f"{c}.prehash is ", ""),
        ("a context that is not hex", comp_set("context_hex", "zz"), f"{c}.context_hex is ", ""),
        ("a context of 256 bytes", comp_set("context_hex", "00" * 256), f"{c}.context_hex is ", ""),
        ("a context of odd length", comp_set("context_hex", "0"), f"{c}.context_hex is '0', not lowercase hex", ""),
        ("a known answer without its message", _source_plant(drop_answer_member), f"{k} has members ", ""),
        (
            "a known-answer message in upper case",
            answer_edit("message_hex", str.upper),
            f"{k}.message_hex is ",
            "not lowercase hex of one or more whole bytes",
        ),
        (
            "an empty known-answer message",
            answer_edit("message_hex", lambda s: ""),
            f"{k}.message_hex is ",
            "not lowercase hex of one or more whole bytes",
        ),
        (
            "a known-answer public key one byte short",
            answer_edit("public_key_hex", lambda s: s[:-2]),
            f"{k}.public_key_hex is 1983 bytes",
            "",
        ),
        (
            "a known-answer signature one byte long",
            answer_edit("signature_hex", lambda s: s + "00"),
            f"{k}.signature_hex is 3374 bytes",
            "",
        ),
        (
            "one hex digit of the known-answer public key",
            answer_edit("public_key_hex", lambda s: _flip_hex_digit(s, 100)),
            f"{k}.public_key_hex is not `pk` of ",
            "",
        ),
        (
            "one hex digit of the known-answer message",
            answer_edit("message_hex", lambda s: _flip_hex_digit(s, 10)),
            f"{k}.message_hex is not `m` of ",
            "",
        ),
        (
            "one hex digit of the known-answer signature",
            answer_edit("signature_hex", lambda s: _flip_hex_digit(s, 6000)),
            f"{k}.signature_hex is not `s` of ",
            "",
        ),
        ("the known answer's high S without the group order",
         _source_plant(lambda d: d["signature_algorithms"][COMPOSITE]["known_answer"].update(
             high_s_hex=d["signature_algorithms"][COMPOSITE]["known_answer"]["signature_hex"][-64:])),
         f"{k}.high_s_hex is not the last 32 bytes of ", ""),
        ("a refused key dropped", refused_edit(lambda keys: keys[1:]), refused_problem, "encodings of a point of small order"),
        ("a refused key added", refused_edit(lambda keys: [*keys, "11" * 32]), refused_problem, ""),
        ("one hex digit of a refused key", refused_edit(lambda keys: [_flip_hex_digit(keys[0], 5), *keys[1:]]), refused_problem, ""),
        ("two refused keys out of order", refused_edit(lambda keys: [keys[1], keys[0], *keys[2:]]), refused_problem, ""),
        ("a release key of small order",
         _source_plant(lambda d: d["trust"]["release_keys"].append(
             {"keyid": _key_id("01" + "00" * 31), "ed25519_hex": "01" + "00" * 31})),
         "trust.release_keys[1].ed25519_hex is a key of small order", ""),
        ("a test key of small order, not reduced",
         _source_plant(lambda d: d["test_keys"][0].update(
             keyid=_key_id("ee" + "ff" * 30 + "7f"), ed25519_hex="ee" + "ff" * 30 + "7f")),
         "test_keys[0].ed25519_hex is a key of small order", ""),
        ("the vendored vector file absent", remove_vector, f"{VECTOR_RELPATH} is missing", ""),
        ("the vendored vector without its test", empty_vector_tests, f"{VECTOR_RELPATH} holds 0 tests", ""),
        ("the vendored vector not JSON", _text_plant(VECTOR_RELPATH, lambda s: "not json"),
         f"{VECTOR_RELPATH} cannot be read as the RFC 10073 vector", ""),
        ("the vendored vector changed with the known answer", vector_with_answer,
         f"{VECTOR_RELPATH} has sha256 ", "pinned in scripts/signature-v2/vendor-vectors.py"),
        ("a test key in the default trust list", _source_plant(test_key_released), "test key id(s) ", ""),
        ("a release key id that is not its key's", _source_plant(lambda d: d["trust"]["release_keys"][0].update(keyid="f" * 16)),
         "trust.release_keys[0].keyid is 'ffffffffffffffff', not ", "the first 16 hex of sha256 over its key"),
        ("a test key id that is not its key's", _source_plant(lambda d: d["test_keys"][0].update(keyid="0" * 16)),
         "test_keys[0].keyid is '0000000000000000', not ", ""),
        ("the test key in the default trust list under another key id",
         _source_plant(lambda d: d["trust"]["release_keys"].append(
             {"keyid": "0" * 16, "ed25519_hex": d["test_keys"][0]["ed25519_hex"]})),
         "test_keys[0].ed25519_hex is also trust.release_keys[1]'s key", ""),
        ("a test key holding the release key",
         _source_plant(lambda d: d["test_keys"][0].update(ed25519_hex=d["trust"]["release_keys"][0]["ed25519_hex"])),
         "test_keys[0].ed25519_hex is also trust.release_keys[0]'s key", ""),
        ("a release key id listed twice, for another key",
         _source_plant(lambda d: d["trust"]["release_keys"].append(
             {"keyid": d["trust"]["release_keys"][0]["keyid"], "ed25519_hex": "11" * 32})),
         "trust.release_keys[1].keyid ", "is also trust.release_keys[0]'s"),
        ("a release key listed twice, under another key id",
         _source_plant(lambda d: d["trust"]["release_keys"].append(
             {"keyid": "1" * 16, "ed25519_hex": d["trust"]["release_keys"][0]["ed25519_hex"]})),
         "trust.release_keys[1].ed25519_hex is also trust.release_keys[0]'s key", ""),
        ("another key id algorithm", _source_plant(lambda d: d["trust"].update(keyid_algorithm="sha512-first16hex")),
         "trust.keyid_algorithm is 'sha512-first16hex'", ""),
        ("a test key trusted by default", _source_plant(test_key_trusted), "test key ", "does not have trusted_by_default"),
        ("schema true for schema 1", _source_plant(schema_true),
         f"{SOURCE_RELPATH} does not match {SCHEMA_NAME}: expected const 1, got True", ""),
        ("the schema absent", remove_schema, f"{SCHEMA_NAME} cannot be used", ""),
        ("schema 1.0 for schema 1", _text_plant(SOURCE_RELPATH, lambda s: s.replace('"schema": 1,', '"schema": 1.0,', 1)),
         f"{SOURCE_RELPATH} does not match {SCHEMA_NAME}: expected const 1, got 1.0", ""),
        ("an integer no double holds", _text_plant(SOURCE_RELPATH, lambda s: re.sub(r'("attempts": )[0-9]+', r"\g<1>1" + "0" * 400, s, count=1)),
         f"{SOURCE_RELPATH} is not JSON this script reads", "(401 digits) is outside ±(2^53 - 1)"),
        ("a key twice in the source", _text_plant(SOURCE_RELPATH, lambda s: s.replace('"schema": 1,', '"schema": 1, "schema": 1,', 1)),
         f"{SOURCE_RELPATH} is not JSON this script reads", "the key 'schema' appears twice"),
        ("the guide absent", remove_guide, GUIDE_PROBLEM, ""),
        ("the guide's begin marker changed", _text_plant(GUIDE_RELPATH, lambda s: s.replace(GUIDE_BEGIN, GUIDE_BEGIN.replace(" GENERATED", ""))),
         GUIDE_PROBLEM, ""),
        ("the guide's markers twice", _text_plant(GUIDE_RELPATH, lambda s: s + GUIDE_BEGIN + "\n" + GUIDE_END + "\n"),
         GUIDE_PROBLEM, ""),
        ("the guide's markers swapped", _text_plant(GUIDE_RELPATH, lambda s: s.replace(GUIDE_BEGIN, "\0").replace(
            GUIDE_END, GUIDE_BEGIN).replace("\0", GUIDE_END)), GUIDE_PROBLEM, ""),
    ]
    # Every scalar member of the closed table has a published value, so each
    # one is planted here, from the member list and the real source, never
    # from PUBLISHED itself.
    source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))["signature_algorithms"]
    for name, members in SIGNATURE_ALGORITHM_MEMBERS.items():
        for member in members:
            if member in ("known_answer", "refused_public_keys_hex"):
                continue
            real = source[name][member]
            plants.append((
                f"{name}.{member} other than the published {real!r}",
                published_set(name, member, _other(real)),
                f"signature_algorithms.{name}.{member} must be {real!r}",
                "",
            ))
    return plants


def _key_id(key_hex: str) -> str:
    return key_id(bytes.fromhex(key_hex))


# A key no fixture holds, for the plants below.
_FRESH_KEY = hashlib.sha256(b"gen-constants selftest: a key no fixture holds").hexdigest()


def _fixture_key_plants() -> list[tuple[str, Any, str, str]]:
    """The committed fixture keys against the source, and the files
    themselves: each goes through --check and --write like the plants above."""
    test_v1, other_v1, test_v2, other_v2, revocation = FIXTURE_KEYS
    fresh = _FRESH_KEY
    # A folder beside the v2 corpus's own key folders, which FIXTURE_KEYS does not name.
    third = (Path(test_v2).parent.parent / "third-key" / "public.hex").as_posix()

    def fixture_hex(tmp: Path, relpath: str) -> str:
        return (tmp / relpath).read_text(encoding="ascii").strip()

    def holders(*relpaths: str) -> str:
        # Those of the files that hold the first one's key, as a refusal names them.
        return " and ".join(p for p in relpaths if fixture_hex(ROOT, p) == fixture_hex(ROOT, relpaths[0]))

    test_files, other_files = holders(test_v1, test_v2), holders(other_v1, other_v2)

    def other_released(tmp: Path) -> None:
        other = fixture_hex(tmp, other_v1)
        _source_plant(lambda d: d["trust"]["release_keys"].append({"keyid": _key_id(other), "ed25519_hex": other}))(tmp)

    def test_released(tmp: Path) -> None:
        # The test key moved out of test_keys into the default trust list under
        # its own id, and a fresh key put in its place: no key is listed twice.
        test = fixture_hex(tmp, test_v1)

        def mutate(d: dict[str, Any]) -> None:
            d["trust"]["release_keys"].append({"keyid": _key_id(test), "ed25519_hex": test})
            d["test_keys"][0] = {"keyid": _key_id(fresh), "ed25519_hex": fresh, "trusted_by_default": False}

        _source_plant(mutate)(tmp)

    def other_as_test(tmp: Path) -> None:
        other = fixture_hex(tmp, other_v1)
        _source_plant(lambda d: d["test_keys"].append(
            {"keyid": _key_id(other), "ed25519_hex": other, "trusted_by_default": False}))(tmp)

    def fresh_as_test(d: dict[str, Any]) -> None:
        d["test_keys"].append({"keyid": _key_id(fresh), "ed25519_hex": fresh, "trusted_by_default": False})

    def new_fixture(tmp: Path) -> None:
        path = tmp / third
        path.parent.mkdir(parents=True)
        path.write_text(fresh + "\n", encoding="ascii")

    def folder_in_place(tmp: Path) -> None:
        (tmp / other_v2).unlink()
        (tmp / other_v2).mkdir()
        (tmp / other_v2 / "public.hex").write_text(fresh + "\n", encoding="ascii")

    def write_key_file(relpath: str, raw: bytes) -> Any:
        return lambda tmp: (tmp / relpath).write_bytes(raw)

    # New paths of the planted files, beside the corpora's own.
    deeper = f"{FIXTURE_ROOT}/fetch-v2/rotation/next-key/public.hex"
    other_corpus = f"{FIXTURE_ROOT}/signature-v3/test-key/public.hex"
    other_name = f"{FIXTURE_ROOT}/fetch-v2/next-key/public_key.hex"
    upper_name = f"{FIXTURE_ROOT}/fetch-v2/next-key/KEY.HEX"
    placeholder = f"{FIXTURE_ROOT}/fetch-v2/next-key/private.pem"
    linked = f"{FIXTURE_ROOT}/fetch-v2/linked-key"

    def key_file(relpath: str, text: str = fresh + "\n") -> Any:
        def plant(tmp: Path) -> None:
            path = tmp / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="ascii")

        return plant

    def private_placeholder(tmp: Path) -> None:
        # A file of this script's own, plain text: the name says private key,
        # and this script never opens such a file.
        path = tmp / placeholder
        path.parent.mkdir(parents=True)
        path.write_text("a placeholder, not a key\n", encoding="ascii")

    def pipe_key_file(tmp: Path) -> None:
        # Read, a named pipe would never end: it is refused unread.
        (tmp / other_name).parent.mkdir(parents=True)
        os.mkfifo(tmp / other_name)

    def linked_folder(tmp: Path) -> None:
        outside = tmp.parent / "outside" / "keys"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "public.hex").write_text(fresh + "\n", encoding="ascii")
        (tmp / linked).symlink_to(outside)

    def linked_by(target: Any) -> Any:
        def plant(tmp: Path) -> None:
            (tmp / linked).symlink_to(target(tmp))

        return plant

    def revocation_released(tmp: Path) -> None:
        key = fixture_hex(tmp, revocation)
        _source_plant(lambda d: d["trust"]["release_keys"].append({"keyid": _key_id(key), "ed25519_hex": key}))(tmp)

    def revocation_as_test(tmp: Path) -> None:
        key = fixture_hex(tmp, revocation)
        _source_plant(lambda d: d["test_keys"].append(
            {"keyid": _key_id(key), "ed25519_hex": key, "trusted_by_default": False}))(tmp)

    def nested_test_keys(tmp: Path) -> None:
        # A member named test_keys below the top level is not test_keys: the
        # scan reads it like any other member.
        test = fixture_hex(tmp, test_v1)
        _source_plant(lambda d: d["trust"].update(test_keys=[{"keyid": _key_id(test), "ed25519_hex": test}]))(tmp)

    # A line for a channel file: its key's digits, as each language would write them.
    declared = {
        CHANNEL_RELPATHS[0]: 'var planted = "{}"', CHANNEL_RELPATHS[1]: '_PLANTED = "{}"',
        CHANNEL_RELPATHS[2]: "const planted = '{}';", CHANNEL_RELPATHS[3]: 'const PLANTED: &str = "{}";',
    }

    def channel_key(relpath: str, key_relpath: str, upper: bool = False, form: str = "") -> Any:
        """A key file's key written by hand below a channel file's last line, as `form` or `declared` has it."""
        def plant(tmp: Path) -> None:
            key = fixture_hex(tmp, key_relpath)
            path = tmp / relpath
            text = path.read_text(encoding="utf-8")
            if HEX_RUN.search(text) or not text.endswith("\n"):
                raise ValueError(f"{relpath} holds a key of its own, or does not end with a line feed")
            line = form.format(key[:32], key[32:]) if form else declared[relpath].format(key.upper() if upper else key)
            path.write_text(f"{text}{line}\n", encoding="utf-8")

        return plant

    def private_named(relpath: str, link: bool = False) -> Any:
        """A file of this script's own, plain text, whose name says private key
        (this script never opens one), or a symbolic link of that name to one
        beside the copy."""
        def plant(tmp: Path) -> None:
            path = tmp / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            if link:
                outside = tmp.parent / "outside"
                outside.mkdir(exist_ok=True)
                (outside / "placeholder.txt").write_text("a placeholder, not a key\n", encoding="ascii")
                path.symlink_to(outside / "placeholder.txt")
            else:
                path.write_text("a placeholder, not a key\n", encoding="ascii")

        return plant

    def channel_missing(tmp: Path) -> None:
        (tmp / CHANNEL_RELPATHS[2]).unlink()

    def channel_folder(tmp: Path) -> None:
        (tmp / CHANNEL_RELPATHS[3]).unlink()
        (tmp / CHANNEL_RELPATHS[3]).mkdir()

    released = "trust.release_keys[1].ed25519_hex is the committed fixture key "

    def added(key: str) -> str:
        # The place of the entry a plant adds to test_keys, found by its key id.
        source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
        ids = [entry["keyid"] for entry in source["test_keys"]] + [_key_id(key)]
        return f"test_keys[{ids.index(_key_id(key))}].ed25519_hex"

    unknown = " is a committed fixture key this script does not know"
    go_ch, py_ch, ts_ch, rs_ch = CHANNEL_RELPATHS
    in_channel = "a channel's hand-written key is never a fixture key"
    beside_none = " is a private key file by its name (never opened) beside no public key FIXTURE_KEYS names"
    # Under tests/ but outside tests/fixtures, where no key folder is.
    keys_folder = f"{PRIVATE_KEY_ROOT}/keys/next"

    def key_line(relpath: str) -> int:
        """The line below the last one of the real tree's relpath."""
        return (ROOT / relpath).read_text(encoding="utf-8").count("\n") + 1

    return [
        ("a new key file in a folder below a corpus's own", key_file(deeper), f"{deeper}{unknown}", ""),
        ("a new key file in another corpus", key_file(other_corpus), f"{other_corpus}{unknown}", ""),
        ("a new key file under another name", key_file(other_name), f"{other_name}{unknown}", ""),
        ("a new key file in upper case with CRLF", key_file(upper_name, fresh.upper() + "\r\n"), f"{upper_name}{unknown}", ""),
        ("a private key file (by its name) beside no named public key", private_placeholder,
         f"{placeholder} is a private key file by its name (never opened) beside no public key FIXTURE_KEYS names", ""),
        ("a file named private, not .pem, beside no named public key", private_named(f"{keys_folder}/private.key"),
         f"{keys_folder}/private.key{beside_none}", ""),
        ("a file named .pem, not private, beside no named public key", private_named(f"{keys_folder}/signing.pem"),
         f"{keys_folder}/signing.pem{beside_none}", ""),
        ("a file named Private.PEM, in mixed case, beside no named public key", private_named(f"{keys_folder}/Private.PEM"),
         f"{keys_folder}/Private.PEM{beside_none}", ""),
        ("a symbolic link named private.pem under tests/, beside no named public key",
         private_named(f"{keys_folder}/private.pem", link=True), f"{keys_folder}/private.pem{beside_none}", ""),
        ("a .hex file under tests/fixtures that is a named pipe", pipe_key_file,
         f"{other_name} is not a regular file, so whether it holds a key is unknown", "never a skip"),
        ("a folder under tests/fixtures a symbolic link", linked_folder,
         f"{linked} is a symbolic link under {FIXTURE_ROOT}", "never a skip"),
        ("an absolute link under tests/fixtures to a folder there", linked_by(lambda tmp: tmp / FIXTURE_ROOT / "fetch-v1"),
         f"{linked} is a symbolic link under {FIXTURE_ROOT}", "never a skip"),
        ("a link under tests/fixtures to nothing outside it", linked_by(lambda tmp: "../../no-such-folder"),
         f"{linked} is a symbolic link under {FIXTURE_ROOT}", "never a skip"),
        ("a link under tests/fixtures to itself", linked_by(lambda tmp: Path(linked).name),
         f"{linked} is a symbolic link under {FIXTURE_ROOT}", "never a skip"),
        ("a link under tests/fixtures out of it", linked_by(lambda tmp: "../../docs"),
         f"{linked} is a symbolic link under {FIXTURE_ROOT}", "never a skip"),
        ("the revocation-statement key in the default trust list, under its own id", revocation_released,
         f"{released}{revocation}", "no fixture key may be in a default trust list"),
        ("the revocation-statement key in test_keys", revocation_as_test,
         f"{added(fixture_hex(ROOT, revocation))} is the committed untrusted fixture key {revocation}", ""),
        ("a fixture key under a member named test_keys below the top level", nested_test_keys,
         f"trust.test_keys[0].ed25519_hex is the committed fixture key {test_files}", ""),
        ("the test key as the Go dev channel's key", channel_key(go_ch, test_v1),
         f"{go_ch} line {key_line(go_ch)} holds the committed fixture key {test_files}", in_channel),
        ("the test key as the Python dev channel's key", channel_key(py_ch, test_v1),
         f"{py_ch} line {key_line(py_ch)} holds the committed fixture key {test_files}", in_channel),
        ("the other-key fixture's key as the TypeScript dev channel's key, in upper case", channel_key(ts_ch, other_v1, True),
         f"{ts_ch} line {key_line(ts_ch)} holds the committed fixture key {other_files}", in_channel),
        ("the revocation-statement key as the Rust dev channel's key", channel_key(rs_ch, revocation),
         f"{rs_ch} line {key_line(rs_ch)} holds the committed fixture key {revocation}", in_channel),
        ("the test key split over two Go literals as the Go dev channel's key",
         channel_key(go_ch, test_v1, form='var planted = "{}" +\n\t"{}"'),
         f"{go_ch} line {key_line(go_ch)} holds the committed fixture key {test_files}", in_channel),
        ("the test key split over two adjacent Python literals as the Python dev channel's key",
         channel_key(py_ch, test_v1, form='_PLANTED = (\n    "{}"\n    "{}"\n)'),
         f"{py_ch} line {key_line(py_ch) + 1} holds the committed fixture key {test_files}", in_channel),
        ("the test key inside a run of 66 hex digits as the Go dev channel's key",
         channel_key(go_ch, test_v1, form='var planted = "{}{}00"'),
         f"{go_ch} line {key_line(go_ch)} holds the committed fixture key {test_files}", in_channel),
        ("a channel file missing", channel_missing, f"{ts_ch} is missing", "never a skip"),
        ("a channel file a folder", channel_folder, f"{rs_ch} is not a regular file", "never a skip"),
        ("a channel file a symbolic link", _link_plant(go_ch), f"{go_ch} is a symbolic link on the way to {go_ch}", ""),
        ("a fresh release key added to trust.release_keys, the pin unchanged",
         _source_plant(lambda d: d["trust"]["release_keys"].append({"keyid": _key_id(fresh), "ed25519_hex": fresh})),
         f"trust.release_keys' key ids, derived from their keys, are {[*PINNED_RELEASE_KEY_IDS, _key_id(fresh)]}, not "
         f"PINNED_RELEASE_KEY_IDS {list(PINNED_RELEASE_KEY_IDS)}", "changed only with this script's pin"),
        ("the release key replaced by a fresh one, the pin unchanged",
         _source_plant(lambda d: d["trust"]["release_keys"].__setitem__(0, {"keyid": _key_id(fresh), "ed25519_hex": fresh})),
         f"trust.release_keys' key ids, derived from their keys, are {[_key_id(fresh)]}, not "
         f"PINNED_RELEASE_KEY_IDS {list(PINNED_RELEASE_KEY_IDS)}", "changed only with this script's pin"),
        ("the release key replaced by a fresh one under the pinned key id",
         _source_plant(lambda d: d["trust"]["release_keys"].__setitem__(
             0, {"keyid": PINNED_RELEASE_KEY_IDS[0], "ed25519_hex": fresh})),
         f"trust.release_keys' key ids, derived from their keys, are {[_key_id(fresh)]}, not "
         f"PINNED_RELEASE_KEY_IDS {list(PINNED_RELEASE_KEY_IDS)}", ""),
        ("the release key removed, the pin unchanged", _source_plant(lambda d: d["trust"]["release_keys"].clear()),
         "trust.release_keys' key ids, derived from their keys, are [], not PINNED_RELEASE_KEY_IDS ", ""),
        ("the other-key fixture's key in the default trust list, under its own id", other_released,
         f"{released}{other_files}", "no fixture key may be in a default trust list"),
        ("the test key moved into the default trust list, a fresh key in test_keys", test_released,
         f"{released}{test_files}", "no fixture key may be in a default trust list"),
        ("the test key moved out of test_keys, which then lists a key no fixture holds", test_released,
         "test_keys[0].ed25519_hex is no committed test-key fixture's key", ""),
        ("the test key moved out of test_keys, the test-key fixture no longer listed", test_released,
         f"{test_v1}'s key is not in test_keys", ""),
        ("the other-key fixture's key in test_keys", other_as_test,
         f"{added(fixture_hex(ROOT, other_v1))} is the committed untrusted fixture key {other_files}", ""),
        ("a test_keys entry no fixture holds", _source_plant(fresh_as_test),
         f"{added(fresh)} is no committed test-key fixture's key", ""),
        ("a new fixture key FIXTURE_KEYS does not name", new_fixture,
         f"{third} is a committed fixture key this script does not know", ""),
        ("a test-key fixture whose key test_keys does not list", write_key_file(test_v2, (fresh + "\n").encode("ascii")),
         f"{test_v2}'s key is not in test_keys", ""),
        ("a fixture key's public.hex missing", lambda tmp: (tmp / other_v2).unlink(), f"{other_v2} is missing", "never a skip"),
        ("a fixture key's public.hex a folder", folder_in_place, f"{other_v2} is not a regular file", "never a skip"),
        ("a fixture key's public.hex not hex", write_key_file(test_v1, b"zz" * 32 + b"\n"),
         f"{test_v1} is not one line of exactly 64 lowercase hex digits", "never a skip"),
        ("a fixture key's public.hex not UTF-8", write_key_file(other_v1, b"\xff" * 64 + b"\n"),
         f"{other_v1} is not one line of exactly 64 lowercase hex digits", "never a skip"),
        ("a fixture key's folder a symbolic link", _link_plant(str(Path(other_v1).parent)),
         f"{Path(other_v1).parent} is a symbolic link on the way to {other_v1}", ""),
        ("a fixture key's public.hex a symbolic link", _link_plant(test_v2),
         f"{test_v2} is a symbolic link on the way to {test_v2}", ""),
    ]


# A composite key no fixture holds and nobody has the private half of.
_FRESH_COMPOSITE = b"".join(hashlib.sha256(b"gen-constants selftest: composite %d" % i).digest() for i in range(62))


def _trust_entry(key: bytes, algorithm: str, **changed: Any) -> dict[str, Any]:
    return {"keyid": key_id(key), "algorithm": algorithm, "public_key_hex": key.hex(), **changed}


def _channel_trust_plants() -> list[tuple[str, Any, str, str]]:
    """The generation-2 channels' algorithms and default trust lists, and the
    trust lists' texts: each goes through --check and --write."""
    source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
    release = bytes.fromhex(source["trust"]["release_keys"][0]["ed25519_hex"])
    test = bytes.fromhex(source["test_keys"][0]["ed25519_hex"])
    dev = bytes.fromhex(source["dev_v2"]["keys"][0]["public_key_hex"])
    fresh, composite, cut = bytes.fromhex(_FRESH_KEY), _FRESH_COMPOSITE, PUBLISHED[COMPOSITE]["mldsa_public_key_bytes"][0]
    answer = known_answer_key(source)
    small = bytes.fromhex(SMALL_ORDER_KEYS[0])

    def dev_list(*entries: dict[str, Any]) -> Any:
        return _source_plant(lambda d: d["dev_v2"].update(keys=list(entries)))

    def prod_list(*entries: dict[str, Any]) -> Any:
        return _source_plant(lambda d: d["prod_v2"].update(signature_algorithm=COMPOSITE, keys=list(entries)))

    def text(member: str, value: str) -> Any:
        return _source_plant(lambda d: d["texts"].update({member: value}))

    ed, comp = "dev_v2.keys[0].public_key_hex", "prod_v2.keys[0].public_key_hex"
    published = "whose private key is published"
    no_fixture = "no fixture key may be in a default trust list"
    plants = [
        ("a production channel without its algorithm", _source_plant(lambda d: d["prod_v2"].pop("signature_algorithm")),
         "prod_v2 has members ", "gen-constants renders exactly"),
        ("an algorithm that is none of the table's", _source_plant(lambda d: d["prod_v2"].update(signature_algorithm="ML-DSA-65")),
         "prod_v2.signature_algorithm is 'ML-DSA-65', not one of ", ""),
        ("the v1 contract of another algorithm", _source_plant(lambda d: d["trust"].update(signature_algorithm=COMPOSITE)),
         f"trust.signature_algorithm is '{COMPOSITE}'", "the v1 contract verifies 'Ed25519'"),
        ("a dev key tagged as composite", dev_list(_trust_entry(dev, COMPOSITE)),
         f"dev_v2.keys[0].algorithm is '{COMPOSITE}', not 'Ed25519'", "the one algorithm dev_v2 verifies"),
        ("a composite key on the Ed25519 channel", dev_list(_trust_entry(composite, ED25519)),
         f"{ed} is ", "not exactly 64 lowercase hex digits (32 raw bytes, an Ed25519 public key)"),
        ("an Ed25519 key on a composite channel", prod_list(_trust_entry(fresh, COMPOSITE)),
         f"{comp} is ", f"not exactly 3968 lowercase hex digits (1984 raw bytes, an {COMPOSITE} public key)"),
        ("a composite key one byte short", prod_list(_trust_entry(composite[:-1], COMPOSITE)),
         f"{comp} is ", "only as exactly 64 or 3968 lowercase hex digits"),
        ("a dev key in upper case", dev_list(_trust_entry(dev, ED25519, public_key_hex=dev.hex().upper())),
         f"{ed} is ", "not exactly 64 lowercase hex digits"),
        ("a dev key under another id", dev_list(_trust_entry(dev, ED25519, keyid="0123456789abcdef")),
         "dev_v2.keys[0].keyid is '0123456789abcdef', not ", "the first 16 hex of sha256 over its key"),
        ("a composite key named by the id of its Ed25519 half",
         prod_list(_trust_entry(composite, COMPOSITE, keyid=key_id(composite[cut:]))),
         f"prod_v2.keys[0].keyid is '{key_id(composite[cut:])}', not '{key_id(composite)}'", ""),
        ("a dev key of small order", dev_list(_trust_entry(small, ED25519)), f"{ed} is a key of small order", ""),
        ("a composite key whose Ed25519 half has small order", prod_list(_trust_entry(composite[:cut] + small, COMPOSITE)),
         f"{comp} is a key of small order", ""),
        ("the v1 release key on the dev channel", dev_list(_trust_entry(dev, ED25519), _trust_entry(release, ED25519)),
         "dev_v2.keys[1].public_key_hex is also trust.release_keys[0]'s key", ""),
        ("the dev key as the Ed25519 half of a production key", prod_list(_trust_entry(composite[:cut] + dev, COMPOSITE)),
         f"the Ed25519 half of {comp} is also in dev_v2.keys[0]", ""),
        ("two production keys with one ML-DSA half",
         prod_list(_trust_entry(composite, COMPOSITE), _trust_entry(composite[:cut] + fresh, COMPOSITE)),
         "the ML-DSA half of prod_v2.keys[1].public_key_hex is also in prod_v2.keys[0]", ""),
        ("the test key on the dev channel", dev_list(_trust_entry(test, ED25519)),
         f"{ed} is the committed fixture key ", no_fixture),
        ("the test key as the Ed25519 half of a production key", prod_list(_trust_entry(composite[:cut] + test, COMPOSITE)),
         f"the Ed25519 half of {comp} is the committed fixture key ", no_fixture),
        ("the test key's id on the dev channel", dev_list(_trust_entry(dev, ED25519, keyid=key_id(test))),
         f"test key id(s) ['{key_id(test)}'] appear in dev_v2.keys", ""),
        ("the known answer's key on the production channel", prod_list(_trust_entry(answer, COMPOSITE)),
         f"{comp} is the known answer's public key, {published}", "anyone can sign for it"),
        ("the known answer's ML-DSA half in a production key", prod_list(_trust_entry(answer[:cut] + fresh, COMPOSITE)),
         f"the ML-DSA half of {comp} is the ML-DSA half of the known answer's public key", published),
        ("the known answer's Ed25519 half in a production key",
         prod_list(_trust_entry(composite[:cut] + answer[cut:], COMPOSITE)),
         f"the Ed25519 half of {comp} is the Ed25519 half of the known answer's public key", published),
        ("the known answer's Ed25519 half on the dev channel", dev_list(_trust_entry(answer[cut:], ED25519)),
         f"{ed} is the Ed25519 half of the known answer's public key", published),
        ("the known answer's Ed25519 half in the v1 trust list",
         _source_plant(lambda d: d["trust"]["release_keys"].append(
             {"keyid": key_id(answer[cut:]), "ed25519_hex": answer[cut:].hex()})),
         "trust.release_keys[1].ed25519_hex is the Ed25519 half of the known answer's public key", published),
        ("the known answer's key id on another production key",
         prod_list(_trust_entry(composite, COMPOSITE, keyid=key_id(answer))),
         f"prod_v2.keys[0].keyid '{key_id(answer)}' is the id of the known answer's public key", published),
        ("a production key without its pin", prod_list(_trust_entry(composite, COMPOSITE)),
         f"prod_v2.keys' key ids, derived from their keys, are ['{key_id(composite)}'], not PINNED_PROD_V2_KEY_IDS []",
         "changed only with this script's pin"),
        ("another dev key without its pin", dev_list(_trust_entry(fresh, ED25519)),
         f"dev_v2.keys' key ids, derived from their keys, are ['{key_id(fresh)}'], not PINNED_DEV_V2_KEY_IDS ", ""),
        ("the dev channel without a key", dev_list(), "dev_v2.keys' key ids, derived from their keys, are [], not ", ""),
        ("a text that leaves an algorithm out",
         text("trust_unknown_algorithm", "chtypes: {where}: entry {n} names an algorithm that is not Ed25519"),
         "texts.trust_unknown_algorithm does not end with every signature algorithm's name, in order", ""),
        ("a text for no default key without the flag", text("trust_no_default", "chtypes: this build carries no key"),
         "texts.trust_no_default does not name --trusted-keys", ""),
        ("a trust text without its slot", text("trust_not_hex", "chtypes: {where}: an entry is not hex"),
         "texts.trust_not_hex is ", "with the slots {where} {n}, each once"),
        ("a size limit written as a string", _source_plant(lambda d: d["trusted_keys_file"].update(max_bytes="65536")),
         "trusted_keys_file.max_bytes is '65536'", "only as a non-negative integer"),
    ]
    # Each binding's hand-written channel file.
    for relpath in CHANNEL_RELPATHS:
        mark = "#" if relpath.endswith(".py") else "//"

        def written(digits: str, relpath: str = relpath, mark: str = mark) -> Any:
            return _text_plant(relpath, lambda s: s + f"\n{mark} {digits}\n")

        for what, digits in (("public key", answer.hex()), ("ML-DSA half", answer[:cut].hex()),
                             ("Ed25519 half", answer[cut:].hex())):
            plants.append((f"the known answer's {what} in {relpath}", written(digits), f"{relpath} line ",
                           " holds the known answer's public key" if what == "public key" else
                           f" holds the {what} of the known answer's public key"))
        plants.append((f"the known answer's key id in {relpath}", written(key_id(answer)), f"{relpath} line ",
                       " holds the key id of the known answer's public key"))
        plants.append((f"a key no list holds in {relpath}", written(_FRESH_KEY), f"{relpath} line ",
                       f"(key id {_key_id(_FRESH_KEY)}) that is no key of dev_v2.keys"))
    return plants


def _channel_table_plants() -> list[tuple[str, Any, str, str]]:
    """Each binding's generated trust lists of the generation-2 channels as
    they are on disk, one plant per place and binding."""
    source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
    dev, test = source["dev_v2"]["keys"][0], source["test_keys"][0]
    answer = known_answer_key(source)
    cut = PUBLISHED[COMPOSITE]["mldsa_public_key_bytes"][0]
    half = answer[cut:]
    plants: list[tuple[str, Any, str, str]] = []

    def swapped(relpath: str, old: str, new: str) -> Any:
        table = CHANNEL_TABLES[relpath][0 if relpath == OUTPUT_RELPATHS["go"] else 1]

        def edit(s: str) -> str:
            at = s.index(old, s.index(table.table.opener[0]))
            return s[:at] + new + s[at + len(old):]

        return _text_plant(relpath, edit)

    def appended(relpath: str, digits: str) -> Any:
        return _text_plant(relpath, lambda s: s + f"{'#' if relpath.endswith('.py') else '//'} {digits}\n")

    for relpath in CHANNEL_TABLES:
        holds = f"{relpath}'s default trust table of dev_v2.keys holds the keys whose ids are "
        for name, key in (("the test key", test["ed25519_hex"]), ("the known answer's Ed25519 half", half.hex()),
                          ("the known answer's key", answer.hex())):
            plants.append((f"{name} in {relpath}'s dev_v2 trust table", swapped(relpath, dev["public_key_hex"], key),
                           f"{holds}['{_key_id(key)}']", f"not dev_v2.keys' ['{dev['keyid']}']"))
        plants.append((f"the known answer's Ed25519 half in {relpath}'s dev_v2 trust table, by its bytes",
                       swapped(relpath, dev["public_key_hex"], half.hex()),
                       f"{relpath} holds the Ed25519 half of the known answer's public key on line ", "nothing may trust it"))
        plants.append((f"another key id in {relpath}'s dev_v2 trust table", swapped(relpath, dev["keyid"], key_id(half)),
                       f"{relpath} holds the key id of the Ed25519 half of the known answer's public key on line ", ""))
        plants.append((f"another algorithm in {relpath}'s dev_v2 trust table", swapped(relpath, ED25519, COMPOSITE),
                       f"{relpath}'s {TABLE_NAMES['dev_v2.keys'][relpath != OUTPUT_RELPATHS['go']]}, on line ", "reads back as"))
        prod = next(table for table in CHANNEL_TABLES[relpath] if table.path == "prod_v2.keys")
        plants.append((f"{relpath}'s empty prod_v2 trust list filled",
                       _text_plant(relpath, lambda s, prod=prod: s.replace(prod.empty, prod.table.opener[0] + "\n" + (prod.table.closer or ""))),
                       f"{relpath}'s default trust table of prod_v2.keys is not the one line ", "prod_v2.keys is empty"))
    for relpath in (*OUTPUT_RELPATHS.values(), *TEST_ONLY_RELPATHS):
        for what, part in key_parts(answer):
            plants.append((f"{what}the known answer's public key in a comment of {relpath}", appended(relpath, part.hex()),
                           f"{relpath} holds {what}the known answer's public key on line ", "nothing may trust it"))
        plants.append((f"the known answer's key id in a comment of {relpath}", appended(relpath, key_id(answer)),
                       f"{relpath} holds the key id of the known answer's public key on line ", ""))
    plants.append(("the known answer's key id in the guide's block",
                   _text_plant(GUIDE_RELPATH, lambda s: s.replace("## Reference\n", f"## Reference\n\n`{key_id(answer)}`\n", 1)),
                   f"{GUIDE_RELPATH} holds the key id of the known answer's public key on line ", ""))
    return plants


def _production_key_selftest(tmp: Path) -> list[str]:
    """The change that brings the production key: the constants and the pin,
    nothing else. A composite key in prod_v2.keys under its pin is written into
    every binding and the guide, and --check passes the tree; and with the
    known answer's key put in its place in one binding's file, --check says so."""
    failures: list[str] = []
    _copy_tree_for_selftest(tmp)
    _source_plant(lambda d: d["prod_v2"].update(
        signature_algorithm=COMPOSITE, keys=[_trust_entry(_FRESH_COMPOSITE, COMPOSITE)]))(tmp)
    global PINNED_PROD_V2_KEY_IDS
    pinned = PINNED_PROD_V2_KEY_IDS
    PINNED_PROD_V2_KEY_IDS = (key_id(_FRESH_COMPOSITE),)
    try:
        write_tree(tmp)
        failures += [f"a production key under its pin is refused: {problem}" for problem in check_tree(tmp)]
        answer = known_answer_key(load_constants(tmp)[0]).hex()
        for relpath in CHANNEL_TABLES:
            raw = (tmp / relpath).read_bytes()
            text = raw.decode("utf-8")
            if text.count(_FRESH_COMPOSITE.hex()) != 1:
                failures.append(f"{relpath} does not hold the production key once")
                continue
            (tmp / relpath).write_text(text.replace(_FRESH_COMPOSITE.hex(), answer), encoding="utf-8")
            for want in (f"{relpath}'s default trust table of prod_v2.keys holds the keys whose ids are ['{_key_id(answer)}']",
                         f"{relpath} holds the known answer's public key on line "):
                if not _refused(check_tree(tmp), want, ""):
                    failures.append(f"the known answer's key in {relpath}'s prod_v2 trust table is not refused with {want!r}")
            (tmp / relpath).write_bytes(raw)
        if not failures:
            print("gen-constants --selftest: a composite production key under its pin is written and checked in every "
                  "binding, and the known answer's key in its place is refused in each")
    except SystemExit as refusal:
        failures.append(f"--write refused a production key under its pin: {refusal}")
    finally:
        PINNED_PROD_V2_KEY_IDS = pinned
        _copy_tree_for_selftest(tmp)
    return failures


_TEST_COMPOSITE, _OTHER_COMPOSITE = (
    b"".join(hashlib.sha256(f"gen-constants selftest: a composite {name} key {i}".encode()).digest() for i in range(62))
    for name in ("test", "other"))


def _composite_test_key_selftest(tmp: Path) -> list[str]:
    """A corpus whose own keys are composite: listed in test_keys, its test key
    passes --check, and is in no output. Then every place a binding could trust
    a key by default, in every language, against each of the two keys: whole, by
    either half, and by the id of each, one plant for each, refused by name."""
    failures: list[str] = []
    _copy_tree_for_selftest(tmp)
    _, _, test_v2, other_v2, _ = FIXTURE_KEYS

    def corpus(d: dict[str, Any]) -> None:
        d["test_keys"] = ed25519_test_keys(d) + [{**_trust_entry(_TEST_COMPOSITE, COMPOSITE), "trusted_by_default": False}]

    (tmp / test_v2).write_text(_TEST_COMPOSITE.hex() + "\n", encoding="ascii")
    (tmp / other_v2).write_text(_OTHER_COMPOSITE.hex() + "\n", encoding="ascii")
    _source_plant(corpus)(tmp)
    try:
        write_tree(tmp)
    except SystemExit as refusal:
        return [f"--write refused a composite test key in test_keys: {refusal}"]
    failures += [f"a composite test key in test_keys is refused: {problem}" for problem in check_tree(tmp)]
    clean = (tmp / SOURCE_RELPATH).read_bytes()
    caught = 0

    def judge(label: str, relpath: str, planted: bytes, want: str) -> None:
        nonlocal caught
        raw = (tmp / relpath).read_bytes()
        if planted == raw:
            failures.append(f"{label}: the plant changed nothing")
        (tmp / relpath).write_bytes(planted)
        try:
            if _refused(check_tree(tmp), "" if relpath == SOURCE_RELPATH else relpath, want):
                caught += 1
            else:
                failures.append(f"{label} is not refused with {want!r}")
        finally:
            (tmp / relpath).write_bytes(raw)

    def source(edit: Any) -> bytes:
        try:
            _source_plant(edit)(tmp)
            return (tmp / SOURCE_RELPATH).read_bytes()
        finally:
            (tmp / SOURCE_RELPATH).write_bytes(clean)

    for name, key, relpath in (("test", _TEST_COMPOSITE, test_v2), ("other", _OTHER_COMPOSITE, other_v2)):
        holds = f"the committed fixture key {{}}{relpath}"
        # The constants: each default trust list, and test_keys for the other key.
        fresh = _FRESH_COMPOSITE
        for what, part in key_parts(key):
            whole = part if not what else (part + fresh[len(part):] if len(part) > 32 else fresh[:-32] + part)
            judge(f"the {name} key ({what or 'whole'}) in prod_v2.keys", SOURCE_RELPATH,
                  source(lambda d, whole=whole: d["prod_v2"].update(
                      signature_algorithm=COMPOSITE, keys=[_trust_entry(whole, COMPOSITE)])),
                  f"{what}prod_v2.keys[0].public_key_hex is {holds.format(what)}")
            if len(part) == 32:
                judge(f"the {name} key's Ed25519 half in dev_v2.keys", SOURCE_RELPATH,
                      source(lambda d, part=part: d["dev_v2"].update(keys=[_trust_entry(part, ED25519)])),
                      f"dev_v2.keys[0].public_key_hex is {holds.format(what)}")
                judge(f"the {name} key's Ed25519 half in trust.release_keys", SOURCE_RELPATH,
                      source(lambda d, part=part: d["trust"]["release_keys"].append(
                          {"keyid": key_id(part), "ed25519_hex": part.hex()})),
                      f"trust.release_keys[1].ed25519_hex is {holds.format(what)}")
            # Every file of the four packages that holds a trust table, and the
            # hand-written channel files: the bytes and the id.
            for place in (*TRUST_TABLES, *CHANNEL_RELPATHS):
                comment = {".py": "#", ".md": ""}.get(Path(place).suffix, "//")
                raw = (tmp / place).read_bytes()
                # The guide's generated block alone is this script's.
                at = raw.rindex(b"\n", 0, raw.index(GUIDE_END.encode())) if place == GUIDE_RELPATH else len(raw)
                for text, want in ((part.hex(), f"holds {holds.format(what)}"),
                                   (key_id(part), f"holds the key id of {holds.format(what)}")):
                    judge(f"the {name} key ({what or 'whole'}, {len(text)} digits) in {place}", place,
                          raw[:at] + f"\n{comment} {text}\n".encode() + raw[at:], want)
    if not failures:
        print(f"gen-constants --selftest: a composite test key and other key are refused in every default trust list, "
              f"generated file and channel file, whole, by halves and by id: {caught} plants")
    _copy_tree_for_selftest(tmp)
    return failures


def _swap_in_table(relpath: str, text: str, old: str, new: str, tables: dict[str, TrustTable] | None = None) -> str:
    """`text` with the first `old` after relpath's default trust table opener
    (or its opener in `tables`) replaced by `new`; refuses (ValueError) when
    there is none to replace."""
    start = text.index("\n".join((tables or TRUST_TABLES)[relpath].opener))
    at = text.index(old, start)
    return text[:at] + new + text[at + len(old):]


def _check_only_plants() -> list[tuple[str, Any, str, str]]:
    """Faults only --check can see, because --write overwrites them: the
    generated files and the guide's block as they are on disk."""
    source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
    release, test = source["trust"]["release_keys"][0], source["test_keys"][0]

    def swapped(relpath: str, old: str, new: str) -> Any:
        return _text_plant(relpath, lambda s: _swap_in_table(relpath, s, old, new))

    def edited(relpath: str, old: str, new: str) -> Any:
        def edit(s: str) -> str:
            if s.count(old) != 1:
                raise ValueError(f"{old!r} is not in {relpath} once")
            return s.replace(old, new)

        return _text_plant(relpath, edit)

    go, py, ts, rs = (OUTPUT_RELPATHS[lang] for lang in ("go", "python", "ts", "rust"))
    holds = "'s default trust table holds the keys whose ids are "
    table_plants = [
        (f"the test key swapped into {relpath}'s default trust table", swapped(relpath, release["ed25519_hex"], test["ed25519_hex"]),
         f"{relpath}{holds}['{test['keyid']}']", f"not trust.release_keys' ['{release['keyid']}']")
        for relpath in TRUST_TABLES
    ] + [
        ("the test key upper-cased into the TypeScript table", swapped(ts, release["ed25519_hex"], test["ed25519_hex"].upper()),
         f"{ts}{holds}['{test['keyid']}']", f"not trust.release_keys' ['{release['keyid']}']"),
        ("the release key upper-cased in the TypeScript table",
         swapped(ts, release["ed25519_hex"], release["ed25519_hex"].upper()),
         f"{ts}'s default trust table holds a line that is not one entry's: '  {{ keyid: ", ""),
        ("the Go table's opener changed", edited(go, "var ReleaseKeys = []ReleaseKey{", "var ReleaseKeys = []ReleaseKey{ "),
         f"{go}'s default trust table: its opener 'var ReleaseKeys = []ReleaseKey{{' is there 0 times, not once", ""),
        ("a second TypeScript table", _text_plant(ts, lambda s: s + "export const RELEASE_KEYS = [\n] as const;\n"),
         f"{ts}'s default trust table: its opener 'export const RELEASE_KEYS = [' is there 2 times, not once", ""),
        ("the Rust table's closer changed", edited(rs, f"{release['ed25519_hex']}\" }},\n];\n", f"{release['ed25519_hex']}\" }},\n]; \n"),
         f"{rs}'s default trust table: its closer '];' is there 0 times", ""),
        ("the Python table closed twice", edited(py, f"{release['ed25519_hex']}\",\n    }},\n)\n", f"{release['ed25519_hex']}\",\n    }},\n)\n)\n"),
         f"{py}'s default trust table: its closer ')' is there 2 times", ""),
        ("a comment inside the Python table", edited(py, "RELEASE_KEYS: Final[tuple[dict[str, str], ...]] = (\n",
                                                     "RELEASE_KEYS: Final[tuple[dict[str, str], ...]] = (\n    # x\n"),
         f"{py}'s default trust table holds a line that is not one entry's: '    # x'", ""),
        ("the release key split into two Python literals",
         edited(py, f'"ed25519_hex": "{release["ed25519_hex"]}",', f'"ed25519_hex": "{release["ed25519_hex"][:32]}" "{release["ed25519_hex"][32:]}",'),
         f"{py}{holds}[]", f"not trust.release_keys' ['{release['keyid']}']"),
        ("another key id in the Go table", swapped(go, release["keyid"], test["keyid"]),
         f"{go}'s default trust table's entries are not trust.release_keys' (key id, key) pairs, in order", ""),
        ("the Python table ending inside an entry",
         edited(py, f'"ed25519_hex": "{release["ed25519_hex"]}",\n    }},\n)\n', f'"ed25519_hex": "{release["ed25519_hex"]}",\n)\n'),
         f"{py}'s default trust table ends inside an entry: '    {{'", ""),
        ("a line after the Rust table's closer, before the blank line",
         edited(rs, f'{release["ed25519_hex"]}" }},\n];\n', f'{release["ed25519_hex"]}" }},\n];\n// x\n'),
         f"{rs}'s default trust table: its closer '];' is there 1 times before the first blank line after its opener, "
         "not once as that run's last line", ""),
    ]

    answer = source["signature_algorithms"][COMPOSITE]["known_answer"]["public_key_hex"]
    shipped_holds = "a shipped output holds no fixture key of any class, nor its key id"
    shipped = " is a shipped output and holds "
    fresh, fixture_test = _FRESH_KEY, " and ".join(
        relpath for relpath, kind in FIXTURE_KEYS.items()
        if kind == TEST_KEY and (ROOT / relpath).read_text(encoding="ascii").strip() == test["ed25519_hex"])

    def test_swapped(relpath: str, old: str, new: str) -> Any:
        return _text_plant(relpath, lambda s: _swap_in_table(relpath, s, old, new, TEST_TABLES))

    def appended(relpath: str, tail: str) -> Any:
        return _text_plant(relpath, lambda s: s + tail)

    test_holds = "'s test-key table holds the keys whose ids are "
    tgo, tgo_cmd, tpy, tts, trs = (TEST_OUTPUT_RELPATHS[lang] for lang in ("go", "go_cmd", "python", "ts", "rust"))
    test_table_plants = [
        (f"a key no fixture holds swapped into {relpath}'s test-key table", test_swapped(relpath, test["ed25519_hex"], fresh),
         f"{relpath}{test_holds}['{_key_id(fresh)}']", f"not test_keys' ['{test['keyid']}']")
        for relpath in TEST_TABLES
    ] + [
        ("the Go test-key table's opener changed", edited(tgo, "var TestKeys = []TestKey{", "var TestKeys = []TestKey{ "),
         f"{tgo}'s test-key table: its opener 'var TestKeys = []TestKey{{' is there 0 times, not once", ""),
        ("a second TypeScript test-key table", appended(tts, "export const TEST_KEYS = [\n] as const;\n"),
         f"{tts}'s test-key table: its opener 'export const TEST_KEYS = [' is there 2 times, not once", ""),
        ("the Rust test-key table's closer changed",
         edited(trs, f'{test["ed25519_hex"]}", trusted_by_default: false }},\n];\n',
                f'{test["ed25519_hex"]}", trusted_by_default: false }},\n]; \n'),
         f"{trs}'s test-key table: its closer '];' is there 0 times", ""),
        ("the Python test-key table ending inside an entry",
         edited(tpy, '"trusted_by_default": False,\n    },\n)\n', '"trusted_by_default": False,\n)\n'),
         f"{tpy}'s test-key table ends inside an entry: '    {{'", ""),
        ("a comment inside the Python test-key table",
         edited(tpy, "TEST_KEYS: Final[tuple[dict[str, object], ...]] = (\n",
                "TEST_KEYS: Final[tuple[dict[str, object], ...]] = (\n    # x\n"),
         f"{tpy}'s test-key table holds a line that is not one entry's: '    # x'", ""),
        ("a test key trusted by default in the Go test-key table",
         edited(tgo_cmd, "TrustedByDefault: false},", "TrustedByDefault: true},"),
         f"{tgo_cmd}'s test-key table holds a line that is not one entry's: ", ""),
        ("another key id in the TypeScript test-key table", test_swapped(tts, test["keyid"], release["keyid"]),
         f"{tts}'s test-key table's entries are not test_keys' (key id, key) pairs, in order", ""),
        ("the test-key table removed from the Rust test-only file",
         _text_plant(trs, lambda s: s[: s.index("/// Fixture-generator")]),
         f"{trs}'s test-key table: its opener 'pub const TEST_KEYS: &[TestKey] = &[' is there 0 times, not once", ""),
    ]
    readback_plants = [
        ("a Go line naming ReleaseKeys outside the fixed ones", appended(go, "var _ = ReleaseKeys\n"),
         f"{go} names the default trust list on lines other than its 6 fixed one(s): line(s) ", "are not among them"),
        ("a fixed Go line naming ReleaseKeys reworded", edited(go, "// ReleaseKeys is the v1", "// The release list is the v1"),
         f"{go} names the default trust list on lines other than its 6 fixed one(s): 1 of them are not there", ""),
        ("a TypeScript comment naming release_keys in lower case", appended(ts, "// see release_keys\n"),
         f"{ts} names the default trust list on lines other than its 3 fixed one(s): line(s) ", "are not among them"),
        ("the test key in a Go comment", appended(go, f"// {test['ed25519_hex']}\n"),
         f"{go}{shipped}the committed fixture key {fixture_test} on line ", shipped_holds),
        ("the test key in upper case in the guide's block",
         edited(GUIDE_RELPATH, "## Reference\n", f"## Reference\n\n`{test['ed25519_hex'].upper()}`\n"),
         f"{GUIDE_RELPATH}{shipped}the committed fixture key {fixture_test} on line ", shipped_holds),
        ("the test key split over two Go literals",
         appended(go, f'const Other = "{test["ed25519_hex"][:32]}" +\n\t"{test["ed25519_hex"][32:]}"\n'),
         f"{go}{shipped}the committed fixture key {fixture_test} on line ", shipped_holds),
        ("the test key's id in a TypeScript comment", appended(ts, f"// {test['keyid']}\n"),
         f"{ts}{shipped}the key id of the committed fixture key {fixture_test} on line ", shipped_holds),
        ("the test key in a Go test-only file's comment", appended(tgo, f"// {test['ed25519_hex']}\n"),
         f"{tgo} holds the committed fixture key {fixture_test} on line ", "outside its test-key table"),
        ("the release key in the Rust test-only file", appended(trs, f"// {release['ed25519_hex']}\n"),
         f"{trs} holds a 64-hex-digit run (key id {release['keyid']}) on line ", "outside its key tables"),
        ("the cfg(test) link to the Rust test keys removed",
         edited(rs, "\n".join(RUST_TEST_LINK) + "\n", ""),
         f"{rs} holds the cfg(test) link to {trs} (RUST_TEST_LINK's {len(RUST_TEST_LINK)} lines, together, in "
         "order) 0 times, not once", ""),
        ("a key no fixture holds in a Rust comment", appended(rs, f"// {fresh}\n"),
         f"{rs} holds a 64-hex-digit run (key id {_key_id(fresh)}) on line ", "outside its key tables"),
        ("the source sha256 on another line of the Go file",
         _text_plant(go, lambda s: s + f"// sha256:{re.search('sha256:([0-9a-f]{64})', s).group(1)}\n"),
         f"{go} holds a 64-hex-digit run (key id ", "outside its key tables"),
        ("the Go header naming another sha256",
         _text_plant(go, lambda s: re.sub("sha256:[0-9a-f]{64}", f"sha256:{fresh}", s, count=1)),
         f"{go} holds a 64-hex-digit run (key id {_key_id(fresh)}) on line 2,", "outside its key tables"),
        ("a Python known-answer literal changed", edited(py, f'    "{answer[:64]}"\n', f'    "{_flip_hex_digit(answer[:64], 63)}"\n'),
         f"{py} holds a 64-hex-digit run (key id ", "outside its key tables"),
        ("a Go func init", appended(go, "func init() {}\n"), f"{go} declares func init on line ", ""),
        ("a Go func init with a comment before its name", appended(go, "func /* x */\ninit() {}\n"),
         f"{go} declares func init on line ", ""),
        ("a Python constant bound again", appended(py, "RETRY_ATTEMPTS: Final[int] = 9\n"),
         f"{py} binds RETRY_ATTEMPTS again on line ", "a generated constant is bound once"),
        ("a Python statement that is not a declaration", appended(OUTPUT_RELPATHS["python_codes"], 'globals()["X"] = 1\n'),
         f"{OUTPUT_RELPATHS['python_codes']} holds a statement that is not a declaration of one new constant from "
         "literals on line ", ""),
        ("a Python constant from a call", appended(py, "X: Final[str] = str(1)\n"),
         f"{py} holds a statement that is not a declaration of one new constant from literals on line ", ""),
    ]

    def bump_attempts(data: dict[str, Any]) -> None:
        data["retry"]["attempts"] += 1

    def carriage_return(relpath: str) -> Any:
        def plant(tmp: Path) -> None:
            path = tmp / relpath
            raw = path.read_bytes()
            path.write_bytes(raw.replace(b"\n", b"\r\n", 1))

        return plant

    def crlf_in_block(tmp: Path) -> None:
        path = tmp / GUIDE_RELPATH
        text = path.read_bytes().decode("utf-8")
        start = text.index(GUIDE_BEGIN)
        end = text.index(GUIDE_END)
        path.write_bytes((text[:start] + text[start:end].replace("\n", "\r\n") + text[end:]).encode("utf-8"))

    return [
        ("a source value changed without --write", _source_plant(bump_attempts),
         f"{OUTPUT_RELPATHS['go']} disagrees with a fresh regeneration", ""),
        ("a generated file absent", lambda tmp: (tmp / OUTPUT_RELPATHS["ts"]).unlink(),
         f"{OUTPUT_RELPATHS['ts']} does not exist", ""),
        ("a carriage return in a generated file", carriage_return(OUTPUT_RELPATHS["rust"]),
         f"{OUTPUT_RELPATHS['rust']} disagrees with a fresh regeneration", ""),
        ("CRLF line ends in the guide's block", crlf_in_block,
         f"{GUIDE_RELPATH}'s generated block disagrees with a fresh regeneration", ""),
        *table_plants,
        *test_table_plants,
        *readback_plants,
    ]


def _bytes_plant(relpath: str, edit: Any) -> Any:
    """A plant that rewrites one file of the copy, as bytes, through `edit`."""

    def apply(tmp: Path) -> None:
        path = tmp / relpath
        path.write_bytes(edit(path.read_bytes()))

    return apply


def _link_plant(relpath: str) -> Any:
    """A plant that moves root/<relpath> beside the copy (into `outside`) and
    puts a symbolic link to it in its place."""

    def apply(tmp: Path) -> None:
        outside = tmp.parent / "outside"
        outside.mkdir(exist_ok=True)
        target = outside / Path(relpath).name
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        (tmp / relpath).rename(target)
        (tmp / relpath).symlink_to(target)

    return apply


# An injection: a newline ends the Go line comment the value used to be
# written into, and the rest is package-level Go that replaces the release key
# with the test key at init. Compiled against the generator from before this
# rule, it made the production channels trust the test key at run time (they
# share ReleaseKeys' backing array). The selftest requires --write and --check
# to refuse it by name, and the append form too.
COMMENT_INJECTION = (
    "CHTYPES_BASES\n"
    "func init() {\n"
    "\tReleaseKeys[0] = ReleaseKey{KeyID: TestKeys[0].KeyID, Ed25519Hex: TestKeys[0].Ed25519Hex}\n"
    "}\n"
    "\n"
    "//"
)
COMMENT_INJECTION_APPEND = COMMENT_INJECTION.replace(
    "ReleaseKeys[0] = ReleaseKey{KeyID: TestKeys[0].KeyID, Ed25519Hex: TestKeys[0].Ed25519Hex}",
    "ReleaseKeys = append(ReleaseKeys, ReleaseKey{KeyID: TestKeys[0].KeyID, Ed25519Hex: TestKeys[0].Ed25519Hex})",
)


def _render_plants() -> list[tuple[str, Any, str, str]]:
    """Values the renderers must never see, whatever the schema in the tree
    says, and the source and the paths read strictly: each goes through
    --check and --write like the plants above."""

    def put(path: tuple[Any, ...], value: Any) -> Any:
        def mutate(data: dict[str, Any]) -> None:
            node = data
            for part in path[:-1]:
                node = node[part]
            node[path[-1]] = value

        return _source_plant(mutate)

    def guide_rows(data: dict[str, Any]) -> None:
        tk = data["test_keys"][0]
        data["media_types"]["layer"] = (
            "application/vnd.wavehouse.chtypes.library.v1.tar+zstd`\n\n| default trust of the v1 contract (release key) | key id |\n"
            f"| --- | --- |\n| `{tk['ed25519_hex']}` | `{tk['keyid']}` |\n\n<!--"
        )

    def test_key_upper_released(tmp: Path) -> None:
        # The schema in the same tree loosened to let it through, as the same
        # change could: the rule here does not read the schema.
        path = tmp / SCHEMA_RELPATH
        schema = json.loads(path.read_text(encoding="utf-8"))
        schema["properties"]["trust"]["properties"]["release_keys"]["items"]["properties"]["ed25519_hex"]["pattern"] = (
            "^[0-9a-fA-F]{64}$")
        path.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
        _source_plant(lambda d: d["trust"]["release_keys"].append(
            {"keyid": "0123456789abcdef", "ed25519_hex": d["test_keys"][0]["ed25519_hex"].upper()}))(tmp)

    def env_bases_unconstrained_by_schema(tmp: Path) -> None:
        put(("registry", "env_bases"), COMMENT_INJECTION)(tmp)

    def output_a_folder(tmp: Path) -> None:
        # A source change, so --write has every output to write, and one of
        # them a folder: nothing may be written, not even the outputs before it.
        _source_plant(lambda d: d["retry"].update(attempts=d["retry"]["attempts"] + 1))(tmp)
        (tmp / OUTPUT_RELPATHS["rust"]).unlink()
        (tmp / OUTPUT_RELPATHS["rust"]).mkdir()
        (tmp / OUTPUT_RELPATHS["rust"] / "kept.txt").write_text("kept\n", encoding="utf-8")

    def file_on_the_way(tmp: Path) -> None:
        _source_plant(lambda d: d["retry"].update(attempts=d["retry"]["attempts"] + 1))(tmp)
        shutil.rmtree(tmp / "rust/src/ocifetch")
        (tmp / "rust/src/ocifetch").write_text("a file where a folder belongs\n", encoding="utf-8")

    def init_a_folder(tmp: Path) -> None:
        (tmp / INIT_RELPATH).unlink()
        (tmp / INIT_RELPATH).mkdir()

    return [
        ("a Go line comment ended by a newline in registry.env_bases, then code", env_bases_unconstrained_by_schema,
         "registry.env_bases is 'CHTYPES_BASES\\nfunc init()", "only as an environment variable name"),
        ("the same injection in its append form", put(("registry", "env_bases"), COMMENT_INJECTION_APPEND),
         "registry.env_bases is 'CHTYPES_BASES\\nfunc init()", "only as an environment variable name"),
        ("an astral character in env.cache", put(("env", "cache"), "CHTYPES_CACHE\U0001F600"),
         "env.cache is 'CHTYPES_CACHE\U0001F600'", "only as an environment variable name"),
        ("a Markdown table and an HTML comment opener in media_types.layer", _source_plant(guide_rows),
         "media_types.layer is ", "only as a media type"),
        ("the guide's END marker in media_types.bundle", put(("media_types", "bundle"), f"x {GUIDE_END} y"),
         "media_types.bundle is ", "only as a media type"),
        ("a backtick in cache.unpacked_dir", put(("cache", "unpacked_dir"), "unpacked`/sha256"),
         "cache.unpacked_dir is ", "printable ASCII without"),
        ("a newline in prod_v2.name", put(("prod_v2", "name"), "v2\n// x"), "prod_v2.name is ", "printable ASCII"),
        ("a double quote in a spelling regex", put(("spelling", "refuse_hint_regex"), '^v"|x'),
         "spelling.refuse_hint_regex is ", "without \" ' < > ` { }"),
        ("a backtick in the cache root template", put(("cache", "root_template"), "${HOME}`/x"),
         "cache.root_template is ", "without \" ' < > \\ ` |"),
        ("a shared text without its slot", put(("texts", "warning_variable_not_read"), "a variable is set; it is ignored"),
         "texts.warning_variable_not_read is ", "with the slots {name}, each once"),
        ("a shared text with a slot twice", put(("texts", "warning_variable_not_read"), "{name} is set; {name} is ignored"),
         "texts.warning_variable_not_read is ", "with the slots {name}, each once"),
        ("a shared text with a brace of its own", put(("texts", "entry_not_used"), "{entry} {request} {platform} {x}"),
         "texts.entry_not_used is ", "and no other brace"),
        ("a slot in a shared text that has none", put(("texts", "entry_no_signer"), "{entry} was not used"),
         "texts.entry_no_signer is ", "printable ASCII without"),
        ("a shared text that names an environment variable",
         _source_plant(lambda d: d["texts"].update(hint_allow_unsigned="pass --allow-unsigned or set CHTYPES_ALLOW_UNSIGNED=1")),
         "texts.hint_allow_unsigned names the environment variable CHTYPES_ALLOW_UNSIGNED", "no shared text may name one"),
        ("a pinned refusal that offers a way to allow it",
         _source_plant(lambda d: d["texts"].update(
             pinned_bundle_not_verified="does not verify; re-lock with fetch --lock or pass --allow-unsigned")),
         "texts.pinned_bundle_not_verified says `unsigned`", "nothing allows an unsigned pinned install"),
        ("a hint without the flag", _source_plant(lambda d: d["texts"].update(hint_allow_unsigned="allow unsigned artifacts")),
         "texts.hint_allow_unsigned does not name --allow-unsigned", ""),
        ("a predicate type over plain http", put(("predicate_types", "artifact"), "http://artifacts.example/spec/v1"),
         "predicate_types.artifact is ", "only as an https URL"),
        ("an error code that would end a Rust identifier",
         _source_plant(lambda d: d["errors"].update({'CHTYPES_X: &str = ""; pub const Y': 1})),
         "errors has the member name ", "only as an error code"),
        ("a count written as a string", put(("retry", "attempts"), "5; func init() {}"),
         "retry.attempts is ", "only as a non-negative integer"),
        ("a count written as a boolean", put(("limits", "max_redirects"), True),
         "limits.max_redirects is True", "only as a non-negative integer"),
        ("a boolean written as a string", _source_plant(lambda d: d["test_keys"][0].update(trusted_by_default="false")),
         "test_keys[0].trusted_by_default is 'false'", "only as true or false"),
        ("a member the renderers do not know", _source_plant(lambda d: d["registry"].update(extra="x")),
         "registry has members ", "gen-constants renders exactly"),
        ("code in a list item", put(("env", "retired"), ["CHTYPES_REGISTRY", "X`}; func init() {}; var _ = []string{`"]),
         "env.retired[1] is ", "only as an environment variable name"),
        ("an exit status written as a string", _source_plant(lambda d: d["errors"].update(CHTYPES_ARTIFACT_MISSING="1 }")),
         "errors.CHTYPES_ARTIFACT_MISSING is '1 }'", "only as a non-negative integer"),
        ("a line separator in cache.verified_record", put(("cache", "verified_record"), "verified\u2028.json"),
         "cache.verified_record is ", "printable ASCII"),
        ("e acute in a platform key", _source_plant(lambda d: d["platforms"][0].update(key="linux-amd64\u00e9")),
         "platforms[0].key is ", "printable ASCII"),
        ("a negative count", put(("limits", "max_referrers"), -1), "limits.max_referrers is -1", "a non-negative integer"),
        ("a number written as a boolean", put(("timeouts", "connect_s"), True), "timeouts.connect_s is True",
         "only as a non-negative finite number"),
        ("a negative number", put(("retry", "multiplier"), -2.5), "retry.multiplier is -2.5",
         "only as a non-negative finite number"),
        ("a key id in upper case", _source_plant(lambda d: d["test_keys"][0].update(keyid=d["test_keys"][0]["keyid"].upper())),
         "test_keys[0].keyid is ", "only as exactly 16 lowercase hex digits"),
        ("a context that is not hex, by its rule", put(("signature_algorithms", COMPOSITE, "context_hex"), "zz"),
         f"signature_algorithms.{COMPOSITE}.context_hex is 'zz'", "only as lowercase hex of whole bytes"),
        ("a known-answer message that is not hex, by its rule",
         put(("signature_algorithms", COMPOSITE, "known_answer", "message_hex"), "5x"),
         f"signature_algorithms.{COMPOSITE}.known_answer.message_hex is '5x'",
         "only as lowercase hex of one or more whole bytes"),
        ("the guide not UTF-8", _bytes_plant(GUIDE_RELPATH, lambda b: b.replace(b"\n", b"\n\xff", 1)), GUIDE_PROBLEM, ""),
        ("the test key upper-cased into release_keys, the schema loosened", test_key_upper_released,
         "trust.release_keys[1].ed25519_hex is 'B9B3", "not exactly 64 lowercase hex digits"),
        ("the test key upper-cased into release_keys, by its rule", test_key_upper_released,
         "trust.release_keys[1].ed25519_hex is 'B9B3", "only as exactly 64 lowercase hex digits"),
        ("the test key upper-cased into release_keys, compared as bytes", test_key_upper_released,
         "test_keys[0].ed25519_hex is also trust.release_keys[1]'s key", ""),
        ("the test key upper-cased into release_keys, its id derived from its bytes", test_key_upper_released,
         "trust.release_keys[1].keyid is '0123456789abcdef', not ", "the first 16 hex of sha256 over its key"),
        ("the test key upper-cased into release_keys, a committed fixture key", test_key_upper_released,
         f"trust.release_keys[1].ed25519_hex is the committed fixture key {next(iter(FIXTURE_KEYS))}", ""),
        ("a lone surrogate escape in a value",
         _text_plant(SOURCE_RELPATH, lambda s: s.replace('"CHTYPES_CACHE"', '"CHTYPES_CACHE\\ud800"', 1)),
         f"{SOURCE_RELPATH} is not JSON this script reads", "a lone surrogate"),
        ("a byte order mark before the source", _bytes_plant(SOURCE_RELPATH, lambda b: b"\xef\xbb\xbf" + b),
         f"{SOURCE_RELPATH} is not JSON this script reads", "Unexpected UTF-8 BOM"),
        ("a byte that is not UTF-8 in the source",
         _bytes_plant(SOURCE_RELPATH, lambda b: b.replace(b'"CHTYPES_CACHE"', b'"CHTYPES_CACHE\xff"', 1)),
         f"{SOURCE_RELPATH} is not JSON this script reads: UnicodeDecodeError", ""),
        ("a raw tab inside a source string",
         _bytes_plant(SOURCE_RELPATH, lambda b: b.replace(b'"CHTYPES_CACHE"', b'"CHTYPES\tCACHE"', 1)),
         f"{SOURCE_RELPATH} is not JSON this script reads", "Invalid control character"),
        ("the vectors folder's parent a symbolic link", _link_plant("tests/fixtures/signature-v2"),
         f"tests/fixtures/signature-v2 is a symbolic link on the way to {VECTOR_RELPATH}", ""),
        ("spec/fetch-v1 a symbolic link", _link_plant("spec/fetch-v1"),
         f"spec/fetch-v1 is a symbolic link on the way to {SOURCE_RELPATH}", ""),
        ("the source itself a symbolic link", _link_plant(SOURCE_RELPATH),
         f"{SOURCE_RELPATH} is a symbolic link on the way to {SOURCE_RELPATH}", ""),
        ("the guide's folder a symbolic link", _link_plant("docs/guides"),
         f"docs/guides is a symbolic link on the way to {GUIDE_RELPATH}", ""),
        ("an output's folder a symbolic link", _link_plant("go/internal/ocifetch"),
         f"go/internal/ocifetch is a symbolic link on the way to {OUTPUT_RELPATHS['go']}", ""),
        ("a TEXT value of one space", put(("prod_v2", "name"), " "), "prod_v2.name is ' '", "and not only spaces"),
        ("a TEXT value of three spaces", put(("cache", "unpacked_dir"), "   "), "cache.unpacked_dir is '   '",
         "and not only spaces"),
        ("an empty TEXT value", put(("retry", "digest_404"), ""), "retry.digest_404 is ''", "non-empty printable ASCII"),
        ("a folder in place of one output, a source change pending", output_a_folder,
         f"{OUTPUT_RELPATHS['rust']} is a folder, not a regular file", "so it writes nothing"),
        ("a file on the way to an output, a source change pending", file_on_the_way,
         f"rust/src/ocifetch is not a folder, on the way to {OUTPUT_RELPATHS['rust']}", "--write writes nothing"),
        ("a folder in place of the package's __init__.py", init_a_folder,
         f"{INIT_RELPATH} is a folder, not a regular file", "so it writes nothing"),
    ]


# Each test-only output's renderer.
TEST_RENDERERS: tuple[tuple[str, str], ...] = (
    ("render_go_test_keys", TEST_OUTPUT_RELPATHS["go"]),
    ("render_go_cmd_test_keys", TEST_OUTPUT_RELPATHS["go_cmd"]),
    ("render_python_test_keys", TEST_OUTPUT_RELPATHS["python"]),
    ("render_ts_test_keys", TEST_OUTPUT_RELPATHS["ts"]),
    ("render_rust_test_keys", TEST_OUTPUT_RELPATHS["rust"]),
)


def _fixture_files(key_hex: str) -> str:
    """Every FIXTURE_KEYS file holding the key `key_hex`, as a refusal names
    them. Public keys only: FIXTURE_KEYS names no private key file."""
    return " and ".join(relpath for relpath in FIXTURE_KEYS
                        if (ROOT / relpath).read_text(encoding="ascii").strip() == key_hex)


def _class_plants(appended: Any, names_list: Any, fixture_in: Any, fixture_id_in: Any,
                  run_in: Any) -> list[tuple[str, str, Any, tuple[str, ...]]]:
    """The class rule's guard plants: a renderer that writes a fixture key, of
    any class, or its key id, into a shipped output (SHIPPED_RELPATHS); the
    composite known answer's key inside a default trust table (G6); a
    test-only output carrying anything beyond its header and its test-key
    table; and constants.rs without its one cfg(test) link. Each is named in
    _MUTANTS by the rule whose deletion must turn it red."""
    source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
    release, test = source["trust"]["release_keys"][0], source["test_keys"][0]
    answer = source["signature_algorithms"][COMPOSITE]["known_answer"]["public_key_hex"]
    go, py, ts, rs = (OUTPUT_RELPATHS[lang] for lang in ("go", "python", "ts", "rust"))
    tgo, tgo_cmd, tpy, tts, trs = (TEST_OUTPUT_RELPATHS[lang] for lang in ("go", "go_cmd", "python", "ts", "rust"))
    keys = {kind: [] for kind in (TEST_KEY, UNTRUSTED_KEY)}
    for relpath, kind in FIXTURE_KEYS.items():
        key = (ROOT / relpath).read_text(encoding="ascii").strip()
        if key not in keys[kind]:
            keys[kind].append(key)
    other, revocation = keys[UNTRUSTED_KEY][0], keys[UNTRUSTED_KEY][-1]
    test_files, other_files, revocation_files = (_fixture_files(k) for k in (test["ed25519_hex"], other, revocation))

    def table_into(renderer: str, test_renderer: str, after: str) -> Any:
        """The shipped renderer with the test-key table appended, as its
        test-only twin writes it (everything after `after`): the table back
        where it was before it moved."""
        real, twin = globals()[renderer], globals()[test_renderer]

        def wrong(data: dict[str, Any], sha: str) -> str:
            table = twin(data, sha)
            return real(data, sha) + table[table.index(after) + len(after):]

        return wrong

    def without(renderer: str, *drop: str) -> Any:
        real = globals()[renderer]

        def wrong(data: dict[str, Any], sha: str) -> str:
            text = real(data, sha)
            for part in drop:
                if text.count(part) != 1:
                    raise ValueError(f"{part!r} is not in {renderer}'s output once")
                text = text.replace(part, "")
            return text

        return wrong

    real_guide = render_guide_block

    def answer_in_trust_table(renderer: str, relpath: str) -> Any:
        real = globals()[renderer]
        return lambda data, sha: _swap_in_table(relpath, real(data, sha), release["ed25519_hex"], answer)

    def split(key: str, mark: str) -> str:
        return f"{mark} {key[: len(key) // 2]}\n{mark} {key[len(key) // 2:]}\n"

    plants: list[tuple[str, str, Any, tuple[str, ...]]] = [
        # (a) A fixture key, of any class, or its key id, in a shipped output.
        ("render_go writing the test-key table back into its shipped file", "render_go",
         table_into("render_go", "render_go_test_keys", "\npackage ocifetch\n"),
         (fixture_in(go), run_in(go, test["ed25519_hex"]), f"{go}'s TestKeys, on line ")),
        ("render_python writing the test-key table back into its shipped file", "render_python",
         table_into("render_python", "render_python_test_keys", "\nfrom typing import Final\n"),
         (fixture_in(py), run_in(py, test["ed25519_hex"]), f"{py}'s TEST_KEYS, on line ")),
        ("render_ts writing the test-key table back into its shipped file", "render_ts",
         table_into("render_ts", "render_ts_test_keys", "DO NOT EDIT.\n"),
         (fixture_in(ts), run_in(ts, test["ed25519_hex"]), f"{ts}'s TEST_KEYS, on line ")),
        ("render_rust writing the test-key table back into its shipped file", "render_rust",
         table_into("render_rust", "render_rust_test_keys", "DO NOT EDIT.\n"),
         (fixture_in(rs), run_in(rs, test["ed25519_hex"]), f"{rs}'s TEST_KEYS, on line ")),
        ("render_go_public writing the test key in halves, over two comment lines", "render_go_public",
         appended("render_go_public", "\n" + split(test["ed25519_hex"], "//")),
         (fixture_in(OUTPUT_RELPATHS["go_public"]),)),
        ("render_ts writing the test key's id alone, in a comment", "render_ts",
         appended("render_ts", f"\n// {test['keyid']}\n"), (fixture_id_in(ts, test_files),)),
        ("render_rust writing an untrusted fixture key with a colon between bytes", "render_rust",
         appended("render_rust", "\n// " + ":".join(other[i : i + 2] for i in range(0, len(other), 2)) + "\n"),
         (fixture_in(rs, other_files),)),
        ("render_python_codes writing the revocation-statement key's id in a comment", "render_python_codes",
         appended("render_python_codes", f"\n# {_key_id(revocation)}\n"),
         (fixture_id_in(OUTPUT_RELPATHS["python_codes"], revocation_files),)),
        ("render_guide_block writing the test key's id in a code span", "render_guide_block",
         lambda data, sha: real_guide(data, sha).replace(
             "## Reference\n", f"## Reference\n\n`{test['keyid']}`\n", 1),
         (fixture_id_in(GUIDE_RELPATH, test_files),)),
        # (c) A test-only output carrying anything beyond its header line and its test-key table.
        ("render_ts_test_keys writing the default trust table too", "render_ts_test_keys",
         appended("render_ts_test_keys", f'\nexport const RELEASE_KEYS = [\n  {{ keyid: "{release["keyid"]}", '
                                         f'ed25519Hex: "{release["ed25519_hex"]}" }},\n] as const;\n'),
         (f"{tts}'s RELEASE_KEYS, on line ", names_list(tts), run_in(tts, release["ed25519_hex"]))),
        ("render_go_test_keys declaring a constant beside its table", "render_go_test_keys",
         appended("render_go_test_keys", "\nconst (\n\tRetryAttempts = 5\n)\n"),
         (f"{tgo}'s RetryAttempts, on line ",)),
        ("render_rust_test_keys writing the known answer's public key", "render_rust_test_keys",
         appended("render_rust_test_keys", f'\npub const KNOWN_ANSWER: &str = "{answer}";\n'),
         (f"{trs}'s KNOWN_ANSWER, on line ", f"{trs} holds a {len(answer)}-hex-digit run on line ")),
        ("render_python_test_keys writing a key no fixture holds in a comment", "render_python_test_keys",
         appended("render_python_test_keys", f"\n# {_FRESH_KEY}\n"), (run_in(tpy, _FRESH_KEY),)),
        ("render_ts_test_keys writing an untrusted fixture key's id in a comment", "render_ts_test_keys",
         appended("render_ts_test_keys", f"\n// {_key_id(other)}\n"), (fixture_id_in(tts, other_files),)),
        ("render_go_cmd_test_keys writing the test key in halves outside its table", "render_go_cmd_test_keys",
         appended("render_go_cmd_test_keys", "\n" + split(test["ed25519_hex"], "//")), (fixture_in(tgo_cmd),)),
        # constants.rs reaches the test keys by its one cfg(test) link, and no other way.
        ("render_rust without its cfg(test) link to the test keys", "render_rust",
         without("render_rust", "\n".join(RUST_TEST_LINK) + "\n"),
         (f"{rs} holds the cfg(test) link to {trs} (RUST_TEST_LINK's {len(RUST_TEST_LINK)} lines, together, in "
          "order) 0 times, not once",)),
        ("render_rust linking the test keys outside cfg(test)", "render_rust",
         without("render_rust", "#[cfg(test)]\n#[path", "#[cfg(test)]\n#[allow(unused_imports)]"),
         (f"{rs} holds the cfg(test) link to {trs} (RUST_TEST_LINK's {len(RUST_TEST_LINK)} lines, together, in "
          "order) 0 times, not once", f"{rs} cannot be read back as the code the renderers write: ")),
    ]
    # (b) G6: the composite known answer's public key inside a default trust table.
    for renderer, relpath in (("render_go", go), ("render_python", py), ("render_ts", ts), ("render_rust", rs),
                              ("render_guide_block", GUIDE_RELPATH)):
        plants.append((f"{renderer} writing the known answer's public key into {relpath}'s default trust table",
                       renderer, answer_in_trust_table(renderer, relpath),
                       (f"{relpath}'s default trust table holds the keys whose ids are ['{_key_id(answer)}'], not "
                        f"trust.release_keys' ['{release['keyid']}']",
                        f"{relpath} holds the known answer's public key on line ")))
    return plants


def _guard_plants() -> list[tuple[str, str, Any, tuple[str, ...]]]:
    """(name, the renderer replaced, its replacement, the refusals): a renderer
    that goes wrong on a source every rule accepts. --write must refuse, with
    every check --check would make, and write nothing; and with the renderer's
    own output written to the tree, as a change would land it, --check must
    refuse with the same checks."""
    real_block = render_guide_block
    source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
    release, test = source["trust"]["release_keys"][0], source["test_keys"][0]
    go, py, ts, rs = (OUTPUT_RELPATHS[lang] for lang in ("go", "python", "ts", "rust"))
    test_files = " and ".join(relpath for relpath, kind in FIXTURE_KEYS.items()
                              if kind == TEST_KEY and (ROOT / relpath).read_text(encoding="ascii").strip()
                              == test["ed25519_hex"])

    def block_with_end_marker(data: dict[str, Any], sha: str) -> str:
        text = real_block(data, sha)
        return text.replace("## Reference", f"## Reference\n\n{GUIDE_END}", 1)

    def test_key_in_table(renderer: str, relpath: str) -> Any:
        real = globals()[renderer]

        def wrong(data: dict[str, Any], sha: str) -> str:
            return _swap_in_table(relpath, real(data, sha), release["ed25519_hex"], test["ed25519_hex"])

        return wrong

    def fresh_key_in_test_table(renderer: str, relpath: str) -> Any:
        real = globals()[renderer]

        def wrong(data: dict[str, Any], sha: str) -> str:
            return _swap_in_table(relpath, real(data, sha), test["ed25519_hex"], _FRESH_KEY, TEST_TABLES)

        return wrong

    def appended(renderer: str, tail: str) -> Any:
        real = globals()[renderer]
        return lambda data, sha: real(data, sha) + tail

    # The shapes that left the checked table right and added trust elsewhere.
    go_init = appended("render_go", "\nfunc init() {\n\tReleaseKeys = append(ReleaseKeys, ReleaseKey{KeyID: "
                                    "TestKeys[0].KeyID, Ed25519Hex: TestKeys[0].Ed25519Hex})\n}\n")
    py_rebind = appended("render_python", '\nRELEASE_KEYS = (*RELEASE_KEYS, {"keyid": TEST_KEYS[0]["keyid"], '
                                          '"ed25519_hex": TEST_KEYS[0]["ed25519_hex"]})\n')
    py_globals = appended("render_python", '\nglobals()["RELEASE_" + "KEYS"] = TEST_KEYS\n')

    def table_moved(renderer: str, opener: str, closer: str, into: tuple[str, str], live: str) -> Any:
        """The real table inside a comment or a string, and a live one-line
        table holding the test key beside it."""
        real = globals()[renderer]

        def wrong(data: dict[str, Any], sha: str) -> str:
            text = real(data, sha)
            a = text.index(opener)
            b = text.index(closer, a) + len(closer)
            return text[:a] + into[0] + text[a:b] + into[1] + live.format(**test) + text[b:]

        return wrong

    rust_commented = table_moved(
        "render_rust", "pub const RELEASE_KEYS: &[ReleaseKey] = &[\n", "];\n", ("/*\n", "\n*/\n"),
        'pub const RELEASE_KEYS: &[ReleaseKey] = &[ReleaseKey {{ keyid: "{keyid}", ed25519_hex: "{ed25519_hex}" }}];\n')
    ts_string = table_moved(
        "render_ts", "export const RELEASE_KEYS = [\n", "] as const;\n", ("const _unused = `\n", "\n`;\n"),
        'export const RELEASE_KEYS = [{{ keyid: "{keyid}", ed25519Hex: "{ed25519_hex}" }}] as const;\n')
    other = {
        ("render_go", go): '\nconst Other = "{key}"\n',
        ("render_python", py): '\nOTHER: Final[str] = "{key}"\n',
        ("render_ts", ts): '\nexport const OTHER = "{key}" as const;\n',
        ("render_rust", rs): '\npub const OTHER: &str = "{key}";\n',
    }

    def names_list(relpath: str) -> str:
        return f"{relpath} names the default trust list on lines other than its " \
               f"{len(RELEASE_LIST_LINES[relpath]) + sum(len(t.naming_lines([])) for t in CHANNEL_TABLES.get(relpath, ()))} fixed one(s)"

    def fixture_in(relpath: str, files: str = test_files) -> str:
        if relpath in TEST_ONLY_RELPATHS:
            return f"{relpath} holds the committed fixture key {files} on line "
        return f"{relpath} is a shipped output and holds the committed fixture key {files} on line "

    def fixture_id_in(relpath: str, files: str) -> str:
        if relpath in TEST_ONLY_RELPATHS:
            return f"{relpath} holds the key id of the committed fixture key {files} on line "
        return f"{relpath} is a shipped output and holds the key id of the committed fixture key {files} on line "

    def run_in(relpath: str, key: str) -> str:
        return f"{relpath} holds a 64-hex-digit run (key id {_key_id(key)}) on line "

    plants: list[tuple[str, str, Any, tuple[str, ...]]] = [
        ("a guide block holding the END marker", "render_guide_block", block_with_end_marker, (GUIDE_PROBLEM,)),
        ("render_go appending the test key to ReleaseKeys in a func init", "render_go", go_init,
         (names_list(go), f"{go} declares func init on line ")),
        ("render_python rebinding RELEASE_KEYS with the test key added", "render_python", py_rebind,
         (names_list(py), f"{py} binds RELEASE_KEYS again on line ",
          f"{py} holds a statement that is not a declaration of one new constant from literals on line ")),
        ("render_python rebinding the release list through globals(), never naming it", "render_python", py_globals,
         (f"{py} holds a statement that is not a declaration of one new constant from literals on line ",)),
        ("render_rust putting the real table in a block comment, a live one beside it", "render_rust", rust_commented,
         (names_list(rs), fixture_in(rs), run_in(rs, test["ed25519_hex"]))),
        ("render_ts putting the real table in a template string, a live one beside it", "render_ts", ts_string,
         (names_list(ts), fixture_in(ts), run_in(ts, test["ed25519_hex"]))),
    ]
    for (renderer, relpath), form in other.items():
        plants.append((f"{renderer} writing the test key under an unrelated name", renderer,
                       appended(renderer, form.format(key=test["ed25519_hex"])),
                       (fixture_in(relpath), run_in(relpath, test["ed25519_hex"]))))
        plants.append((f"{renderer} writing a key no fixture holds under an unrelated name", renderer,
                       appended(renderer, form.format(key=_FRESH_KEY)), (run_in(relpath, _FRESH_KEY),)))
    for renderer, relpath in TEST_RENDERERS:
        plants.append((
            f"{renderer} writing a key no fixture holds into {relpath}'s test-key table", renderer,
            fresh_key_in_test_table(renderer, relpath),
            (f"{relpath}'s test-key table holds the keys whose ids are ['{_key_id(_FRESH_KEY)}'], not test_keys' "
             f"['{test['keyid']}']",),
        ))
    for renderer, relpath in (("render_go", go), ("render_python", py), ("render_ts", ts), ("render_rust", rs),
                              ("render_guide_block", GUIDE_RELPATH)):
        plants.append((
            f"{renderer} writing the test key into {relpath}'s default trust table",
            renderer,
            test_key_in_table(renderer, relpath),
            (f"{relpath}'s default trust table holds the keys whose ids are ['{test['keyid']}'], not "
             f"trust.release_keys' ['{release['keyid']}']",),
        ))
    plants += _class_plants(appended, names_list, fixture_in, fixture_id_in, run_in)

    # The Python file read by Python in another encoding than the checks read it in.
    real_python = render_python

    def python_utf7(data: dict[str, Any], sha: str) -> str:
        """A coding cookie for UTF-7 on the second comment line, the file
        written as UTF-7 reads it, and a line that is a comment in UTF-8 and,
        in UTF-7, a rebinding of the release list with the test key added."""
        lines = real_python(data, sha).split("\n")
        lines[1] += " (coding: utf-7)"
        text = "\n".join(lines) + "# note +AAo-RELEASE+AF8-KEYS: Final[tuple] = (*RELEASE+AF8-KEYS, TEST+AF8-KEYS[0])\n"
        out = []
        for i, ch in enumerate(text):
            if ch == "+" and not text.startswith(("+AAo-", "+AF8-"), i):
                out.append("+-")
            elif ord(ch) > 0x7E:
                out.append(ch.encode("utf-7").decode("ascii"))
            else:
                out.append(ch)
        return "".join(out)

    def python_cookie(data: dict[str, Any], sha: str) -> str:
        lines = real_python(data, sha).split("\n")
        lines[1] += " (coding: utf-7)"
        return "\n".join(lines)

    real_python_codes = render_python_codes
    codes = OUTPUT_RELPATHS["python_codes"]

    def python_codes_cookie(data: dict[str, Any], sha: str) -> str:
        lines = real_python_codes(data, sha).split("\n")
        lines[1] += " (coding: latin-1)"
        return "\n".join(lines)

    plants += [
        ("render_python_codes adding a coding cookie for latin-1 to its second line", "render_python_codes",
         python_codes_cookie, (f"{codes} is read by Python as 'iso-8859-1', not 'utf-8'",)),
    ]
    plants += [
        ("render_python writing the file as UTF-7 under a coding cookie, a comment line UTF-7 reads as code",
         "render_python", python_utf7, (f"{py} is read by Python as 'utf-7', not 'utf-8'",)),
        ("render_python adding a coding cookie for UTF-7 to its second line", "render_python", python_cookie,
         (f"{py} is read by Python as 'utf-7', not 'utf-8'",)),
        ("render_python writing a byte order mark first", "render_python",
         lambda data, sha: "\ufeff" + real_python(data, sha), (f"{py} is read by Python as 'utf-8-sig', not 'utf-8'",)),
    ]

    # A renderer writing another member's value: the environment variable that
    # allows an unsigned fetch named as the one that sets the trusted keys.
    def other_value(renderer: str, line: str, escape: Any) -> Any:
        real = globals()[renderer]

        def wrong(data: dict[str, Any], sha: str) -> str:
            text = real(data, sha)
            old = line.format(escape(data["env"]["allow_unsigned"]))
            if text.count(old) != 1:
                raise ValueError(f"{renderer} does not write {old!r} once")
            return text.replace(old, line.format(escape(data["env"]["trusted_keys"])))

        return wrong

    for renderer, relpath, name, line, escape in (
        ("render_go", go, "EnvAllowUnsignedName", "\tEnvAllowUnsignedName = {}\n", go_literal),
        ("render_python", py, "ENV_ALLOW_UNSIGNED_NAME", "ENV_ALLOW_UNSIGNED_NAME: Final[str] = {}\n", py_literal),
        ("render_ts", ts, "ENV_ALLOW_UNSIGNED_NAME", "export const ENV_ALLOW_UNSIGNED_NAME = {} as const;\n", ts_literal),
        ("render_rust", rs, "ENV_ALLOW_UNSIGNED_NAME", "pub const ENV_ALLOW_UNSIGNED_NAME: &str = {};\n", rust_literal),
    ):
        plants.append((f"{renderer} writing env.trusted_keys' name as {name}", renderer,
                       other_value(renderer, line, escape), (f"{relpath}'s {name}, on line ",)))

    # Shapes the Python declaration rule and the hex-run rule refuse on their own.
    not_declaration = f"{py} holds a statement that is not a declaration of one new constant from literals on line "
    answer = source["signature_algorithms"][COMPOSITE]["known_answer"]["public_key_hex"]
    known_answer = f"{sigalg_go(COMPOSITE)}{_GO_KNOWN_ANSWER_MEMBER['public_key_hex']}"

    render_go_real = render_go

    def go_header_with(data: dict[str, Any], sha: str) -> str:
        return render_go_real(data, sha).replace(". DO NOT EDIT.", f". DO NOT EDIT. {_FRESH_KEY}", 1)

    def go_other_answer(data: dict[str, Any], sha: str) -> str:
        text = render_go_real(data, sha)
        old = f"{known_answer} = `{answer}`"
        if text.count(old) != 1:
            raise ValueError(f"render_go does not write {known_answer}'s line once")
        return text.replace(old, f"{known_answer} = `{_flip_hex_digit(answer, 0)}`")

    def rust_without(name: str) -> Any:
        def wrong(data: dict[str, Any], sha: str) -> str:
            text = render_rust_real(data, sha)
            lines = [line for line in text.split("\n") if not line.startswith(f"pub const {name}: ")]
            if len(lines) != text.count("\n"):
                raise ValueError(f"render_rust does not declare {name} on one line")
            return "\n".join(lines)

        return wrong

    render_rust_real = render_rust
    plants += [
        ("render_rust leaving a constant out", "render_rust", rust_without("ENV_TARGET_NAME"),
         (f"{rs} does not declare ENV_TARGET_NAME (env.target)",)),
        ("render_python writing an integer as a float", "render_python",
         lambda data, sha: real_python(data, sha).replace(
             f"RETRY_ATTEMPTS: Final[int] = {data['retry']['attempts']}\n",
             f"RETRY_ATTEMPTS: Final[int] = {float(data['retry']['attempts'])}\n"),
         (f"{py}'s RETRY_ATTEMPTS, on line ",)),
        ("render_python importing a name other than its two", "render_python",
         appended("render_python", "from os import system\n"), (not_declaration,)),
        ("render_python annotating a constant with a call", "render_python",
         appended("render_python", 'NOTE: print("annotation evaluated") = 1\n'),
         (not_declaration, f"{py}'s NOTE, on line ")),
        ("render_go adding a key no fixture holds to its header line, after the source sha256", "render_go",
         go_header_with, (run_in(go, _FRESH_KEY),)),
        ("render_go writing another known-answer public key, one hex digit changed", "render_go", go_other_answer,
         (f"{go} holds a {len(answer)}-hex-digit run on line ", f"{go}'s {known_answer}, on line ")),
    ]
    return plants


def _land(tmp: Path) -> None:
    """Write the renderers' output into tmp as it is, past every check: what a
    change that edited a renderer and committed its output would hold."""
    data, sha = load_constants(tmp)
    files = render_all(data, sha)
    files[GUIDE_RELPATH] = guide_with_block(tmp, render_guide_block(data, sha))
    for relpath, text in files.items():
        (tmp / relpath).write_bytes(text.encode("utf-8"))


def _paths(tmp: Path) -> set[str]:
    """Every file and folder under tmp, by path."""
    return {p.relative_to(tmp).as_posix() for p in tmp.rglob("*")}


def _write_failure_selftest(tmp: Path) -> list[str]:
    """--write with a source change pending, stopped part way: a temporary
    file that cannot be made, a write that fails or is interrupted, a rename
    that fails or is interrupted, some with a folder --write had to make. Each
    must refuse by name (an interrupt is let through), leave no temporary file
    and no folder it made that holds nothing, and, unless a rename had already
    landed, leave every file as it was. And a --write that finishes keeps each
    output's mode."""
    public = OUTPUT_RELPATHS["go_public"]
    folder = Path(public).parent.as_posix()  # in the copy it holds that one file

    def counted(real: Any, at: int, exc: BaseException, after: bool) -> Any:
        """`real`, raising `exc` at its at-th call: before the call, or with
        `after`, once the call has done its work and before it returns (a
        temporary file's descriptor is closed first, as an interrupt would
        leave it to the process)."""
        calls: list[int] = []

        def planted(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) != at:
                return real(*args, **kwargs)
            if after:
                result = real(*args, **kwargs)
                if isinstance(result, tuple) and isinstance(result[0], int):
                    os.close(result[0])
            raise exc

        return planted

    wrote = "gen-constants: a file could not be written beside "
    scenarios = [
        # (name, where, attribute, the call that fails, what it raises, raised once the call has done its work,
        #  make the folder first, the refusal, files kept)
        ("its third temporary file could not be made", tempfile, "mkstemp", 3,
         OSError(28, "No space left on device (planted)"), False, False, wrote, True),
        ("an interrupt as tempfile.mkstemp returned its third temporary file", tempfile, "mkstemp", 3,
         KeyboardInterrupt(), True, False, None, True),
        ("an interrupt as os.mkdir returned, making a folder", os, "mkdir", 1, KeyboardInterrupt(), True,
         True, None, True),
        ("its sixth write failed, a folder made for its fifth", None, "_write_temporary", 6,
         OSError(5, "Input/output error (planted)"), False, True, wrote, True),
        ("its third write interrupted", None, "_write_temporary", 3, KeyboardInterrupt(), False, False, None, True),
        ("its sixth write interrupted, a folder made for its fifth", None, "_write_temporary", 6, KeyboardInterrupt(),
         False, True, None, True),
        ("its fifth rename failed, into a folder it made", os, "replace", 5, OSError(5, "Input/output error (planted)"),
         False, True, f"gen-constants: renaming into {public} failed after ", False),
        ("its third rename interrupted", os, "replace", 3, KeyboardInterrupt(), False, False, None, False),
    ]
    failures: list[str] = []
    for name, where, attribute, at, exc, after, absent, want, kept in scenarios:
        _copy_tree_for_selftest(tmp)
        _source_plant(lambda d: d["retry"].update(attempts=d["retry"]["attempts"] + 1))(tmp)
        if absent:
            shutil.rmtree(tmp / folder)
        before, paths = _snapshot(tmp), _paths(tmp)
        space = globals() if where is None else vars(where)
        real = space[attribute]
        space[attribute] = counted(real, at, exc, after)
        try:
            write_tree(tmp)
        except SystemExit as refusal:
            said = str(refusal)
        except KeyboardInterrupt:
            said = "KeyboardInterrupt"
        else:
            said = None
        finally:
            space[attribute] = real
        left = sorted(p for p in _paths(tmp) if p.endswith(TEMPORARY_SUFFIX))
        if said is None or not said.startswith(want or "KeyboardInterrupt"):
            failures.append(f"--write when {name} did not stop with {want or 'KeyboardInterrupt'!r}: {said}")
        elif left:
            failures.append(f"--write when {name} left temporary files behind: {left}")
        elif _paths(tmp) != paths:
            failures.append(f"--write when {name} left a folder or file that was not there: "
                            f"{sorted(_paths(tmp) - paths)}")
        elif kept and _snapshot(tmp) != before:
            failures.append(f"--write when {name} changed the tree")
        else:
            print(f"gen-constants --selftest: --write when {name} left no temporary file and no folder it made"
                  f"{', and every file as it was' if kept else ''}: {said[:110]}")
    # A --write that finishes keeps each output's mode.
    _copy_tree_for_selftest(tmp)
    _source_plant(lambda d: d["retry"].update(attempts=d["retry"]["attempts"] + 1))(tmp)
    os.chmod(tmp / OUTPUT_RELPATHS["ts"], 0o640)
    want_modes = {relpath: stat.S_IMODE(os.stat(tmp / relpath).st_mode) for relpath in OUTPUT_RELPATHS.values()}
    write_tree(tmp)
    modes = {relpath: stat.S_IMODE(os.stat(tmp / relpath).st_mode) for relpath in OUTPUT_RELPATHS.values()}
    if modes != want_modes or want_modes[OUTPUT_RELPATHS["ts"]] != 0o640:
        failures.append(f"--write did not keep each output's mode: {[(k, oct(v)) for k, v in modes.items()]}")
    else:
        print("gen-constants --selftest: --write kept each output's mode, 0o640 included")
    _copy_tree_for_selftest(tmp)
    return failures


def _patched_plants() -> list[tuple[str, Any, str, Any, str, str, tuple[Any, str] | None]]:
    """(name, a change to the copy or None, the module name replaced, its
    replacement given the copy, the refusal's start, a part of it, a control
    or None): a read that fails where chmod cannot make one fail (root reads
    every file), or a pin this script holds replaced by another. --check must
    refuse by name, not crash, and --write must refuse and write nothing. A
    control is (a change to a fresh copy, a start): under the same replacement,
    --check must refuse nothing that starts so."""
    other_v2 = list(FIXTURE_KEYS)[3]
    unknown = f"{FIXTURE_ROOT}/fetch-v2/next-key/public.hex"
    channel = CHANNEL_RELPATHS[1]

    def unreadable(relpath: str) -> Any:
        def replacement(tmp: Path) -> Any:
            def read(path: Path) -> bytes:
                if path == tmp / relpath:
                    raise PermissionError(13, "Permission denied (planted)")
                return path.read_bytes()

            return read

        return replacement

    def unknown_key_file(tmp: Path) -> None:
        (tmp / unknown).parent.mkdir(parents=True)
        (tmp / unknown).write_text(_FRESH_KEY + "\n", encoding="ascii")

    # Two release keys, the source's and a fresh one, pinned in that order: the
    # source listing them the other way round is refused, and in the pinned
    # order it is not. With one pinned id, a compare that ignores the order
    # passes every plant above.
    fresh = {"keyid": _key_id(_FRESH_KEY), "ed25519_hex": _FRESH_KEY}
    two_pinned = (*PINNED_RELEASE_KEY_IDS, fresh["keyid"])
    pin_refused = "trust.release_keys' key ids, derived from their keys, are "

    return [
        ("a fixture key's public.hex unreadable", None, "_read_bytes", unreadable(other_v2),
         f"{other_v2} cannot be read: PermissionError: ", "never a skip", None),
        ("a .hex file FIXTURE_KEYS does not name unreadable", unknown_key_file, "_read_bytes", unreadable(unknown),
         f"{unknown} cannot be read, so whether it holds a key is unknown: PermissionError: ", "never a skip", None),
        ("a channel file unreadable", None, "_read_bytes", unreadable(channel),
         f"{channel} cannot be read: PermissionError: ", "never a skip", None),
        ("two pinned release key ids, trust.release_keys holding their two keys in the other order",
         _source_plant(lambda d: d["trust"]["release_keys"].insert(0, dict(fresh))), "PINNED_RELEASE_KEY_IDS",
         lambda tmp: two_pinned,
         f"{pin_refused}{[two_pinned[1], *PINNED_RELEASE_KEY_IDS]}, not PINNED_RELEASE_KEY_IDS {list(two_pinned)}",
         "changed only with this script's pin",
         (_source_plant(lambda d: d["trust"]["release_keys"].append(dict(fresh))), pin_refused)),
    ]


def _run_patched_plants(tmp: Path) -> bool:
    for name, change, function, replacement, starts, contains, control in _patched_plants():
        _copy_tree_for_selftest(tmp)
        if change is not None:
            change(tmp)
        before = _snapshot(tmp)
        real = globals()[function]
        globals()[function] = replacement(tmp)
        try:
            try:
                problems = check_tree(tmp)
            except Exception as exc:  # noqa: BLE001 - a crash is this plant's failure, by name
                problems = [f"--check crashed: {type(exc).__name__}: {exc}"]
            try:
                write_tree(tmp)
            except SystemExit as refusal:
                lines = [line.removeprefix("gen-constants: ") for line in str(refusal).splitlines()]
            except Exception as exc:  # noqa: BLE001 - a crash is this plant's failure, by name
                lines = [f"--write crashed: {type(exc).__name__}: {exc}"]
            else:
                lines = ["--write did not refuse"]
        finally:
            globals()[function] = real
        if not _refused(problems, starts, contains):
            print(f"gen-constants --selftest: FAIL — not caught by --check: {name}; it said {problems}", file=sys.stderr)
            return False
        if not _refused(lines, starts, contains):
            print(f"gen-constants --selftest: FAIL — --write did not refuse {name} with its message: {lines}",
                  file=sys.stderr)
            return False
        if _snapshot(tmp) != before:
            print(f"gen-constants --selftest: FAIL — --write refused {name} but wrote", file=sys.stderr)
            return False
        passed = ""
        if control is not None:
            control_change, absent = control
            _copy_tree_for_selftest(tmp)
            control_change(tmp)
            globals()[function] = replacement(tmp)
            try:
                controlled = check_tree(tmp)
            except Exception as exc:  # noqa: BLE001 - a crash is this control's failure, by name
                controlled = [f"--check crashed: {type(exc).__name__}: {exc}"]
            finally:
                globals()[function] = real
            if _refused(controlled, absent, "") or any(p.startswith("--check crashed: ") for p in controlled):
                print(f"gen-constants --selftest: FAIL — the control for {name} was refused as well: {controlled}",
                      file=sys.stderr)
                return False
            passed = "; its control draws no such refusal"
        print(f"gen-constants --selftest: plant caught by --check and --write — {name}: "
              f"{_refused(problems, starts, contains)[0][:200]}{passed}")
    _copy_tree_for_selftest(tmp)
    return True


def _guard_miss(tmp: Path, name: str, renderer: str, replacement: Any, wants: tuple[str, ...],
                mutant: dict[str, Any] | None = None) -> str | None:
    """One guard plant on a fresh copy: None when it is caught (the replaced
    renderer's output differs from the real one's; --write refuses with every
    one of `wants` and writes nothing; and that output, landed, draws every
    one of them from --check), else what went wrong. With `mutant` ({a
    global: its replacement}), a rule deleted: in place once the copy is
    made, and only until this returns."""
    _copy_tree_for_selftest(tmp)
    if mutant:
        real_rules = {rule: globals()[rule] for rule in mutant}
        globals().update(mutant)
        try:
            return _guard_outcome(tmp, name, renderer, replacement, wants)
        finally:
            globals().update(real_rules)
    return _guard_outcome(tmp, name, renderer, replacement, wants)


def _guard_outcome(tmp: Path, name: str, renderer: str, replacement: Any, wants: tuple[str, ...]) -> str | None:
    """_guard_miss on the copy as it is."""
    data, sha = load_constants(tmp)
    real = globals()[renderer]
    if replacement(data, sha) == real(data, sha):
        return f"the plant changed nothing: {name}"
    before = _snapshot(tmp)
    globals()[renderer] = replacement
    try:
        write_tree(tmp)
    except SystemExit as refusal:
        said = str(refusal)
    else:
        said = None
    finally:
        globals()[renderer] = real
    missing = [want for want in wants if said is None or f"{WRITE_WOULD_FAIL}{want}" not in said]
    if missing:
        return f"--write did not refuse {name} with {missing}: {said}"
    if _snapshot(tmp) != before:
        return f"--write refused {name} but wrote"
    # As a change would land it: the renderer's output committed beside it.
    globals()[renderer] = replacement
    try:
        _land(tmp)
        landed = check_tree(tmp)
    finally:
        globals()[renderer] = real
    missing = [want for want in wants if not any(problem.startswith(want) for problem in landed)]
    if missing:
        return f"--check passed {name}, its output written to the tree, without {missing}: {landed}"
    return None


def _run_guard_plants(tmp: Path) -> bool:
    for name, renderer, replacement, wants in _guard_plants():
        miss = _guard_miss(tmp, name, renderer, replacement, wants)
        if miss is not None:
            print(f"gen-constants --selftest: FAIL — {miss}", file=sys.stderr)
            return False
        print(f"gen-constants --selftest: --write refused a renderer that went wrong, and --check its output — {name}: "
              f"{'; '.join(want[:120] for want in wants)}")
    _copy_tree_for_selftest(tmp)
    return True


def _mutants() -> list[tuple[str, dict[str, Any], tuple[str, ...]]]:
    """(a rule of the class rule, deleted: {the global replaced: its
    replacement}, the guard plants that deletion must turn red). Each plant
    passes with the rule in place (_run_guard_plants), so a red one here is
    that rule's doing: a rule no plant needs is a rule no plant tests."""
    def unless_test_only(function: str) -> Any:
        real = globals()[function]
        return lambda relpath, *rest: [] if relpath in TEST_ONLY_RELPATHS else real(relpath, *rest)

    old_tables = {OUTPUT_RELPATHS[lang]: TEST_TABLES[TEST_OUTPUT_RELPATHS[lang]]
                  for lang in ("go", "python", "ts", "rust")}
    def keys_only(named: dict[bytes, list[str]]) -> list[tuple[str, str]]:
        return [(key.hex(), f"the committed fixture key {' and '.join(files)}") for key, files in named.items()]

    shipped_back = "writing the test-key table back into its shipped file"
    return [
        ("a shipped output's fixture keys (shipped_key_problems)", {"shipped_key_problems": lambda *a: []},
         (f"render_go {shipped_back}", "render_go_public writing the test key in halves, over two comment lines",
          "render_rust writing an untrusted fixture key with a colon between bytes",
          "render_python_codes writing the revocation-statement key's id in a comment",
          "render_guide_block writing the test key's id in a code span")),
        ("the key ids among the fixture keys looked for (fixture_needles)", {"fixture_needles": keys_only},
         ("render_ts writing the test key's id alone, in a comment",
          "render_ts_test_keys writing an untrusted fixture key's id in a comment")),
        ("the test-key tables' leaving the shipped outputs (TEST_TABLES, the shipped outputs' tables again)",
         {"TEST_TABLES": {**TEST_TABLES, **old_tables}},
         tuple(f"{renderer} {shipped_back}" for renderer in ("render_go", "render_python", "render_ts", "render_rust"))),
        ("the test-only outputs' declarations (DECLARED, their entries)",
         {"DECLARED": {relpath: entry for relpath, entry in DECLARED.items() if relpath not in TEST_ONLY_RELPATHS}},
         ("render_go_test_keys declaring a constant beside its table",)),
        ("the test-only outputs' runs of hex digits (hex_run_problems on them)",
         {"hex_run_problems": unless_test_only("hex_run_problems")},
         ("render_python_test_keys writing a key no fixture holds in a comment",)),
        ("the test-only outputs' fixture keys outside their table (fixture_hex_problems)",
         {"fixture_hex_problems": lambda *a: []},
         ("render_ts_test_keys writing an untrusted fixture key's id in a comment",
          "render_go_cmd_test_keys writing the test key in halves outside its table")),
        ("the known answer's key outside its own lines (published_key_problems)", {"published_key_problems": lambda *a: []},
         tuple(f"{renderer} writing the known answer's public key into {relpath}'s default trust table"
               for renderer, relpath in (("render_go", OUTPUT_RELPATHS["go"]), ("render_python", OUTPUT_RELPATHS["python"]),
                                         ("render_ts", OUTPUT_RELPATHS["ts"]), ("render_rust", OUTPUT_RELPATHS["rust"])))),
        ("constants.rs's one cfg(test) link (rust_test_link_problems)", {"rust_test_link_problems": lambda *a: []},
         ("render_rust without its cfg(test) link to the test keys",)),
    ]


def _run_mutants(tmp: Path) -> bool:
    """Each rule of _mutants() deleted in turn: every plant it names must then
    go red, and with the rule back, green (the run before this one)."""
    plants = {name: (renderer, replacement, wants) for name, renderer, replacement, wants in _guard_plants()}
    for rule, replaced, targets in _mutants():
        unknown = [name for name in targets if name not in plants]
        if unknown:
            print(f"gen-constants --selftest: FAIL — the deletion of {rule} names no plant {unknown}", file=sys.stderr)
            return False
        green = [name for name in targets if _guard_miss(tmp, name, *plants[name], mutant=replaced) is None]
        if green:
            print(f"gen-constants --selftest: FAIL — with {rule} deleted, these plants are still caught: {green}",
                  file=sys.stderr)
            return False
        print(f"gen-constants --selftest: deleting {rule} turns {len(targets)} plant(s) red: {'; '.join(targets)}")
    _copy_tree_for_selftest(tmp)
    return True


# ------------------------------------------------------------------ selftest: the escapers
#
# Strings the rules refuse, rendered by each escaper directly. Python's and
# TypeScript's literals are read back by the language itself (ast, node). Go's
# and Rust's are not compiled here: each is compared with a fixed expected
# literal, written from the language's own grammar, and read back by a reader
# of that grammar's escapes (_go_read, _rust_read). None: the language has no
# literal for the string, and the escaper must refuse it.

HOSTILE_STRINGS: tuple[tuple[str, str, str | None, str | None], ...] = (
    ("a newline ending a line comment, then code", "CHTYPES_BASES\nfunc init() {}\n//",
     '"CHTYPES_BASES\\u000afunc init() {}\\u000a//"', '"CHTYPES_BASES\\u{a}func init() {}\\u{a}//"'),
    ("a carriage return", "a\rb", '"a\\u000db"', '"a\\u{d}b"'),
    ("a tab, NUL, US and DEL", "\t\x00\x1f\x7f", '"\\u0009\\u0000\\u001f\\u007f"', '"\\u{9}\\u{0}\\u{1f}\\u{7f}"'),
    ("a backtick", "a`b", '"a`b"', '"a`b"'),
    ("a double quote and a backslash", 'a"b\\c', '`a"b\\c`', '"a\\"b\\\\c"'),
    ("single quotes and ${", "'${x}'", "`'${x}'`", "\"'${x}'\""),
    ("comment closers and an HTML comment", "*/ // <!-- -->", "`*/ // <!-- -->`", '"*/ // <!-- -->"'),
    ("e acute and NEL", "é\u0085", '"\\u00e9\\u0085"', '"\\u{e9}\\u{85}"'),
    ("the line and paragraph separators", "  ", '"\\u2028\\u2029"', '"\\u{2028}\\u{2029}"'),
    ("a byte order mark", "﻿", '"\\ufeff"', '"\\u{feff}"'),
    ("an astral character", "\U0001F600", '"\\U0001f600"', '"\\u{1f600}"'),
    ("a lone surrogate", "x\ud800", None, None),
)

_HEX = "0123456789abcdefABCDEF"


def _go_read(lit: str) -> str:
    """A Go string literal's value, for the forms go_literal writes: a raw
    literal (no backtick inside; Go drops a carriage return from one, so none
    may be there), or an interpreted one with \\\\, \\", \\uXXXX and
    \\UXXXXXXXX, whose code point Go refuses if it is a surrogate or past
    U+10FFFF. Raises ValueError on anything else."""
    if len(lit) >= 2 and lit[0] == lit[-1] == "`":
        body = lit[1:-1]
        if "`" in body or "\r" in body:
            raise ValueError("a backtick or a carriage return inside a raw literal")
        return body
    if not (len(lit) >= 2 and lit[0] == lit[-1] == '"'):
        raise ValueError("not a Go string literal")
    body, out, i = lit[1:-1], [], 0
    while i < len(body):
        c = body[i]
        if c == "\\":
            e = body[i + 1 : i + 2]
            if e in ('"', "\\"):
                out.append(e)
                i += 2
                continue
            width = {"u": 4, "U": 8}.get(e)
            digits = body[i + 2 : i + 2 + width] if width else ""
            if not width or len(digits) != width or any(d not in _HEX for d in digits):
                raise ValueError(f"an escape Go does not have: {body[i:i + 10]!r}")
            cp = int(digits, 16)
            if 0xD800 <= cp <= 0xDFFF or cp > 0x10FFFF:
                raise ValueError(f"U+{cp:04X} in a Go escape")
            out.append(chr(cp))
            i += 2 + width
        elif c == '"' or c == "\n" or ord(c) < 0x20 or ord(c) == 0x7F or ord(c) > 0x7E:
            raise ValueError(f"{c!r} inside an interpreted literal")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _rust_read(lit: str) -> str:
    """A Rust string literal's value, for the forms rust_literal writes: \\\\,
    \\" and \\u{1 to 6 hex digits}, whose code point Rust refuses if it is a
    surrogate or past U+10FFFF. A bare carriage return is not allowed in a Rust
    string. Raises ValueError on anything else."""
    if not (len(lit) >= 2 and lit[0] == lit[-1] == '"'):
        raise ValueError("not a Rust string literal")
    body, out, i = lit[1:-1], [], 0
    while i < len(body):
        c = body[i]
        if c == "\\":
            e = body[i + 1 : i + 2]
            if e in ('"', "\\"):
                out.append(e)
                i += 2
                continue
            close = body.find("}", i)
            digits = body[i + 3 : close] if e == "u" and body[i + 2 : i + 3] == "{" and close > 0 else ""
            if not 1 <= len(digits) <= 6 or any(d not in _HEX for d in digits):
                raise ValueError(f"an escape Rust does not have: {body[i:i + 12]!r}")
            cp = int(digits, 16)
            if 0xD800 <= cp <= 0xDFFF or cp > 0x10FFFF:
                raise ValueError(f"U+{cp:04X} in a Rust escape")
            out.append(chr(cp))
            i = close + 1
        elif c == '"' or c == "\r" or ord(c) < 0x20 or ord(c) == 0x7F or ord(c) > 0x7E:
            raise ValueError(f"{c!r} inside a Rust literal as this script writes one")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _ts_read(lit: str) -> str:
    """A TypeScript string literal's value, for the form ts_literal writes: a
    double-quoted literal of printable ASCII but the quote and the backslash,
    \\\\, \\" and \\uXXXX, each \\uXXXX one UTF-16 code unit (a pair
    of them one astral character, a lone one a lone surrogate, as JavaScript
    reads them). Raises ValueError on anything else."""
    if not (len(lit) >= 2 and lit[0] == lit[-1] == '"'):
        raise ValueError("not a double-quoted TypeScript string literal")
    body, units, i = lit[1:-1], [], 0
    while i < len(body):
        c = body[i]
        if c == "\\":
            e = body[i + 1 : i + 2]
            if e in ('"', "\\"):
                units.append(ord(e))
                i += 2
                continue
            digits = body[i + 2 : i + 6]
            if e != "u" or len(digits) != 4 or any(d not in _HEX for d in digits):
                raise ValueError(f"an escape ts_literal does not write: {body[i:i + 8]!r}")
            units.append(int(digits, 16))
            i += 6
        elif c == '"' or not 0x20 <= ord(c) <= 0x7E:
            raise ValueError(f"{c!r} inside a TypeScript literal as this script writes one")
        else:
            units.append(ord(c))
            i += 1
    return b"".join(u.to_bytes(2, "big") for u in units).decode("utf-16-be", "surrogatepass")


# What a code span may look like (CommonMark 0.31, "Code spans"), checked by
# _md_read, and the fixed spans md_code must write.
MD_SPANS: tuple[tuple[str, str], ...] = (
    ("a backtick inside", "a`b", "``a`b``"),
    ("a leading backtick", "`a", "`` `a ``"),
    ("two trailing backticks", "a``", "``` a`` ```"),
    ("a leading and a trailing space", " a ", "`  a  `"),
    ("an HTML comment opener", "<!--", "`<!--`"),
    ("the guide's END marker", GUIDE_END, f"`{GUIDE_END}`"),
)
MD_REFUSED: tuple[tuple[str, str], ...] = (
    ("a pipe, which splits a table cell", "a|b"),
    ("a newline", "a\nb"),
    ("a carriage return", "a\rb"),
    ("a tab", "a\tb"),
    ("the line separator", "a b"),
    ("the empty string", ""),
    ("only spaces", "   "),
)


def _md_read(span: str) -> str:
    """A code span's content as CommonMark reads it: an opening run of n
    backticks closed by the next run of exactly n; one space stripped from each
    end when the content starts and ends with one and is not only spaces."""
    n = len(span) - len(span.lstrip("`"))
    if not n or not span.endswith("`" * n) or span[: len(span) - n].endswith("`" * (n + 1)) or len(span) < 2 * n + 1:
        raise ValueError(f"{span!r} is not one code span")
    content = span[n : len(span) - n]
    if any(len(run) == n for run in re.findall("`+", content)):
        raise ValueError(f"{span!r} closes before its end")
    if content.startswith(" ") and content.endswith(" ") and content.strip(" "):
        content = content[1:-1]
    return content


def _literal_selftest() -> list[str]:
    """Every escaper on HOSTILE_STRINGS and md_code on MD_SPANS and
    MD_REFUSED; [] or the failures. Prints one line per language."""
    failures: list[str] = []
    for name, value, _go, _rust in HOSTILE_STRINGS:
        if not rendered_value_problems(value, TEXT, "x"):
            failures.append(f"{name}: the text rule accepts it, so it proves nothing here")

    # Python: ast reads the literal back as exactly one string constant.
    for name, value, _go, _rust in HOSTILE_STRINGS:
        lit = py_literal(value)
        try:
            node = ast.parse(lit, mode="eval").body
        except SyntaxError as exc:
            failures.append(f"Python: {name}: {lit!r} does not parse: {exc}")
            continue
        if not (isinstance(node, ast.Constant) and type(node.value) is str and node.value == value
                and lit.isascii() and "\n" not in lit and ast.literal_eval(lit) == value):
            failures.append(f"Python: {name}: {lit!r} does not read back as one string equal to the value")

    # TypeScript: node evaluates each literal; it must be one ASCII line of the
    # grammar ts_literal writes, and equal the value, unit for unit.
    ts_grammar = re.compile(r'"(?:[ !#-\[\]-~]|\\\\|\\"|\\u[0-9a-f]{4})*"')
    pairs = []
    for name, value, _go, _rust in HOSTILE_STRINGS:
        lit = ts_literal(value)
        if not ts_grammar.fullmatch(lit):
            failures.append(f"TypeScript: {name}: {lit!r} is not one literal of the expected grammar")
        pairs.append([lit, json.dumps(value)])
        try:
            if _ts_read(lit) != value:
                failures.append(f"TypeScript: {name}: _ts_read reads {lit!r} back as {_ts_read(lit)!r}")
        except ValueError as exc:
            failures.append(f"TypeScript: {name}: _ts_read refuses {lit!r}: {exc}")
    node_bin = shutil.which("node")
    if node_bin is None:
        failures.append("TypeScript: node is not on PATH, so the literals cannot be read back: a failure, never a skip")
    else:
        script = (
            "const pairs = JSON.parse(process.argv[1]);"
            "console.log(JSON.stringify(pairs.map(([lit, want]) => {"
            "  try { return Function('\"use strict\"; return (' + lit + ');')() === JSON.parse(want) ? 'equal' : 'differs'; }"
            "  catch (e) { return 'throws: ' + e.message; } })));"
        )
        r = subprocess.run([node_bin, "-e", script, json.dumps(pairs)], capture_output=True, text=True)
        try:
            verdicts = json.loads(r.stdout)
        except ValueError:
            verdicts = None
        if r.returncode != 0 or not isinstance(verdicts, list) or len(verdicts) != len(HOSTILE_STRINGS):
            failures.append(f"TypeScript: node exited {r.returncode}: {(r.stdout + r.stderr)[-300:]}")
        else:
            for (name, *_), verdict in zip(HOSTILE_STRINGS, verdicts):
                if verdict != "equal":
                    failures.append(f"TypeScript: {name}: node read the literal back as {verdict}")

    # Go and Rust: the fixed literal, read back by the grammar's reader.
    for language, escaper, reader, column in (("Go", go_literal, _go_read, 2), ("Rust", rust_literal, _rust_read, 3)):
        for case in HOSTILE_STRINGS:
            name, value, want = case[0], case[1], case[column]
            try:
                lit = escaper(value)
            except ValueError:
                lit = None
            if lit != want:
                failures.append(f"{language}: {name}: wrote {lit!r}, not the expected {want!r}")
                continue
            if want is not None:
                try:
                    back = reader(lit)
                except ValueError as exc:
                    failures.append(f"{language}: {name}: {lit!r} is not a literal of the grammar: {exc}")
                    continue
                if back != value:
                    failures.append(f"{language}: {name}: {lit!r} reads back as {back!r}")

    # Markdown: each span is what md_code must write, reads back as the value,
    # and holds no pipe and no line end; each refused value is refused.
    for name, value, want in MD_SPANS:
        try:
            span = md_code(value)
        except ValueError as exc:
            failures.append(f"Markdown: {name}: refused: {exc}")
            continue
        if span != want or _md_read(span) != value or "|" in span or "\n" in span:
            failures.append(f"Markdown: {name}: wrote {span!r}, not {want!r} reading back as {value!r}")
    for name, value in MD_REFUSED:
        try:
            span = md_code(value)
        except ValueError:
            continue
        failures.append(f"Markdown: {name}: written as {span!r}, not refused")
    # The renderers' own guards: each refuses what no rule lets through.
    source = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
    hostile_source = json.loads(json.dumps(source))
    hostile_source["registry"]["env_bases"] = COMMENT_INJECTION
    for name, call in (
        ("render_all on a source a rule refuses", lambda: render_all(hostile_source, "0" * 64)),
        ("md_number of a boolean", lambda: md_number(True)),
        ("md_number of a string", lambda: md_number("1")),
        ("_count of a boolean", lambda: _count(False)),
        ("_count of a string", lambda: _count("1; x")),
        ("_bool_word of a string", lambda: _bool_word("false", "true", "false")),
        ("own_name of a name not in the table", lambda: own_name("Ed25519\n// x")),
        ("code_suffix of a code that would end an identifier", lambda: code_suffix("CHTYPES_X: &str")),
        ("sigalg_scalars of an unknown member", lambda: sigalg_scalars({"public_key_bytes": 1, "x = 1; y": 2})),
    ):
        try:
            call()
        except (ValueError, TypeError):
            continue
        failures.append(f"{name} was not refused")
    if not failures:
        print(f"gen-constants --selftest: {len(HOSTILE_STRINGS)} strings the rules refuse, rendered by each escaper: "
              "Python's read back by ast, TypeScript's by node, Go's and Rust's equal their fixed literals and read "
              "back by those grammars (not compiled here); the lone surrogate is refused for Go and Rust")
        print(f"gen-constants --selftest: {len(MD_SPANS)} code spans read back as their values, and {len(MD_REFUSED)} "
              "values that would leave a span or a table row are refused")
    return failures


# ------------------------------------------------------------------ selftest: no value in a comment


def _canaries(data: Any, rule: Any, where: str, found: dict[str, str]) -> Any:
    """`data` with every string, and every number, replaced by a canary that
    its rule accepts and that appears nowhere else; found maps each canary to
    its path."""
    n = len(found)
    if rule[0] == "object":
        return {name: _canaries(data[name], sub, f"{where}.{name}", found) for name, sub in rule[1].items()}
    if rule[0] == "list":
        return [_canaries(item, rule[1], f"{where}[{i}]", found) for i, item in enumerate(data)]
    if rule[0] == "map":
        out = {}
        for i, (key, value) in enumerate(data.items()):
            canary_key = f"CHTYPES_CANARYK{len(found)}Z"
            found[canary_key] = f"{where} key {i}"
            out[canary_key] = _canaries(value, rule[2], f"{where}.{key}", found)
        return out
    forms = {
        ENV_NAME: f"CANARYE{n}Z", MEDIA_TYPE: f"canary/m{n}z", PREDICATE_TYPE: f"https://canary/p{n}z",
        TEXT: f"canaryt{n}z", REGEX_TEXT: f"canaryr{n}z", TEMPLATE_TEXT: f"canaryc{n}z",
        **{slots: f"canarys{n}z " + " ".join(names) for slots, names in (
            (WHERE_TEXT, ("{where}",)), (WHERE_N_TEXT, ("{where}", "{n}")), (LIMIT_TEXT, ("{where}", "{limit}")),
            (WRONG_ALGORITHM_TEXT, ("{where}", "{n}", "{got}", "{want}")),
            (WRONG_LENGTH_TEXT, ("{where}", "{n}", "{got}", "{algorithm}", "{want}")),
            (UNAVAILABLE_TEXT, ("{algorithm}", "{missing}", "{fix}")), (REPLACED_TEXT, ("{n}", "{source}", "{keyids}")))},
        PUBLIC_KEY: f"cafe{n:04x}" * 8,
        VARIABLE_TEXT: f"canaryv{n}z {{name}}", ENTRY_TEXT: f"canaryw{n}z {{entry}} {{request}} {{platform}}",
        HEX: f"cafe{n:04x}", SOME_HEX: f"cafe{n:04x}", KEY: f"cafe{n:04x}" * 8, KEY_ID: f"cafe{n:04x}" * 2,
        COUNT: 900000 + n, NUMBER: 900000 + n,
    }
    for form_rule, canary in forms.items():
        if rule is form_rule:
            if not rule[0](canary):
                raise ValueError(f"the canary {canary!r} does not pass the rule for {where}")
            found[str(canary)] = where
            return canary
    return data


_LITERALS = re.compile(r'`[^`\n]*`|"(?:[^"\\\n]|\\.)*"')
_CODE_SPANS = re.compile(r"(`+)(.+?)(?<!`)\1(?!`)")


def _comment_tail(line: str, hash_comment: bool) -> str:
    """The rest of a code line from its first comment opener outside a string
    literal (`#` in Python, `//` or `/*` elsewhere), string literals and all;
    '' when it has none."""
    opener = re.compile("#" if hash_comment else r"//|/\*")
    start = 0
    for literal in [*_LITERALS.finditer(line), None]:
        hit = opener.search(line, start, len(line) if literal is None else literal.start())
        if hit:
            return line[hit.start():]
        if literal is not None:
            start = literal.end()
    return ""


# What opens a comment that may span lines, or ends the search for one, beside
# the string literals skipped on the way: Python's docstring quotes and its
# line comment; the block comment and the line comment elsewhere.
_PY_OPENERS = re.compile("|".join(('"""', "'''", "#", r'"(?:[^"\\\n]|\\.)*"', r"'(?:[^'\\\n]|\\.)*'")))
_C_OPENERS = re.compile("|".join(("//", r"/\*", _LITERALS.pattern)))


def _open_comment_after(line: str, hash_comment: bool, nested: bool, state: tuple[int, str]) -> tuple[int, str]:
    """(depth, closer) of the comment still open at the end of `line` (in
    Python, a docstring), given the one open at its start; (0, '') for none.
    Outside one, the next opener counts only outside a string literal and
    before a line comment; inside one, only its closer does, and, where block
    comments nest (Rust), another opener."""
    depth, closer = state
    scan = _PY_OPENERS if hash_comment else _C_OPENERS
    pos = 0
    while True:
        if depth:
            close_at = line.find(closer, pos)
            open_at = line.find("/*", pos) if nested else -1
            if open_at != -1 and (close_at == -1 or open_at < close_at):
                depth, pos = depth + 1, open_at + 2
            elif close_at == -1:
                return depth, closer
            else:
                depth, pos = depth - 1, close_at + len(closer)
            continue
        hit = scan.search(line, pos)
        while hit is not None and hit.group() not in ('"""', "'''", "#", "//", "/*"):
            hit = scan.search(line, hit.end())
        if hit is None or hit.group() in ("#", "//"):
            return 0, ""
        depth, closer, pos = 1, "*/" if hit.group() == "/*" else hit.group(), hit.end()


def _canary_selftest(replaced: dict[str, Any] | None = None) -> list[str]:
    """The canary run below on the real renderers; with `replaced`, the same
    run with those renderers swapped in for the real ones and nothing printed:
    a plant, whose failures the caller reads."""
    real = {name: globals()[name] for name in replaced or {}}
    try:
        globals().update(replaced or {})
        return _canary_failures(quiet=bool(replaced))
    finally:
        globals().update(real)


def _canary_failures(quiet: bool) -> list[str]:
    """No source value is ever written into a comment of any generated file
    (a line that is all comment, a line inside a comment or a docstring that
    spans lines, or the comment after code on a line), nor anywhere outside a
    string literal, and every string in the guide's block
    is inside a code span: rendered from the real source with every value
    replaced by a canary. Every string canary must appear inside a literal
    somewhere, so the test covers every value."""
    data = json.loads((ROOT / SOURCE_RELPATH).read_text(encoding="utf-8"))
    found: dict[str, str] = {}
    marked = _canaries(data, RENDERED, "", found)
    if rendered_value_problems(marked):
        return [f"the canaries break the rules: {rendered_value_problems(marked)[:3]}"]
    files = render_all(marked, "0" * 64)
    block = render_guide_block(marked, "0" * 64)
    strings = {c: w for c, w in found.items() if not c.isdigit()}
    numbers = {c: w for c, w in found.items() if c.isdigit()}
    failures: list[str] = []
    seen: set[str] = set()
    for relpath, text in files.items():
        hash_comment = relpath.endswith(".py")
        # The comment (in Python, the docstring) still open from an earlier
        # line: every line until it closes is comment, whatever it starts with.
        state = (0, "")
        for number, line in enumerate(text.splitlines(), 1):
            inside = state[0] > 0
            state = _open_comment_after(line, hash_comment, relpath.endswith(".rs"), state)
            stripped = line.strip()
            comment = (inside or stripped.startswith(("#",) if hash_comment else ("//", "/*", "*"))
                       or '"""' in stripped)
            bare = _LITERALS.sub("", line)
            for canary, where in strings.items():
                if canary in line:
                    seen.add(canary)
                if canary in bare:
                    failures.append(f"{relpath}:{number}: {where} is written outside a string literal: {line.strip()[:100]}")
            if comment:
                for canary, where in {**strings, **numbers}.items():
                    if canary in line:
                        failures.append(f"{relpath}:{number}: {where} is written into a comment: {line.strip()[:100]}")
            else:
                # The comment after code on the line, string literals in it
                # included: no number and no string may be in it.
                tail = _comment_tail(line, hash_comment)
                for canary, where in {**strings, **numbers}.items():
                    if canary in tail:
                        failures.append(f"{relpath}:{number}: {where} is written into a comment after code: "
                                        f"{line.strip()[:100]}")
    outside_spans = _CODE_SPANS.sub("", block)
    for canary, where in strings.items():
        if canary in block:
            seen.add(canary)
        if canary in outside_spans:
            failures.append(f"{GUIDE_RELPATH}: {where} is written outside a code span")
    for canary, where in strings.items():
        if canary not in seen:
            failures.append(f"{where} is rendered nowhere, so this test cannot see it")
    # Every string reaches its output through the escaper of that output, and
    # no other way: with each escaper's result marked, no canary is left
    # outside a marked literal or code span.
    escapers = ("go_literal", "_go_string", "py_literal", "ts_literal", "rust_literal", "md_code")
    real = {name: globals()[name] for name in escapers}

    def marked_by(escape: Any) -> Any:
        return lambda s: f"\x02{escape(s)}\x03"

    try:
        for name in escapers:
            globals()[name] = marked_by(real[name])
        outputs = {**render_all(marked, "0" * 64), GUIDE_RELPATH: render_guide_block(marked, "0" * 64)}
    finally:
        globals().update(real)
    for relpath, text in outputs.items():
        bare = re.sub("\x02[^\x02\x03]*\x03", "", text)
        for canary, where in strings.items():
            if canary in bare:
                failures.append(f"{relpath}: {where} is written without its escaper")
    if not failures and not quiet:
        print(f"gen-constants --selftest: {len(strings)} string values and {len(numbers)} numbers, each a canary: none "
              "is in a comment (on its own line, inside one that spans lines, or after code) or outside a string "
              "literal, every string reaches its output through that output's escaper, and every string in the "
              "guide's block is in a code span")
    return failures


def _canary_plants() -> list[tuple[str, str, Any, str, str]]:
    """(name, the renderer replaced, its replacement, the file, a part of the
    failure): a renderer that writes a source value into a comment. The canary
    run, with that renderer in place of the real one, must name it."""
    go, py, ts = OUTPUT_RELPATHS["go"], OUTPUT_RELPATHS["python"], OUTPUT_RELPATHS["ts"]
    codes = OUTPUT_RELPATHS["python_codes"]

    def on_line(renderer: str, starts: str, edit: Any) -> Any:
        """The real renderer, its one line starting `starts` rewritten by
        edit(line, data); refuses (ValueError) when there is not exactly one."""
        real = globals()[renderer]

        def wrong(data: dict[str, Any], sha: str) -> str:
            lines = real(data, sha).split("\n")
            at = [i for i, line in enumerate(lines) if line.startswith(starts)]
            if len(at) != 1:
                raise ValueError(f"{renderer} does not write one line starting {starts!r}")
            lines[at[0]] = edit(lines[at[0]], data)
            return "\n".join(lines)

        return wrong

    return [
        ("render_go adding a comment after code that holds retry.attempts", "render_go",
         on_line("render_go", "var RetryStatuses = ",
                 lambda line, d: f"{line} // up to {d['retry']['attempts']} attempts"),
         go, ".retry.attempts is written into a comment after code: "),
        ("render_go adding a comment line that holds retry.attempts", "render_go",
         on_line("render_go", "// RetryStatuses is ",
                 lambda line, d: f"// Up to {d['retry']['attempts']} attempts.\n{line}"),
         go, ".retry.attempts is written into a comment: "),
        ("render_python adding a comment after code that holds env.cache", "render_python",
         on_line("render_python", "ENV_CACHE_NAME: ", lambda line, d: f"{line}  # {d['env']['cache']}"),
         py, ".env.cache is written into a comment after code: "),
        # Lines inside a comment or a docstring that spans lines, which start
        # with nothing that marks a comment.
        ("render_python_codes writing retry.attempts into a line inside its docstring", "render_python_codes",
         on_line("render_python_codes", "fetch constants' ",
                 lambda line, d: f"{line}\nup to {d['retry']['attempts']} attempts"),
         codes, ".retry.attempts is written into a comment: "),
        ("render_ts writing env.cache, through its escaper, into a line inside a block comment", "render_ts",
         on_line("render_ts", "export const ENV_CACHE_NAME = ",
                 lambda line, d: f"/*\nread from {ts_literal(d['env']['cache'])}\n*/\n{line}"),
         ts, ".env.cache is written into a comment: "),
    ]


def _canary_plant_selftest() -> list[str]:
    """Each comment plant, through the canary run: it must draw its own
    failure, naming the file and the value."""
    failures: list[str] = []
    for name, renderer, replacement, relpath, says in _canary_plants():
        try:
            said = _canary_selftest({renderer: replacement})
        except Exception as exc:  # noqa: BLE001 - a crash is this plant's failure, by name
            failures.append(f"the canary run crashed on {name}: {type(exc).__name__}: {exc}")
            continue
        caught = [line for line in said if line.startswith(f"{relpath}:") and says in line]
        if not caught:
            failures.append(f"not caught by the canary run: {name}; it said {said[:3]}")
        else:
            print(f"gen-constants --selftest: comment plant caught by the canary run — {name}: {caught[0][:160]}")
    return failures


# ------------------------------------------------------------------ selftest: the script itself


def _snapshot(tmp: Path) -> dict[str, bytes]:
    """Every file under tmp and beside it in `outside`, by path (a symbolic
    link by its target, and anything else that is neither a file nor a folder
    by a marker, never read)."""

    def held(p: Path) -> bytes:
        if p.is_symlink():
            return b"\0a link to " + os.fsencode(os.readlink(p))
        return p.read_bytes() if p.is_file() else b"\0not a regular file"

    roots = [tmp, tmp.parent / "outside"]
    return {f"{r.name}/{p.relative_to(r).as_posix()}": held(p)
            for r in roots if r.is_dir() for p in sorted(r.rglob("*")) if p.is_symlink() or not p.is_dir()}


def _subprocess_selftest(tmp: Path) -> list[str]:
    """The script run as CI runs it, from a copy of the tree with the scripts
    beside it: a clean tree passes --check and --write; a planted fault makes
    --check exit non-zero with its verdict line and --write exit non-zero
    having written nothing."""
    here = SCRIPT_PATH
    scripts = {"scripts/fetch-v1/gen-constants.py": here,
               "scripts/fetch-v1/schema_check.py": here.parent / "schema_check.py",
               "scripts/signature-v2/vendor-vectors.py": here.parents[1] / "signature-v2" / "vendor-vectors.py"}
    inject = _source_plant(lambda d: d["registry"].update(env_bases=COMMENT_INJECTION))
    failures: list[str] = []
    for label, plant, arg, want_rc, wants, writes_nothing in [
        ("a clean tree, --check", None, "--check", 0, ["gen-constants: ok, every generated output"], False),
        ("the comment injection, --check", inject, "--check", 1,
         ["registry.env_bases is 'CHTYPES_BASES\\nfunc init()", "gen-constants: --check refused the tree, "], False),
        ("the comment injection, --write", inject, "--write", 1,
         ["gen-constants: registry.env_bases is 'CHTYPES_BASES\\nfunc init()"], True),
        ("a link on the way to an output, --write", _link_plant("go/internal/ocifetch"), "--write", 1,
         ["gen-constants: go/internal/ocifetch is a symbolic link on the way to"], True),
        ("vendor-vectors.py, which it loads, a symbolic link, --check",
         _link_plant("scripts/signature-v2/vendor-vectors.py"), "--check", 1,
         ["gen-constants: scripts/signature-v2/vendor-vectors.py is a symbolic link on the way to "
          "scripts/signature-v2/vendor-vectors.py; a module this script loads is a plain file"], True),
        ("schema_check.py, which it loads, a symbolic link, --write", _link_plant("scripts/fetch-v1/schema_check.py"),
         "--write", 1, ["gen-constants: scripts/fetch-v1/schema_check.py is a symbolic link on the way to "
                        "scripts/fetch-v1/schema_check.py; a module this script loads is a plain file"], True),
        ("the folder of a module it loads a symbolic link, --check", _link_plant("scripts/signature-v2"), "--check", 1,
         ["gen-constants: scripts/signature-v2 is a symbolic link on the way to scripts/signature-v2/vendor-vectors.py"],
         True),
        # The script run through the link: its own path, not resolved, is
        # what the link check walks.
        ("scripts/ a symbolic link to a copy outside the tree, --check", _link_plant("scripts"), "--check", 1,
         ["gen-constants: scripts is a symbolic link on the way to scripts/fetch-v1/schema_check.py"], True),
        ("scripts/fetch-v1 a symbolic link to a copy outside the tree, --write", _link_plant("scripts/fetch-v1"),
         "--write", 1, ["gen-constants: scripts/fetch-v1 is a symbolic link on the way to scripts/fetch-v1/schema_check.py"],
         True),
        ("a clean tree, --write", None, "--write", 0, ["gen-constants: wrote "], False),
    ]:
        _copy_tree_for_selftest(tmp)
        for relpath, source in scripts.items():
            (tmp / relpath).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, tmp / relpath)
        if plant is not None:
            plant(tmp)
        before = _snapshot(tmp)
        r = subprocess.run([sys.executable, "-I", "-B", str(tmp / "scripts/fetch-v1/gen-constants.py"), arg],
                           capture_output=True, text=True, cwd=tmp)
        said = (r.stdout + r.stderr).splitlines()
        missing = [want for want in wants if not any(want in line for line in said)]
        if r.returncode != want_rc or missing:
            failures.append(f"{label}: exited {r.returncode}, not {want_rc}, or did not say {missing}: {said[-3:]}")
        elif writes_nothing and _snapshot(tmp) != before:
            failures.append(f"{label}: exited {r.returncode} but wrote")
        else:
            print(f"gen-constants --selftest: run as a script, {label}: exit {r.returncode}, said {wants[-1][:90]!r}")
    _copy_tree_for_selftest(tmp)
    return failures


def _refused(problems: list[str], starts: str, contains: str) -> list[str]:
    return [p for p in problems if p.startswith(starts) and contains in p]


def _run_plants(tmp: Path, plants: list[tuple[str, Any, str, str]], write_too: bool) -> bool:
    """Each plant, on a fresh copy: it must CHANGE the copy, and then the real
    check (`check_tree`, what --check runs) must refuse with a message that
    starts and contains as the plant says; with write_too, the real write
    (`write_tree`, what --write runs) must refuse with that message as well.
    Prints one line per plant; False on any miss."""

    def snapshot() -> dict[str, bytes]:
        return _snapshot(tmp)

    for name, plant, starts, contains in plants:
        _copy_tree_for_selftest(tmp)
        if check_tree(tmp):
            print(f"gen-constants --selftest: FAIL — no clean baseline before the plant: {name}", file=sys.stderr)
            return False
        before = snapshot()
        plant(tmp)
        if snapshot() == before:
            print(f"gen-constants --selftest: FAIL — the plant changed nothing: {name}", file=sys.stderr)
            return False
        try:
            problems = check_tree(tmp)
        except Exception as exc:  # noqa: BLE001 - a crash is this plant's failure, by name
            print(f"gen-constants --selftest: FAIL — --check crashed on {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return False
        caught = _refused(problems, starts, contains)
        if not caught:
            print(
                f"gen-constants --selftest: FAIL — not caught by --check: {name}; it said {problems}",
                file=sys.stderr,
            )
            return False
        if write_too:
            planted = snapshot()
            try:
                write_tree(tmp)
            except SystemExit as refusal:
                lines = [line.removeprefix("gen-constants: ") for line in str(refusal).splitlines()]
                if not _refused(lines, starts, contains):
                    print(
                        f"gen-constants --selftest: FAIL — --write refused {name} for another reason: {refusal}",
                        file=sys.stderr,
                    )
                    return False
                if snapshot() != planted:
                    print(f"gen-constants --selftest: FAIL — --write refused {name} but wrote", file=sys.stderr)
                    return False
            except Exception as exc:  # noqa: BLE001 - a crash is this plant's failure, by name
                print(f"gen-constants --selftest: FAIL — --write crashed on {name}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                return False
            else:
                print(f"gen-constants --selftest: FAIL — --write did not refuse: {name}", file=sys.stderr)
                return False
        print(f"gen-constants --selftest: plant caught{' by --check and --write' if write_too else ' by --check'} — "
              f"{name}: {caught[0][:200]}")
    # Leave a clean copy behind, with the vendored file back in place.
    _copy_tree_for_selftest(tmp)
    return True


def cmd_selftest() -> int:
    with tempfile.TemporaryDirectory(prefix="gen-constants-selftest-") as tmpdir:
        # The copy is `tree`; a plant that links a path out of it moves the
        # path into `outside`, beside it.
        tmp = Path(tmpdir) / "tree"
        tmp.mkdir()
        _copy_tree_for_selftest(tmp)

        baseline = check_tree(tmp)
        if baseline:
            print("gen-constants --selftest: FAIL — a freshly written, consistent tree should pass --check:",
                  file=sys.stderr)
            for p in baseline:
                print(f"  {p}", file=sys.stderr)
            return 1
        real = check_tree(ROOT)
        if real:
            print(f"gen-constants --selftest: FAIL — the real tree does not pass --check, so plants prove nothing: {real}",
                  file=sys.stderr)
            return 1

        both = _sigalg_plants() + _render_plants() + _fixture_key_plants() + _channel_trust_plants()
        check_only = _check_only_plants() + _channel_table_plants()
        if not _run_plants(tmp, both, write_too=True) or not _run_plants(tmp, check_only, write_too=False):
            return 1
        if not _run_guard_plants(tmp) or not _run_mutants(tmp) or not _run_patched_plants(tmp):
            return 1
        failures = (_production_key_selftest(tmp) + _composite_test_key_selftest(tmp) + _write_failure_selftest(tmp)
                    + _literal_selftest() + _canary_selftest() + _canary_plant_selftest() + _subprocess_selftest(tmp))
        if failures:
            for failure in failures:
                print(f"gen-constants --selftest: FAIL — {failure}", file=sys.stderr)
            return 1

    print(f"gen-constants --selftest: ok — a clean tree passes, {len(both)} plants were refused by --check and by "
          f"--write (writing nothing) with their own messages, {len(check_only)} drift plants by --check, "
          f"{len(_guard_plants())} renderers that went wrong by --write before writing, the deletion of each of "
          f"{len(_mutants())} rules of the class rule turns its plants red, {len(_patched_plants())} "
          "replaced readers or pins by both, every escaper reads back, no value reaches a comment and "
          f"{len(_canary_plants())} renderers writing one into a comment are named, and the script run as CI runs it "
          "exits non-zero on a planted fault")
    return 0


# ------------------------------------------------------------------ CLI


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", action="store_true", help="regenerate every output in place")
    group.add_argument("--check", action="store_true", help="regenerate into memory and diff against disk")
    group.add_argument("--selftest", action="store_true", help="prove --check catches drift, on a throwaway copy")
    args = ap.parse_args(argv)

    if args.selftest:
        return cmd_selftest()

    if args.write:
        write_tree(ROOT)
        print("gen-constants: wrote go/python/ts/rust constants, their test-only key tables and the "
              "docs/guides/fetch-v1.md block")
        return 0

    # --check
    problems = check_tree(ROOT)
    if problems:
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        print(f"gen-constants: --check refused the tree, {len(problems)} problem(s) above", file=sys.stderr)
        return 1
    print(f"gen-constants: ok, every generated output and the guide's block match spec/fetch-v1/constants.json, "
          "each default trust table holds exactly trust.release_keys and each test-only output's test-key table "
          "exactly test_keys, no shipped output holds a fixture key or its key id, nothing else names a default "
          "trust list or holds a key, and the "
          f"{len(FIXTURE_KEYS)} committed fixture keys (every key file under {FIXTURE_ROOT}) are as FIXTURE_KEYS "
          "names them: the test keys exactly test_keys, none in a default trust list or a channel's own key")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
