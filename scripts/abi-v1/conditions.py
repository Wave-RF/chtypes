"""When each member of a result document is there, and when it may be null.

abi.json fixes what a document holds: an object schema names the members it
always carries (`required`, or the byte rule with exactly one of F and F_b64)
and the types that admit null. conditions.json, beside it, says the rest:

  objects    per document and object path (`rows[]`, `rows[].cols[]`; "" is the
             document): `presence` {member: condition} for every member that is
             not always there, `null_when` {member: condition} for every member
             whose type admits null (`member[]` for an array whose items do)
  conditions each with a `text`, which completes "exactly when ..." or "only
             when ...", and how a reader knows it:
               iff      the document alone proves it, both ways. A binding
                        reports a document that breaks it as a library fault
               only_if  the document can show that the member may not be there,
                        never that it is missing. A binding reports nothing
               call     only the call, or its schema, decides it; names what.
                        A binding reports nothing
  rules      every conformance case that docs.md or a condition cites, sorted

`iff` and `only_if` hold a list of tests, and all must hold. A test is
{"member": M, "in": [...]} (or "not_in") over a sibling (with "or_absent": true
it also holds where M is absent), or {"document_has": [M, ...]} over the whole
document, which holds where it has one of them (F_b64 counts as F). A value of M
that the description does not list suspends the condition (rule r3): a later
library may write it.

A `text` begins with its tests in words (`words`), so neither changes without
the other: an `iff` adds nothing but an explanation after a colon, an `only_if`
goes on after a comma with what the document cannot show.

A condition may name its conformance case (`rule`). A released binding holds a
library to the conditions of its own release, so for a member that is already
there a later edit in one generation may not change an `iff`, widen an `only_if`
or turn a `call` into an `iff`. A new member moves the fingerprint (rule r9).

gen.py writes these facts as tables and refuses a claim of presence in a
document's own prose. No pattern finds every wording of such a claim, so
presence-read.json holds a digest of each sentence of docs.md that names a
member of a document or an input document, together with what the tables say of
that member. A new or changed sentence, and a changed table, fail until
`gen.py --major 2 --read-prose` has run: it prints each with its members' facts
and records it, for somebody to compare the two. Green means that the command
ran, not that anyone compared them. A sentence counts only where it names the
member itself, in backticks: a clause that says "it", "one" or "neither", a path
such as `rows[].partition_id`, and docs.md before the Preamble are not read.

conditions.json and presence-read.json are outside the fingerprint;
`required` and the types are inside it.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

KINDS = ("iff", "only_if", "call")
_CONSTANTS = {-2: "CHS_CODE_DECLINED"}
_RULE = re.compile(r"\[`([a-z_]+(?:\.[a-z_]+)+)`\]")
_LEAD = {"iff": "exactly when", "call": "exactly when", "only_if": "only when"}

# What the prose of a document may not say: the tables say it.
_CLAIM = re.compile(
    r"\b(?:always|never) (?:present|carrie[sd]|carry|null)\b"
    r"|\b[Pp]resent (?:when|whenever|with|on|exactly|only|for)\b"
    r"|\b[Aa]bsent (?:when|whenever|with|on|exactly|only|for)\b"
    r"|\bnull`? (?:when|for|where)\b"
)


def deref(root: dict, node: Any) -> Any:
    while isinstance(node, dict) and "$ref" in node:
        node = root["$defs"][node["$ref"].removeprefix("#/$defs/")]
    return node


def _branches(root: dict, node: Any) -> list[dict]:
    node = deref(root, node)
    if not isinstance(node, dict):
        return []
    out = [node]
    for key in ("oneOf", "anyOf"):
        for b in node.get(key, ()):
            out += _branches(root, b)
    return out


def admits_null(root: dict, node: Any) -> bool:
    for b in _branches(root, node):
        t = b.get("type")
        if t == "null" or (isinstance(t, list) and "null" in t) or None in b.get("enum", ()):
            return True
    return False


def objects(schema: dict) -> list[tuple[str, dict]]:
    """Every object of the document, with its path, the document first."""
    out: list[tuple[str, dict]] = []

    def walk(node: Any, path: str) -> None:
        for b in _branches(schema, node):
            if "items" in b:
                walk(b["items"], path + "[]")
            if "properties" in b and b.get("type") == "object":
                out.append((path, b))
                for name, sub in b["properties"].items():
                    walk(sub, f"{path}.{name}" if path else name)

    walk(schema, "")
    return out


def twins(obj: dict) -> tuple[set[str], set[str]]:
    """(the members that are the `_b64` form of another, the byte fields of
    which exactly one form is always there)."""
    forms, always = set(), set()
    rules = [obj, *obj.get("allOf", ())]
    for rule in rules:
        req = [b.get("required", []) for b in rule.get("oneOf", ()) if isinstance(b, dict)]
        for r in req:
            if len(r) == 1 and r[0].endswith("_b64") and [r[0][: -len("_b64")]] in req:
                forms.add(r[0])
                if [] not in req:
                    always.add(r[0][: -len("_b64")])
    return forms, always


def split(obj: dict) -> tuple[list[str], list[str]]:
    """(always there, sometimes there), in the schema's order, `_b64` forms left out."""
    forms, always = twins(obj)
    names = [m for m in obj["properties"] if m not in forms]
    req = set(obj.get("required", ())) | always
    return [m for m in names if m in req], [m for m in names if m not in req]


def nullable(root: dict, obj: dict) -> list[str]:
    out = []
    for m, sub in obj["properties"].items():
        if admits_null(root, sub):
            out.append(m)
        out += [m + "[]" for b in _branches(root, sub) if "items" in b and admits_null(root, b["items"])]
    return out


def _tests(cond: dict) -> list[dict]:
    return cond.get("iff") or cond.get("only_if") or []


def _values(root: dict, sub: Any) -> set | None:
    vals = [v for b in _branches(root, sub) for v in b.get("enum", ())]
    return set(vals) if vals else None


def _never(root: dict, sub: Any, listed: set) -> list:
    """The listed values that the member's enum lacks or its type refuses."""
    vals, types = _values(root, sub), set()
    for b in _branches(root, sub):
        t = b.get("type", ())
        types |= {t} if isinstance(t, str) else set(t)
    kind = {str: "string", bool: "boolean", int: "integer", type(None): "null"}
    return sorted((v for v in listed if (vals and v not in vals) or (types and kind[type(v)] not in types)), key=str)


def words(tests: list[dict]) -> str:
    """The tests as a condition's text says them."""

    def one(v: Any) -> str:
        if isinstance(v, bool):
            return str(v).lower()
        return "empty" if v == "" else f"`{_CONSTANTS.get(v, v)}`"

    out = []
    for t in tests:
        if "document_has" in t:
            out.append("the document has " + " or ".join(f"`{m}`" for m in t["document_has"]))
        else:
            says = " or ".join(one(v) for v in t.get("in", t.get("not_in")))
            out.append(f"`{t['member']}` is {'' if 'in' in t else 'not '}{says}" + (" or absent" if t.get("or_absent") else ""))
    return " and ".join(out)


def _entry(facts: dict, doc: str, path: str) -> tuple[dict, dict]:
    e = facts["objects"].get(doc, {}).get(path, {})
    return e.get("presence", {}), e.get("null_when", {})


def problems(documents: dict[str, dict], facts: dict, prose: dict[str, str], docs_md: str) -> list[str]:
    """`documents`: name -> schema. `prose`: name -> its section of docs.md.
    `docs_md`: the whole file."""
    out: list[str] = []
    used: set[str] = set()
    conditions = facts["conditions"]
    for cid, c in conditions.items():
        kinds = [k for k in KINDS if k in c]
        if len(kinds) != 1 or not c[kinds[0]] or not str(c.get("text", "")).strip():
            out.append(f"conditions.{cid}: wants a `text` and exactly one of {', '.join(KINDS)}")
        out += [f"conditions.{cid}: unknown key {k!r}" for k in c if k not in (*KINDS, "text", "rule")]
        for t in _tests(c):
            if set(t) not in ({"document_has"}, {"member", "in"}, {"member", "not_in"}) and set(t) not in (
                {"member", "in", "or_absent"},
                {"member", "not_in", "or_absent"},
            ):
                out.append(f"conditions.{cid}: a test is a member with `in` or `not_in`, or `document_has`, not {t}")
                break
        else:
            says, text = words(_tests(c)), str(c.get("text", ""))
            goes_on = ": " if "iff" in c else ", "
            if says and text != says and not text.startswith(says + goes_on):
                out.append(f"conditions.{cid}: the text is {text!r}, and its tests say {says!r}")
    listed_rules = facts.get("rules", [])
    cited = {c["rule"] for c in conditions.values() if "rule" in c} | set(_RULE.findall(docs_md))
    if listed_rules != sorted(set(listed_rules)):
        out.append("rules: wants each id once, sorted")
    out += [f"rules: {i!r} is cited and not listed" for i in sorted(cited - set(listed_rules))]
    out += [f"rules: nothing cites {i!r}" for i in sorted(set(listed_rules) - cited)]
    for doc, schema in documents.items():
        seen = set()
        for path, obj in objects(schema):
            seen.add(path)
            at = f"document {doc}" + (f" {path}" if path else "")
            always, sometimes = split(obj)
            pres, nulls = _entry(facts, doc, path)
            for m in sometimes:
                if m not in pres:
                    out.append(f"{at}: `{m}` is not required, and `presence` does not say when it is there")
            for m in pres:
                if m in always:
                    out.append(f"{at}: `{m}` is always there, and `presence` gives it a condition")
                elif m not in sometimes:
                    out.append(f"{at}: `presence` names `{m}`, which the schema does not have")
            can = nullable(schema, obj)
            out += [f"{at}: `{m}` may be null, and `null_when` does not say when" for m in can if m not in nulls]
            out += [f"{at}: `null_when` names `{m}`, whose type admits no null" for m in nulls if m not in can]
            for m, cid in [*pres.items(), *nulls.items()]:
                if cid not in conditions:
                    out.append(f"{at}: `{m}` names the condition {cid!r}, which `conditions` does not have")
                    continue
                used.add(cid)
                for t in _tests(conditions[cid]):
                    if "document_has" in t:
                        for has in t["document_has"]:
                            if has not in schema["properties"]:
                                out.append(f"{at}: condition {cid}: the document has no `{has}`")
                        continue
                    listed = set(t.get("in", t.get("not_in", ())))
                    if not listed or t.get("member") not in obj["properties"]:
                        out.append(f"{at}: condition {cid} tests `{t.get('member')}`, which is no sibling of `{m}`")
                    elif never := _never(schema, obj["properties"][t["member"]], listed):
                        out.append(f"{at}: condition {cid}: `{t['member']}` never holds {never}")
        out += [f"document {doc}: no object is at {p!r}" for p in facts["objects"].get(doc, {}) if p not in seen]
        for hit in _CLAIM.finditer(prose.get(doc, "")):
            out.append(
                f"docs.md: document:{doc} says {hit.group(0)!r}; when a member is there or null is generated "
                "from abi.json and conditions.json, so say here only what it means"
            )
    out += [f"objects: no document {d!r}" for d in facts["objects"] if d not in documents]
    out += [f"conditions.{c}: nothing uses it" for c in conditions if c not in used]
    return out


def tables(doc: str, schema: dict, facts: dict) -> list[tuple[list[str], list[tuple[str, str, str]]]]:
    """(the paths of one object, its rows: members, when, whether a binding
    refuses a document that breaks it). Paths that share an
    object and its conditions share a table."""
    groups: list[tuple[list[str], dict, tuple]] = []
    for path, obj in objects(schema):
        entry = _entry(facts, doc, path)
        for paths, seen, e in groups:
            if seen is obj and e == entry:
                paths.append(path)
                break
        else:
            groups.append(([path], obj, entry))
    out = []
    for paths, obj, (pres, nulls) in groups:
        forms, _ = twins(obj)
        always, _ = split(obj)
        name = lambda m: f"`{m}` or `{m}_b64`" if f"{m}_b64" in forms else f"`{m}`"  # noqa: E731
        rows: dict[tuple[str, str], list[str]] = {}
        if always:
            rows["always", "yes"] = [name(m) for m in always]
        for entry, verb in ((pres, ""), (nulls, "null ")):
            for m, cid in entry.items():
                c = facts["conditions"][cid]
                lead = _LEAD[next(k for k in KINDS if k in c)]
                rule = f" [`{c['rule']}`]" if "rule" in c else ""
                rows.setdefault((f"{verb}{lead} {c['text']}{rule}", "yes" if "iff" in c else "no"), []).append(name(m))
        out.append((paths, [(", ".join(ms), when, checked) for (when, checked), ms in rows.items()]))
    return out


def violations(document: dict, doc: str, schema: dict, facts: dict, *, enforced: bool = True) -> list[str]:
    """The `iff` conditions the document breaks: what a binding reports. With
    `enforced` false, also the `only_if` ones it can show broken, for a check of
    the conditions themselves against recorded documents."""
    out: list[str] = []

    def holds(c: dict, obj: dict, props: dict) -> bool | None:
        verdict: bool | None = True
        for t in _tests(c):
            if "document_has" in t:
                ok: bool | None = any(m in document or f"{m}_b64" in document for m in t["document_has"])
            elif t["member"] not in obj:
                ok = bool(t.get("or_absent"))
            else:
                v, vals = obj[t["member"]], _values(schema, props[t["member"]])
                if vals is not None and v not in vals:
                    ok = None
                else:
                    ok = v in t["in"] if "in" in t else v not in t["not_in"]
            if ok is False:
                return False
            verdict = None if ok is None else verdict
        return verdict

    def judge(c: dict, there: bool, obj: dict, props: dict, what: str, yes: str, no: str) -> None:
        if "call" in c or (enforced and "iff" not in c):
            return
        h = holds(c, obj, props)
        if there and h is False:
            out.append(f"{what}: {yes}, but not: {c['text']}")
        if not there and h is True and "iff" in c:
            out.append(f"{what}: {no}, but: {c['text']}")

    def walk(node: Any, value: Any, path: str, at: str) -> None:
        for b in _branches(schema, node):
            if isinstance(value, list) and "items" in b:
                for i, v in enumerate(value):
                    walk(b["items"], v, path + "[]", f"{at}[{i}]")
            if isinstance(value, dict) and "properties" in b and b.get("type") == "object":
                props = b["properties"]
                pres, nulls = _entry(facts, doc, path)
                for m, cid in pres.items():
                    there = m in value or f"{m}_b64" in value
                    judge(facts["conditions"][cid], there, value, props, f"{at}.{m}", "there", "absent")
                for m, cid in nulls.items():
                    c = facts["conditions"][cid]
                    if m.endswith("[]"):
                        for i, v in enumerate(value.get(m[:-2]) or ()):
                            judge(c, v is None, value, props, f"{at}.{m[:-2]}[{i}]", "null", "not null")
                    elif m in value:
                        judge(c, value[m] is None, value, props, f"{at}.{m}", "null", "not null")
                for m, v in value.items():
                    if m in props:
                        walk(props[m], v, f"{path}.{m}" if path else m, f"{at}.{m}")

    walk(schema, document, "", "$")
    return out


def _says(schemas: dict[str, dict], inputs: dict[str, dict], facts: dict) -> dict[str, dict[str, list[str]]]:
    """member -> what the tables say of it -> the places where they say it. An
    input document has no table: its schema says what a caller must give."""
    out: dict[str, dict[str, list[str]]] = {}
    for doc, schema in schemas.items():
        for path, obj in objects(schema):
            always, sometimes = split(obj)
            presence, nulls = _entry(facts, doc, path)
            for m in always + sometimes:
                cid = presence.get(m)
                lines = ["always there" if cid is None else _when(facts, cid)]
                lines += [f"{k.removeprefix(m)} null {_when(facts, c)}".strip() for k, c in nulls.items() if k in (m, m + "[]")]
                out.setdefault(m, {}).setdefault("; ".join(lines), []).append(f"{doc} {path}".strip())
    for doc, schema in inputs.items():
        for path, obj in objects(schema):
            for members, must in zip(split(obj), ("required", "optional")):
                for m in members:
                    out.setdefault(m, {}).setdefault(must, []).append(f"input:{doc} {path}".strip())
    return out


def _when(facts: dict, cid: str) -> str:
    c = facts["conditions"][cid]
    return f"{_LEAD[next(k for k in KINDS if k in c)]} {c['text']}"


def sentences(
    schemas: dict[str, dict], inputs: dict[str, dict], facts: dict, prose: dict[str, str]
) -> dict[str, tuple[str, str, dict]]:
    """digest -> (section, sentence, {member: what the tables say}), for every
    sentence that names a member of a document or claims presence outright."""
    says, out = _says(schemas, inputs, facts), {}
    for section, text in prose.items():
        for line in text.splitlines():
            for sentence in re.split(r"(?<=[.;:]) +", line.strip()):
                names = set(re.findall(r"`([a-z0-9_]+)(?:\[\])?`", sentence))
                names |= {n.removesuffix("_b64") for n in names}
                about = {n: says[n] for n in sorted(names & set(says))}
                if about or _CLAIM.search(sentence):
                    raw = json.dumps([section, sentence, about], ensure_ascii=False).encode()
                    out[hashlib.sha256(raw).hexdigest()[:16]] = (section, sentence, about)
    return out
