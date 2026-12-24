#!/usr/bin/env python3
"""check-release-todos.py — a final release with a TODO(x.y.z) marker left in it is refused.

WHY THIS EXISTS. Some sentences in this repository become true only once a
change merges, so each one waits in a comment that opens with TODO(x.y.z), the
release that must not go out without it. A comment does not show on a rendered
page, so nothing else would notice one that was still there on release day. All
four release workflows run this before anything is built, dry runs included.

    scripts/check-release-todos.py <version>     check the tracked files for a release of <version>
    scripts/check-release-todos.py --selftest    plant each fault and see what the check gives

<version> is x.y.z, or x.y.z-<pre-release> such as 2.0.0-dev.3.

  - A pre-release passes, and prints how many markers are left.
  - A final version fails if a tracked file holds a marker for that version or
    an earlier one, and lists each as file:line: text.

A marker spelled another way (lower case, a space, a leading v, two numbers, a
suffix, no closing parenthesis) stops a final release too: which release it
holds back can't be told. So does one wrapped onto a second line before the
parenthesis or before the version.

WHAT IS READ. Every file `git ls-files` names, as bytes, so Markdown, source,
workflows and files with no suffix alike. An untracked file is not read. A run
that read no file fails.

NO EXEMPTION. This file is read like any other. No line of it spells a marker
with digits, and the selftest puts its markers together at run time.

Exit 0 is a pass, 1 is a refused release, 2 is a check that could not be made
(a version it can't read, no git, a tracked file it can't read, no file read).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent

NUMBER = r"(0|[1-9][0-9]*)"
VERSION = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?")
# Everything that reads as a marker, however it is spelled: TODO, a parenthesis
# and something that begins like a version.
MARKER = re.compile(rb"todo\s*\(\s*(?:v[0-9]|[0-9]+\.)[^)\r\n]*\)?", re.IGNORECASE)
# The one spelling whose version is known.
EXACT = re.compile(rb"TODO\(([0-9]+)\.([0-9]+)\.([0-9]+)\)")
TEXT_MAX = 160


class Unreadable(Exception):
    pass


class Found(NamedTuple):
    path: str
    line: int
    version: tuple[int, int, int] | None  # None: not spelled TODO(x.y.z)
    text: str  # the line from the marker on


def git_env() -> dict[str, str]:
    """The environment without GIT_*, which would point git at another tree."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def tracked(root: Path) -> list[str]:
    done = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, env=git_env())
    if done.returncode != 0:
        raise Unreadable(f"git ls-files failed: {done.stderr.decode(errors='replace').strip()}")
    return [os.fsdecode(name) for name in done.stdout.split(b"\0") if name]


def scan(root: Path) -> tuple[int, list[Found]]:
    """(tracked files read, the markers in them)."""
    read, found = 0, []
    for rel in tracked(root):
        path = root / rel
        try:
            # A link's own content is its target; the file it points at is read
            # under its own name when it is tracked.
            data = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        except OSError as error:
            raise Unreadable(f"{rel} is tracked and can't be read: {error.strerror}") from error
        read += 1
        # Over the whole file, not line by line: a marker can be wrapped.
        for match in MARKER.finditer(data):
            exact = EXACT.fullmatch(match.group(0))
            version = (int(exact[1]), int(exact[2]), int(exact[3])) if exact else None
            number = data.count(b"\n", 0, match.start()) + 1
            text = data[match.start():].split(b"\n", 1)[0].decode("utf-8", errors="replace").rstrip()
            if len(text) > TEXT_MAX:
                text = text[:TEXT_MAX] + "…"
            found.append(Found(rel, number, version, text))
    return read, found


def run(root: Path, version: str) -> int:
    parsed = VERSION.fullmatch(version)
    if not parsed:
        print(f"::error::check-release-todos: {version!r} is not x.y.z or x.y.z-<pre-release>")
        return 2
    release = (int(parsed[1]), int(parsed[2]), int(parsed[3]))
    final = "%d.%d.%d" % release
    try:
        read, found = scan(root)
    except Unreadable as error:
        print(f"::error::check-release-todos: {error}")
        return 2
    if read == 0:
        print("::error::check-release-todos: read no tracked file, so nothing was checked")
        return 2
    holds = [f for f in found if f.version is None or f.version <= release]

    if parsed[4]:
        print(
            f"check-release-todos: {version} is a pre-release and passes. Read {read} tracked file(s): "
            f"{len(found)} TODO(x.y.z) marker(s) left, {len(holds)} of which would stop the final {final}."
        )
        return 0
    if holds:
        for f in holds:
            print(f"{f.path}:{f.line}: {f.text}")
        print(
            f"::error::check-release-todos: {version} is a final release and {len(holds)} TODO(x.y.z) "
            f"marker(s) for it or an earlier version are left in the {read} tracked file(s) read. "
            "Make each sentence true, then take its comment out."
        )
        return 1
    print(
        f"check-release-todos: {version} passes. Read {read} tracked file(s): no TODO(x.y.z) marker "
        f"for {final} or an earlier version ({len(found)} for a later one)."
    )
    return 0


# -------------------------------------------------------------------- selftest
#
# Each case is a throwaway git repository with planted files. The markers are put
# together here at run time (see NO EXEMPTION above).


def marker(inside: str) -> str:
    return "TODO" + "(" + inside + ")"


def plant(root: Path, tracked_files: dict[str, bytes], untracked: dict[str, bytes]) -> None:
    env = git_env()
    subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True, env=env)
    for files, add in ((tracked_files, True), (untracked, False)):
        for name, data in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if add:
                subprocess.run(["git", "-C", str(root), "add", "--force", "--", name], check=True, capture_output=True, env=env)


def selftest() -> int:
    failures: list[str] = []
    cases = 0

    def outcome(root: Path, version: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run(root, version)
        return code, out.getvalue()

    def judge(label: str, root: Path, version: str, want: int, has: tuple[str, ...] = ()) -> None:
        nonlocal cases
        cases += 1
        code, out = outcome(root, version)
        wrong = []
        if code != want:
            wrong.append(f"exit {code}, wanted {want}")
        wrong += [f"the output lacks {text!r}" for text in has if text not in out]
        print(f"{'FAILED' if wrong else 'ok'}: {label}: release {version} gives exit {code}")
        for line in out.splitlines():
            print(f"    {line}")
        if wrong:
            failures.append(f"{label} ({version}): " + "; ".join(wrong))

    def case(label: str, version: str, want: int, files: dict[str, bytes], has: tuple[str, ...] = (), untracked: dict[str, bytes] | None = None) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plant(Path(tmp), files, untracked or {})
            judge(label, Path(tmp), version, want, has)

    clean = {"page.md": b"# A page\n\nNothing waits here. A TODO with no version is not a marker.\n"}
    waiting = {**clean, "guide.md": f"# Guide\n\n<!-- {marker('2.0.0')}: add the sentence. -->\n".encode()}

    case("a clean tree", "2.0.0", 0, clean, has=("passes",))
    case("a marker in Markdown, final", "2.0.0", 1, waiting, has=(f"guide.md:3: {marker('2.0.0')}: add the sentence. -->", "1 TODO"))
    case("the same marker, dev pre-release", "2.0.0-dev.16", 0, waiting, has=("1 TODO(x.y.z) marker(s) left, 1 of which",))
    case("the same marker, another pre-release", "2.0.0-rc.1", 0, waiting, has=("pre-release and passes",))
    for name in ("code.py", "lib.go", "lib.rs", "lib.ts", "flow.yml", "NOTICE", "deep/er/.hidden"):
        case(f"a marker in {name}", "2.0.0", 1, {**clean, name: f"one\n# {marker('2.0.0')}: wait\n".encode()}, has=(f"{name}:2: ",))
    case("a marker in a file that is not UTF-8", "2.0.0", 1, {"blob": b"\0\xff\xfe " + marker("2.0.0").encode() + b"\n"}, has=("blob:1: ",))
    case("a marker on the last line, with no newline", "2.0.0", 1, {"a": marker("2.0.0").encode()}, has=("a:1: ",))
    case("two markers on one line", "2.0.0", 1, {"a": f"{marker('2.0.0')} {marker('2.0.0')}\n".encode()}, has=("2 TODO",))
    case("a marker for an earlier version", "2.0.0", 1, {"a": marker("1.9.9").encode()}, has=("a:1: ",))
    case("a marker for a later version", "2.0.0", 0, {"a": marker("2.0.1").encode()}, has=("(1 for a later one)",))
    case("versions compare as numbers: nine holds back ten", "2.0.10", 1, {"a": marker("2.0.9").encode()})
    case("versions compare as numbers: ten does not hold back nine", "2.0.9", 0, {"a": marker("2.0.10").encode()})
    for spelling in (
        marker("v2.0.0"),
        marker("2.0"),
        marker("2.0.0-dev.3"),
        marker(" 2.0.0"),
        marker("2.0.0").lower(),
        "TODO " + "(2.0.0)",
        marker("2.0.0")[:-1],
        "TODO" + "\n(2.0.0)",
        "TODO(" + "\r\n2.0.0)",
    ):
        case(f"a marker spelled {spelling!r}", "2.0.0", 1, {"a": spelling.encode()}, has=("a:1: ",))
    case("an untracked file is not read", "2.0.0", 0, clean, untracked={"note.md": marker("2.0.0").encode()})
    own = {"scripts/" + Path(__file__).name: Path(__file__).read_bytes()}
    case("this script and its selftest, tracked", "999.0.0", 0, own, has=("(0 for a later one)",))
    case("no tracked file", "2.0.0", 2, {}, has=("read no tracked file",), untracked={"a": b"x"})
    case("no tracked file, dev pre-release", "2.0.0-dev.1", 2, {}, has=("read no tracked file",))
    for bad in ("2.0", "v2.0.0", "2.0.0.dev16", "2.0.0+build", ""):
        case(f"a version it can't read {bad!r}", bad, 2, clean, has=("is not x.y.z",))

    with tempfile.TemporaryDirectory() as tmp:
        plant(Path(tmp), clean, {})
        (Path(tmp) / "link").symlink_to(".git")
        subprocess.run(["git", "-C", tmp, "add", "--", "link"], check=True, capture_output=True, env=git_env())
        judge("a tracked link to a directory is read as its target's name", Path(tmp), "2.0.0", 0, has=("Read 2 tracked",))
    with tempfile.TemporaryDirectory() as tmp:
        judge("not a git repository", Path(tmp), "2.0.0", 2, has=("git ls-files failed",))
    with tempfile.TemporaryDirectory() as tmp:
        plant(Path(tmp), waiting, {})
        before = os.environ.get("GIT_DIR")
        os.environ["GIT_DIR"] = str(Path(tmp) / "no-such-dir")
        try:
            judge("GIT_DIR from the caller does not move the scan", Path(tmp), "2.0.0", 1, has=("guide.md:3: ",))
        finally:
            if before is None:
                del os.environ["GIT_DIR"]
            else:
                os.environ["GIT_DIR"] = before
    with tempfile.TemporaryDirectory() as tmp:
        plant(Path(tmp), clean, {})
        (Path(tmp) / "page.md").unlink()
        judge("a tracked file that is not there", Path(tmp), "2.0.0", 2, has=("can't be read",))

    if failures:
        for failure in failures:
            print(f"SELFTEST FAILED: {failure}", file=sys.stderr)
        return 1
    print(f"check-release-todos: selftest ok, {cases} planted case(s) each gave the expected answer")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version", nargs="?", help="the version being released, x.y.z or x.y.z-<pre-release>")
    parser.add_argument("--selftest", action="store_true", help="run this script's own correctness gate")
    args = parser.parse_args(argv)
    if args.selftest == (args.version is not None):
        parser.error("give a version or --selftest, one of the two")
    return selftest() if args.selftest else run(ROOT, args.version)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
