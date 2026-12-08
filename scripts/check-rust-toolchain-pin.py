#!/usr/bin/env python3
"""check-rust-toolchain-pin.py: CI installs the Rust toolchain and cargo-audit
by exact version, never by a floating channel name.

    scripts/check-rust-toolchain-pin.py             check .github/workflows
    scripts/check-rust-toolchain-pin.py --selftest  plant five faults in a copy
                                                    and require each to fail

Every dtolnay/rust-toolchain step names its toolchain. One MAJOR.MINOR.PATCH
version is installed for the stable role across all workflows, a matrix label
`stable` is mapped to that version in the expression, every other literal
version equals `rust-version` in rust/Cargo.toml, and the cargo-audit install
names `--version "=X.Y.Z"`. Raising a pin is a one-line change per use, and
this check then holds the uses consistent. The exit code is the verdict: 0 only
when the check passed (or, for --selftest, when every planted fault was caught
with a message naming the file). Standard library only.
"""

import argparse
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
USES = re.compile(r"^(\s*)(- )?uses:\s*dtolnay/rust-toolchain@")
TOOLCHAIN = re.compile(r"^\s*toolchain:\s*(.*?)\s*$")
FULL = re.compile(r"^\d+\.\d+\.\d+$")
MINOR = re.compile(r"^\d+\.\d+$")
CHANNELS = ("stable", "beta", "nightly")
MAPPING = re.compile(r"==\s*'stable'\s*&&\s*'(\d+\.\d+\.\d+)'")
AUDIT = re.compile(r"cargo\s+install\s+cargo-audit\b")
AUDIT_PIN = re.compile(r"""--version[ =]["']?=\d+\.\d+\.\d+["']?""")


def indent(line):
    return len(line) - len(line.lstrip())


def unquote(value):
    value = re.sub(r"\s+#.*$", "", value)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def msrv(root):
    text = (Path(root) / "rust" / "Cargo.toml").read_text(encoding="utf-8")
    m = re.search(r'(?m)^rust-version\s*=\s*"(\d+\.\d+)"', text)
    return m.group(1) if m else None


def check(workflows, cargo_root=ROOT):
    """Return (failure messages, the stable-role versions found)."""
    errors = []
    stable = {}
    minimum = msrv(cargo_root)
    if minimum is None:
        errors.append("rust/Cargo.toml: no rust-version line")
    steps = 0
    audits = 0
    for path in sorted(Path(workflows).glob("*.yml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines, 1):
            where = f"{path.name}:{n}"
            if AUDIT.search(line) and not line.lstrip().startswith("#"):
                audits += 1
                if not AUDIT_PIN.search(line):
                    errors.append(f'{where}: cargo-audit install has no --version "=X.Y.Z"')
            m = USES.match(line)
            if not m:
                continue
            steps += 1
            key = len(m.group(1)) + (2 if m.group(2) else 0)
            value = None
            for j in range(n, len(lines)):
                body = lines[j]
                if body.strip() and not body.lstrip().startswith("#") and indent(body) < key:
                    break
                t = TOOLCHAIN.match(body)
                if t:
                    value, where = t.group(1), f"{path.name}:{j + 1}"
                    break
            if value is None:
                errors.append(f"{where}: dtolnay/rust-toolchain step has no toolchain: input")
                continue
            value = unquote(value)
            if value.startswith("${{"):
                mapped = MAPPING.search(value)
                bare = MAPPING.sub("", value)
                if not mapped:
                    errors.append(f"{where}: matrix expression does not map the label 'stable' to a version: {value}")
                else:
                    stable.setdefault(mapped.group(1), []).append(where)
                for word in CHANNELS:
                    if re.search(rf"'{word}'", bare):
                        errors.append(f"{where}: installs '{word}' by name: {value}")
            elif value in CHANNELS:
                errors.append(f"{where}: installs {value} by name")
            elif FULL.match(value):
                stable.setdefault(value, []).append(where)
            elif MINOR.match(value):
                if minimum is not None and value != minimum:
                    errors.append(f"{where}: installs {value}, not rust-version {minimum} from rust/Cargo.toml")
            else:
                errors.append(f"{where}: toolchain {value!r} is not an exact version")
    if steps == 0:
        errors.append(f"{workflows}: no dtolnay/rust-toolchain step found, so the check would verify nothing")
    if audits == 0:
        errors.append(f"{workflows}: no cargo-audit install found, so its pin is not checked")
    if len(stable) > 1:
        for version, places in sorted(stable.items()):
            errors.append(f"{places[0]}: stable role installs {version} ({len(places)} uses); {len(stable)} versions in all")
    return errors, sorted(stable)


def selftest():
    work = Path(tempfile.mkdtemp(prefix="rust-pin-selftest-"))
    try:
        (work / "rust").mkdir()
        shutil.copy(ROOT / "rust" / "Cargo.toml", work / "rust" / "Cargo.toml")
        base = work / "base"
        shutil.copytree(ROOT / ".github" / "workflows", base)
        errors, _ = check(base, work)
        if errors:
            print("selftest FAIL: the unplanted copy does not pass:\n  " + "\n  ".join(errors))
            return 1

        def plant(name, fname, edit):
            copy = work / name
            shutil.copytree(base, copy)
            text = (copy / fname).read_text(encoding="utf-8")
            new = edit(text)
            if new == text:
                raise SystemExit(f"selftest FAIL: plant {name!r} changed nothing in {fname}")
            (copy / fname).write_text(new, encoding="utf-8")
            return copy

        def first_step(text, new):
            # Rewrite the first literal toolchain input of a dtolnay step.
            return re.sub(r'(?m)^(\s*toolchain: )"\d+\.\d+\.\d+"$', lambda m: m.group(1) + new, text, count=1)

        plants = [
            ("back to stable", "v1-goldens.yml", lambda t: first_step(t, "stable")),
            ("no toolchain input", "release-rust.yml",
             lambda t: re.sub(r'(?m)^(\s*)with:\n\s*toolchain: "\d+\.\d+\.\d+"\n', "", t, count=1)),
            ("two stable versions", "v1-goldens.yml", lambda t: first_step(t, '"1.99.9"')),
            ("matrix mapping removed", "v1.yml",
             lambda t: re.sub(r"\$\{\{ matrix\.toolchain == 'stable' && '[\d.]+' \|\| matrix\.toolchain \}\}",
                              "${{ matrix.toolchain }}", t, count=1)),
            ("cargo-audit unpinned", "ci.yml", lambda t: re.sub(r' --version "=[\d.]+"', "", t, count=1)),
        ]
        bad = 0
        for name, fname, edit in plants:
            copy = plant(name.replace(" ", "-"), fname, edit)
            errors, _ = check(copy, work)
            named = [e for e in errors if e.startswith(fname + ":") or f"{fname}:" in e]
            if named:
                print(f"selftest: caught {name!r}: {named[0]}")
            else:
                print(f"selftest FAIL: {name!r} was not caught by a message naming {fname}")
                bad += 1
        if bad:
            return 1
        print(f"selftest: all {len(plants)} planted faults were caught and the unplanted copy passes")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--selftest", action="store_true", help="plant faults in a copy and require each to fail")
    ap.add_argument("--dir", default=str(ROOT / ".github" / "workflows"), help="the workflows folder")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    errors, stable = check(args.dir)
    for e in errors:
        print(f"FAIL {e}")
    if errors:
        print(f"check-rust-toolchain-pin: {len(errors)} violation(s)")
        return 1
    print(f"check-rust-toolchain-pin: ok; stable role installs {stable[0]}, minimum is rust-version {msrv(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
