#!/usr/bin/env python3
"""vendor-vectors.py: write the vendored signature test vectors from the
upstream files, deterministically.

    scripts/signature-v2/vendor-vectors.py <upstream-dir> <out-dir>
    scripts/signature-v2/vendor-vectors.py --selftest   plant a changed upstream
                                                        file and a changed reduced
                                                        file, and require each refused

<upstream-dir> holds the upstream files under their upstream base names:

    mldsa_65_verify_test.json   C2SP/wycheproof testvectors_v1/
    testvectors.json            lamps-wg/draft-composite-sigs src/

Each input is checked first against the sha256 pinned here (UPSTREAM_SHA256),
which check-vectors.py holds equal to the sums SOURCES.md lists; a different
file is refused. Two files are written to <out-dir>:

    wycheproof-mldsa-65-verify.json   a byte-identical copy of the upstream file
    rfc10073-mldsa65-ed25519.json     m, ctx and one test's pk, s, sWithContext

The reduced file keeps the upstream field names and string values exactly.
They are written with two-space indentation, the key order set here, and a
trailing newline; nothing depends on the clock. The reduced file's own sha256
is pinned here too (REDUCED_SHA256), and a reduction that produces other bytes
is refused before anything is written. Private-key fields in the upstream file
(sk, sk_pkcs8) and the certificate chain (x5c) are never read into the output.
Standard library only.
"""

import hashlib
import json
import shutil
import sys
import tempfile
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

# Vendored files reduced from an upstream file, by vendored name, with the
# sha256 of the reduced bytes. check-vectors.py holds each one's line in
# SHA256SUMS to this sum, so the reduced vector, its listed sum and the known
# answer taken from it (spec/fetch-v1/constants.json) cannot change together.
REDUCED_SHA256 = {
    "rfc10073-mldsa65-ed25519.json": "4e28735237f7e057c2fe1508918b543d6812e0c8358a12918566d7f3b3acee65",
}
# The upstream file each reduced file is cut from, by vendored name.
REDUCED_FROM = {
    "rfc10073-mldsa65-ed25519.json": "testvectors.json",
}

COMPOSITE_TCID = "id-MLDSA65-Ed25519-SHA512"


class Refused(Exception):
    """An input or an output this script will not use."""


def load(folder, name):
    raw = (folder / name).read_bytes()
    got = hashlib.sha256(raw).hexdigest()
    if got != UPSTREAM_SHA256[name]:
        raise Refused(f"{name}: sha256 {got} is not the pinned upstream {UPSTREAM_SHA256[name]}")
    return raw


def dump(obj):
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def composite(folder):
    doc = json.loads(load(folder, REDUCED_FROM["rfc10073-mldsa65-ed25519.json"]))
    hits = [t for t in doc["tests"] if t["tcId"] == COMPOSITE_TCID]
    if len(hits) != 1:
        raise Refused(f"{COMPOSITE_TCID}: expected one test, found {len(hits)}")
    t = hits[0]
    out = {
        "m": doc["m"],
        "ctx": doc["ctx"],
        "tests": [{k: t[k] for k in ("tcId", "pk", "s", "sWithContext")}],
    }
    return dump(out)


def write_all(dst, files):
    """Write `files` ({vendored name: bytes}) into dst, after checking every
    reduced file against its pinned sha256 and that the set of names is
    exactly the pinned one. Nothing is written when anything is refused."""
    want = set(BYTE_IDENTICAL) | set(REDUCED_SHA256)
    if set(files) != want:
        raise Refused(f"the files to write are {sorted(files)}, not the pinned {sorted(want)}")
    for name, pinned in sorted(REDUCED_SHA256.items()):
        got = hashlib.sha256(files.get(name, b"")).hexdigest()
        if got != pinned:
            raise Refused(f"{name}: the reduction's sha256 {got} is not the pinned {pinned}; nothing was written")
    dst.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (dst / name).write_bytes(data)
        print(f"wrote {name} ({len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()})")


def selftest():
    """Plant on copies, never the real folder: an upstream file that differs
    from its pin, a reduced file that differs from its pin, and a missing
    file. Each must be refused with its own message, and the real vendored
    bytes must pass."""
    vectors = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "signature-v2" / "vectors"
    real = {name: (vectors / name).read_bytes() for name in sorted(set(BYTE_IDENTICAL) | set(REDUCED_SHA256))}
    failures = []
    with tempfile.TemporaryDirectory(prefix="vendor-vectors-selftest-") as tmp:
        tmp = Path(tmp)
        out = tmp / "out"
        write_all(out, real)
        if {p.name: p.read_bytes() for p in out.iterdir()} != real:
            failures.append("the real vendored bytes were not written back unchanged")
        shutil.rmtree(out)

        def flipped(data):
            b = bytearray(data)
            b[len(b) // 2] ^= 0x01
            return bytes(b)

        upstream = tmp / "upstream"
        upstream.mkdir()
        for name, source in BYTE_IDENTICAL.items():
            (upstream / source).write_bytes(real[name])
            load(upstream, source)  # the byte-identical copy is its upstream file
            (upstream / source).write_bytes(flipped(real[name]))

        reduced = next(iter(sorted(REDUCED_SHA256)))
        plants = [
            ("an upstream file that differs from its pin",
             lambda: load(upstream, next(iter(BYTE_IDENTICAL.values()))), "is not the pinned upstream"),
            ("a reduced file that differs from its pin",
             lambda: write_all(out, {**real, reduced: flipped(real[reduced])}), "the reduction's sha256"),
            ("a reduced file missing from the files to write",
             lambda: write_all(out, {k: v for k, v in real.items() if k != reduced}), "the files to write are ["),
            ("an extra file among the files to write",
             lambda: write_all(out, {**real, "extra.json": b"{}\n"}), "the files to write are ["),
        ]
        for label, plant, needle in plants:
            try:
                plant()
            except Refused as e:
                if needle in str(e):
                    print(f"vendor-vectors --selftest: refused {label}: {e}")
                else:
                    failures.append(f"{label} was refused for another reason: {e}")
            except Exception as e:  # noqa: BLE001 - a crash is this plant's failure, by name
                failures.append(f"{label} crashed: {type(e).__name__}: {e}")
            else:
                failures.append(f"{label} was not refused")
            if out.exists():
                failures.append(f"{label}: something was written to the output folder")
    for f in failures:
        print(f"vendor-vectors --selftest: FAIL {f}", file=sys.stderr)
    if failures:
        return 1
    print(f"vendor-vectors --selftest: ok, all {len(plants)} plants refused and the real vendored bytes pass")
    return 0


def main(argv):
    if argv == ["--selftest"]:
        return selftest()
    if len(argv) != 2:
        print("vendor-vectors: usage: vendor-vectors.py <upstream-dir> <out-dir> | --selftest", file=sys.stderr)
        return 1
    src, dst = Path(argv[0]), Path(argv[1])
    try:
        files = {name: load(src, upstream) for name, upstream in BYTE_IDENTICAL.items()}
        files["rfc10073-mldsa65-ed25519.json"] = composite(src)
        write_all(dst, files)
    except Refused as e:
        print(f"vendor-vectors: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
