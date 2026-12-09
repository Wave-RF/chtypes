#!/usr/bin/env python3
"""check-vectors.py: the vendored signature test vectors are exactly what
SHA256SUMS says, and SHA256SUMS says what vendor-vectors.py pins.

    scripts/signature-v2/check-vectors.py [--dir FOLDER]   check the folder
    scripts/signature-v2/check-vectors.py --write-sources  write SOURCES.md from the pins,
                                                           then check the folder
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
from it therefore cannot change together. Each listed file must also have the
size vendor-vectors.py pins for it (VENDORED_BYTES), and the pins must agree
with each other (vendor-vectors.py's pin_problems). SOURCES.md, the record of
where each file comes from, must be, byte for byte, the text vendor-vectors.py
renders from its pins and its fixed prose (render_sources), so the sums and
sizes a reader sees are the pinned ones, and no comment, fenced block or second
section can show another; --write-sources writes it. The folder itself,
SHA256SUMS and SOURCES.md must be plain (no symbolic link, and no folder where
a file belongs), and so must every folder on the way to the vectors folder from
the repository root (with --dir, when the folder lies in the repository as
written; a folder elsewhere is checked from itself down). vendor-vectors.py is
loaded as a module only when no component from the repository root down to it,
the file included, is a symbolic link; otherwise the pins cannot be read, which
fails the check. The repository root is taken from this script's own path as
it was run, never resolved, so a link at scripts/ or scripts/signature-v2/ is
one of those components, not a way to another tree. The exit code is the
verdict: 0 only when the check passed (or, for --selftest, when every planted
fault was caught with its own message, and the script run on a planted copy
exited non-zero with its verdict). Standard library only.
"""

import argparse
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# The script's path as it was run, never resolved: resolving would follow a
# symbolic link at scripts/ or scripts/signature-v2/ to wherever it points, and
# the link check on the way to vendor-vectors.py would then walk that other
# folder, not this tree.
SCRIPT_PATH = Path(os.path.abspath(__file__))
ROOT = SCRIPT_PATH.parents[2]
VECTORS_RELPATH = "tests/fixtures/signature-v2/vectors"
DEFAULT_DIR = ROOT / VECTORS_RELPATH
EXEMPT = {"SHA256SUMS", "SOURCES.md"}
VENDOR_SCRIPT = SCRIPT_PATH.with_name("vendor-vectors.py")
LINE = re.compile(r"([0-9a-f]{64})  (.+)")
NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")


def linked_module_component(vendor_script):
    """The first of scripts/, scripts/signature-v2/ and vendor-vectors.py itself,
    below the repository root the script sits in, that is a symbolic link, as a
    path relative to that root; or None."""
    vendor_script = Path(vendor_script)
    root = vendor_script.parents[2]
    here = root
    for part in vendor_script.relative_to(root).parts:
        here = here / part
        if here.is_symlink():
            return here.relative_to(root).as_posix()
    return None


def load_vendor(vendor_script=VENDOR_SCRIPT):
    """vendor-vectors.py, loaded as a module. No component from the repository
    root down to it, the file included, may be a symbolic link: a module that
    is not a plain file in the tree is never run."""
    linked = linked_module_component(vendor_script)
    if linked:
        raise ValueError(f"{linked} is a symbolic link on the way to scripts/signature-v2/vendor-vectors.py; a module "
                         "this script loads is a plain file in the tree, so it was not loaded")
    spec = importlib.util.spec_from_file_location("vendor_vectors", vendor_script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pinned_sums(vendor_script=VENDOR_SCRIPT, module=None):
    """Vendored name -> (the sha256 pinned in vendor-vectors.py, what it is,
    the sha256 of the upstream file it comes from). Raises when the script or a
    pin is missing: a pin that cannot be read is a failure, never a check that
    is skipped. Pins that disagree with each other are refused by
    render_sources, which check() calls beside this."""
    module = module or load_vendor(vendor_script)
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


def linked_on_the_way(folder, root):
    """The first folder from root down to `folder`'s parent that is a symbolic
    link, as a path relative to root; or None. `folder` itself is checked by
    check()."""
    if root is None:
        return None
    here = Path(root)
    for part in Path(folder).relative_to(root).parts[:-1]:
        here = here / part
        if here.is_symlink():
            return here.relative_to(root).as_posix()
    return None


def check(folder, vendor_script=VENDOR_SCRIPT, root=None):
    """Return a list of failure messages; empty means the folder is exactly as
    listed and pinned. With `root`, every folder from root down to `folder`
    must be plain too."""
    folder = Path(folder)
    linked = linked_on_the_way(folder, root)
    if linked:
        return [f"{linked} is a symbolic link on the way to the vectors folder; every folder from the repository "
                "root down is a plain folder"]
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
        module = load_vendor(vendor_script)
        pins = pinned_sums(vendor_script, module)
        sources = module.render_sources().encode("utf-8")
    except Exception as e:  # noqa: BLE001 - any failure to read the pins fails the check
        return errors + [f"{vendor_script.name}: the pinned sums cannot be read: {type(e).__name__}: {e}"]
    errors += sources_problems(folder / "SOURCES.md", sources, vendor_script)
    for name in sorted(set(listed) & set(pins)):
        path = folder / name
        if plain_file(path) is None and path.stat().st_size != module.VENDORED_BYTES[name]:
            errors.append(f"{name}: {path.stat().st_size} bytes, not the {module.VENDORED_BYTES[name]} pinned in "
                          f"{vendor_script.name}")
    for name, (pinned, what, _upstream) in sorted(pins.items()):
        got = listed.get(name)
        if got is None:
            errors.append(f"{name}: pinned in {vendor_script.name}, but not listed in SHA256SUMS")
        elif got != pinned:
            errors.append(f"{name}: SHA256SUMS lists {got}, not the {what} {pinned} pinned in {vendor_script.name}")
    for name in sorted(set(listed) - set(pins)):
        errors.append(f"{name}: listed in SHA256SUMS but pinned nowhere in {vendor_script.name}")
    return errors


def sources_problems(path, rendered, vendor_script):
    """SOURCES.md against `rendered`, the text vendor-vectors.py renders from
    its pins: equal byte for byte, or one problem naming the first line that
    differs."""
    if plain_file(path):
        return ["SOURCES.md: missing or not a plain file, so its listed sums cannot be held to the pins"]
    have = path.read_bytes()
    if have == rendered:
        return []
    have_lines, want_lines = have.split(b"\n"), rendered.split(b"\n")
    line = next((i for i, (a, b) in enumerate(zip(have_lines, want_lines)) if a != b),
                min(len(have_lines), len(want_lines)))
    return [f"SOURCES.md: is not the text {vendor_script.name} renders from its pins (line {line + 1} differs); "
            "run check-vectors.py --write-sources"]


def write_sources(folder, vendor_script=VENDOR_SCRIPT, root=None):
    """Write folder/SOURCES.md from the pins. Refuses, writing nothing, when a
    folder on the way is a symbolic link or SOURCES.md is not a plain file."""
    folder = Path(folder)
    linked = linked_on_the_way(folder, root)
    if linked or folder.is_symlink():
        return [f"{linked or folder.name} is a symbolic link on the way to SOURCES.md; nothing was written"]
    path = folder / "SOURCES.md"
    if (path.exists() or path.is_symlink()) and plain_file(path):
        return [f"SOURCES.md: {plain_file(path)}; nothing was written"]
    try:
        text = load_vendor(vendor_script).render_sources()
    except Exception as e:  # noqa: BLE001 - pins that cannot be rendered write nothing
        return [f"{vendor_script.name}: the pinned sums cannot be read: {type(e).__name__}: {e}; nothing was written"]
    path.write_bytes(text.encode("utf-8"))
    return []


def snapshot(folder):
    return {p.name: (p.is_symlink(), p.read_bytes() if p.is_file() else None) for p in sorted(Path(folder).iterdir())}


def selftest(source, root=None):
    if check(source, root=root):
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
    NOT_RENDERED = "SOURCES.md: is not the text vendor-vectors.py renders from its pins"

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
         NOT_RENDERED),
        ("SOURCES.md listing another vendored sum", sources_edit(lambda t: t.replace(listed[reduced], "0" * 64, 1)),
         NOT_RENDERED),
        ("SOURCES.md without a file's section", sources_edit(lambda t: t.replace(f"## {reduced}", "## renamed", 1)),
         NOT_RENDERED),
        ("SOURCES.md with a file's section twice",
         sources_edit(lambda t: t + "\n" + t[t.index(f"## {reduced}"):].replace(listed[reduced], "0" * 64)),
         NOT_RENDERED),
        # A reader sees one sum, a line-based reader would take another: an HTML
        # comment, a section under a tab heading with the pinned one hidden, a
        # fenced block, a second sum on the line, a bare carriage return.
        ("SOURCES.md showing a wrong sum, the pinned one in an HTML comment",
         sources_edit(lambda t: t.replace(f"sha256 `{listed[reduced]}`", f"sha256 `{'2' * 64}` <!-- sha256 `{listed[reduced]}` -->", 1)),
         NOT_RENDERED),
        ("SOURCES.md showing a wrong section, the pinned one in an HTML comment",
         sources_edit(lambda t: t[:t.index(f"## {reduced}")] + t[t.index(f"## {reduced}"):].replace(
             f"## {reduced}", f"##\t{reduced}", 1).replace(listed[reduced], "2" * 64) + "<!--\n"
             + t[t.index(f"## {reduced}"):] + "-->\n"),
         NOT_RENDERED),
        ("SOURCES.md with the pinned sum in a fenced block",
         sources_edit(lambda t: t.replace(f"- Upstream file: ", "* Upstream file: ", 1) + "```\n- Upstream file: x\n```\n"),
         NOT_RENDERED),
        ("SOURCES.md with a second sum later on the line",
         sources_edit(lambda t: t.replace(f"sha256 `{listed[reduced]}`", f"sha256 `{listed[reduced]}`, sha256 `{'2' * 64}`", 1)),
         NOT_RENDERED),
        ("SOURCES.md with a bare carriage return", sources_edit(lambda t: t.replace("\n- Vendored", "\r- Vendored", 1)),
         NOT_RENDERED),
        ("SOURCES.md with one trailing space", sources_edit(lambda t: t.replace("\n", " \n", 1)), NOT_RENDERED),
        ("SOURCES.md with a final blank line", sources_edit(lambda t: t + "\n"), NOT_RENDERED),
        ("a vendored size other than the pinned one",
         script_edit(lambda t: re.sub(rf'("{reduced}": )([0-9]+)', lambda m: m.group(1) + str(int(m.group(2)) + 1), t, count=1)),
         f"{reduced}: {len((Path(source) / reduced).read_bytes())} bytes, not the "),
        ("pins that disagree: an upstream sum in upper case",
         script_edit(lambda t: t.replace(upstream_of_reduced, upstream_of_reduced.upper(), 1)),
         "the pinned sums cannot be read: ValueError: UPSTREAM_SHA256["),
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
    def linked_up(relpath):
        # A folder on the way to the vectors folder, moved out of the copy and
        # linked back: everything still reads the same through the link.
        def plant(d, _script):
            root = d.parents[len(Path(VECTORS_RELPATH).parts) - 1]
            outside = root.parent / ("outside-" + Path(relpath).name)
            (root / relpath).rename(outside)
            (root / relpath).symlink_to(outside)
        return plant

    def module_linked(relpath):
        # vendor-vectors.py, or a folder on the way to it, moved out of the copy
        # and linked back: the module still loads the same through the link.
        def plant(_d, script):
            root = script.parents[2]
            outside = root.parent / ("outside-" + Path(relpath).name)
            (root / relpath).rename(outside)
            (root / relpath).symlink_to(outside)
        return plant

    module_refused = "vendor-vectors.py: the pinned sums cannot be read: ValueError: "
    plants += (
        ("tests/fixtures/signature-v2 a symbolic link", linked_up("tests/fixtures/signature-v2"),
         "tests/fixtures/signature-v2 is a symbolic link on the way to the vectors folder"),
        ("tests/ a symbolic link", linked_up("tests"), "tests is a symbolic link on the way to the vectors folder"),
        ("vendor-vectors.py, which it loads, a symbolic link", module_linked("scripts/signature-v2/vendor-vectors.py"),
         f"{module_refused}scripts/signature-v2/vendor-vectors.py is a symbolic link on the way to "
         "scripts/signature-v2/vendor-vectors.py; a module this script loads is a plain file"),
    )

    def copy_of(tmp):
        """tmp/repo: the folder at VECTORS_RELPATH and both scripts under scripts/signature-v2/."""
        repo = Path(tmp) / "repo"
        work = repo / VECTORS_RELPATH
        shutil.copytree(source, work, symlinks=True)
        (repo / "scripts" / "signature-v2").mkdir(parents=True)
        script = repo / "scripts" / "signature-v2" / "vendor-vectors.py"
        shutil.copy2(VENDOR_SCRIPT, script)
        shutil.copy2(SCRIPT_PATH, repo / "scripts" / "signature-v2" / "check-vectors.py")
        return repo, work, script

    caught = 0
    for label, plant, needle in plants:
        with tempfile.TemporaryDirectory() as tmp:
            repo, work, script = copy_of(tmp)
            def on_the_way():
                parts = Path(VECTORS_RELPATH).parts
                vectors = tuple((repo.joinpath(*parts[:i])).is_symlink() for i in range(1, len(parts) + 1))
                module = tuple(p.is_symlink() for p in (repo / "scripts", script.parent, script))
                return vectors + module

            before = (snapshot(work), script.read_bytes(), on_the_way())
            plant(work, script)
            after = (snapshot(work) if work.is_dir() else None, script.read_bytes() if script.exists() else None,
                     on_the_way())
            if after == before:
                print(f"selftest: plant '{label}' changed nothing", file=sys.stderr)
                return 1
            try:
                errors = check(work, script, root=repo)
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

    # --write-sources writes what the check then accepts, and writes nothing
    # through a link.
    with tempfile.TemporaryDirectory() as tmp:
        repo, work, script = copy_of(tmp)
        (work / "SOURCES.md").write_text("# hand-written\n", encoding="utf-8")
        wrote = write_sources(work, script, root=repo)
        if wrote or check(work, script, root=repo):
            print(f"selftest: --write-sources did not write a SOURCES.md the check accepts: {wrote}", file=sys.stderr)
            return 1
        outside = Path(tmp) / "outside-SOURCES.md"
        outside.write_text("# elsewhere\n", encoding="utf-8")
        (work / "SOURCES.md").unlink()
        (work / "SOURCES.md").symlink_to(outside)
        refused = write_sources(work, script, root=repo)
        if not refused or outside.read_text(encoding="utf-8") != "# elsewhere\n":
            print(f"selftest: --write-sources wrote through a symbolic link: {refused}", file=sys.stderr)
            return 1
        print(f"selftest: --write-sources writes what the check accepts, and refused a link: {refused[0]}")

    # The script itself, as CI runs it, from a copy with its default folder: a
    # clean copy exits 0 with its ok line, a planted fault exits non-zero with
    # the FAIL verdict line.
    def sources_comment(work, _script):
        p = work / "SOURCES.md"
        p.write_text(p.read_text(encoding="utf-8").replace(
            f"sha256 `{listed[reduced]}`", f"sha256 `{'2' * 64}` <!-- sha256 `{listed[reduced]}` -->", 1), encoding="utf-8")

    for label, plant, args, want_rc, want in (
        ("a clean copy", None, [], 0, "check-vectors: ok, "),
        ("a wrong sum shown in SOURCES.md", sources_comment, [], 1, "check-vectors: FAIL SOURCES.md: is not the text"),
        ("a folder on the way a symbolic link", linked_up("tests/fixtures/signature-v2"), [], 1,
         "check-vectors: FAIL tests/fixtures/signature-v2 is a symbolic link on the way"),
        ("--write-sources over a wrong SOURCES.md", sources_comment, ["--write-sources"], 0, "check-vectors: ok, "),
        ("--write-sources through a linked folder", linked_up("tests/fixtures/signature-v2"), ["--write-sources"], 1,
         "check-vectors: FAIL tests/fixtures/signature-v2 is a symbolic link on the way to SOURCES.md"),
        ("vendor-vectors.py, which it loads, a symbolic link", module_linked("scripts/signature-v2/vendor-vectors.py"),
         [], 1, f"check-vectors: FAIL {module_refused}scripts/signature-v2/vendor-vectors.py is a symbolic link"),
        # The script run through the link: its own path, not resolved, is what
        # the link check walks, so the link is named and nothing is loaded.
        ("scripts/ a symbolic link to a copy outside the tree", module_linked("scripts"), [], 1,
         f"check-vectors: FAIL {module_refused}scripts is a symbolic link on the way to "
         "scripts/signature-v2/vendor-vectors.py"),
        ("scripts/signature-v2 a symbolic link to a copy outside the tree", module_linked("scripts/signature-v2"), [], 1,
         f"check-vectors: FAIL {module_refused}scripts/signature-v2 is a symbolic link on the way to "
         "scripts/signature-v2/vendor-vectors.py"),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            repo, work, script = copy_of(tmp)
            if plant is not None:
                plant(work, script)
            r = subprocess.run([sys.executable, "-I", "-B", str(repo / "scripts" / "signature-v2" / "check-vectors.py"),
                                *args], capture_output=True, text=True, cwd=repo, env={**os.environ})
            said = (r.stdout + r.stderr).splitlines()
            if r.returncode != want_rc or not any(line.startswith(want) for line in said):
                print(f"selftest: run as a script on {label}, it exited {r.returncode}, not {want_rc}, or did not say "
                      f"{want!r}: {said[-3:]}", file=sys.stderr)
                return 1
            print(f"selftest: run as a script on {label}: exit {r.returncode}, said {want!r}")
    print(f"selftest: ok, {caught} of {len(plants)} plants caught, and the script exits non-zero with its verdict "
          "on a planted fault")
    return 0


def repo_root_of(folder):
    """ROOT when `folder`, as written, lies in this repository; else None, and
    the folder is checked from itself down."""
    try:
        Path(os.path.abspath(folder)).relative_to(ROOT)
    except ValueError:
        return None
    return ROOT


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--write-sources", action="store_true", help="write SOURCES.md from the pins, then check")
    args = ap.parse_args()
    root = repo_root_of(args.dir)
    folder = Path(os.path.abspath(args.dir)) if root else args.dir
    if args.selftest:
        return selftest(folder, root)
    if args.write_sources:
        refused = write_sources(folder, root=root)
        for e in refused:
            print(f"check-vectors: FAIL {e}", file=sys.stderr)
        if refused:
            return 1
        print(f"check-vectors: wrote SOURCES.md from the pins in {VENDOR_SCRIPT.name}")
    errors = check(folder, root=root)
    for e in errors:
        print(f"check-vectors: FAIL {e}", file=sys.stderr)
    if errors:
        return 1
    listed, _ = read_sums(folder)
    print(
        f"check-vectors: ok, {len(listed)} files match SHA256SUMS, each held to its sha256 and size pinned in "
        f"{VENDOR_SCRIPT.name}, SOURCES.md is what it renders from them, and nothing else is in {folder.name}/"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
