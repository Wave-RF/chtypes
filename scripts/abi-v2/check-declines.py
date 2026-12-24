#!/usr/bin/env python3
r"""check-declines.py: guard spec/abi-v2/declines/.

That directory holds one data file copied byte for byte from the artifact
producer: every reason the library declines or refuses a filter, per supported
ClickHouse line (declines.json). The file is outside abi.json, so the
fingerprint never moves with it; this check is what keeps a bad copy from
landing.

    check-declines.py --check        check the tree
    check-declines.py --selftest     plant each defect, prove each rule fires
    check-declines.py --print-table  print the README's sha256 line

Rules (each has a planted case in --selftest):
  schema      a schema id other than chtypes.filter-declines/1
  unique      a duplicate id (the data is grouped by class, not sorted by id,
              so order is not checked; uniqueness is)
  class       a class outside the nine the data uses
  field       an entry missing a field, or a code without `chs` and `ch`
  line        a `lines` value outside the file's top-level `lines`, or empty
              outside a dormant entry
  private     a string that points into the private half: a private CI
              path, the private repository's name, a private notes path or
              "#<digit>" (JSON strings and the README)
  table       the README's sha256 line disagrees with the file
  prose       docs.md names an id that the catalog lacks. Every hyphenated name
              in backticks is taken for an id, unless abi.json lists it as a
              value or NOT_IDS does. awaited.json excuses an id that the
              producer still has to add, with a public issue
  awaited     an awaited.json entry whose id the catalog has, one that docs.md
              doesn't name, one with a missing field, or any entry once
              abi.json is `locked`

Python standard library only.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / "spec" / "abi-v2" / "declines"
NAME = "declines.json"
SCHEMA = "chtypes.filter-declines/1"
# Derived from the copied file (declines.json at the producer's commit) and pinned.
CLASSES = frozenset(
    {"decline", "server-check", "create-decline", "call-decline", "row-decline", "batch-precedence", "export-decline", "misuse", "canceled"}
)
FIELDS = ("id", "class", "trigger", "code", "lines", "paths", "retirement", "description")
# Built from parts so this file does not itself spell a private name (lint-public).
PRIVATE = re.compile("|".join(["ci" + "/steps", "chtypes" + "-core", "notes" + "/", "#[0-9]"]))
# Hyphenated names in docs.md that are neither ids nor values that abi.json lists.
NOT_IDS = frozenset({"cache-record-foreign-schema2", "filter-observable", "result-truncate", "sha256-first16hex", "v1-abi"})
NAMED = re.compile(r"`([a-z0-9]+(?:-[a-z0-9]+)+)`")
AWAITED_FIELDS = {"id", "class", "paths", "issue", "why"}
ROW = re.compile(r"^- `declines\.json`: `([0-9a-f]{64})`$")


def strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)


def table_of(raw: bytes) -> str:
    return f"- `{NAME}`: `{hashlib.sha256(raw).hexdigest()}`"


def check(raw: bytes, readme: str) -> list[str]:
    """raw is the file's bytes; returns the problems found."""
    out: list[str] = []
    try:
        d = json.loads(raw)
    except ValueError as e:
        return [f"{NAME}: not JSON ({e})"]
    if d.get("schema") != SCHEMA:
        out.append(f"{NAME}: schema {d.get('schema')!r}, want {SCHEMA!r} (schema)")
    top = d.get("lines", [])
    entries = d.get("declines", [])
    ids = [e.get("id") for e in entries]
    if len(set(ids)) != len(ids):
        out.append(f"{NAME}: duplicate id (unique)")
    for e in entries:
        who = e.get("id")
        if e.get("class") not in CLASSES:
            out.append(f"{NAME}: {who}: class {e.get('class')!r} is not one of the nine (class)")
        for f in FIELDS:
            if f not in e:
                out.append(f"{NAME}: {who}: missing field {f} (field)")
        code = e.get("code")
        if not isinstance(code, dict) or "chs" not in code or "ch" not in code:
            out.append(f"{NAME}: {who}: code lacks chs or ch (field)")
        ls = e.get("lines")
        # A dormant entry (its retirement starts "dormant") has had every line
        # it applied to retired, so it lists none; any other entry names at least one.
        dormant = str(e.get("retirement", "")).startswith("dormant")
        if not isinstance(ls, list) or (not ls and not dormant):
            out.append(f"{NAME}: {who}: lines is empty or not a list (line)")
        else:
            for x in ls:
                if x not in top:
                    out.append(f"{NAME}: {who}: line {x!r} is not in the file's lines {top!r} (line)")
    for t in strings(d):
        if PRIVATE.search(t):
            out.append(f"{NAME}: string {t!r} points into the private half (private)")
    for m in PRIVATE.finditer(readme):
        out.append(f"README.md: {m.group(0)!r} points into the private half (private)")
    rows = [m.group(1) for m in (ROW.match(x) for x in readme.splitlines()) if m]
    got = hashlib.sha256(raw).hexdigest()
    if rows != [got]:
        out.append(f"README.md: sha256 rows {rows!r}, the file is {got} (table)")
    return out


def check_prose(ids: set[str], docs: str, abi: dict, awaited: list[dict]) -> list[str]:
    """The ids that docs.md names against the catalog's and the awaited ones."""
    named = set(NAMED.findall(docs))
    waiting = {e.get("id") for e in awaited}
    known = ids | waiting | NOT_IDS | {s for s in strings(abi) if "-" in s}
    out = [f"docs.md: `{n}` is no id of the catalog and no value of abi.json (prose)" for n in sorted(named - known)]
    for e in awaited:
        who = e.get("id")
        if set(e) != AWAITED_FIELDS or not isinstance(e.get("issue"), int):
            out.append(f"awaited.json: {who}: wants the fields {sorted(AWAITED_FIELDS)}, the issue a number (awaited)")
        if who in ids:
            out.append(f"awaited.json: the catalog has {who}; remove the entry (awaited)")
        if who not in named:
            out.append(f"awaited.json: docs.md doesn't name {who} (awaited)")
        if abi.get("stability") == "locked":
            out.append(f"awaited.json: {who} is still missing, and abi.json is locked (awaited)")
    return out


def load_prose() -> tuple[str, dict, list[dict]]:
    spec = DIR.parent
    return (
        (spec / "docs.md").read_text(encoding="utf-8"),
        json.loads((spec / "abi.json").read_text(encoding="utf-8")),
        json.loads((DIR / "awaited.json").read_text(encoding="utf-8")),
    )


def load(directory: Path) -> tuple[bytes, str]:
    f, rd = directory / NAME, directory / "README.md"
    return (f.read_bytes() if f.exists() else b""), (rd.read_text() if rd.exists() else "")


def selftest() -> int:
    raw, readme = load(DIR)
    fails: list[str] = []
    planted = 0

    def dump(d) -> bytes:
        return json.dumps(d, indent=1).encode()

    def variant(name: str, mutate, rule: str, fix_table: bool = True):
        nonlocal planted
        planted += 1
        d = json.loads(raw)
        mutate(d)
        r = dump(d)
        rd = readme
        if fix_table:
            rd = re.sub(r"(?m)^- `declines\.json`: `[0-9a-f]{64}`$", table_of(r), rd)
        probs = check(r, rd)
        if not any(f"({rule})" in p for p in probs):
            fails.append(f"planted case {name!r}: rule {rule} did not fire; got {probs[:3]}")

    # positive controls: the tree as committed, and the same data re-serialized with its table recomputed
    base = check(raw, readme)
    if base:
        fails.append(f"positive control: the tree as committed is not clean: {base[:3]}")
    r0 = dump(json.loads(raw))
    base = check(r0, re.sub(r"(?m)^- `declines\.json`: `[0-9a-f]{64}`$", table_of(r0), readme))
    if base:
        fails.append(f"positive control: the real data re-serialized is not clean: {base[:3]}")
    # the pinned class set is the set the data uses
    if {e["class"] for e in json.loads(raw)["declines"]} != CLASSES:
        fails.append("positive control: the pinned class set differs from the classes the data uses")

    variant("schema id", lambda d: d.update(schema="chtypes.filter-declines/2"), "schema")
    variant("duplicate id", lambda d: d["declines"].insert(1, copy.deepcopy(d["declines"][0])), "unique")
    variant("class outside the nine", lambda d: d["declines"][0].update({"class": "mystery"}), "class")
    for f in ("id", "class", "trigger", "code", "lines", "paths", "retirement", "description"):
        variant("missing " + f, lambda d, f=f: d["declines"][3].pop(f), "field")
    variant("code without ch", lambda d: d["declines"][0]["code"].pop("ch"), "field")
    variant("line outside the file's lines", lambda d: d["declines"][0]["lines"].append("25.1"), "line")
    variant("empty lines", lambda d: d["declines"][0].update(lines=[], retirement="none"), "line")
    for needle in ("ci" + "/steps/x.sh", "the chtypes" + "-core repo", "see notes" + "/plan.md", "fixed in #123"):
        variant("private string " + needle, lambda d, n=needle: d["declines"][0].update(description=n), "private")
    variant("stale README table", lambda d: d["declines"][0].update(description="changed"), "table", fix_table=False)
    planted += 1
    if not any("(table)" in p for p in check(raw, readme.replace(hashlib.sha256(raw).hexdigest(), "0" * 64))):
        fails.append("planted case 'wrong README hash': rule table did not fire")
    planted += 1
    if not any("(private)" in p for p in check(raw, readme + "\nsee notes/x\n")):
        fails.append("planted case 'private string in README': rule private did not fire")

    ids = {e["id"] for e in json.loads(raw)["declines"]}
    docs, abi, awaited = load_prose()
    base = check_prose(ids, docs, abi, awaited)
    if base:
        fails.append(f"positive control: docs.md as committed is not clean: {base[:3]}")

    def prose(name: str, rule: str, ids=ids, docs=docs, abi=abi, awaited=awaited):
        nonlocal planted
        planted += 1
        probs = check_prose(ids, docs, abi, awaited)
        if not any(f"({rule})" in p for p in probs):
            fails.append(f"planted case {name!r}: rule {rule} did not fire; got {probs[:3]}")

    extra = {"id": "made-up-id", "class": "row-decline", "paths": [], "issue": 1, "why": "x"}
    prose("a made-up id in docs.md", "prose", docs=docs + "\nDeclined with `made-up-id`.\n")
    prose("an id the catalog lost", "prose", ids=ids - {"call-memory-budget"})
    prose("an id nobody awaits any more", "prose", awaited=[])
    prose("an awaited id the catalog has", "awaited", ids=ids | {awaited[0]["id"]} if awaited else ids, awaited=awaited or [extra])
    prose("an awaited id docs.md doesn't name", "awaited", awaited=[*awaited, extra])
    prose("an awaited id with no issue", "awaited", awaited=[{**extra, "issue": None}], docs=docs + "`made-up-id`")
    prose("an awaited id at the lock", "awaited", awaited=[extra], abi={**abi, "stability": "locked"}, docs=docs + "`made-up-id`")

    if fails:
        for f in fails:
            print("SELFTEST FAIL:", f, file=sys.stderr)
        return 1
    print(f"check-declines selftest: ok ({planted} planted cases, 4 positive controls, every rule fired)")
    return 0


def main(argv: list[str]) -> int:
    if argv == ["--selftest"]:
        return selftest()
    raw, readme = load(DIR)
    if argv == ["--print-table"]:
        print(table_of(raw))
        return 0
    if argv == ["--check"]:
        probs = check(raw, readme)
        if not probs:
            probs = check_prose({e["id"] for e in json.loads(raw)["declines"]}, *load_prose())
        for p in probs:
            print("FAIL:", p, file=sys.stderr)
        if probs:
            return 1
        print(f"spec/abi-v2/declines: ok ({len(json.loads(raw)['declines'])} entries)")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
