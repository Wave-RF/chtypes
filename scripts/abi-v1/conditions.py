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

`iff` and `only_if` hold a list of tests, and all must hold. A test is
{"member": M, "in": [...]} (or "not_in") over a sibling (with "or_absent": true
it also holds where M is absent), or {"document_has": [M, ...]} over the whole
document, which holds where it has one of them (F_b64 counts as F). A value of M that the description does not list suspends the condition
(rule r3): a later library may write it.

A condition may name its conformance case (`rule`). A released binding holds a
library to the conditions of its own release, so for a member that is already
there a later edit in one generation may not change an `iff`, widen an `only_if`
or turn a `call` into an `iff`. A new member moves the fingerprint (rule r9).

gen.py writes these facts as tables and refuses a claim of presence in the prose
of docs.md, so the text and the schema cannot differ. conditions.json is outside
the fingerprint; `required` and the types are inside it.
"""

from __future__ import annotations

import re
from typing import Any

KINDS = ("iff", "only_if", "call")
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


def _entry(facts: dict, doc: str, path: str) -> tuple[dict, dict]:
    e = facts["objects"].get(doc, {}).get(path, {})
    return e.get("presence", {}), e.get("null_when", {})


def problems(documents: dict[str, dict], facts: dict, prose: dict[str, str]) -> list[str]:
    """`documents`: name -> schema. `prose`: name -> its section of docs.md."""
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
                    elif (vals := _values(schema, obj["properties"][t["member"]])) and not listed <= vals:
                        out.append(f"{at}: condition {cid}: `{t['member']}` never holds {sorted(listed - vals)}")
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
