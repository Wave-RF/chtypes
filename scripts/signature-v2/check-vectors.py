#!/usr/bin/env python3
"""check-vectors.py: the vendored signature test vectors are exactly what
SHA256SUMS says, and SHA256SUMS says what upstream published.

    scripts/signature-v2/check-vectors.py [--dir FOLDER]   check the folder
    scripts/signature-v2/check-vectors.py --selftest       plant four faults in a
                                                           copy and require each to fail

The folder is tests/fixtures/signature-v2/vectors by default. Every file named
in SHA256SUMS must exist with that sha256, and the folder must hold no file
that is not listed (SHA256SUMS and SOURCES.md aside). SHA256SUMS alone can be
edited together with a vector, so each file that is a byte-identical copy of
an upstream file (BYTE_IDENTICAL in vendor-vectors.py) must also be listed
with the upstream sha256 pinned there. The exit code is the verdict: 0 only
when the check passed (or, for --selftest, when all four planted faults were
caught with a message naming the file). Standard library only.
"""

import argparse
import hashlib
import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "signature-v2" / "vectors"
EXEMPT = {"SHA256SUMS", "SOURCES.md"}
VENDOR_SCRIPT = Path(__file__).resolve().with_name("vendor-vectors.py")


def upstream_pins():
    """Vendored name -> the upstream sha256 pinned in vendor-vectors.py, for
    every byte-identical copy. Raises when the script or a pin is missing: a
    pin that cannot be read is a failure, never a check that is skipped."""
    spec = importlib.util.spec_from_file_location("vendor_vectors", VENDOR_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    pins = {name: module.UPSTREAM_SHA256[upstream] for name, upstream in module.BYTE_IDENTICAL.items()}
    if not pins:
        raise ValueError("BYTE_IDENTICAL names no file")
    return pins


def sha256_of(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(folder):
    """Return a list of failure messages; empty means the folder is exactly as listed."""
    folder = Path(folder)
    sums = folder / "SHA256SUMS"
    if not sums.is_file():
        return [f"SHA256SUMS: missing in {folder}"]
    listed = {}
    for n, line in enumerate(sums.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        digest, sep, name = line.partition("  ")
        if not sep or len(digest) != 64 or not name or name != name.strip():
            return [f"SHA256SUMS:{n}: not '<sha256>  <name>': {line!r}"]
        if name in listed:
            return [f"SHA256SUMS:{n}: {name} is listed twice"]
        listed[name] = digest
    if not listed:
        return ["SHA256SUMS: lists no files, so the check would verify nothing"]
    errors = []
    for name, digest in sorted(listed.items()):
        path = folder / name
        if not path.is_file():
            errors.append(f"{name}: listed in SHA256SUMS but missing")
        elif sha256_of(path) != digest:
            errors.append(f"{name}: sha256 {sha256_of(path)} is not the listed {digest}")
    present = {p.name for p in folder.iterdir()} - EXEMPT
    for name in sorted(present - set(listed)):
        errors.append(f"{name}: in the folder but not listed in SHA256SUMS")
    try:
        pins = upstream_pins()
    except Exception as e:  # noqa: BLE001 - any failure to read the pins fails the check
        return errors + [f"{VENDOR_SCRIPT.name}: the pinned upstream sums cannot be read: {type(e).__name__}: {e}"]
    for name, pinned in sorted(pins.items()):
        if name not in listed:
            errors.append(f"{name}: a byte-identical upstream copy, but not listed in SHA256SUMS")
        elif listed[name] != pinned:
            errors.append(
                f"{name}: SHA256SUMS lists {listed[name]}, not the upstream sha256 {pinned} pinned in {VENDOR_SCRIPT.name}"
            )
    return errors


def snapshot(folder):
    return {p.name: sha256_of(p) for p in sorted(Path(folder).iterdir()) if p.is_file()}


def selftest(source):
    if check(source):
        print("selftest: the real folder does not pass the check, so plants prove nothing", file=sys.stderr)
        return 1
    first = sorted(
        line.partition("  ")[2] for line in (Path(source) / "SHA256SUMS").read_text().splitlines() if line.strip()
    )[0]

    def flip(d):
        p = d / first
        b = bytearray(p.read_bytes())
        b[len(b) // 2] ^= 0x01
        p.write_bytes(bytes(b))
        return first

    def extra(d):
        (d / "planted-extra.json").write_text("{}\n")
        return "planted-extra.json"

    def remove(d):
        (d / first).unlink()
        return first

    pinned = sorted(upstream_pins())[0]

    def flip_with_sum(d):
        # The fault SHA256SUMS alone cannot see: a vector and its listed sum
        # changed together. Only the pinned upstream sum catches it.
        p = d / pinned
        b = bytearray(p.read_bytes())
        b[len(b) // 2] ^= 0x01
        p.write_bytes(bytes(b))
        sums = d / "SHA256SUMS"
        lines = sums.read_text(encoding="utf-8").splitlines()
        new = [f"{sha256_of(p)}  {pinned}" if line.endswith("  " + pinned) else line for line in lines]
        if new == lines:
            raise SystemExit(f"selftest: {pinned} has no line in SHA256SUMS to change")
        sums.write_text("\n".join(new) + "\n", encoding="utf-8")
        return pinned

    plants = (
        ("one byte changed", flip, None),
        ("one extra file", extra, None),
        ("one file removed", remove, None),
        ("one byte and its listed sum changed together", flip_with_sum, "upstream sha256"),
    )
    caught = 0
    for label, plant, only in plants:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "vectors"
            shutil.copytree(source, work)
            before = snapshot(work)
            name = plant(work)
            if snapshot(work) == before:
                print(f"selftest: plant '{label}' did not change the folder", file=sys.stderr)
                return 1
            errors = check(work)
            hit = [e for e in errors if e.startswith(name + ":")]
            if only is not None and (len(errors) != 1 or only not in errors[0]):
                # This plant must be invisible to every other check, or it
                # proves nothing about the one it is here for.
                print(f"selftest: plant '{label}' was not caught by the pinned-sum check alone: {errors}", file=sys.stderr)
                return 1
            if hit:
                print(f"selftest: plant '{label}' caught: {hit[0]}")
                caught += 1
            else:
                print(f"selftest: plant '{label}' NOT caught by a message naming {name}: {errors}", file=sys.stderr)
    if caught != len(plants):
        print(f"selftest: FAIL, {caught} of {len(plants)} plants caught", file=sys.stderr)
        return 1
    print(f"selftest: ok, {caught} of {len(plants)} plants caught")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest(args.dir)
    errors = check(args.dir)
    for e in errors:
        print(f"check-vectors: FAIL {e}", file=sys.stderr)
    if errors:
        return 1
    n = len([1 for line in (args.dir / "SHA256SUMS").read_text().splitlines() if line.strip()])
    held = len(upstream_pins())
    print(
        f"check-vectors: ok, {n} files match SHA256SUMS, {held} of them held to its pinned upstream sha256, "
        f"and nothing else is in {args.dir.name}/"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
