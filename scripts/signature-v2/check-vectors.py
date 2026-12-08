#!/usr/bin/env python3
"""check-vectors.py: the vendored signature test vectors are exactly what
SHA256SUMS says.

    scripts/signature-v2/check-vectors.py [--dir FOLDER]   check the folder
    scripts/signature-v2/check-vectors.py --selftest       plant three faults in a
                                                           copy and require each to fail

The folder is tests/fixtures/signature-v2/vectors by default. Every file named
in SHA256SUMS must exist with that sha256, and the folder must hold no file
that is not listed (SHA256SUMS and SOURCES.md aside). The exit code is the
verdict: 0 only when the check passed (or, for --selftest, when all three
planted faults were caught with a message naming the file). Standard library
only.
"""

import argparse
import hashlib
import shutil
import sys
import tempfile
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "signature-v2" / "vectors"
EXEMPT = {"SHA256SUMS", "SOURCES.md"}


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

    caught = 0
    for label, plant in (("one byte changed", flip), ("one extra file", extra), ("one file removed", remove)):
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
            if hit:
                print(f"selftest: plant '{label}' caught: {hit[0]}")
                caught += 1
            else:
                print(f"selftest: plant '{label}' NOT caught by a message naming {name}: {errors}", file=sys.stderr)
    if caught != 3:
        print(f"selftest: FAIL, {caught} of 3 plants caught", file=sys.stderr)
        return 1
    print("selftest: ok, 3 of 3 plants caught")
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
    print(f"check-vectors: ok, {n} files match SHA256SUMS and nothing else is in {args.dir.name}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
