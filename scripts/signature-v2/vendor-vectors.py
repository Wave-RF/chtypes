#!/usr/bin/env python3
"""vendor-vectors.py: write the vendored signature test vectors from the
upstream files, deterministically.

    scripts/signature-v2/vendor-vectors.py <upstream-dir> <out-dir>

<upstream-dir> holds the upstream files under their upstream base names:

    mldsa_65_verify_test.json   C2SP/wycheproof testvectors_v1/
    testvectors.json            lamps-wg/draft-composite-sigs src/

Each input is checked against the sha256 recorded in SOURCES.md first; a
different file is refused. Two files are written to <out-dir>:

    wycheproof-mldsa-65-verify.json   a byte-identical copy of the upstream file
    rfc10073-mldsa65-ed25519.json     m, ctx and one test's pk, s, sWithContext

The reduced file keeps the upstream field names and string values exactly.
They are written with two-space indentation, the key order set here, and a
trailing newline; nothing depends on the clock. Private-key fields in the
upstream file (sk, sk_pkcs8) and the certificate chain (x5c) are never read
into the output. Standard library only.
"""

import hashlib
import json
import sys
from pathlib import Path

UPSTREAM_SHA256 = {
    "mldsa_65_verify_test.json": "1ca235f61928421a173a171780beb00264ae9155dc33c52a11e1766cc7979034",
    "testvectors.json": "a60f697f9fd94c3cd5e4501a40c4396d9a9ffc7cf0f8a1ddd87dedbb46a7abf0",
}

# Vendored files that are byte-identical copies of an upstream file, by
# vendored name. check-vectors.py holds each one's line in SHA256SUMS to the
# upstream sum above, so a vector and its listed sum cannot change together.
BYTE_IDENTICAL = {
    "wycheproof-mldsa-65-verify.json": "mldsa_65_verify_test.json",
}

COMPOSITE_TCID = "id-MLDSA65-Ed25519-SHA512"


def die(msg):
    print(f"vendor-vectors: {msg}", file=sys.stderr)
    sys.exit(1)


def load(folder, name):
    raw = (folder / name).read_bytes()
    got = hashlib.sha256(raw).hexdigest()
    if got != UPSTREAM_SHA256[name]:
        die(f"{name}: sha256 {got} is not the pinned upstream {UPSTREAM_SHA256[name]}")
    return raw


def dump(obj):
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def composite(folder):
    doc = json.loads(load(folder, "testvectors.json"))
    hits = [t for t in doc["tests"] if t["tcId"] == COMPOSITE_TCID]
    if len(hits) != 1:
        die(f"{COMPOSITE_TCID}: expected one test, found {len(hits)}")
    t = hits[0]
    out = {
        "m": doc["m"],
        "ctx": doc["ctx"],
        "tests": [{k: t[k] for k in ("tcId", "pk", "s", "sWithContext")}],
    }
    return dump(out)


def main(argv):
    if len(argv) != 3:
        die("usage: vendor-vectors.py <upstream-dir> <out-dir>")
    src, dst = Path(argv[1]), Path(argv[2])
    dst.mkdir(parents=True, exist_ok=True)
    files = {name: load(src, upstream) for name, upstream in BYTE_IDENTICAL.items()}
    files["rfc10073-mldsa65-ed25519.json"] = composite(src)
    for name, data in files.items():
        (dst / name).write_bytes(data)
        print(f"wrote {name} ({len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()})")


if __name__ == "__main__":
    main(sys.argv)
