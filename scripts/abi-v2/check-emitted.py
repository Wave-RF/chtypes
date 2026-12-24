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
  <function>=<status>          a status the description lets a function return
  decline=<id>                 an id of declines.json that some line raises; a
                               retired entry, which stays there under its id and
                               is never raised (rule r4), is no item

emitted.json holds `library_commit`, `written` (the items of documents, the
vocabulary values the library puts in one, the statuses and the decline ids) and
`honored` (the options, and the vocabulary values, the library accepts and acts
on; one it declines is not honored). Both map each item to its proof: `run <id>`,
a case of the library's own tests whose answer showed it, or `source <id>`, a
place in the library's source; an option's value needs a run. So the list is
never a copy of --print-items. It also holds `presence`, what the library did in each case of presence.json: a
member a document carries only sometimes, the case, and `present`, `absent` or
the one number it must be. exceptions.json holds the items that are described and not in that
list, each with a `state`, an `owner` and a public `issue`:
  planned     the library's change is being made
  undecided   whether the item stays is being decided
  input-only  a vocabulary value a caller may ask for and no document carries
  removing    the item is leaving: the library still writes or honors what the
              description no longer names, or no longer writes a decline id that
              its next catalog retires
A case of presence.json may be `planned` too, under its own name: until its
change is in, the library answers it otherwise, or not at all.

Until the first list arrives, --check checks the exceptions and the cases alone
and says NOT RUN; a description that is not `unstable` fails without a list.
--check ends with one `emitted: verdict:` line on stderr naming its exit status.

Not checked here: that `library_commit` is the shipped library's and that a proof
says what its item says (both are the library's own tests to hold), and the
strings of `capabilities.features`, which the description lists nowhere.

Rules (each has a planted case in --selftest, which asserts the rule's name and a
non-zero exit status):
  data         a file that is missing, is not JSON, or is not the shape above,
               or a schema keyword this check does not read
  proof        an item with no proof, an option's value with no run, or one proof
               for more than half of the items
  unwritten    a described item that is not in the list and has no exception;
               an option value every build declines is one, listed as written or not
  declined     an honored option value that declines.json names, as
               `<input>.<path>=<value>`, in the trigger of a decline
  presence     a case the library answered otherwise, or did not answer, and no
               exception plans
  undescribed  an item in the list that the description does not name, and no
               `removing` exception
  stale        an exception for an item the description does not name, or that
               the library already writes or honors; a `removing` one once
               neither side has the item
  input-only   an input-only exception for a value no option honors
  locked       a planned, undecided or removing exception once abi.json's `stability` is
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
DECLINES = "spec/abi-v2/declines/declines.json"
PROOF = re.compile(r"^(run|source) [a-z0-9][a-z0-9._-]{2,}$")
# Every schema keyword walk() reads, or that names no member and no value.
KEYWORDS = {"$defs", "$ref", "additionalProperties", "allOf", "anyOf", "const", "enum", "items", "maximum", "minLength",
            "minimum", "oneOf", "pattern", "properties", "propertyNames", "required", "type", "vocabulary"}
STATES = ("planned", "undecided", "input-only", "removing")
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
        if set(s) - KEYWORDS:
            raise Bad(f"{ABI}: {path}: schema keyword {sorted(set(s) - KEYWORDS)} is not read here")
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


def described(abi: dict, declines: dict) -> dict[str, set[str]]:
    """The description's items by kind."""
    docs: set[str] = set()
    for name, d in abi["documents"].items():
        docs |= walk(name, d["schema"])
    docs |= walk("build_info", abi["build_info"]["schema"])
    options: set[str] = set()
    for name, d in abi["inputs"].items():
        options |= walk(name, d["schema"])
    values = {f"{e}={_text(v['value'])}" for e, d in abi["enums"].items() for v in d["values"]}
    statuses = {f"{f['name']}={s}" for f in abi["functions"] for s in f.get("may_return", [])}
    ids = {f"decline={d['id']}" for d in declines["declines"] if d["lines"] and not d["retirement"].startswith("retired: ")}
    items = {"document": docs, "option": options, "value": values, "status": statuses, "decline": ids}
    for kind, got in items.items():
        if not got:
            raise Bad(f"{ABI}: names no {kind}")
    return items


def read_list(data, key: str) -> dict[str, str]:
    v = data.get(key)
    if not isinstance(v, dict) or not v or not all(isinstance(x, str) for x in v.values()):
        raise Bad(f"{EMITTED}: `{key}` is not a non-empty map of items to proofs")
    return v


def answers(got, rel: str) -> dict:
    if not isinstance(got, dict) or not got or not all(v in ("present", "absent") or type(v) is int for v in got.values()):
        raise Bad(f"{rel}: a case is not `present`, `absent` or a number")
    return got


def waiting(root: Path, abi: dict) -> bool:
    """No list has arrived, and the description may still change."""
    return not (root / EMITTED).exists() and abi.get("stability") == "unstable"


def problems(root: Path) -> list[str]:
    try:
        abi = load(root, ABI)
        catalog = load(root, DECLINES)
        items = described(abi, catalog)
        cases = answers(load(root, PRESENCE), PRESENCE)
        exceptions = load(root, EXCEPTIONS)
        if not isinstance(exceptions, dict):
            raise Bad(f"{EXCEPTIONS}: not an object")
        for item, x in exceptions.items():
            words = {"owner", "why"} if isinstance(x, dict) and x.get("state") == "input-only" else {"owner", "why", "until"}
            ok = isinstance(x, dict) and set(x) == {"state", "issue"} | words and x["state"] in STATES
            if not ok or not all(isinstance(x[w], str) and x[w].strip() for w in words) or type(x["issue"]) is not int or x["issue"] < 1:
                raise Bad(f"{EXCEPTIONS}: {item}: not a `state` of {list(STATES)}, an `owner`, a public `issue` number, `why` it is open and, "
                          "but for `input-only`, `until` what")
            if x["state"] == "removing" and item in items["document"] | items["option"] | items["value"] | items["status"]:
                raise Bad(f"{EXCEPTIONS}: {item}: `removing`, and {ABI} still names it")
            if item in cases and x["state"] != "planned":
                raise Bad(f"{EXCEPTIONS}: {item}: a case of {PRESENCE} can only be `planned`")
        every = set().union(cases, *items.values())
        wait = waiting(root, abi)
        if not wait:
            emitted = load(root, EMITTED)
            if not isinstance(emitted, dict) or set(emitted) != {"library_commit", "written", "honored", "presence"} or not COMMIT.match(str(emitted["library_commit"])):
                raise Bad(f"{EMITTED}: not exactly `library_commit` (40 hex digits), `written`, `honored` and `presence`")
            proofs = {"written": read_list(emitted, "written"), "honored": read_list(emitted, "honored")}
            seen = answers(emitted["presence"], EMITTED)
    except Bad as e:
        return [f"data: {e}"]
    except (KeyError, TypeError, AttributeError) as e:
        return [f"data: {ABI}: {type(e).__name__}: {e}"]

    out = [f"presence: {c}: names no described member" for c in sorted(cases) if c.partition(": ")[0] not in items["document"]]
    out += private_names(root, [EXCEPTIONS, PRESENCE] if wait else [EMITTED, EXCEPTIONS, PRESENCE])
    if wait:
        return out + [f"stale: {i}: {ABI} does not name it" for i in sorted(set(exceptions) - every) if exceptions[i]["state"] != "removing"]
    written, honored = set(proofs["written"]), set(proofs["honored"])
    for key, got in proofs.items():
        for i, p in sorted(got.items()):
            if not PROOF.match(p):
                out.append(f"proof: {i}: {p!r} is not `run <id>` or `source <id>`")
            elif key == "honored" and "=" in i and i in items["option"] and not p.startswith("run "):
                out.append(f"proof: {i}: an option's value is honored only where a run showed it")
    used = [*proofs["written"].values(), *proofs["honored"].values()]
    top = max(set(used), key=used.count)
    if used.count(top) * 2 > len(used):
        out.append(f"proof: {top!r} answers for {used.count(top)} of {len(used)} items")
    for d in catalog["declines"]:
        for i in sorted(honored & items["option"]):
            if "=" in i and re.search(rf"(?<![\w.]){re.escape(i)}(?![\w-])", d["trigger"]):
                out.append(f"declined: {i}: listed as honored, and {DECLINES} declines it ({d['id']})")
    # A document's member must be written and an option honored: one list never
    # answers for the other. A vocabulary value a document can carry must be
    # written; any other vocabulary's value is used either way.
    carried = set(re.findall(r'"vocabulary": "(\w+)"', json.dumps(abi["documents"])))
    missing = ((items["document"] | items["status"] | items["decline"]) - written) | (items["option"] - honored)
    for i in items["value"]:
        if i not in written and (i.partition("=")[0] in carried or i not in honored):
            missing.add(i)
    for i in sorted(missing - set(exceptions)):
        why = "no build honors it" if i in items["option"] else "the library neither writes nor honors it"
        out.append(f"unwritten: {i}: described, and {why}; remove it, or list it in {EXCEPTIONS}")
    leaving = {i for i, x in exceptions.items() if x["state"] == "removing"}
    extra = (written | honored) - every.difference(cases)
    for i in sorted(extra - leaving):
        out.append(f"undescribed: {i}: the library writes or honors it, and {ABI} does not name it")
    late = {c for c in cases if cases[c] != seen.get(c)}
    for i, x in sorted(exceptions.items()):
        if i not in missing | late | (extra & leaving):
            out.append(f"stale: {i}: " + ("the library writes or honors it now" if i in every else f"{ABI} does not name it"))
            continue
        if x["state"] == "input-only":
            vocab, _, value = i.partition("=")
            asked = any(h.endswith(f".{vocab}={value}") for h in honored & items["option"])
            if i not in items["value"] or not asked:
                out.append(f"input-only: {i}: no option takes that value and has it honored")
        elif abi.get("stability") != "unstable":
            out.append(f"locked: {i}: still {x['state']} ({x['owner']}, issue {x['issue']}), and the description is {abi.get('stability')}")
    for c in sorted(set(cases) | set(seen)):
        if cases.get(c) != seen.get(c) and not (c in late and c in exceptions):
            out.append(f"presence: {c}: want {cases.get(c, 'no such case')}, the library gave {seen.get(c, 'no answer')}")
    return out


def private_names(root: Path, files: list[str]) -> list[str]:
    return [
        f"private: {rel}:{n}: names the artifact producer's private half"
        for rel in files
        for n, line in enumerate((root / rel).read_text(encoding="utf-8").splitlines(), 1)
        if PRIVATE.search(line)
    ]


def check(root: Path) -> int:
    bad = problems(root)
    for p in bad:
        print(f"emitted: {p}")
    if not bad:
        abi = load(root, ABI)
        n = sum(len(v) for v in described(abi, load(root, DECLINES)).values())
        exc = load(root, EXCEPTIONS)
        for i, x in sorted(exc.items()):
            print(f"emitted: open: {i}: {x['state']} ({x['owner']}, issue {x['issue']})")
        print(f"emitted: {n} described items, {len(exc)} exception(s)")
    verdict = "FAIL" if bad else "NOT RUN, no list yet" if waiting(root, abi) else "ok"
    print(f"emitted: verdict: {verdict} (exit {1 if bad else 0})", file=sys.stderr)
    return 1 if bad else 0


OPEN = {"why": "not written yet", "until": "a library writes it"}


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
        "functions": [{"name": "chs_go", "may_return": ["CHS_OK", "CHS_DECLINED"]}, {"name": "chs_free"}],
    }
    declines = {"declines": [{"id": "no-raw", "trigger": "opts.basis=input, or opts.posture=raw", "lines": ["1"], "retirement": "none"}, {"id": "dormant", "trigger": "", "lines": [], "retirement": "none"}, {"id": "old", "trigger": "", "lines": ["1"], "retirement": "retired: replaced by no-raw"}]}
    good = {
        "library_commit": "0" * 40,
        "written": ["batch.rows", "batch.rows[].name", "batch.rows[].why", "batch.kind", "batch.kind=array", "batch.posture", "build_info.abi", "reason=wrap", "posture=load", "status=0", "chs_go=CHS_OK", "chs_go=CHS_DECLINED", "decline=no-raw"],
        "honored": ["opts.posture", "opts.posture=create", "opts.posture=load"],
        "presence": {"batch.kind: a case": "present", "batch.kind: another": 0},
    }
    for key in ("written", "honored"):
        good[key] = {item: f"run case-{n}" for n, item in enumerate(good[key])}
    presence = dict(good["presence"])
    exc = {
        "posture=create": {"state": "input-only", "owner": "library", "issue": 1, "why": "asked for"},
        "reason=later": {"state": "planned", "owner": "library", "issue": 1, **OPEN},
    }

    def drop(key, item):
        return lambda a, g, x: g[key].pop(item)

    def member(a, g, x):
        a["documents"]["batch"]["schema"]["$defs"]["row"]["properties"]["merged"] = {}

    def value(a, g, x):
        a["enums"]["reason"]["values"].append({"value": "never"})

    def option(a, g, x):
        a["inputs"]["opts"]["schema"]["properties"]["basis"] = {"enum": ["input"]}

    def declined_value(a, g, x):
        # The library reads the value and declines it: listed as written, not honored.
        a["inputs"]["opts"]["schema"]["properties"]["posture"]["enum"].append("raw")
        g["written"]["opts.posture=raw"] = "run case-raw"

    def declined_honored(a, g, x):
        a["inputs"]["opts"]["schema"]["properties"]["posture"]["enum"].append("raw")
        g["honored"]["opts.posture=raw"] = "run case-raw"

    def honored_member(a, g, x):
        g["honored"]["batch.kind"] = g["written"].pop("batch.kind")

    def no_owner(a, g, x):
        x["reason=later"]["owner"] = " "

    def no_issue(a, g, x):
        del x["reason=later"]["issue"]

    def no_reason(a, g, x):
        x["posture=create"]["why"] = ""

    def no_end(a, g, x):
        del x["reason=later"]["until"]

    def gone(a, g, x):
        x["reason=older"] = dict(x["reason=later"])

    def private(a, g, x):
        x["reason=later"]["owner"] = "chtypes" + "-core"

    def planned_case(answer, state="planned"):
        def plant(a, g, x):
            x["batch.kind: a case"] = {"state": state, "owner": "library", "issue": 1, **OPEN}
            if answer is None:
                del g["presence"]["batch.kind: a case"]
            else:
                g["presence"]["batch.kind: a case"] = answer

        return plant

    def removed(key, item, still):
        def plant(a, g, x):
            x[item] = {"state": "removing", "owner": "library", "issue": 1, **OPEN}
            if still:
                g[key][item] = "run case-x"

        return plant

    def leaving_id(a, g, x):
        del g["written"]["decline=no-raw"]
        x["decline=no-raw"] = {"state": "removing", "owner": "library", "issue": 1, **OPEN}

    def removed_at_the_lock(a, g, x):
        removed("written", "batch.old", True)(a, g, x)
        del x["reason=later"]
        g["written"]["reason=later"] = "run case-x"
        a["stability"] = "locked"

    def planned_case_at_the_lock(a, g, x):
        planned_case("absent")(a, g, x)
        del x["reason=later"]
        g["written"]["reason=later"] = "run case-x"
        a["stability"] = "locked"

    cases = [
        ("clean", None, "ok"),
        ("a case whose change is planned", planned_case("absent"), "ok"),
        ("a planned case the library now answers", planned_case("present"), "stale: batch.kind: a case"),
        ("a planned case with no answer", planned_case(None), "ok"),
        ("a case that is not planned but undecided", planned_case("absent", "undecided"), "data: "),
        ("a planned case at the lock", planned_case_at_the_lock, "locked: batch.kind: a case"),
        ("a removed member the library still writes", removed("written", "batch.old", True), "ok"),
        ("a removed member the library no longer writes", removed("written", "batch.old", False), "stale: batch.old"),
        ("a decline id on its way out", leaving_id, "ok"),
        ("a removed member the description still names", removed("written", "batch.kind", True), "data: "),
        ("a removed member at the lock", removed_at_the_lock, "locked: batch.old"),
        ("a retired id the library still raises", lambda a, g, x: g["written"].update({"decline=old": "run case-x"}), "undescribed: decline=old"),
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
        ("an undescribed member", lambda a, g, x: g["written"].update({"batch.extra": "run case-x"}), "undescribed: batch.extra"),
        ("an exception the library outgrew", lambda a, g, x: g["written"].update({"reason=later": "run case-x"}), "stale: reason=later"),
        ("an exception nobody describes", gone, "stale: reason=older"),
        ("input-only, and not honored", lambda a, g, x: (g["honored"].pop("opts.posture=create"), x.update({"opts.posture=create": dict(x["reason=later"])})), "input-only: posture=create"),
        ("planned at the lock", lambda a, g, x: a.update(stability="locked"), "locked: reason=later"),
        ("no owner", no_owner, "data: "),
        ("no issue", no_issue, "data: "),
        ("no reason", no_reason, "data: "),
        ("no condition that ends it", no_end, "data: "),
        ("no commit", lambda a, g, x: g.update(library_commit="main"), "data: "),
        ("an empty list", lambda a, g, x: g.update(written={}), "data: "),
        ("a bare list of items", lambda a, g, x: g.update(written=list(g["written"])), "data: "),
        ("an item that is its own proof", lambda a, g, x: g["written"].update({"batch.kind": "batch.kind"}), "proof: batch.kind"),
        ("one proof for everything", lambda a, g, x: g.update({k: dict.fromkeys(g[k], "run all") for k in ("written", "honored")}), "proof: 'run all'"),
        ("an option's value only read", lambda a, g, x: g["honored"].update({"opts.posture=load": "source place-1"}), "proof: opts.posture=load"),
        ("a declined value listed as honored", declined_honored, "declined: opts.posture=raw"),
        ("a status nobody returns", drop("written", "chs_go=CHS_DECLINED"), "unwritten: chs_go=CHS_DECLINED"),
        ("a decline nobody raises", drop("written", "decline=no-raw"), "unwritten: decline=no-raw"),
        ("a keyword the walker does not read", lambda a, g, x: a["documents"]["batch"]["schema"].update(then={}), "data: "),
        ("no list yet", "missing", "waiting"),
        ("no list yet, and a stale exception", "missing-stale", "stale: reason=older"),
        ("no list at the lock", "missing-locked", "data: "),
        ("a private name", private, "private: "),
    ]
    bad = 0
    for name, plant, want in cases:
        a, g, x = (json.loads(json.dumps(v)) for v in (abi, good, exc))
        if callable(plant):
            plant(a, g, x)
        elif plant == "missing-stale":
            gone(a, g, x)
        elif plant == "missing-locked":
            a["stability"] = "locked"
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for rel, v in ((ABI, a), (EMITTED, g), (EXCEPTIONS, x), (PRESENCE, presence), (DECLINES, declines)):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(json.dumps(v, indent=2), encoding="utf-8")
            if str(plant).startswith("missing"):
                (root / EMITTED).unlink()
            me = root / "scripts" / "abi-v2" / Path(__file__).name
            me.parent.mkdir(parents=True)
            shutil.copy(__file__, me)
            r = subprocess.run([sys.executable, str(me), "--check"], capture_output=True, text=True, check=False)
        code = 0 if want in ("ok", "waiting") else 1
        said = r.returncode == code and f"(exit {code})" in r.stderr and (f"verdict: {'ok' if want == 'ok' else 'NOT RUN'}" in r.stderr if code == 0 else any(line.startswith(f"emitted: {want}") for line in r.stdout.splitlines()))
        print(f"  {'ok  ' if said else 'FAIL'} {name}: {want}")
        if not said:
            bad += 1
            print(r.stdout + r.stderr)
    # The real description parses, and yields every kind of item.
    real = described(load(ROOT, ABI), load(ROOT, DECLINES))
    for i, kind in (("batch.rows[].cols[].stored", "document"), ("insert_options.defer_defaults=server", "option"), ("refusal_site=where", "value"), ("chs_server_create=CHS_DECLINED", "status"), ("decline=vendored-crash-previously", "decline")):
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
        for kind, got in described(load(ROOT, ABI), load(ROOT, DECLINES)).items():
            print(f"# {kind}: {len(got)}")
            print("\n".join(sorted(got)))
        return 0
    print((__doc__ or "").split("Rules")[0], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
