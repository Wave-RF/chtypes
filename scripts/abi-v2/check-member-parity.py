#!/usr/bin/env python3
r"""check-member-parity.py: every member of the ABI v2 description reaches a
caller of all four bindings the same way, or the reference says why it does not.

scripts/parity-surface.py compares each binding's public names with
docs/reference/bindings-v1.md. It cannot see a member the page never mentions:
a document member no binding reads leaves the page and the four surfaces in
agreement. This check closes that side, in two halves:

  description against the page (here, no toolchain)
    Every member spec/abi-v2/abi.json defines must be on the page, and every
    member the page reads "from" must be in the description:
      a function        in a §2 "C entry point" cell, or in "What no binding wraps"
      a constant        in a §2 or §3 table
      a vocabulary      in §3's table, and each of its facts (`lossy`) with it
      an option         in §2's call options table, or a "carries" sentence
      a document member in §5: the field that carries it, or a row of
                        "What no result carries" with its reason
      a build_info key  in §5's BuildInfo table
  the page against each binding (tests/fixtures/abi-v2/members.json)
    From the same reading this writes one fixture: for each document, samples
    that between them carry every member, and the result every binding must
    decode them to, by the page's names; each result type's exact field list,
    spelled per binding by §1's mechanical rule; and for each options document
    the text the binding must build from all of its named options. One unit test
    per binding (go/chtypes/member_parity_test.go,
    python/tests/api/test_member_parity.py, ts/test/member-parity.test.ts,
    rust/tests/unit/member_parity.rs) reads it through the binding's own
    decoders and encoders, so a member the binding does not read, reads from
    another key, or has under a name the page does not give, fails there.

    check-member-parity.py             the page, and the fixture is current
    check-member-parity.py --write     rewrite the fixture
    check-member-parity.py --table     print each member and where it is exposed
    check-member-parity.py --selftest  prove every rule fires, on copies in memory

There is no list of members here. An option value a schema only bounds (a
decimal string) is sampled from its type; the samples are validated against the
description's own schemas. Python standard library only.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import importlib.util
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "abi-v1"))
import model as abimodel

ABI = ROOT / "spec" / "abi-v2" / "abi.json"
DOC = ROOT / "docs" / "reference" / "bindings-v1.md"
FIXTURE = ROOT / "tests" / "fixtures" / "abi-v2" / "members.json"
SCHEMA = "chtypes.abi-v2.members-fixture/1"
UNWRAPPED = "What no binding wraps"
UNCARRIED = "What no result carries"
B64 = "_b64"


def _parity_surface():
    """scripts/parity-surface.py by path (its name has a hyphen): its reader of
    the page and its spelling rule are this check's too."""
    spec = importlib.util.spec_from_file_location("parity_surface", ROOT / "scripts" / "parity-surface.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


PS = _parity_surface()
BINDINGS = PS.BINDINGS


# ------------------------------------------------------------ the description


def members(schema: dict) -> dict[str, dict]:
    """An object schema's members. `<key>_b64` is the byte form of `<key>`; one
    with no `<key>` beside it (`value_b64`) is a member of its own."""
    props = schema.get("properties") or {}
    return {k: v for k, v in props.items() if not (k.endswith(B64) and k[: -len(B64)] in props)}


def resolve(schema: dict, defs: dict) -> dict:
    """Through `$ref`, arrays and `oneOf [x, null]`, to what one entry is."""
    while True:
        if "$ref" in schema:
            schema = defs[schema["$ref"].rsplit("/", 1)[-1]]
        elif schema.get("type") == "array" and "items" in schema:
            schema = schema["items"]
        elif "oneOf" in schema and not schema.get("properties"):
            schema = next((s for s in schema["oneOf"] if s.get("type") != "null"), {})
        else:
            return schema


def is_name(schema: dict) -> bool:
    """A name object (`{name}` or `{name_b64}`) is one value, not a record."""
    return set(members(schema)) == {"name"}


# ------------------------------------------------------------------- the page


@dataclass
class Page:
    """What bindings-v1.md says, read from its own tables."""

    functions: set[str] = field(default_factory=set)
    symbols: set[str] = field(default_factory=set)  # every code span of a §2 or §3 table
    wildcards: list[tuple[str, set[str]]] = field(default_factory=list)  # `CHS_DOC_*` -> its row's code spans
    vocabularies: dict[str, str] = field(default_factory=dict)  # vocabulary -> its row's text
    options: dict[str, set[str]] = field(default_factory=dict)  # input -> its members
    roots: dict[str, str] = field(default_factory=dict)  # document -> result type
    # type -> field -> the wire key it is read from ("" for one the page derives)
    types: dict[str, dict[str, str]] = field(default_factory=dict)
    child: dict[tuple[str, str], str] = field(default_factory=dict)  # (type, field) -> its entry's type
    uncarried: dict[str, str] = field(default_factory=dict)  # document member path -> reason
    initialisms: dict[str, str] = field(default_factory=dict)

    def add(self, owner: str, name: str, wire: str) -> None:
        self.types.setdefault(owner, {}).setdefault(name, wire)


def described(text: str) -> list[tuple[str, str]]:
    """`` `a` (int), `b` (bytes, from `x` or `x_b64`) `` -> [(a, a), (b, x)]: each
    field and the key it is read from. A field whose parenthesis says its value
    is another table's fact is derived: no key."""
    out = []
    for m in re.finditer(r"`(\w+)`(?:\s*\(((?:[^()]|\([^()]*\))*)\))?", list_part(text)):
        name, note = m.group(1), m.group(2) or ""
        src = re.search(r"\bfrom `(\w+)`", note)
        derived = re.search(r"\bthe `\w+` table's `\w+` for `\w+`", note)
        out.append((name, "" if derived else src.group(1) if src else name))
    return out


def list_part(text: str) -> str:
    """The list part of a cell: up to the sentence that ends it."""
    depth = 0
    for i, c in enumerate(text):
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "." and depth == 0 and text[i + 1 : i + 2] in ("", " "):
            return text[:i]
    return text


def leading(cell: str, n: int) -> list[str]:
    """The first `n` keys a "from" cell starts with; fewer when it starts with
    prose (`the out_export buffer`), which reads no member."""
    if not cell.startswith("`"):
        return []
    return [s for s, _, _ in PS.spans_of(PS.outside_parens(cell))][:n]


def read_page(text: str) -> Page:
    page = Page(initialisms=PS.parse_doc(text).initialisms)
    for b in PS.blocks(text):
        if b.kind == "table":
            first = b.header[0] if b.header else ""
            if b.h2.startswith(("2.", "3.")):
                for row in b.rows:
                    spans = {s for cell in row for s, _, _ in PS.spans_of(cell)}
                    page.symbols |= spans
                    page.wildcards += [(s[:-1], spans) for s in spans if re.fullmatch(r"CHS_\w+_\*", s)]
            if "C entry point" in b.header:
                i = b.header.index("C entry point")
                for row in b.rows:
                    page.functions.update(re.findall(r"`(chs_\w+)`", row[i]))
            if first == "vocabulary":
                for row in b.rows:
                    for s, _, _ in PS.spans_of(row[1]):
                        page.vocabularies[s] = page.vocabularies.get(s, "") + " ".join(row)
            if first == "option":
                i = b.header.index("C parameter")
                for row in b.rows:
                    for doc, key in re.findall(r"`(\w+_options)\.(\w+)`", row[i]):
                        page.options.setdefault(doc, set()).add(key)
                    m = re.match(r"the call's `(\w+)` member \((.*)\)$", row[i])
                    for doc, _, _ in PS.spans_of(m.group(2)) if m else ():
                        page.options.setdefault(doc, set()).add(m.group(1))
            if b.h2.startswith("5."):
                if b.h3 == UNCARRIED:
                    for row in b.rows:
                        for path, _, _ in PS.spans_of(row[0]):
                            page.uncarried[path] = row[-1].strip()
                elif first in ("field", "type"):
                    read_result_table(b, page)
        elif b.h2.startswith("2."):
            m = re.match(r"A `(\w+)` carries: (.*)$", b.text)
            src = re.search(r"\(input:(\w+)", b.text)
            if m and src:
                page.options.setdefault(src.group(1), set()).update(n for n, _ in described(m.group(2)))
            m = re.search(r"A `(\w+)` entry is `\{(.*?)\}`", b.text)
            if m:
                page.options.setdefault(m.group(1), set()).update(k.strip() for k in m.group(2).split(","))
        elif b.h2.startswith("5."):
            read_result_prose(b, page)
    return page


def read_result_table(b, page: Page) -> None:
    if b.header[0] == "type":
        for row in b.rows:
            for name, wire in described(row[1]):
                page.add(PS.first_span(row[0]), name, wire)
        return
    owner = PS.doc_owner(b.h3)
    src = re.search(r"from (?:the )?`(\w+)`", b.h3)
    if not owner:
        return
    if src:
        page.roots[src.group(1)] = owner
    for row in b.rows:
        names = [s for s, _, _ in PS.spans_of(row[0])]
        cell, type_cell = row[1], row[-1]
        carried = re.search(r"\. From `(\w+)`", cell)  # `` `SchemaServer`: … From `server`, … ``
        nested = PS.nested_fields(cell, type_cell) or PS.nested_fields(type_cell, type_cell)
        wires = [carried.group(1)] if carried else leading(cell, len(names))
        for i, name in enumerate(names):
            page.add(owner, name, wires[i] if i < len(wires) else "")
        entry = next((t for t, _, _ in PS.spans_of(type_cell) if t[:1].isupper()), None)
        if entry:
            page.child[(owner, names[0])] = entry
        if nested:
            sub = nested[0][0]
            at = cell if f"`{sub}`" in cell or cell.startswith(f"`{names[0]}`: `") else type_cell
            for name, wire in described(at.split(":", 1)[1]):
                page.add(sub, name, wire)


def read_result_prose(b, page: Page) -> None:
    """`` `Framing` is `a`, `b` and `c` ``, `` `header` is a `Header` (`x` (bool), …) ``
    and ErrorCodeTable's `{"code": int, "name": string}` array."""
    m = re.match(r"^`([A-Z]\w+)` is ((?:`\w+`(?:, | and |,? and )?)+)", b.text)
    if m:
        for s, _, _ in PS.spans_of(m.group(2)):
            page.add(m.group(1), s, s)
    m = re.match(r"^\s*[-*]?\s*`(\w+)` is an? `([A-Z]\w+)` \((.*)\)", b.text)
    if m:
        for name, wire in described(m.group(3)):
            page.add(m.group(2), name, wire)
        for owner, fields in page.types.items():
            if m.group(1) in fields and owner != m.group(2):
                page.child[(owner, m.group(1))] = m.group(2)
    src = re.search(r"from the `(\w+)` document", b.h3)
    m = re.search(r"JSON array of `(\{.*?\})`", b.text)
    e = re.search(r"`(\w+) \{ ([\w, ]+) \}`", b.text)
    if src and m and e:
        page.roots[src.group(1)] = e.group(1)
        for name in e.group(2).split(","):
            page.add(e.group(1), name.strip(), name.strip())


# ------------------------------------------------------------------ the check


@dataclass
class Exposed:
    where: str
    how: str


def walk(abi: dict, page: Page):
    """Each document member: (path, document, owning type or None, key, field or
    None). A type the page gives no name is not descended into: the one row that
    lists the member lists what is inside it."""
    todo = [(name, d["schema"]) for name, d in abi["documents"].items()]
    todo.append(("build_info", abi["build_info"]["schema"]))
    for doc, schema in todo:
        defs = schema.get("$defs", {})
        root = page.roots.get(doc) or page.roots.get("chs_" + doc)
        stack = [(doc, resolve(schema, defs), root)]
        while stack:
            at, obj, owner = stack.pop(0)
            # A derived field of a member's own name carries it only when it is a
            # fact of a vocabulary beside it, which the document repeats (`lossy`,
            # of `reason`). Any other is a "from" cell that names no key.
            facts = {f for s in members(obj).values() for f in abi["enums"].get(s.get("vocabulary", ""), {}).get("fields", {})}
            for key, sub in members(obj).items():
                shape = resolve(sub, defs)
                path = f"{at}.{key}"
                base = key.removesuffix(B64)
                fields = page.types.get(owner, {})
                got = [f for f, wire in fields.items() if wire in (key, base) or (not wire and f == key in facts)]
                yield path, doc, owner, key, got[0] if got else None
                if got and members(shape) and not is_name(shape):
                    child = page.child.get((owner, got[0]))
                    # `rows[]` of a batch is the row document's own type.
                    stack.append((path, shape, child))


def check(abi: dict, page: Page) -> tuple[list[str], dict[str, str]]:
    """(findings, member -> where a caller reads it)."""
    bad: list[str] = []
    at: dict[str, str] = {}

    functions = {f["name"] for f in abi["functions"]}
    for f in sorted(functions):
        if f in page.functions:
            at[f] = "§2"
        else:
            bad.append(f"function {f}: no §2 'C entry point' cell names it, and '{UNWRAPPED}' does not list it")
    for f in sorted(page.functions - functions):
        bad.append(f"function {f}: the page names it, the description does not define it")

    for c in abi["constants"]:
        # `CHS_DOC_*` stands for a constant only where its row names the constant's
        # public form too (`DocValues`), so a new flag is not waved through.
        public = "".join(w.capitalize() for w in c.split("_")[1:])
        if c in page.symbols or any(c.startswith(p) and public in row for p, row in page.wildcards):
            at[c] = "§2 or §3"
        else:
            bad.append(f"constant {c}: no §2 or §3 table names it")

    for v, e in abi["enums"].items():
        row = page.vocabularies.get(v)
        if row is None:
            bad.append(f"vocabulary {v}: §3's vocabularies table has no row for it")
            continue
        at[v] = "§3"
        for fact in e.get("fields", {}):
            if f"`{fact}`" in row or f"`.{fact}`" in row or f"`{fact}()`" in row:
                at[f"{v}.{fact}"] = "§3"
            elif f"{v}.{fact}" in page.uncarried:
                at[f"{v}.{fact}"] = "not carried: " + page.uncarried[f"{v}.{fact}"]
            else:
                bad.append(f"vocabulary fact {v}.{fact}: its §3 row does not name it, and '{UNCARRIED}' does not list it")
    known = set(abi["enums"]) | {x["value"] for e in abi["enums"].values() for x in e["values"]} | {
        s for s in page.symbols if s.startswith("CHS_")
    }
    for v in sorted(set(page.vocabularies) - known):
        bad.append(f"vocabulary {v}: §3 names it, the description does not define it")

    for doc, e in abi["inputs"].items():
        defs = e["schema"].get("$defs", {})
        named = page.options.get(doc, set())
        have = members(e["schema"])
        for key, sub in have.items():
            if key in named:
                at[f"{doc}.{key}"] = "§2"
            else:
                bad.append(f"option {doc}.{key}: §2 gives it no option")
            shape = resolve(sub, defs)
            if members(shape) and not is_name(shape):
                entry = page.options.get(key, set())
                for k in sorted(set(members(shape)) ^ entry):
                    bad.append(f"option {doc}.{key}[].{k}: §2's '`{key}` entry' and the description disagree on it")
        for key in sorted(named - set(have)):
            bad.append(f"option {doc}.{key}: §2 names it, the description does not define it")

    seen: set[str] = set()
    read: set[tuple[str, str]] = set()
    for path, _doc, owner, key, name in walk(abi, page):
        # A batch's rows and a single row share one type; its members are listed once.
        short = re.sub(r"^batch\.rows\.", "row.", path)
        listed = page.uncarried.get(short)
        if name and listed:
            bad.append(f"member {short}: {owner}.{name} carries it, and '{UNCARRIED}' lists it too")
        elif name:
            at[short] = f"{owner}.{name}"
            read.add((owner, name))
        elif listed:
            at[short] = "not carried: " + listed
            if len(listed) < 30:
                bad.append(f"member {short}: '{UNCARRIED}' gives no reason")
        elif not owner:
            bad.append(f"member {short}: the page gives no type for the object that holds it")
        else:
            bad.append(f"member {short}: no field of {owner} is read from `{key}`, and '{UNCARRIED}' does not list it")
        seen.add(short)
    facts = {f"{v}.{f}" for v, e in abi["enums"].items() for f in e.get("fields", {})}
    for path in sorted(set(page.uncarried) - seen - facts):
        bad.append(f"member {path}: '{UNCARRIED}' lists it, the description does not define it")
    reached = {t for t, _ in read}
    for t, fields in page.types.items():
        for name, wire in fields.items():
            if wire and t not in reached:
                bad.append(f"field {t}.{name}: no document of the description reaches {t}")
            elif wire and (t, name) not in read:
                bad.append(f"field {t}.{name}: the page reads it from `{wire}`, which the description does not define there")
    return list(dict.fromkeys(bad)), at


# ---------------------------------------------------------------- the fixture


class Sampler:
    """A sample for a schema, each scalar unlike every other, so a field read
    from the wrong key cannot match. Booleans have two values only: each is
    sampled as both, and a list whose entries hold several gets one more entry
    per boolean, true in that member alone."""

    def __init__(self, abi: dict, page: Page):
        self.abi, self.page, self.n = abi, page, 0

    def value(self, name: str, schema: dict, defs: dict, raw: bool, spin: int = 0):
        """(the document's value, the canonical value) of one scalar, or of a
        map the binding hands on as it came."""
        if "const" in schema:
            return schema["const"], schema["const"]
        if "enum" in schema:
            v = [x for x in schema["enum"] if x not in ("", None)]
            return v[spin % len(v)], v[spin % len(v)]
        self.n += 1
        kind = schema.get("type")
        if isinstance(kind, list):
            kind = next(k for k in kind if k != "null")
        if kind == "boolean":
            return not raw, not raw
        if kind == "integer":
            return 100 + self.n, 100 + self.n
        if kind == "object":
            of = schema.get("additionalProperties")
            count = isinstance(of, dict) and of.get("type") == "integer"
            text = {f"k{self.n}": 100 + self.n if count else f"{name}-{self.n}"}
            return text, text
        text = f"{name}-{self.n}"
        if name.endswith(B64):  # the caller encodes it
            return text, text
        pattern = schema.get("pattern", "")
        for candidate in (text, text.replace("_", "-"), f"{name}{self.n}".replace("_", ""), "26.8.1.2", "26.8",
                          f"sha256:{self.n:064x}", f"{self.n:040x}", f"{self.n:064x}", "20261224.010203",
                          "c" + "01" * 8, str(1000 + self.n)):
            if re.search(pattern, candidate):
                return candidate, candidate
        raise SystemExit(f"check-member-parity: no sample matches {name}'s pattern {pattern!r}")

    def entry(self, owner: str, obj: dict, defs: dict, *, raw: bool = False, skip=frozenset(), only_bool=None, spin=0):
        """One object of `owner`'s shape: (document, canonical result)."""
        doc, want = {}, {}
        fields = {wire: f for f, wire in self.page.types.get(owner, {}).items() if wire}
        props = obj.get("properties") or {}
        for key, sub in members(obj).items():
            if key in skip:
                continue
            base = key.removesuffix(B64)
            name = fields.get(key) or fields.get(base)
            child = self.page.child.get((owner, name)) if name else None
            got = self.member(key, sub, defs, child, raw, only_bool, spin)
            wire, canon = got
            as_bytes = raw and isinstance(wire, str) and key + B64 in props
            if key.endswith(B64) or as_bytes:
                data = b"\xff\x00" + str(wire).encode()
                wire = base64.b64encode(data).decode()
                canon = {"b64": wire}
                if as_bytes:
                    key += B64
            doc[key] = wire
            if name:
                want[name] = canon
        self.facts(owner, obj, doc, want)
        if doc.get("is_stored") is False and owner == "Value":
            # An entry that is not stored shows no value and no NULL. A library
            # built before that rule still writes them, so both shapes are here.
            for field in NO_VALUE:
                want.pop(field, None)
            if spin >= len(obj["properties"]["src"]["enum"]):
                for key in ("stored", "stored_b64", "value_b64"):
                    doc.pop(key, None)
                doc["null"] = False
        return doc, want

    def member(self, key, sub, defs, child, raw, only_bool, spin):
        if "$ref" in sub:
            return self.member(key, defs[sub["$ref"].rsplit("/", 1)[-1]], defs, child, raw, only_bool, spin)
        if "oneOf" in sub and not sub.get("properties"):
            return self.member(key, resolve(sub, defs), defs, child, raw, only_bool, spin)
        if sub.get("type") == "array":
            item = sub["items"]
            if item.get("type") == "array":
                w, c = self.member(key, item, defs, child, raw, only_bool, spin)
                return [w], [c]
            shape = resolve(item, defs)
            if is_name(shape):
                a, _ = self.value(key, {"type": "string"}, defs, raw)
                b = base64.b64encode(b"\xff" + a.encode()).decode()
                return [{"name": a}, {"name_b64": b}], [a, {"b64": b}]
            if members(shape):
                pairs = [self.entry(child, shape, defs, raw=r, spin=i) for i, r in enumerate((False, True))]
                bools = [k for k, v in members(shape).items() if v.get("type") == "boolean"]
                if len(bools) > 1:
                    pairs += [self.entry(child, shape, defs, only_bool=k, spin=2 + i) for i, k in enumerate(bools)]
                pairs += [self.entry(child, shape, defs, spin=i) for i in self.other_facts(shape, len(pairs))]
                nullable = any(s.get("type") == "null" for s in item.get("oneOf", ()))
                wire, canon = [p[0] for p in pairs], [p[1] for p in pairs]
                return (wire + [None], canon + [None]) if nullable else (wire, canon)
            w, c = self.value(key, shape, defs, raw)
            return [w], [c]
        if members(sub):
            return self.entry(child, sub, defs, raw=raw, spin=spin)
        if key == "verdicts":  # one character per row, each a verdict
            letters = [v["value"] for v in self.abi["enums"]["filter_verdict"]["values"]]
            return "".join(letters), letters
        w, c = self.value(key, sub, defs, raw, spin)
        if sub.get("type") == "boolean" and only_bool is not None:
            w = c = key == only_bool
        if sub.get("type") == "object" and "bytes_value" in json.dumps(sub):
            blob = base64.b64encode(b"\xff" + key.encode()).decode()
            w, c = {**w, "raw": {"b64": blob}}, {**c, "raw": {"b64": blob}}
        return w, c

    def other_facts(self, shape: dict, n: int) -> list[int]:
        """The `spin` of every further value of a vocabulary the entries carry
        that has a boolean fact, twice: each binding keeps its own table of the
        facts, so each value is sampled, and in both shapes (`entry`)."""
        out = []
        for sub in members(shape).values():
            vocab = self.abi["enums"].get(sub.get("vocabulary", ""), {})
            for fact, kind in vocab.get("fields", {}).items():
                if kind != "boolean":
                    continue
                out += range(n, 2 * sum(x not in ("", None) for x in sub["enum"]))
        return sorted(set(out))

    def facts(self, owner, obj, doc, want) -> None:
        """A derived field's value: the vocabulary's fact, from the description."""
        for f in self.page.types.get(owner, {}):
            for key, sub in members(obj).items():
                vocab = self.abi["enums"].get(sub.get("vocabulary", ""), {})
                if f in vocab.get("fields", {}) and key in doc:
                    row = next(v for v in vocab["values"] if v["value"] == doc[key])
                    want[f] = row[f]
                    if f in members(obj):
                        doc[f] = row[f]


# The fields of a Value that an entry which is not stored leaves empty.
NO_VALUE = ("text", "null", "value")

# Members the description keeps apart in its words and not in its schema
# (docs.md, "The export"): the columns come with the row map, the reason with the
# decline. A sample that broke this would be a document no library writes.
APART = (("export_declined", "export_columns"), ("row_spans", "export_declined_reason"), ("row_positions", "export_declined_reason"))


def variants(schema: dict) -> list[frozenset]:
    """The sets of root members left out, one per document needed for the
    documents to carry every member between them: members the schema's `allOf`
    says exclude each other (`{"row_spans": …, "export_declined": false}`)."""
    keys = members(schema)
    against: dict[str, set[str]] = {k: set() for k in keys}
    for clause in schema.get("allOf", ()):
        for alt in clause.get("oneOf", ()):
            for has in alt.get("required", ()):
                for other, v in alt.get("properties", {}).items():
                    if v is False and has in keys and other in keys:
                        against[has].add(other)
                        against[other].add(has)
    for one, other in APART:
        if one in keys and other in keys:
            against[one].add(other)
            against[other].add(one)
    out: list[frozenset] = []
    left = set(keys)
    while left:
        take: list[str] = []
        for k in sorted(keys, key=lambda k: (k not in left, list(keys).index(k))):
            if not against[k] & set(take):
                take.append(k)
        out.append(frozenset(set(keys) - set(take)))
        left -= set(take)
    return out


def build_fixture(abi: dict, page: Page) -> dict:
    s = Sampler(abi, page)
    docs = []
    schemas = {n: d["schema"] for n, d in abi["documents"].items()}
    schemas["build_info"] = abi["build_info"]["schema"]
    for name, schema in schemas.items():
        root = page.roots.get(name) or page.roots.get("chs_" + name)
        defs = schema.get("$defs", {})
        shape = resolve(schema, defs)
        if not root:  # live_handles: a map, no named member
            continue
        for i, skip in enumerate(variants(shape)):
            for raw in (False, True):
                doc, want = s.entry(root, shape, defs, raw=raw, skip=skip)
                if name == "build_info":
                    doc["abi"] = want["abi"] = abi["abi"]
                if schema.get("type") == "array":
                    doc, want = [doc], [want]
                errs = abimodel.validate(doc, schema)
                if errs:
                    raise SystemExit(f"check-member-parity: the {name} sample is not a valid {name} document: {errs[:3]}")
                docs.append({"id": f"{name}-{i}{'-bytes' if raw else ''}", "document": name, "type": root,
                             "doc": doc, "want": want})
    inputs = {}
    for name, e in abi["inputs"].items():
        if members(e["schema"]):
            doc = {}
            defs = e["schema"].get("$defs", {})
            for key, sub in members(e["schema"]).items():
                doc[key] = option_sample(s, key, sub, defs)
            errs = abimodel.validate(doc, e["schema"])
            if errs:
                raise SystemExit(f"check-member-parity: the {name} sample is not a valid {name}: {errs[:3]}")
            inputs[name] = doc
    types = {
        t: [{"field": f, "from": w or None, "holds": page.child.get((t, f)), **{b: PS.spell(f, b, page.initialisms) for b in BINDINGS}} for f, w in fs.items()]
        for t, fs in page.types.items()
    }
    return {
        "schema": SCHEMA,
        "about": "Generated by scripts/abi-v2/check-member-parity.py --write from spec/abi-v2/abi.json and "
        "docs/reference/bindings-v1.md; do not edit. `types`: each result type's fields, the document key each is read "
        "from (null: derived), the type it holds one or a list of (null: a plain value) and its name per binding. `documents`: samples that carry every member, and what each must "
        "decode to, by field; {\"b64\"} is bytes that are not UTF-8, and a field `want` leaves out is not in the document. "
        "`inputs`: the options document that all of a binding's named options build.",
        "types": types,
        "documents": docs,
        "inputs": inputs,
    }


def option_sample(s: Sampler, key: str, sub: dict, defs: dict):
    if sub.get("type") == "array":
        shape = resolve(sub, defs)
        blob = base64.b64encode(b"\xff").decode()
        return [{k: f"{k}-{key}" for k in members(shape)}, {k + B64: blob for k in members(shape)}]
    if sub.get("type") == "object":
        return s.value(key, sub, defs, False)[0]
    return s.value(key, sub, defs, False, spin=1)[0]


def render(fixture: dict) -> str:
    """One line per type field, sample and options document, so a diff shows
    which one moved."""
    line = lambda v: json.dumps(v, ensure_ascii=True)
    types = ",\n".join(f"  {line(t)}: [\n   " + ",\n   ".join(line(f) for f in fs) + "\n  ]" for t, fs in fixture["types"].items())
    docs = ",\n".join("  " + line(d) for d in fixture["documents"])
    inputs = ",\n".join(f"  {line(k)}: {line(v)}" for k, v in fixture["inputs"].items())
    return (
        f'{{\n "schema": {line(fixture["schema"])},\n "about": {line(fixture["about"])},\n "types": {{\n{types}\n }},\n'
        f' "documents": [\n{docs}\n ],\n "inputs": {{\n{inputs}\n }}\n}}\n'
    )


# ----------------------------------------------------------------- selftest


def selftest() -> int:
    abi = json.loads(ABI.read_text(encoding="utf-8"))
    text = DOC.read_text(encoding="utf-8")
    failures: list[str] = []
    fired = 0

    def expect(label: str, want: str | None, abi2: dict = abi, text2: str = text) -> None:
        nonlocal fired
        if want is not None and abi2 is abi and text2 == text:
            failures.append(f"{label}: the plant changed nothing")
            return
        got, _ = check(abi2, read_page(text2))
        if want is None:
            if got:
                failures.append(f"{label}: {got}")
        elif not any(want in g for g in got):
            failures.append(f"{label}: want a finding with {want!r}, got {got or 'a pass'}")
        else:
            fired += 1

    def planted(edit) -> dict:
        a = copy.deepcopy(abi)
        edit(a)
        return a

    expect("the tree as it is", None)

    # A member added to the description, one of each kind and in every document.
    expect("a new function", "function chs_planted", planted(lambda a: a["functions"].append({"name": "chs_planted"})))
    expect("a new constant", "constant CHS_PLANTED", planted(lambda a: a["constants"].update(CHS_PLANTED={"value": 9})))
    expect("a new vocabulary", "vocabulary planted", planted(lambda a: a["enums"].update(planted={"values": []})))
    expect("a new fact", "fact row_outcome.planted",
           planted(lambda a: a["enums"]["row_outcome"].setdefault("fields", {}).update(planted="boolean")))
    for doc in abi["inputs"]:
        expect(f"a new {doc} member", f"option {doc}.planted",
               planted(lambda a, d=doc: a["inputs"][d]["schema"].setdefault("properties", {}).update(planted={"type": "string"})))
    objects = 0
    for doc, d in [*abi["documents"].items(), ("build_info", abi["build_info"])]:
        names = [None, *[n for n, v in d["schema"].get("$defs", {}).items() if len(members(v)) > 1]]
        for name in names:
            if name is None and not members(d["schema"]):
                continue

            def edit(a, doc=doc, name=name):
                s = (a["build_info"] if doc == "build_info" else a["documents"][doc])["schema"]
                (s["$defs"][name] if name else s)["properties"]["planted"] = {"type": "boolean"}

            expect(f"a new member of {doc} {name or ''}", ".planted: no field of", planted(edit))
            objects += 1
    if objects < 15:
        failures.append(f"only {objects} document objects were planted in")

    # A name a wildcard row covers by its prefix, and does not give.
    expect("a new document flag", "constant CHS_DOC_PLANTED", planted(lambda a: a["constants"].update(CHS_DOC_PLANTED={"value": 9})))

    # A member removed from the description that the page still reads.
    expect("a removed function", "function chs_back_quote: the page names it",
           planted(lambda a: a["functions"].remove(next(f for f in a["functions"] if f["name"] == "chs_back_quote"))))
    expect("a removed option", "option insert_options.defer_defaults: §2 names it",
           planted(lambda a: a["inputs"]["insert_options"]["schema"]["properties"].pop("defer_defaults")))
    expect("a removed vocabulary", "vocabulary transform_reason: §3 names it", planted(lambda a: a["enums"].pop("transform_reason")))

    def drop(a, doc, name, key):
        for d in a["documents"].values():
            props = d["schema"].get("$defs", {}).get(name, {}).get("properties", {})
            props.pop(key, None)

    expect("a removed document member", "field Value.null_input: the page reads it from `null_input`",
           planted(lambda a: drop(a, None, "col", "null_input")))

    # The page: a field no longer read, read from another key, an unlisted
    # member, a member listed as uncarried that is carried, one without a reason.
    expect("a field the page drops", "row.cols.null_input: no field of Value", text2=re.sub(r"`null_input` \(bool, .*?\), ", "", text, count=1))
    expect("a cell that starts with prose", "insert_result.rows_undecided: no field of InsertResult",
           text2=re.sub(r"(\| `rows_undecided` +\| )`rows_undecided`: ", r"\1", text, count=1))
    expect("a field read from another key", "row.cols.src: no field of Value", text2=text.replace("from `src`)", "from `source`)", 1))
    first = next(iter(read_page(text).uncarried))
    row = next(line for line in text.splitlines() if line.startswith("|") and f"`{first}`" in line)
    expect("a member no longer listed", f"{first}: no field of", text2=text.replace(row + "\n", "", 1))
    expect("a carried member listed", "row.code: RowResult.err_code carries it",
           text2=text.replace(row, "| `row.code` | " + "a planted reason that is long enough" + " |\n" + row, 1))
    expect("a listed member that is not there", "row.no_such: '" + UNCARRIED + "' lists it",
           text2=text.replace(row, "| `row.no_such` | " + "a planted reason that is long enough" + " |\n" + row, 1))
    expect("a listed member without a reason", "gives no reason", text2=text.replace(row, re.sub(r"\|[^|]*\|$", "| - |", row), 1))

    # The fixture: every carried member is in a sample with a value of its own.
    fixture = build_fixture(abi, read_page(text))
    for f in fixture_gaps(fixture):
        failures.append(f"the fixture: {f}")
    holes = copy.deepcopy(fixture)
    for d in holes["documents"]:
        d["want"][0].pop("name", None) if isinstance(d["want"], list) else d["want"].pop("rows_read", None)
    if not any("no sample carries" in g for g in fixture_gaps(holes)):
        failures.append("a member no sample carries was not reported")
    else:
        fired += 1
    for t, f in (("Transform", "lossy"), ("Header", "consumed"), ("Framing", "bom_skipped"), ("EngineCell", "null")):
        always = json.loads(re.sub(rf'"{f}": false', f'"{f}": true', json.dumps(fixture)))
        if f"every sample of {t}.{f} is true" not in fixture_gaps(always):
            failures.append(f"{t}.{f} sampled as true only was not reported")
        else:
            fired += 1
    cols = [(d, w) for doc in fixture["documents"] if doc["document"] == "row" for d, w in zip(doc["doc"]["cols"], doc["want"]["columns"], strict=True)]
    for v in abi["enums"]["value_src"]["values"]:
        if not any(d["src"] == v["value"] and d["is_stored"] is v["is_stored"] for d, _ in cols):
            failures.append(f"no sample of value_src {v['value']}")
        if not v["is_stored"] and {"stored" in d for d, _ in cols if d["src"] == v["value"]} != {True, False}:
            failures.append(f"value_src {v['value']} is not sampled in both shapes")
    if any(not d["is_stored"] and set(NO_VALUE) & set(w) for d, w in cols):
        failures.append("an entry that is not stored wants a value")
    if render(fixture) == render(build_fixture(planted(lambda a: a["documents"]["filter_result"]["schema"]["properties"]
                                                       .update(rows_read={"type": "integer", "const": 7})), read_page(text))):
        failures.append("a changed description left the fixture unchanged")
    else:
        fired += 1

    for f in failures:
        print(f"check-member-parity selftest FAILED: {f}", file=sys.stderr)
    if failures:
        return 1
    print(f"check-member-parity selftest: ok ({fired} planted reds, each for its own reason; {objects} document objects)")
    return 0


def fixture_gaps(fixture: dict) -> list[str]:
    """A field read from a document key that no sample gives a value, and a
    boolean the samples give one value only: a decoder that always answers it
    would pass."""
    got: dict[str, set[str]] = {}
    booleans: dict[tuple[str, str], set[bool]] = {}

    def visit(t: str, want: dict) -> None:
        got.setdefault(t, set()).update(want)
        for f, v in want.items():
            if isinstance(v, bool):
                booleans.setdefault((t, f), set()).add(v)

    page = read_page(DOC.read_text(encoding="utf-8"))

    def descend(t: str, v) -> None:
        if isinstance(v, list):
            for x in v:
                descend(t, x)
        elif isinstance(v, dict) and set(v) != {"b64"}:
            visit(t, v)
            for f, x in v.items():
                if (t, f) in page.child:
                    descend(page.child[(t, f)], x)

    for d in fixture["documents"]:
        descend(d["type"], d["want"])
    return [
        f"no sample carries {t}.{f['field']}"
        for t, fs in fixture["types"].items()
        for f in fs
        if f["from"] and f["field"] not in got.get(t, set())
    ] + [f"every sample of {t}.{f} is {str(min(v)).lower()}" for (t, f), v in sorted(booleans.items()) if len(v) == 1]


def main(argv: list[str]) -> int:
    if argv == ["--selftest"]:
        return selftest()
    if argv not in ([], ["--write"], ["--table"]):
        print(__doc__, file=sys.stderr)
        return 2
    abi = json.loads(ABI.read_text(encoding="utf-8"))
    page = read_page(DOC.read_text(encoding="utf-8"))
    bad, at = check(abi, page)
    for b in bad:
        print(f"check-member-parity: {b}", file=sys.stderr)
    if argv == ["--table"]:
        for m, where in at.items():
            print(f"{m}\t{where}")
    if bad:
        print(f"check-member-parity: {len(bad)} finding(s)", file=sys.stderr)
        return 1
    fixture = build_fixture(abi, page)
    gaps = fixture_gaps(fixture)
    for g in gaps:
        print(f"check-member-parity: {g}", file=sys.stderr)
    if gaps:
        return 1
    text = render(fixture)
    if argv == ["--write"]:
        FIXTURE.write_text(text, encoding="utf-8")
        print(f"check-member-parity: wrote {FIXTURE.relative_to(ROOT)}")
    else:
        current = ""
        with contextlib.suppress(OSError):
            current = FIXTURE.read_text(encoding="utf-8")
        if current != text:
            print("check-member-parity: tests/fixtures/abi-v2/members.json is not what the description and the page give; "
                  "run scripts/abi-v2/check-member-parity.py --write", file=sys.stderr)
            return 1
    carried = sum(1 for w in at.values() if not w.startswith("not carried"))
    print(f"check-member-parity: ok ({len(at)} members: {carried} reach a caller, {len(at) - carried} listed with a reason; "
          f"{len(fixture['documents'])} samples, {len(fixture['inputs'])} options documents)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
