#!/usr/bin/env python3
r"""check-emitted.py: the ABI v2 description names only what the library writes or honors.

abi.json describes documents the library writes and options it takes. A member
nobody writes reads, to a caller, as "it did not happen", so this check compares
the whole description with a list of what the library really writes and honors,
read from the library itself (emitted.json in spec/abi-v2/emitted/, which names the
library commit it was read from).

    check-emitted.py --check         compare the description with the list
    check-emitted.py --print-items   print every item the description names, by kind
    check-emitted.py --selftest      plant each defect, prove each rule fires

An item is one of:
  <document>.<path>            a member of a document, `[]` for a list's elements
                               and `{}` for a free map's values; `<name>_b64` is
                               the other spelling of `<name>`, never its own item
  <document>.<path>=<value>    a value the member's own schema lists, when no
                               vocabulary does
  <vocabulary>=<value>         a value of a vocabulary (abi.json's `enums`)
  <input>.<path>[=<value>]     an option, and each value its schema lists

emitted.json holds `library_commit`, `written` (the items of documents, and the
vocabulary values the library puts in one) and `honored` (the options, and the
vocabulary values, the library accepts and acts on; one it declines is not
honored), and `presence`, what the library did in each case of presence.json: a
member a document carries only sometimes, the case, and `present`, `absent` or
the one number it must be. exceptions.json holds the items that are described and not in that
list, each with a `state`, an `owner` and a public `issue`:
  planned     the library's change is being made
  undecided   whether the item stays is being decided
  input-only  a vocabulary value a caller may ask for and no document carries

Every mode but --selftest and --print-items ends with one `emitted: verdict:` line
on stderr naming its exit status.

Rules (each has a planted case in --selftest, which asserts the rule's name and a
non-zero exit status):
  data         a file that is missing, is not JSON, or is not the shape above
  unwritten    a described item that is not in the list and has no exception;
               an option value every build declines is one, listed as written or not
  presence     a case the library answered otherwise, or did not answer
  undescribed  an item in the list that the description does not name
  stale        an exception for an item the description does not name, or that
               the library already writes or honors
  input-only   an input-only exception for a value no option honors
  locked       a planned or undecided exception once abi.json's `stability` is
               no longer `unstable`
  private      a string that points into the artifact producer's private half

Python standard library only.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ABI = "spec/abi-v2/abi.json"
LISTS = "spec/abi-v2/emitted"
EMITTED = f"{LISTS}/emitted.json"
EXCEPTIONS = f"{LISTS}/exceptions.json"
PRESENCE = f"{LISTS}/presence.json"
STATES = ("planned", "undecided", "input-only")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
# Built from parts so this file does not itself spell a private name (lint-public).
PRIVATE = re.compile("|".join(["ci" + "/steps", "chtypes" + "-core", "chtypes" + "-infra", "notes" + "/", r"[.](?:inc|cpp|h)\b", "#[0-9]"]))


class Bad(Exception):
    """A file this check cannot use: rule `data`."""


def load(root: Path, rel: str):
    try:
        return json.loads((root / rel).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Bad(f"{rel}: {type(e).__name__}: {e}") from None


def _text(v) -> str:
    return v if isinstance(v, str) else json.dumps(v)


def walk(name: str, schema: dict) -> set[str]:
    """Every item one document's (or input's) schema names."""
    defs = schema.get("$defs", {})
    out: set[str] = set()

    def node(s, path: str, seen: tuple[str, ...]) -> None:
        if not isinstance(s, dict):  # `true`/`false`, a presence rule
            return
        ref = s.get("$ref")
        if ref is not None:
            if ref in seen:
                raise Bad(f"{ABI}: {name}: {ref} refers to itself")
            node(defs[ref.removeprefix("#/$defs/")], path, (*seen, ref))
        if "vocabulary" not in s and path != name:
            values = s.get("enum", [s["const"]] if "const" in s else [])
            out.update(f"{path}={_text(v)}" for v in values if v is not None)
        props = s.get("properties", {})
        for k, v in props.items():
            if k.endswith("_b64") and k[:-4] in props:
                continue
            if v is False or (v is True and f"{path}.{k}" in out):
                continue
            out.add(f"{path}.{k}")
            node(v, f"{path}.{k}", seen)
        if "items" in s:
            node(s["items"], f"{path}[]", seen)
        if isinstance(s.get("additionalProperties"), dict):
            node(s["additionalProperties"], f"{path}{{}}", seen)
        for key in ("allOf", "oneOf", "anyOf"):
            for sub in s.get(key, []):
                node(sub, path, seen)

    node(schema, name, ())
    # A presence rule may name `<x>_b64` alone; it is `<x>`'s other spelling.
    return {i for i in out if not (i.endswith("_b64") and i[:-4] in out)}


def described(abi: dict) -> dict[str, set[str]]:
    """The description's items by kind."""
    docs: set[str] = set()
    for name, d in abi["documents"].items():
        docs |= walk(name, d["schema"])
    docs |= walk("build_info", abi["build_info"]["schema"])
    options: set[str] = set()
    for name, d in abi["inputs"].items():
        options |= walk(name, d["schema"])
    values = {f"{e}={_text(v['value'])}" for e, d in abi["enums"].items() for v in d["values"]}
    items = {"document": docs, "option": options, "value": values}
    for kind, got in items.items():
        if not got:
            raise Bad(f"{ABI}: names no {kind}")
    return items


def read_list(data, rel: str, key: str) -> set[str]:
    v = data.get(key) if isinstance(data, dict) else None
    if not isinstance(v, list) or not v or not all(isinstance(x, str) for x in v):
        raise Bad(f"{rel}: `{key}` is not a non-empty list of strings")
    if len(set(v)) != len(v):
        raise Bad(f"{rel}: `{key}` repeats an item")
    return set(v)


def problems(root: Path) -> list[str]:
    try:
        abi = load(root, ABI)
        items = described(abi)
        emitted = load(root, EMITTED)
        exceptions = load(root, EXCEPTIONS)
        written = read_list(emitted, EMITTED, "written")
        honored = read_list(emitted, EMITTED, "honored")
        cases = load(root, PRESENCE)
        if set(emitted) != {"library_commit", "written", "honored", "presence"} or not COMMIT.match(str(emitted["library_commit"])):
            raise Bad(f"{EMITTED}: not exactly `library_commit` (40 hex digits), `written`, `honored` and `presence`")
        for rel, got in ((PRESENCE, cases), (EMITTED, emitted["presence"])):
            if not isinstance(got, dict) or not got or not all(v in ("present", "absent") or type(v) is int for v in got.values()):
                raise Bad(f"{rel}: a case is not `present`, `absent` or a number")
        if not isinstance(exceptions, dict):
            raise Bad(f"{EXCEPTIONS}: not an object")
        for item, x in exceptions.items():
            ok = isinstance(x, dict) and set(x) == {"state", "owner", "issue"} and x["state"] in STATES
            if not ok or not isinstance(x["owner"], str) or not x["owner"].strip() or type(x["issue"]) is not int or x["issue"] < 1:
                raise Bad(f"{EXCEPTIONS}: {item}: not a `state` of {list(STATES)}, an `owner` and a public `issue` number")
    except Bad as e:
        return [f"data: {e}"]
    except (KeyError, TypeError, AttributeError) as e:
        return [f"data: {ABI}: {type(e).__name__}: {e}"]

    out: list[str] = []
    every = items["document"] | items["option"] | items["value"]
    # A document's member must be written and an option honored: one list never
    # answers for the other. A vocabulary value a document can carry must be
    # written; any other vocabulary's value is used either way.
    carried = set(re.findall(r'"vocabulary": "(\w+)"', json.dumps(abi["documents"])))
    missing = (items["document"] - written) | (items["option"] - honored)
    for i in items["value"]:
        if i not in written and (i.partition("=")[0] in carried or i not in honored):
            missing.add(i)
    for i in sorted(missing - set(exceptions)):
        why = "no build honors it" if i in items["option"] else "the library neither writes nor honors it"
        out.append(f"unwritten: {i}: described, and {why}; remove it, or list it in {EXCEPTIONS}")
    for i in sorted((written | honored) - every):
        out.append(f"undescribed: {i}: the library writes or honors it, and {ABI} does not name it")
    for i, x in sorted(exceptions.items()):
        if i not in missing:
            out.append(f"stale: {i}: " + ("the library writes or honors it now" if i in every else f"{ABI} does not name it"))
            continue
        if x["state"] == "input-only":
            vocab, _, value = i.partition("=")
            asked = any(h.endswith(f".{vocab}={value}") for h in honored & items["option"])
            if i not in items["value"] or not asked:
                out.append(f"input-only: {i}: no option takes that value and has it honored")
        elif abi.get("stability") != "unstable":
            out.append(f"locked: {i}: still {x['state']} ({x['owner']}, issue {x['issue']}), and the description is {abi.get('stability')}")
    seen = emitted["presence"]
    for c in sorted(set(cases) | set(seen)):
        if c.partition(": ")[0] not in items["document"]:
            out.append(f"presence: {c}: names no described member")
        elif cases.get(c) != seen.get(c):
            out.append(f"presence: {c}: want {cases.get(c, 'no such case')}, the library gave {seen.get(c, 'no answer')}")
    for rel in (EMITTED, EXCEPTIONS, PRESENCE):
        for n, line in enumerate((root / rel).read_text(encoding="utf-8").splitlines(), 1):
            if PRIVATE.search(line):
                out.append(f"private: {rel}:{n}: names the artifact producer's private half")
    return out


def check(root: Path) -> int:
    bad = problems(root)
    for p in bad:
        print(f"emitted: {p}")
    if not bad:
        n = sum(len(v) for v in described(load(root, ABI)).values())
        exc = load(root, EXCEPTIONS)
        for i, x in sorted(exc.items()):
            print(f"emitted: open: {i}: {x['state']} ({x['owner']}, issue {x['issue']})")
        print(f"emitted: {n} described items, {len(exc)} exception(s)")
    print(f"emitted: verdict: {'FAIL' if bad else 'ok'} (exit {1 if bad else 0})", file=sys.stderr)
    return 1 if bad else 0


def selftest() -> int:
    """Each rule on a planted tree, through this file's own entry point."""
    abi = {
        "stability": "unstable",
        "enums": {
            "reason": {"values": [{"value": "wrap"}, {"value": "later"}]},
            "posture": {"values": [{"value": "create"}, {"value": "load"}]},
            "status": {"values": [{"value": 0}]},
        },
        "documents": {
            "batch": {
                "schema": {
                    "properties": {
                        "rows": {"type": "array", "items": {"$ref": "#/$defs/row"}},
                        "kind": {"enum": ["array", None]},
                        "posture": {"vocabulary": "posture", "enum": ["create", "load"]},
                    },
                    "$defs": {
                        "row": {
                            "properties": {"name": {}, "name_b64": {}, "why": {"vocabulary": "reason", "enum": ["wrap", "later"]}},
                            "oneOf": [{"required": ["name"], "properties": {"name_b64": False}}],
                        }
                    },
                }
            }
        },
        "build_info": {"schema": {"properties": {"abi": {}}}},
        "inputs": {"opts": {"schema": {"properties": {"posture": {"enum": ["create", "load"]}}}}},
    }
    good = {
        "library_commit": "0" * 40,
        "written": ["batch.rows", "batch.rows[].name", "batch.rows[].why", "batch.kind", "batch.kind=array", "batch.posture", "build_info.abi", "reason=wrap", "posture=load", "status=0"],
        "honored": ["opts.posture", "opts.posture=create", "opts.posture=load"],
        "presence": {"batch.kind: a case": "present", "batch.kind: another": 0},
    }
    presence = dict(good["presence"])
    exc = {
        "posture=create": {"state": "input-only", "owner": "library", "issue": 1},
        "reason=later": {"state": "planned", "owner": "library", "issue": 1},
    }

    def drop(key, item):
        return lambda a, g, x: g[key].remove(item)

    def member(a, g, x):
        a["documents"]["batch"]["schema"]["$defs"]["row"]["properties"]["merged"] = {}

    def value(a, g, x):
        a["enums"]["reason"]["values"].append({"value": "never"})

    def option(a, g, x):
        a["inputs"]["opts"]["schema"]["properties"]["basis"] = {"enum": ["input"]}

    def declined_value(a, g, x):
        # The library reads the value and declines it: listed as written, not honored.
        a["inputs"]["opts"]["schema"]["properties"]["posture"]["enum"].append("raw")
        g["written"].append("opts.posture=raw")

    def honored_member(a, g, x):
        g["written"].remove("batch.kind")
        g["honored"].append("batch.kind")

    def no_owner(a, g, x):
        x["reason=later"]["owner"] = " "

    def no_issue(a, g, x):
        del x["reason=later"]["issue"]

    def gone(a, g, x):
        x["reason=older"] = dict(x["reason=later"])

    def private(a, g, x):
        x["reason=later"]["owner"] = "chtypes" + "-core"

    cases = [
        ("clean", None, "ok"),
        ("a member nobody writes", member, "unwritten: batch.rows[].merged"),
        ("a value nobody writes", value, "unwritten: reason=never"),
        ("an option nobody honors", option, "unwritten: opts.basis"),
        ("an option's value nobody honors", option, "unwritten: opts.basis=input"),
        ("an option value every build declines", declined_value, "unwritten: opts.posture=raw: described, and no build honors it"),
        ("a member present where it must be absent", lambda a, g, x: g["presence"].update({"batch.kind: a case": "absent"}), "presence: batch.kind: a case"),
        ("a count that is not the one number", lambda a, g, x: g["presence"].update({"batch.kind: another": "present"}), "presence: batch.kind: another"),
        ("a case the library did not answer", lambda a, g, x: g["presence"].pop("batch.kind: another"), "presence: batch.kind: another"),
        ("an answer to no case", lambda a, g, x: g["presence"].update({"batch.kind: more": 0}), "presence: batch.kind: more"),
        ("no answers", lambda a, g, x: g.pop("presence"), "data: "),
        ("a member's own value nobody writes", drop("written", "batch.kind=array"), "unwritten: batch.kind=array"),
        ("a member listed only as honored", honored_member, "unwritten: batch.kind"),
        ("a carried value only an option honors", lambda a, g, x: x.pop("posture=create"), "unwritten: posture=create"),
        ("an undescribed member", lambda a, g, x: g["written"].append("batch.extra"), "undescribed: batch.extra"),
        ("an exception the library outgrew", lambda a, g, x: g["written"].append("reason=later"), "stale: reason=later"),
        ("an exception nobody describes", gone, "stale: reason=older"),
        ("input-only, and not honored", lambda a, g, x: (g["honored"].remove("opts.posture=create"), x.update({"opts.posture=create": dict(x["reason=later"])})), "input-only: posture=create"),
        ("planned at the lock", lambda a, g, x: a.update(stability="locked"), "locked: reason=later"),
        ("no owner", no_owner, "data: "),
        ("no issue", no_issue, "data: "),
        ("no commit", lambda a, g, x: g.update(library_commit="main"), "data: "),
        ("an empty list", lambda a, g, x: g.update(written=[]), "data: "),
        ("a repeated item", lambda a, g, x: g["written"].append("batch.kind"), "data: "),
        ("a missing list", "missing", "data: "),
        ("a private name", private, "private: "),
    ]
    bad = 0
    for name, plant, want in cases:
        a, g, x = (json.loads(json.dumps(v)) for v in (abi, good, exc))
        if callable(plant):
            plant(a, g, x)
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for rel, v in ((ABI, a), (EMITTED, g), (EXCEPTIONS, x), (PRESENCE, presence)):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(json.dumps(v, indent=2), encoding="utf-8")
            if plant == "missing":
                (root / EMITTED).unlink()
            me = root / "scripts" / "abi-v2" / Path(__file__).name
            me.parent.mkdir(parents=True)
            shutil.copy(__file__, me)
            r = subprocess.run([sys.executable, str(me), "--check"], capture_output=True, text=True, check=False)
        code = 0 if want == "ok" else 1
        said = r.returncode == code and f"(exit {code})" in r.stderr and (want == "ok" or any(line.startswith(f"emitted: {want}") for line in r.stdout.splitlines()))
        print(f"  {'ok  ' if said else 'FAIL'} {name}: {want}")
        if not said:
            bad += 1
            print(r.stdout + r.stderr)
    # The real description parses, and yields every kind of item.
    real = described(load(ROOT, ABI))
    for i, kind in (("batch.rows[].cols[].stored", "document"), ("insert_options.defer_defaults=server", "option"), ("refusal_site=where", "value")):
        if i not in real[kind]:
            bad += 1
            print(f"  FAIL the real description names no {i}")
    for c in load(ROOT, PRESENCE):
        if c.partition(": ")[0] not in real["document"]:
            bad += 1
            print(f"  FAIL {PRESENCE}: {c}: names no described member")
    print(f"check-emitted: selftest: {'FAIL' if bad else f'ok, {len(cases)} planted cases'}")
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        return check(ROOT)
    if argv == ["--selftest"]:
        return selftest()
    if argv == ["--print-items"]:
        for kind, got in described(load(ROOT, ABI)).items():
            print(f"# {kind}: {len(got)}")
            print("\n".join(sorted(got)))
        return 0
    print((__doc__ or "").split("Rules")[0], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
