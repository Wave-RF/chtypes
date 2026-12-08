#!/usr/bin/env python3
"""check-vectors.py: the vendored signature test vectors are exactly what
SHA256SUMS says, and SHA256SUMS says what vendor-vectors.py pins.

    scripts/signature-v2/check-vectors.py [--dir FOLDER]   check the folder
    scripts/signature-v2/check-vectors.py --selftest       plant each fault below in a
                                                           copy and require its own message

The folder is tests/fixtures/signature-v2/vectors by default. SHA256SUMS holds
one `<lowercase sha256>  <name>` line per file, ending in a newline and with no
carriage return; a name is a plain file name in the folder (letters, digits,
`.`, `_` and `-`, not starting with `.`, no `..`; so no `/`, no `\\`, no space),
listed once. Every file named in SHA256SUMS must exist there as a plain
file (not a symbolic link) with that sha256, and the folder must hold nothing
that is not listed (SHA256SUMS and SOURCES.md aside). SHA256SUMS alone can be
edited together with a vector, so every listed file must also be pinned in
vendor-vectors.py, and its line must carry that pin: the upstream sha256 for a
byte-identical copy (BYTE_IDENTICAL), and the reduced file's own sha256 for a
reduction (REDUCED_SHA256). A vector, its listed sum and the known answer taken
from it therefore cannot change together. SOURCES.md, the record of where each
file comes from, must list the same sums: each pinned file's `## <name>`
section carries the pinned upstream sha256 on its `Upstream file:` line and
the pinned sha256 of the vendored file on its `Vendored file:` line. The
folder itself, SHA256SUMS and SOURCES.md must be plain (no symbolic link, and
no folder where a file belongs). The exit code is the verdict: 0 only
when the check passed (or, for --selftest, when every planted fault was caught
with its own message). Standard library only.
"""

import argparse
import hashlib
import importlib.util
import re
import shutil
import sys
import tempfile
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "signature-v2" / "vectors"
EXEMPT = {"SHA256SUMS", "SOURCES.md"}
VENDOR_SCRIPT = Path(__file__).resolve().with_name("vendor-vectors.py")
LINE = re.compile(r"([0-9a-f]{64})  (.+)")
NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")


def pinned_sums(vendor_script=VENDOR_SCRIPT):
    """Vendored name -> (the sha256 pinned in vendor-vectors.py, what it is,
    the sha256 of the upstream file it comes from). Raises when the script or a
    pin is missing: a pin that cannot be read is a failure, never a check that
    is skipped."""
    spec = importlib.util.spec_from_file_location("vendor_vectors", vendor_script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not module.BYTE_IDENTICAL:
        raise ValueError("BYTE_IDENTICAL names no file")
    if not module.REDUCED_SHA256:
        raise ValueError("REDUCED_SHA256 names no file")
    pins = {
        name: (module.UPSTREAM_SHA256[upstream], "upstream sha256", module.UPSTREAM_SHA256[upstream])
        for name, upstream in module.BYTE_IDENTICAL.items()
    }
    for name, digest in module.REDUCED_SHA256.items():
        if name in pins:
            raise ValueError(f"{name} is pinned both as a byte-identical copy and as a reduction")
        pins[name] = (digest, "reduced file's sha256", module.UPSTREAM_SHA256[module.REDUCED_FROM[name]])
    return pins


def sha256_of(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plain_name(name):
    """A file name in the folder itself: letters, digits, `.`, `_` and `-`, not
    starting with `.`, and no `..` anywhere, so no path, no hidden file and no
    way out of the folder."""
    return NAME.fullmatch(name) is not None and ".." not in name


def plain_file(path):
    """None, or why `path` is not a plain file: a symbolic link, or not a file."""
    if path.is_symlink():
        return "is a symbolic link; it is a plain file in the folder"
    if not path.is_file():
        return "is not a regular file"
    return None


def read_sums(folder):
    """(listed {name: sha256}, []) or (None, [failure])."""
    sums = folder / "SHA256SUMS"
    if not sums.exists() and not sums.is_symlink():
        return None, [f"SHA256SUMS: missing in {folder}"]
    why = plain_file(sums)
    if why:
        return None, [f"SHA256SUMS: {why}"]
    raw = sums.read_bytes()
    if b"\r" in raw:
        return None, ["SHA256SUMS: carries a carriage return; every line ends in \\n alone"]
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None, ["SHA256SUMS: is not ASCII"]
    if text and not text.endswith("\n"):
        return None, ["SHA256SUMS: does not end in a newline"]
    listed = {}
    for n, line in enumerate(text.split("\n")[:-1], 1):
        m = LINE.fullmatch(line)
        if not m:
            return None, [f"SHA256SUMS:{n}: not '<lowercase sha256>  <name>': {line!r}"]
        digest, name = m.groups()
        if not plain_name(name):
            return None, [f"SHA256SUMS:{n}: {name!r} is not a plain file name in the folder"]
        if name in listed:
            return None, [f"SHA256SUMS:{n}: {name} is listed twice"]
        listed[name] = digest
    if not listed:
        return None, ["SHA256SUMS: lists no files, so the check would verify nothing"]
    return listed, []


def check(folder, vendor_script=VENDOR_SCRIPT):
    """Return a list of failure messages; empty means the folder is exactly as listed and pinned."""
    folder = Path(folder)
    if folder.is_symlink():
        return [f"{folder.name}/: the vectors folder is a symbolic link; it is a plain folder in the tree"]
    listed, errors = read_sums(folder)
    if listed is None:
        return errors
    for name in sorted(EXEMPT - {"SHA256SUMS"}):
        path = folder / name
        if path.exists() or path.is_symlink():
            why = plain_file(path)
            if why:
                errors.append(f"{name}: {why}")
    for name, digest in sorted(listed.items()):
        path = folder / name
        if path.is_symlink():
            errors.append(f"{name}: a symbolic link; a vendored vector is a plain file in the folder")
        elif not path.is_file():
            errors.append(f"{name}: listed in SHA256SUMS but missing")
        elif sha256_of(path) != digest:
            errors.append(f"{name}: sha256 {sha256_of(path)} is not the listed {digest}")
    present = {p.name for p in folder.iterdir()} - EXEMPT
    for name in sorted(present - set(listed)):
        errors.append(f"{name}: in the folder but not listed in SHA256SUMS")
    try:
        pins = pinned_sums(vendor_script)
    except Exception as e:  # noqa: BLE001 - any failure to read the pins fails the check
        return errors + [f"{vendor_script.name}: the pinned sums cannot be read: {type(e).__name__}: {e}"]
    errors += sources_problems(folder / "SOURCES.md", pins, vendor_script)
    for name, (pinned, what, _upstream) in sorted(pins.items()):
        got = listed.get(name)
        if got is None:
            errors.append(f"{name}: pinned in {vendor_script.name}, but not listed in SHA256SUMS")
        elif got != pinned:
            errors.append(f"{name}: SHA256SUMS lists {got}, not the {what} {pinned} pinned in {vendor_script.name}")
    for name in sorted(set(listed) - set(pins)):
        errors.append(f"{name}: listed in SHA256SUMS but pinned nowhere in {vendor_script.name}")
    return errors


def sources_problems(path, pins, vendor_script):
    """SOURCES.md's listed sums against the pins: each pinned file has a
    `## <name>` section whose `Upstream file:` and `Vendored file:` lines carry
    the pinned upstream sha256 and the pinned sha256 of the vendored file."""
    if plain_file(path):
        return [f"SOURCES.md: missing or not a plain file, so its listed sums cannot be held to the pins"]
    text = path.read_text(encoding="utf-8")
    sections = {}
    for block in re.split(r"(?m)^## ", text)[1:]:
        title, _, body = block.partition("\n")
        sections.setdefault(title.strip(), []).append(body)
    problems = []
    for name, (vendored, _what, upstream) in sorted(pins.items()):
        bodies = sections.get(name, [])
        if len(bodies) != 1:
            problems.append(f"SOURCES.md: has {len(bodies)} `## {name}` sections, not one")
            continue
        for label, want in (("Upstream file", upstream), ("Vendored file", vendored)):
            found = re.findall(rf"(?m)^- {label}: .*sha256 `([0-9a-f]{{64}})`", bodies[0])
            if found != [want]:
                problems.append(
                    f"SOURCES.md: the {name} section's `{label}:` sha256 is {found}, not the {want} pinned in "
                    f"{vendor_script.name}"
                )
    return problems


def snapshot(folder):
    return {p.name: (p.is_symlink(), p.read_bytes() if p.is_file() else None) for p in sorted(Path(folder).iterdir())}


def selftest(source):
    if check(source):
        print("selftest: the real folder does not pass the check, so plants prove nothing", file=sys.stderr)
        return 1
    print(f"selftest: the real folder passes ({len(read_sums(Path(source))[0])} files)")
    listed = read_sums(Path(source))[0]
    pins = pinned_sums()
    first = sorted(listed)[0]
    byte_identical = sorted(n for n, (_, what, _u) in pins.items() if what == "upstream sha256")[0]
    reduced = sorted(n for n, (_, what, _u) in pins.items() if what == "reduced file's sha256")[0]

    def sums_text(d):
        return (d / "SHA256SUMS").read_text(encoding="ascii")

    def set_sums(d, text):
        (d / "SHA256SUMS").write_bytes(text.encode("ascii"))

    def flip(name):
        def plant(d, _script):
            p = d / name
            b = bytearray(p.read_bytes())
            b[len(b) // 2] ^= 0x01
            p.write_bytes(bytes(b))
        return plant

    def flip_with_sum(name):
        # The fault SHA256SUMS alone cannot see: a vector and its listed sum
        # changed together. Only the pinned sum catches it.
        def plant(d, script):
            flip(name)(d, script)
            lines = sums_text(d).splitlines()
            new = [f"{sha256_of(d / name)}  {name}" if line.endswith("  " + name) else line for line in lines]
            if new == lines:
                raise SystemExit(f"selftest: {name} has no line in SHA256SUMS to change")
            set_sums(d, "\n".join(new) + "\n")
        return plant

    def extra(d, _script):
        (d / "planted-extra.json").write_text("{}\n")

    def extra_listed(d, _script):
        (d / "planted-extra.json").write_text("{}\n")
        set_sums(d, sums_text(d) + f"{sha256_of(d / 'planted-extra.json')}  planted-extra.json\n")

    def remove(d, _script):
        (d / first).unlink()

    def listed_also_as(alias):
        def plant(d, _script):
            set_sums(d, sums_text(d) + f"{listed[first]}  {alias}\n")
        return plant

    def symlinked(d, _script):
        outside = d.parent / "outside.json"
        shutil.copy2(d / first, outside)
        (d / first).unlink()
        (d / first).symlink_to(outside)

    def sums_edit(edit):
        def plant(d, _script):
            set_sums(d, edit(sums_text(d)))
        return plant

    def unlist_pinned(d, _script):
        set_sums(d, "".join(line + "\n" for line in sums_text(d).splitlines() if not line.endswith("  " + reduced)))
        (d / reduced).unlink()

    def script_edit(edit):
        def plant(_d, script):
            text = script.read_text(encoding="utf-8")
            new = edit(text)
            if new == text:
                raise SystemExit("selftest: a vendor-vectors.py plant changed nothing")
            script.write_text(new, encoding="utf-8")
        return plant

    def script_removed(_d, script):
        script.unlink()

    def replace_with_folder(name):
        def plant(d, _script):
            (d / name).unlink()
            (d / name).mkdir()
            (d / name / "extra-vector.json").write_text("{}\n")
        return plant

    def replace_with_link(name):
        def plant(d, _script):
            outside = d.parent / ("outside-" + name)
            shutil.copy2(d / name, outside)
            (d / name).unlink()
            (d / name).symlink_to(outside)
        return plant

    def folder_link(d, _script):
        elsewhere = d.parent / "vectors-elsewhere"
        d.rename(elsewhere)
        d.symlink_to(elsewhere)

    def sources_edit(edit):
        def plant(d, _script):
            p = d / "SOURCES.md"
            text = p.read_text(encoding="utf-8")
            new = edit(text)
            if new == text:
                raise SystemExit("selftest: a SOURCES.md plant changed nothing")
            p.write_text(new, encoding="utf-8")
        return plant

    upstream_of_reduced = pins[reduced][2]

    def remove_sums(d, _script):
        (d / "SHA256SUMS").unlink()

    def non_ascii(d, _script):
        (d / "SHA256SUMS").write_bytes((d / "SHA256SUMS").read_bytes() + f"{listed[first]}  é.json\n".encode("utf-8"))

    plants = (
        ("SOURCES.md a folder of extra files", replace_with_folder("SOURCES.md"), "SOURCES.md: is not a regular file"),
        ("SOURCES.md a symbolic link", replace_with_link("SOURCES.md"), "SOURCES.md: is a symbolic link"),
        ("SHA256SUMS a symbolic link", replace_with_link("SHA256SUMS"), "SHA256SUMS: is a symbolic link"),
        ("SHA256SUMS a folder", replace_with_folder("SHA256SUMS"), "SHA256SUMS: is not a regular file"),
        ("the vectors folder a symbolic link", folder_link, "the vectors folder is a symbolic link"),
        ("SOURCES.md removed", lambda d, _s: (d / "SOURCES.md").unlink(), "SOURCES.md: missing or not a plain file"),
        ("SOURCES.md listing another upstream sum", sources_edit(lambda t: t.replace(upstream_of_reduced, "0" * 64, 1)),
         f"SOURCES.md: the {reduced} section's `Upstream file:` sha256 is"),
        ("SOURCES.md listing another vendored sum", sources_edit(lambda t: t.replace(listed[reduced], "0" * 64, 1)),
         f"SOURCES.md: the {reduced} section's `Vendored file:` sha256 is"),
        ("SOURCES.md without a file's section", sources_edit(lambda t: t.replace(f"## {reduced}", "## renamed", 1)),
         f"SOURCES.md: has 0 `## {reduced}` sections"),
        ("SOURCES.md with a file's section twice",
         sources_edit(lambda t: t + "\n" + t[t.index(f"## {reduced}"):].replace(listed[reduced], "0" * 64)),
         f"SOURCES.md: has 2 `## {reduced}` sections"),
        ("a name with a folder in it", listed_also_as(f"sub/{first}"), f"'sub/{first}' is not a plain file name"),
        ("a name starting with a dot", listed_also_as(f".{first}"), f"'.{first}' is not a plain file name"),
        ("SHA256SUMS removed", remove_sums, "SHA256SUMS: missing in "),
        ("a name that is not ASCII", non_ascii, "SHA256SUMS: is not ASCII"),
        ("one byte changed", flip(first), f"{first}: sha256 "),
        ("one extra file", extra, "planted-extra.json: in the folder but not listed"),
        ("one extra .md file", lambda d, _s: (d / "NOTES.md").write_text("notes\n"), "NOTES.md: in the folder but not listed"),
        ("one extra file, listed with its sum", extra_listed, "planted-extra.json: listed in SHA256SUMS but pinned nowhere"),
        ("one file removed", remove, f"{first}: listed in SHA256SUMS but missing"),
        ("a byte-identical copy and its listed sum changed together", flip_with_sum(byte_identical), "not the upstream sha256"),
        ("a reduced file and its listed sum changed together", flip_with_sum(reduced), "not the reduced file's sha256"),
        ("a pinned file not listed", unlist_pinned, f"{reduced}: pinned in vendor-vectors.py, but not listed"),
        ("a name listed twice", sums_edit(lambda t: t + t.splitlines(keepends=True)[0]), "is listed twice"),
        ("no line at all", sums_edit(lambda t: ""), "lists no files"),
        ("a line in another format", sums_edit(lambda t: t.replace("  ", " *", 1)), "not '<lowercase sha256>  <name>'"),
        ("an upper-case sum", sums_edit(lambda t: t[:64].upper() + t[64:]), "not '<lowercase sha256>  <name>'"),
        ("a carriage return", sums_edit(lambda t: t.replace("\n", "\r\n")), "carries a carriage return"),
        ("no final newline", sums_edit(lambda t: t.rstrip("\n")), "does not end in a newline"),
        ("a name with a /", listed_also_as(f"./{first}"), f"'./{first}' is not a plain file name"),
        ("a name with a \\", listed_also_as(f"sub\\{first}"), "is not a plain file name"),
        ("a name with ..", listed_also_as(f"x..{first}"), f"'x..{first}' is not a plain file name"),
        ("a name with a trailing space", listed_also_as(f"{first} "), f"'{first} ' is not a plain file name"),
        ("a vector replaced by a symbolic link", symlinked, f"{first}: a symbolic link"),
        ("the pins unreadable", script_removed, "the pinned sums cannot be read"),
        ("no byte-identical pin", script_edit(lambda t: re.sub(r"(?ms)^BYTE_IDENTICAL = \{.*?^\}", "BYTE_IDENTICAL = {}", t)),
         "BYTE_IDENTICAL names no file"),
        ("no reduced pin", script_edit(lambda t: re.sub(r"(?ms)^REDUCED_SHA256 = \{.*?^\}", "REDUCED_SHA256 = {}", t)),
         "REDUCED_SHA256 names no file"),
        ("a file pinned twice", script_edit(lambda t: t.replace(f'"{reduced}": "', f'"{byte_identical}": "', 1)),
         "pinned both as a byte-identical copy and as a reduction"),
    )
    caught = 0
    for label, plant, needle in plants:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "vectors"
            shutil.copytree(source, work, symlinks=True)
            script = Path(tmp) / "vendor-vectors.py"
            shutil.copy2(VENDOR_SCRIPT, script)
            before = (snapshot(work), script.read_bytes(), work.is_symlink())
            plant(work, script)
            after = (snapshot(work), script.read_bytes() if script.exists() else None, work.is_symlink())
            if after == before:
                print(f"selftest: plant '{label}' changed nothing", file=sys.stderr)
                return 1
            try:
                errors = check(work, script)
            except Exception as exc:  # noqa: BLE001 - a crash is this plant's failure, by name
                errors = [f"the check crashed: {type(exc).__name__}: {exc}"]
            hit = [e for e in errors if needle in e]
            if hit:
                print(f"selftest: plant '{label}' caught: {hit[0]}")
                caught += 1
            else:
                print(f"selftest: plant '{label}' NOT caught with {needle!r}: {errors}", file=sys.stderr)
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
    listed, _ = read_sums(args.dir)
    print(
        f"check-vectors: ok, {len(listed)} files match SHA256SUMS, each held to its sha256 pinned in "
        f"{VENDOR_SCRIPT.name}, and nothing else is in {args.dir.name}/"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
