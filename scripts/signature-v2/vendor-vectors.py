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
Each file's size is pinned beside its sum (UPSTREAM_BYTES, VENDORED_BYTES),
and an input or an output of another size is refused.

SOURCES.md, the record of where each file comes from, is a template rendered
here (render_sources) from these pins and the fixed prose in SOURCES, so the
sums and sizes it shows are the pinned ones and nothing else.
check-vectors.py holds the file to the template byte for byte and writes it
with --write-sources. Standard library only.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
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

# Sizes in bytes, beside the sums: an upstream file by its upstream name, and
# a vendored file by its vendored name.
UPSTREAM_BYTES = {
    "mldsa_65_verify_test.json": 1664284,
    "testvectors.json": 491883,
}
VENDORED_BYTES = {
    "wycheproof-mldsa-65-verify.json": 1664284,
    "rfc10073-mldsa65-ed25519.json": 11960,
}

COMPOSITE_TCID = "id-MLDSA65-Ed25519-SHA512"

# SOURCES.md's fixed prose. Each vendored file's section is its `## <name>`
# heading, then the `before` lines, the `Upstream file:` line rendered from the
# pins, the `between` lines, the `Vendored file:` line rendered from the pins,
# and the `after` lines, each a `- ` item. No sum or size is written here.
SOURCES_HEAD = (
    "# Signature test vectors: sources\n"
    "\n"
    "Public test vectors, vendored so tests can read them offline. Regenerate the\n"
    "reduced file with `scripts/signature-v2/vendor-vectors.py`; check the folder\n"
    "with `scripts/signature-v2/check-vectors.py`. This file is rendered from the\n"
    "pins in `vendor-vectors.py`: write it with `check-vectors.py --write-sources`.\n"
)
SOURCES = {
    "wycheproof-mldsa-65-verify.json": {
        "before": (
            "Source: `C2SP/wycheproof`, `testvectors_v1/mldsa_65_verify_test.json`",
            "Commit: `20b256949ea8f21a11375619b1825027ca0668bd` (2026-10-12)",
        ),
        "between": (
            "License: Apache License 2.0 (the repository's `LICENSE`, sha256 "
            "`58d1e17ffe5109a7ae296caafcadfdbe6a7d176f0bc4ab01e12a689b0499d8bd`)",
            "Reduction: none; byte-identical to the upstream file",
        ),
        "after": ("Contents: ML-DSA-65 verification, 210 tests (79 valid, 131 invalid)",),
    },
    "rfc10073-mldsa65-ed25519.json": {
        "before": (
            "Source: `lamps-wg/draft-composite-sigs`, `src/testvectors.json`",
            "Commit: `f0627ab34acfe1aee0abce4bee91ed2b577eab76` (2026-01-07)",
        ),
        "between": (
            "Source of record: RFC 10073, `https://www.rfc-editor.org/rfc/rfc10073.txt` (661708 bytes, sha256 "
            "`f3c1a1e2499eec60c54a6334281b3341307214c41938230a65dbb711dafb43c0`). With all whitespace removed from "
            "the text, the public key, the signature without context, the signature with context, `m` and `ctx` each "
            "occur once, whole.",
            "License: the repository's `license.txt` (sha256 "
            "`df6e10567fa902dfe43d23fcfbb3ff2d1e9a01c2aca8f8cdc26b4f2773e92c2c`): IETF Trust Legal Provisions "
            "Relating to IETF Documents (BCP 78); code components extracted from the document carry the Simplified "
            "BSD License text as described in Section 4.e of the Trust Legal Provisions",
            "Reduction: the top-level `m` and `ctx`, and from the test whose `tcId` is `id-MLDSA65-Ed25519-SHA512` "
            "only `tcId`, `pk`, `s` and `sWithContext`, values unchanged. `sk`, `sk_pkcs8` and `x5c` are dropped.",
        ),
        "after": (),
    },
}

_SHA256 = re.compile(r"[0-9a-f]{64}")


def upstream_of(name):
    """The upstream file a vendored file comes from."""
    return BYTE_IDENTICAL[name] if name in BYTE_IDENTICAL else REDUCED_FROM[name]


def vendored_sha256(name):
    """The pinned sha256 of a vendored file: its upstream file's for a
    byte-identical copy, its own for a reduction."""
    return UPSTREAM_SHA256[BYTE_IDENTICAL[name]] if name in BYTE_IDENTICAL else REDUCED_SHA256[name]


def pin_problems():
    """Every way the pins disagree with each other: [] or the failures. The
    vendored names are exactly the byte-identical and the reduced ones, none
    is both, every sum is 64 lowercase hex digits, every file has a size and a
    section of prose, and a byte-identical copy has its upstream file's size."""
    problems = []
    names = set(BYTE_IDENTICAL) | set(REDUCED_SHA256)
    if set(BYTE_IDENTICAL) & set(REDUCED_SHA256):
        problems.append(f"{sorted(set(BYTE_IDENTICAL) & set(REDUCED_SHA256))} pinned both as a byte-identical copy "
                        "and as a reduction")
    if set(REDUCED_FROM) != set(REDUCED_SHA256):
        problems.append(f"REDUCED_FROM names {sorted(REDUCED_FROM)}, not the reduced files {sorted(REDUCED_SHA256)}")
    for what, table in (("UPSTREAM_SHA256", UPSTREAM_SHA256), ("REDUCED_SHA256", REDUCED_SHA256)):
        for name, digest in table.items():
            if not (isinstance(digest, str) and _SHA256.fullmatch(digest)):
                problems.append(f"{what}[{name!r}] is {digest!r}, not 64 lowercase hex digits")
    upstreams = set(BYTE_IDENTICAL.values()) | set(REDUCED_FROM.values())
    for what, table, want in (("UPSTREAM_BYTES", UPSTREAM_BYTES, set(UPSTREAM_SHA256)),
                              ("VENDORED_BYTES", VENDORED_BYTES, names), ("SOURCES", SOURCES, names)):
        if set(table) != want:
            problems.append(f"{what} names {sorted(table)}, not {sorted(want)}")
    if not upstreams <= set(UPSTREAM_SHA256):
        problems.append(f"an upstream file without a pinned sum: {sorted(upstreams - set(UPSTREAM_SHA256))}")
    for table in (UPSTREAM_BYTES, VENDORED_BYTES):
        for name, size in table.items():
            if type(size) is not int or size <= 0:
                problems.append(f"the size of {name} is {size!r}, not a positive integer")
    for name, upstream in BYTE_IDENTICAL.items():
        if VENDORED_BYTES.get(name) != UPSTREAM_BYTES.get(upstream):
            problems.append(f"{name} is a byte-identical copy of {upstream}, but their pinned sizes differ")
    return problems


def render_sources():
    """SOURCES.md as the pins and SOURCES say it is. Raises ValueError when
    the pins disagree with each other."""
    problems = pin_problems()
    if problems:
        raise ValueError("; ".join(problems))
    sections = [SOURCES_HEAD]
    for name, prose in SOURCES.items():
        upstream = upstream_of(name)
        lines = [f"## {name}", ""]
        lines += [f"- {line}" for line in prose["before"]]
        lines.append(f"- Upstream file: {UPSTREAM_BYTES[upstream]} bytes, sha256 `{UPSTREAM_SHA256[upstream]}`")
        lines += [f"- {line}" for line in prose["between"]]
        lines.append(f"- Vendored file: {VENDORED_BYTES[name]} bytes, sha256 `{vendored_sha256(name)}`")
        lines += [f"- {line}" for line in prose["after"]]
        sections.append("\n".join(lines) + "\n")
    return "\n".join(sections)


class Refused(Exception):
    """An input or an output this script will not use."""


def load(folder, name):
    raw = (folder / name).read_bytes()
    got = hashlib.sha256(raw).hexdigest()
    if got != UPSTREAM_SHA256[name]:
        raise Refused(f"{name}: sha256 {got} is not the pinned upstream {UPSTREAM_SHA256[name]}")
    if len(raw) != UPSTREAM_BYTES[name]:
        raise Refused(f"{name}: {len(raw)} bytes, not the pinned {UPSTREAM_BYTES[name]}")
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
    for name, data in sorted(files.items()):
        if len(data) != VENDORED_BYTES[name]:
            raise Refused(f"{name}: {len(data)} bytes, not the pinned {VENDORED_BYTES[name]}; nothing was written")
    dst.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (dst / name).write_bytes(data)
        print(f"wrote {name} ({len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()})")


def _composite_of(tmp, copies):
    """composite() on a made-up upstream file holding the composite test
    `copies` times, pinned for the call (its real pin cannot be met)."""
    folder = tmp / "made-up"
    folder.mkdir(exist_ok=True)
    test = {"tcId": COMPOSITE_TCID, "pk": "", "s": "", "sWithContext": ""}
    raw = json.dumps({"m": "", "ctx": "", "tests": [test] * copies}).encode("utf-8")
    name = REDUCED_FROM["rfc10073-mldsa65-ed25519.json"]
    (folder / name).write_bytes(raw)
    saved = UPSTREAM_SHA256[name], UPSTREAM_BYTES[name]
    UPSTREAM_SHA256[name], UPSTREAM_BYTES[name] = hashlib.sha256(raw).hexdigest(), len(raw)
    try:
        composite(folder)
    finally:
        UPSTREAM_SHA256[name], UPSTREAM_BYTES[name] = saved


def _write_with_size(out, real, reduced):
    """write_all with VENDORED_BYTES for the reduced file one byte off."""
    saved = VENDORED_BYTES[reduced]
    VENDORED_BYTES[reduced] = saved + 1
    try:
        write_all(out, real)
    finally:
        VENDORED_BYTES[reduced] = saved


def selftest():
    """Plant on copies, never the real folder: an upstream file that differs
    from its pin, a reduced file that differs from its pin, a missing or an
    extra file, a size that differs from its pin, and pins that disagree with
    each other. Each must be refused with its own message, the real vendored
    bytes must pass, the real SOURCES.md must be what render_sources writes,
    and the script run on a changed upstream file must exit non-zero with its
    refusal and write nothing."""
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
        # The pins and the template: the real SOURCES.md is what render_sources
        # writes, and pins that disagree with each other are refused.
        if render_sources().encode("utf-8") != (vectors / "SOURCES.md").read_bytes():
            failures.append("the real SOURCES.md is not what render_sources writes from the pins")

        def with_pin(table, key, value):
            def plant():
                saved = table[key]
                table[key] = value
                try:
                    render_sources()
                finally:
                    table[key] = saved
            return plant

        def with_upstream_size(size):
            def plant():
                source = next(iter(BYTE_IDENTICAL.values()))
                saved = UPSTREAM_BYTES[source]
                UPSTREAM_BYTES[source] = size
                (upstream / source).write_bytes(real[next(iter(BYTE_IDENTICAL))])
                try:
                    load(upstream, source)
                finally:
                    UPSTREAM_BYTES[source] = saved
                    (upstream / source).write_bytes(flipped(real[next(iter(BYTE_IDENTICAL))]))
            return plant

        byte_identical = next(iter(sorted(BYTE_IDENTICAL)))
        plants += [
            ("an upstream sum in upper case", with_pin(UPSTREAM_SHA256, BYTE_IDENTICAL[byte_identical],
                                                       UPSTREAM_SHA256[BYTE_IDENTICAL[byte_identical]].upper()),
             "not 64 lowercase hex digits"),
            ("a reduced sum one digit short", with_pin(REDUCED_SHA256, reduced, REDUCED_SHA256[reduced][:-1]),
             "not 64 lowercase hex digits"),
            ("a byte-identical copy's size other than its upstream file's",
             with_pin(VENDORED_BYTES, byte_identical, VENDORED_BYTES[byte_identical] + 1), "their pinned sizes differ"),
            ("a size of zero", with_pin(VENDORED_BYTES, reduced, 0), "not a positive integer"),
            ("a file pinned both ways", lambda: (REDUCED_SHA256.update({byte_identical: "0" * 64}), render_sources()),
             "pinned both as a byte-identical copy and as a reduction"),
            ("a vendored file without its prose", lambda: (SOURCES.pop(reduced), render_sources()), "SOURCES names "),
            ("an upstream file of another size than its pin",
             with_upstream_size(UPSTREAM_BYTES[BYTE_IDENTICAL[byte_identical]] + 1), "bytes, not the pinned"),
            ("a reduced file of another size than its pin", lambda: _write_with_size(out, real, reduced),
             "bytes, not the pinned"),
            ("an upstream file with the composite test twice", lambda: _composite_of(tmp, 2),
             f"{COMPOSITE_TCID}: expected one test, found 2"),
            ("an upstream file without the composite test", lambda: _composite_of(tmp, 0),
             f"{COMPOSITE_TCID}: expected one test, found 0"),
        ]
        for label, plant, needle in plants:
            saved_sources, saved_reduced = dict(SOURCES), dict(REDUCED_SHA256)
            try:
                plant()
            except (Refused, ValueError) as e:
                if needle in str(e):
                    print(f"vendor-vectors --selftest: refused {label}: {e}")
                else:
                    failures.append(f"{label} was refused for another reason: {e}")
            except Exception as e:  # noqa: BLE001 - a crash is this plant's failure, by name
                failures.append(f"{label} crashed: {type(e).__name__}: {e}")
            else:
                failures.append(f"{label} was not refused")
            finally:
                SOURCES.clear()
                SOURCES.update(saved_sources)
                REDUCED_SHA256.clear()
                REDUCED_SHA256.update(saved_reduced)
            if out.exists():
                failures.append(f"{label}: something was written to the output folder")

        # The script itself, run as it is run: a changed upstream file makes it
        # exit non-zero with its refusal, and write nothing.
        runs = tmp / "runs"
        runs.mkdir()
        shutil.copy2(Path(__file__).resolve(), runs / "vendor-vectors.py")
        r = subprocess.run([sys.executable, "-I", "-B", str(runs / "vendor-vectors.py"), str(upstream), str(out)],
                           capture_output=True, text=True, env={**os.environ})
        said = (r.stdout + r.stderr).splitlines()
        want = f"vendor-vectors: {next(iter(BYTE_IDENTICAL.values()))}: sha256 "
        if r.returncode == 0 or not any(line.startswith(want) and "is not the pinned upstream" in line for line in said):
            failures.append(f"run as a script on a changed upstream file, it exited {r.returncode}: {said[-2:]}")
        elif out.exists():
            failures.append("run as a script on a changed upstream file, it wrote to the output folder")
        else:
            print(f"vendor-vectors --selftest: run as a script on a changed upstream file: exit {r.returncode}, "
                  f"said {said[-1][:120]!r}")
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
