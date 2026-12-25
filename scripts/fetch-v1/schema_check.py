#!/usr/bin/env python3
r"""scripts/fetch-v1/schema_check.py — a Python-stdlib-only validator for
the fixtures this repository generates against the frozen schemas in
spec/fetch-v1/schema/*.json. No `jsonschema` dependency: the `v1-fixtures`
job runs this with nothing but a checkout, the same discipline
scripts/fetch-v1/gen-constants.py follows.

    scripts/fetch-v1/schema_check.py            validate everything this script covers
    scripts/fetch-v1/schema_check.py --selftest  prove each refusal below fires with its
                                                  own message: documents and schemas held
                                                  in memory, and the fixture folders in a
                                                  temporary copy — never the real tree

WHAT IT VALIDATES, and the one deliberate exclusion:

  - spec/fetch-v1/constants.json                  against constants.schema.json
  - tests/fixtures/fetch-v1/cases.json            against cases.schema.json
  - tests/fixtures/fetch-v1/http/**               against http-script.schema.json
  - tests/fixtures/fetch-v1/locks/{inputs,expected}/**
                                                  against lock3.schema.json
  - tests/fixtures/fetch-v1/layouts/<name>/unpacked/sha256/<hex>/verified.json
                                                  against verified.schema.json, for each
                                                  canonical-record layout named in
                                                  CANONICAL_LAYOUTS, every one of which must
                                                  exist (the foreign, schema-2 and 0.x layouts
                                                  exist to FAIL it and are deliberately not
                                                  validated; a layout named like a canonical one
                                                  but not in the set is refused)

and, from the generation-2 corpus (tests/fixtures/fetch-v2, the same case
builders run with --abi=2, which alone carries the revocation cases), its
cases.json and http/**, whose schemas are generation-neutral. Its locks and
records are not checked here: lock3.schema.json and verified.schema.json pin
generation 1 (`abi` 1, `schema` 1), and the fetch-v2 runners refuse anything
else themselves.

The locks named in INVALID_LOCKS (locks/inputs/invalid-schema-2.json,
invalid-abi-2.json and the invalid-checked-* ones) are DELIBERATELY held to
the opposite. Those fixtures exist to prove that a wrong-schema or wrong-ABI
lock, or one that holds a malformed name, is refused (frozen-lock-abi-2,
lock-schema-2-refused, checked-lock-*), so each must exist, be strict JSON, and FAIL
lock3.schema.json. The locks named in REPEATED_KEY_LOCKS prove that a lock which
repeats a key is refused, so each must exist, be refused here for a repeated
key alone, and match lock3.schema.json when the last value is taken. Both
exemptions are by exact name: any other file under
locks/inputs/, `invalid-*` or not, is checked to pass, same as locks/expected/.

A covered folder that is missing or holds no file is a failure, never a pass
with nothing checked. Every file in a covered folder, subfolders included,
must match one of the rules above (an http script or a lock is a `.json`
file; a canonical layout holds `oci-layout`, `index.json` and
`unpacked/sha256/<hex>/` folders, each with its `verified.json` and its
library), and a symbolic link is refused (a covered folder, constants.json, a
cases.json, a schema, anything inside a covered folder, and every folder on the
way to one of them from the repository root), so a fixture cannot leave the
check by being renamed, moved or linked. The ok line counts the files checked
of each kind.

JSON is read strictly: bytes that are not UTF-8, a byte order mark, a raw
control character inside a string, NaN, Infinity, -Infinity, a float too large
to be finite, an integer outside ±(2^53 - 1) (the I-JSON range, beyond which a
double does not hold it exactly), a key that appears twice in one object, and a
string or key holding a lone surrogate (U+D800 to U+DFFF, which I-JSON forbids
and which readers in other languages read differently) are refused in every
document and every schema, never read the way Python's json module would read
them (as a float, a big integer, the last value, or a surrogate code point).

SUPPORTED SUBSET of JSON Schema (draft 2020-12), exactly what the schema files
in spec/fetch-v1/schema/ use — not a general-purpose validator: type, const,
enum, pattern, required, properties, propertyNames (one schema),
additionalProperties (bool or schema),
items (one schema), minItems, maxItems, uniqueItems, minLength, maxLength,
minimum, maximum, exclusiveMinimum, $ref (to #/$defs/<name> only, with no
sibling but annotations and $defs), oneOf (with no sibling but annotations and
$defs); `$id` and `$schema` only at the root, since below it they would start
another resource that $ref resolves against. `const`, `enum` and `uniqueItems`
never take true for 1, and arrays and objects compare member by member. Two
reads are STRICTER than JSON Schema 2020-12, on purpose: `const` and `enum`
take 1.0 only for 1.0, never for 1, and `type: integer` refuses 1.0 (2020-12
accepts both); uniqueItems still counts 1 and 1.0 as one item, as 2020-12
does. A stricter read of a branch would turn `oneOf` into an acceptance (a
value two branches match under 2020-12, one of them only under its read, would
count as matching one), so `oneOf` counts its matching branches as 2020-12
reads them, and refuses unless exactly one matches; that one branch is then
held to the stricter reads as well. So every read refuses more than 2020-12,
never less. `pattern` is an ECMA-262 regular expression in unicode mode, as JSON
Schema defines it, translated to Python's dialect for the subset these schemas
use (a final `$` is the end of the string, never before a final newline; `.`,
`\d`, `\w`, `\D` and `\W` mean what they mean in ECMA-262, ASCII for the
escapes); a pattern outside that subset, or one unicode mode itself refuses (a
quantifier after a quantifier but for one lazy `?`, a quantifier with nothing
to repeat, a range with a class escape at either end), is refused. `format` is accepted and ignored (every use in
these schemas is "uri", which this script does not verify beyond "is a string"
— the content of a predicateType or media type URL is not this gate's job).
Every schema it loads is first walked for a keyword outside that subset, a
keyword whose value has the wrong shape, a $ref or oneOf with a sibling, and a
$ref that is not #/$defs/<name>: any of those would otherwise be ignored or
misread, and the rule it states would pass unchecked.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
SCHEMA_RELDIR = "spec/fetch-v1/schema"
CONSTANTS_RELPATH = "spec/fetch-v1/constants.json"
FIXTURES_RELDIR = "tests/fixtures/fetch-v1"
FIXTURES_V2_RELDIR = "tests/fixtures/fetch-v2"
CANONICAL_LAYOUT = "cache-record-canonical"
# The canonical-record layouts and the exempt invalid-* locks, by exact name:
# a fixture renamed out of the first set or into the second would otherwise
# leave the check.
CANONICAL_LAYOUTS = frozenset({"cache-record-canonical", "cache-record-canonical-predicate-unknown-member"})
INVALID_LOCKS = frozenset({"invalid-schema-2.json", "invalid-abi-2.json"}) | frozenset({
    # each with one malformed name, platform or digest (genfixtures/checkednamescases.go)
    "invalid-checked-bundle-line-break.json", "invalid-checked-bundle-parent.json",
    "invalid-checked-index-empty.json", "invalid-checked-index-line-break.json",
    "invalid-checked-index-parent.json",
    "invalid-checked-layer-line-break.json", "invalid-checked-layer-parent.json",
    "invalid-checked-manifest-capitals.json", "invalid-checked-manifest-line-break.json",
    "invalid-checked-manifest-long.json", "invalid-checked-manifest-parent.json", "invalid-checked-manifest-sha512.json",
    "invalid-checked-manifest-short.json", "invalid-checked-manifest-suffix.json",
    "invalid-checked-name-digest.json", "invalid-checked-name-empty.json",
    "invalid-checked-name-line-break-last.json", "invalid-checked-name-parent.json",
    "invalid-checked-name-percent.json", "invalid-checked-name-plus.json",
    "invalid-checked-other-platform-manifest-short.json",
    "invalid-checked-other-request-layer-parent.json",
    "invalid-checked-other-request-manifest-capitals.json",
    "invalid-checked-pin-platform-characters-65.json",
    "invalid-checked-pin-platform-five-parts.json", "invalid-checked-pin-platform-line-break-last.json",
    "invalid-checked-pin-platform-parent.json", "invalid-checked-platforms-characters-65.json",
    "invalid-checked-platforms-empty.json", "invalid-checked-platforms-five-parts.json",
    "invalid-checked-platforms-line-break-last.json",
    "invalid-checked-platforms-parent.json",
    "invalid-checked-unknown-platform-layer-parent.json", "invalid-checked-unknown-platform-manifest-short.json",
})
REPEATED_KEY_LOCKS = frozenset({"invalid-frozen-lock-repeated-key.json", "invalid-frozen-lock-repeated-key-nested.json"})
HEX64 = re.compile(r"[0-9a-f]{64}")
KINDS = ("constants", "cases", "http-script", "lock3", "verified")
# Everything run_checks reads, each checked for a symbolic link at every path
# component from the repository root down.
READ_RELPATHS = (
    CONSTANTS_RELPATH,
    SCHEMA_RELDIR,
    f"{FIXTURES_RELDIR}/cases.json",
    f"{FIXTURES_RELDIR}/http",
    f"{FIXTURES_RELDIR}/locks",
    f"{FIXTURES_RELDIR}/layouts",
    f"{FIXTURES_V2_RELDIR}/cases.json",
    f"{FIXTURES_V2_RELDIR}/http",
)


class SchemaError(Exception):
    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message


# ------------------------------------------------------------------ reading JSON


class JSONRefused(ValueError):
    """A document that parses under Python's json module but is not JSON this
    script accepts."""


class RepeatedKey(JSONRefused):
    """A document with one key twice in one object."""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise RepeatedKey(f"the key {key!r} appears twice in one object")
        out[key] = value
    return out


def _constant(name: str) -> Any:
    raise JSONRefused(f"{name} is not a JSON number")


def _float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise JSONRefused(f"the number {text} is not finite as a double")
    return value


# The I-JSON range: an integer beyond it has no exact double, so a reader in
# another language would read another number.
MAX_INTEGER = 2**53 - 1


def _int(text: str) -> int:
    value = int(text)
    if abs(value) > MAX_INTEGER:
        shown = text if len(text) <= 24 else f"{text[:12]}… ({len(text)} digits)"
        raise JSONRefused(f"the integer {shown} is outside ±(2^53 - 1), so no double holds it exactly")
    return value


_SURROGATE = re.compile("[\ud800-\udfff]")


def _no_surrogate(text: str) -> None:
    hit = _SURROGATE.search(text)
    if hit:
        shown = repr(text) if len(text) <= 40 else f"{text[:20]!r}… ({len(text)} characters)"
        raise JSONRefused(
            f"the string {shown} holds U+{ord(hit.group()):04X}, a lone surrogate: I-JSON forbids it, and readers "
            "in other languages read it differently"
        )


def refuse_surrogates(value: Any) -> None:
    """Raise JSONRefused if any string or object key in `value` holds a code
    point in U+D800-U+DFFF (only a lone \\uD8xx escape reads as one)."""
    stack = [value]
    while stack:
        here = stack.pop()
        if isinstance(here, str):
            _no_surrogate(here)
        elif isinstance(here, list):
            stack.extend(here)
        elif isinstance(here, dict):
            for key, member in here.items():
                _no_surrogate(key)
                stack.append(member)


def load_json(text: str) -> Any:
    """json.loads, refusing NaN, Infinity, -Infinity, a float that overflows a
    double, an integer outside ±(2^53 - 1), a key that appears twice in one
    object, a raw control character in a string (json's own strict mode), a
    byte order mark (json refuses one at the start of the text), and a lone
    surrogate in any string or key."""
    value = json.loads(text, object_pairs_hook=_object, parse_constant=_constant, parse_float=_float, parse_int=_int)
    refuse_surrogates(value)
    return value


def read_json(path: Path) -> Any:
    """The JSON document at `path`, read as strict UTF-8 (a byte that is not
    UTF-8 is refused, never replaced) and parsed with load_json."""
    return load_json(path.read_bytes().decode("utf-8"))


# ------------------------------------------------------------------ JSON equality


def json_equal(a: Any, b: Any, *, same_number_type: bool = True) -> bool:
    """Equality for const, enum and uniqueItems. A boolean equals only a
    boolean (true is not 1), and arrays and objects compare member by member
    under the same rule. For const and enum an integer equals only an integer
    (1.0 is not 1), which is stricter than JSON Schema; for uniqueItems,
    same_number_type=False compares numbers by value (1 and 1.0 are one item),
    as JSON Schema does, so both read refuse more, never less."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b and (not same_number_type or type(a) is type(b))
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if a is None and b is None:
        return True
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(
            json_equal(x, y, same_number_type=same_number_type) for x, y in zip(a, b)
        )
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(
            json_equal(a[k], b[k], same_number_type=same_number_type) for k in a
        )
    return False


# ------------------------------------------------------------------ ECMA-262 patterns

# Escapes that mean the same in both dialects once written this way: ECMA-262's
# \d and \w are ASCII even in unicode mode, Python's are not. Outside a class
# `\-` is a syntax error in ECMA-262's unicode mode, so it is allowed only
# inside one.
_ATOM_ESCAPES = {"d": "[0-9]", "D": "[^0-9]", "w": "[A-Za-z0-9_]", "W": "[^A-Za-z0-9_]"}
_CLASS_ESCAPES = {"d": "0-9", "w": "A-Za-z0-9_"}
_CLASS_ESCAPE_LETTERS = "dDwWsSpP"  # every class escape ECMA-262 has, read or not
_SYNTAX = set("^$\\.*+?()[]{}|/")
_QUANTIFIER = re.compile(r"\{[0-9]+(,[0-9]*)?\}")
_PATTERNS: dict[str, re.Pattern[str]] = {}


def ecma_to_python(pattern: str) -> str:
    """The Python regular expression that matches what `pattern` matches as an
    ECMA-262 regular expression (unicode mode, no flags), for the subset these
    schemas use. Raises ValueError, naming the construct, for anything outside
    it, and for what unicode mode itself refuses (a quantifier after a
    quantifier but for one lazy `?`, a range with a class escape at either
    end), so a pattern whose meaning differs between the two dialects is
    refused rather than read Python's way."""
    out: list[str] = []
    i, n = 0, len(pattern)
    repeatable = False  # the last thing written is an atom a quantifier may follow
    quantified = 0  # 1 just after a quantifier, 2 after its lazy `?`
    while i < n:
        c = pattern[i]
        if c in "*+?{":
            if quantified == 1 and c == "?":
                out.append("?")
                quantified = 2
                i += 1
                continue
            if quantified:
                raise ValueError("a quantifier after a quantifier")
            if c == "{":
                m = _QUANTIFIER.match(pattern, i)
                if not m:
                    raise ValueError("a { that is not a quantifier")
                if not repeatable:
                    raise ValueError("a quantifier with nothing to repeat")
                out.append(m.group(0))
                i = m.end()
            else:
                if not repeatable:
                    raise ValueError("a quantifier with nothing to repeat")
                out.append(c)
                i += 1
            quantified = 1
            repeatable = False
            continue
        quantified = 0
        repeatable = True
        if c == "\\":
            if i + 1 == n:
                raise ValueError("a trailing backslash")
            e = pattern[i + 1]
            if e in _ATOM_ESCAPES:
                out.append(_ATOM_ESCAPES[e])
            elif e in _SYNTAX:
                out.append("\\" + e)
            else:
                raise ValueError(f"the escape \\{e}")
            i += 2
        elif c == "[":
            j = i + 1
            body = ["["]
            if j < n and pattern[j] == "^":
                body.append("^")
                j += 1
            if j < n and pattern[j] == "]":
                raise ValueError("an empty character class")
            while True:
                if j == n:
                    raise ValueError("an unterminated character class")
                d = pattern[j]
                if d == "]":
                    break
                if d == "\\":
                    if j + 1 == n:
                        raise ValueError("a trailing backslash in a character class")
                    e = pattern[j + 1]
                    if e in _CLASS_ESCAPES:
                        if pattern[j + 2 : j + 3] == "-" and pattern[j + 3 : j + 4] != "]":
                            raise ValueError("a - after a class escape in a character class")
                        body.append(_CLASS_ESCAPES[e])
                    elif e in _SYNTAX or e == "-":
                        body.append("\\" + e)
                    else:
                        raise ValueError(f"the escape \\{e} in a character class")
                    j += 2
                    continue
                if d == "-" and j + 1 < n and pattern[j + 1] == "-":
                    raise ValueError("-- in a character class")
                if d == "-" and pattern[j + 1 : j + 2] == "\\" and pattern[j + 2 : j + 3] in tuple(_CLASS_ESCAPE_LETTERS):
                    raise ValueError("a - before a class escape in a character class")
                # Literal in ECMA-262; Python reserves [ and doubled & ~ | in a class.
                body.append("\\" + d if d in "[&~|" else d)
                j += 1
            body.append("]")
            out.append("".join(body))
            i = j + 1
        elif c == "(":
            repeatable = False
            if pattern.startswith("(?", i):
                if not pattern.startswith("(?:", i):
                    raise ValueError("a group that starts (? other than (?:")
                out.append("(?:")
                i += 3
            else:
                out.append("(")
                i += 1
        elif c in "}]":
            raise ValueError(f"a lone {c}")
        elif c == "$":
            repeatable = False
            out.append(r"\Z")  # ECMA-262 $ without the m flag: the end of the input, never before a final newline
            i += 1
        elif c == ".":
            out.append("[^\\n\\r\\u2028\\u2029]")  # ECMA-262 . excludes every line terminator
            i += 1
        else:
            if c in "^|":
                repeatable = False
            out.append(c)
            i += 1
    return "".join(out)


def _compile(pattern: str) -> re.Pattern[str]:
    """re.compile of the translation, with Python's warnings (a possible set
    operation or nested set in a class) raised as errors."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return re.compile(ecma_to_python(pattern))


def compiled_pattern(pattern: str) -> re.Pattern[str]:
    if pattern not in _PATTERNS:
        _PATTERNS[pattern] = _compile(pattern)
    return _PATTERNS[pattern]


# ------------------------------------------------------------------ validation


def _resolve_ref(ref: str, root_schema: dict[str, Any]) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise SchemaError(ref, "only local #/... refs are supported")
    node: Any = root_schema
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            raise SchemaError(ref, "does not resolve")
        node = node[part]
    return node


def validate(instance: Any, schema: dict[str, Any], root_schema: dict[str, Any], path: str = "$") -> None:
    """Raise SchemaError unless `instance` matches `schema` under this
    validator's reads, which refuse more than JSON Schema 2020-12, never less
    (the module docstring)."""
    _validate(instance, schema, root_schema, path, as_2020_12=False)


def _validate(instance: Any, schema: dict[str, Any], root_schema: dict[str, Any], path: str, as_2020_12: bool) -> None:
    """validate(), or with as_2020_12 JSON Schema 2020-12's own reads (1.0 is an
    integer, and const and enum compare numbers by value): what oneOf counts
    its matching branches under."""
    if "$ref" in schema:
        _validate(instance, _resolve_ref(schema["$ref"], root_schema), root_schema, path, as_2020_12)

    if "oneOf" in schema:
        errors: list[str] = []
        matched: list[int] = []
        for i, sub in enumerate(schema["oneOf"]):
            try:
                _validate(instance, sub, root_schema, path, as_2020_12=True)
                matched.append(i)
            except SchemaError as e:
                errors.append(e.message)
        if len(matched) != 1:
            raise SchemaError(
                path,
                f"matched {len(matched)} of {len(schema['oneOf'])} oneOf branches, as JSON Schema 2020-12 reads "
                f"them: {errors}",
            )
        if not as_2020_12:
            try:
                _validate(instance, schema["oneOf"][matched[0]], root_schema, path, as_2020_12=False)
            except SchemaError as e:
                raise SchemaError(e.path, f"oneOf branch {matched[0]}, the one JSON Schema 2020-12 matches, fails "
                                          f"this validator's stricter read: {e.message}")

    if "const" in schema:
        if not json_equal(instance, schema["const"], same_number_type=not as_2020_12):
            raise SchemaError(path, f"expected const {schema['const']!r}, got {instance!r}")

    if "enum" in schema:
        if not any(json_equal(instance, one, same_number_type=not as_2020_12) for one in schema["enum"]):
            raise SchemaError(path, f"{instance!r} is not one of {schema['enum']!r}")

    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_is_type(instance, one, as_2020_12) for one in types):
            raise SchemaError(path, f"expected type {t!r}, got {type(instance).__name__}: {instance!r}")

    if isinstance(instance, str):
        if "pattern" in schema:
            try:
                compiled = compiled_pattern(schema["pattern"])
            except (ValueError, re.error, Warning) as e:
                raise SchemaError(path, f"pattern {schema['pattern']!r} is outside the ECMA-262 subset this validator reads ({e})")
            if not compiled.search(instance):
                raise SchemaError(path, f"{instance!r} does not match pattern {schema['pattern']!r}")
        if "minLength" in schema and len(instance) < schema["minLength"]:
            raise SchemaError(path, f"{instance!r} is shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            raise SchemaError(path, f"{instance!r} is longer than maxLength {schema['maxLength']}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            raise SchemaError(path, f"{instance!r} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            raise SchemaError(path, f"{instance!r} > maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            raise SchemaError(path, f"{instance!r} <= exclusiveMinimum {schema['exclusiveMinimum']}")

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            raise SchemaError(path, f"has {len(instance)} items, minItems is {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            raise SchemaError(path, f"has {len(instance)} items, maxItems is {schema['maxItems']}")
        if schema.get("uniqueItems") is True:
            for i, item in enumerate(instance):
                if any(json_equal(item, other, same_number_type=False) for other in instance[:i]):
                    raise SchemaError(path, f"items are not unique: {item!r} appears twice")
        if "items" in schema:
            for i, item in enumerate(instance):
                _validate(item, schema["items"], root_schema, f"{path}[{i}]", as_2020_12)

    if isinstance(instance, dict):
        required = schema.get("required", [])
        missing = [k for k in required if k not in instance]
        if missing:
            raise SchemaError(path, f"missing required propert{'y' if len(missing) == 1 else 'ies'}: {missing}")

        props = schema.get("properties", {})
        for key, value in instance.items():
            if "propertyNames" in schema:
                _validate(key, schema["propertyNames"], root_schema, f"{path}, the name {key!r}", as_2020_12)
            if key in props:
                _validate(value, props[key], root_schema, f"{path}.{key}", as_2020_12)
            else:
                ap = schema.get("additionalProperties", True)
                if ap is False:
                    raise SchemaError(path, f"additional property {key!r} is not allowed")
                if isinstance(ap, dict):
                    _validate(value, ap, root_schema, f"{path}.{key}", as_2020_12)


TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")


def _is_type(instance: Any, t: str, as_2020_12: bool = False) -> bool:
    if t == "object":
        return isinstance(instance, dict)
    if t == "array":
        return isinstance(instance, list)
    if t == "string":
        return isinstance(instance, str)
    if t == "integer":
        if as_2020_12 and isinstance(instance, float):
            return instance.is_integer()  # 2020-12: a number whose fractional part is zero
        return isinstance(instance, int) and not isinstance(instance, bool)
    if t == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if t == "boolean":
        return isinstance(instance, bool)
    if t == "null":
        return instance is None
    raise SchemaError("$", f"unsupported schema type {t!r}")


# ------------------------------------------------------------------ the schema walk

# The keywords validate() implements, the annotations it may ignore, and the
# keys whose value is a map of NAMES to subschemas (not keywords).
SUPPORTED_KEYWORDS = {
    "type", "const", "enum", "pattern", "required", "properties", "propertyNames",
    "additionalProperties", "items", "minItems", "maxItems", "uniqueItems", "minLength", "maxLength",
    "minimum", "maximum", "exclusiveMinimum", "$ref", "oneOf", "$defs",
}
ANNOTATIONS = {"$schema", "$id", "title", "description", "format", "$comment", "examples", "default"}
REF = re.compile(r"#/\$defs/([A-Za-z0-9_-]+)")


def _is_count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_type_value(v: Any) -> bool:
    if isinstance(v, list):
        return bool(v) and all(one in TYPES for one in v) and len(set(v)) == len(v)
    return v in TYPES


# What each keyword's value must be; a value of another shape would be misread.
VALUE_SHAPES: dict[str, tuple[Any, str]] = {
    "type": (_is_type_value, f"one of {list(TYPES)} or a list of them"),
    "enum": (lambda v: isinstance(v, list) and bool(v), "a non-empty list"),
    "pattern": (lambda v: isinstance(v, str), "a string"),
    "required": (lambda v: isinstance(v, list) and all(isinstance(k, str) for k in v), "a list of strings"),
    "properties": (lambda v: isinstance(v, dict) and all(isinstance(s, dict) for s in v.values()),
                   "an object of schemas"),
    "$defs": (lambda v: isinstance(v, dict) and all(isinstance(s, dict) for s in v.values()), "an object of schemas"),
    "additionalProperties": (lambda v: isinstance(v, (bool, dict)), "a boolean or a schema"),
    "propertyNames": (lambda v: isinstance(v, dict), "one schema"),
    "items": (lambda v: isinstance(v, dict), "one schema"),
    "oneOf": (lambda v: isinstance(v, list) and bool(v) and all(isinstance(s, dict) for s in v),
              "a non-empty list of schemas"),
    "$ref": (lambda v: isinstance(v, str), "a string"),
    "uniqueItems": (lambda v: isinstance(v, bool), "a boolean"),
    "minItems": (_is_count, "a non-negative integer"),
    "maxItems": (_is_count, "a non-negative integer"),
    "minLength": (_is_count, "a non-negative integer"),
    "maxLength": (_is_count, "a non-negative integer"),
    "minimum": (_is_number, "a number"),
    "maximum": (_is_number, "a number"),
    "exclusiveMinimum": (_is_number, "a number"),
}


def unsupported_keywords(schema: Any, where: str = "#", root: Any = None) -> list[str]:
    """Everything in `schema` that validate() would ignore or misread, as
    '<json pointer>: <what>': a keyword outside the subset, a keyword whose
    value has the wrong shape, a pattern outside the ECMA-262 subset, a $ref or
    oneOf with a sibling that is not an annotation, and a $ref that is not
    #/$defs/<name> naming an entry of the root schema's $defs. A boolean
    additionalProperties is a value, not a subschema."""
    root = schema if root is None else root
    found: list[str] = []
    if not isinstance(schema, dict):
        return [f"{where}: a schema here is {type(schema).__name__}, not an object"]
    for applier in ("$ref", "oneOf"):
        if applier in schema:
            siblings = sorted(set(schema) - {applier, "$defs"} - ANNOTATIONS)
            if siblings:
                found.append(f"{where}: {siblings} beside {applier}, which this validator does not combine with it")
    for key, value in schema.items():
        if key not in SUPPORTED_KEYWORDS and key not in ANNOTATIONS:
            found.append(f"{where}: {key}")
            continue
        if key in VALUE_SHAPES:
            ok, shape = VALUE_SHAPES[key]
            if not ok(value):
                found.append(f"{where}: {key} is {value!r}, not {shape}")
                continue
        if key in ("$id", "$schema") and where != "#":
            found.append(f"{where}: {key} below the schema root, where it would start another resource for $ref")
        if key == "pattern":
            try:
                _compile(value)
            except (ValueError, re.error, Warning) as e:
                found.append(f"{where}: pattern {value!r} is outside the ECMA-262 subset this validator reads ({e})")
        elif key == "$ref":
            m = REF.fullmatch(value)
            if not m:
                found.append(f"{where}: $ref {value!r} is not #/$defs/<name>")
            elif m.group(1) not in (root.get("$defs") or {}):
                found.append(f"{where}: $ref {value!r} names no entry of the root schema's $defs")
        elif key in ("properties", "$defs"):
            for name, sub in value.items():
                found += unsupported_keywords(sub, f"{where}/{key}/{name}", root)
        elif key in ("items", "additionalProperties", "propertyNames") and isinstance(value, dict):
            found += unsupported_keywords(value, f"{where}/{key}", root)
        elif key == "oneOf":
            for i, sub in enumerate(value):
                found += unsupported_keywords(sub, f"{where}/oneOf/{i}", root)
    return found


def linked_component(root: Path, relpath: str) -> str | None:
    """The first of root/<relpath>'s path components below root, the last one
    included, that is a symbolic link, as a path relative to root; or None.
    A link anywhere on the way would let a read leave the tree."""
    here = root
    for part in Path(relpath).parts:
        here = here / part
        if here.is_symlink():
            return here.relative_to(root).as_posix()
    return None


def load_schema(name: str, root: Path = ROOT) -> dict[str, Any]:
    path = root / SCHEMA_RELDIR / name
    if path.is_symlink():
        raise SystemExit(f"schema_check.py: {name} is a symbolic link; a schema is a plain file in the tree")
    linked = linked_component(root, f"{SCHEMA_RELDIR}/{name}")
    if linked:
        raise SystemExit(f"schema_check.py: {linked} is a symbolic link on the way to {name}; every folder from the "
                         "repository root down is a plain folder")
    try:
        schema = read_json(path)
    except (OSError, ValueError) as e:
        raise SystemExit(f"schema_check.py: {name} cannot be read: {type(e).__name__}: {e}")
    bad = unsupported_keywords(schema)
    if bad:
        raise SystemExit(f"schema_check.py: {name} uses what this validator does not implement: {bad}")
    return schema


# ------------------------------------------------------------------ the fixtures


def validate_file(path: Path, schema: dict[str, Any], root: Path = ROOT) -> list[str]:
    where = _rel(path, root)
    try:
        instance = read_json(path)
    except (OSError, ValueError) as e:
        return [f"{where}: not JSON this script reads: {type(e).__name__}: {e}"]
    try:
        validate(instance, schema, schema)
    except SchemaError as e:
        return [f"{where}: {e.message} (at {e.path})"]
    return []


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _plain_files(folder: Path, what: str, root: Path, problems: list[str]) -> list[Path]:
    """Every file under `folder`, subfolders included. A missing or empty
    folder and a symbolic link are problems."""
    if folder.is_symlink():
        problems.append(f"{_rel(folder, root)}: is a symbolic link; a covered folder is a plain folder in the tree")
        return []
    if not folder.is_dir():
        problems.append(f"{_rel(folder, root)}: does not exist as a folder, so no {what} is checked")
        return []
    files: list[Path] = []
    for here, dirs, names in os.walk(folder):
        for name in sorted(dirs + names):
            p = Path(here) / name
            if p.is_symlink():
                problems.append(f"{_rel(p, root)}: a symbolic link; a fixture is a plain file or folder")
            elif name in names:
                files.append(p)
        dirs[:] = sorted(d for d in dirs if not (Path(here) / d).is_symlink())
    if not files:
        problems.append(f"{_rel(folder, root)}: holds no file, so no {what} is checked")
    return sorted(files)


def run_checks(root: Path = ROOT) -> tuple[list[str], dict[str, int]]:
    """(problems, files checked per kind) for the tree at `root`."""
    problems: list[str] = []
    counts = {kind: 0 for kind in KINDS}
    counts["exempt invalid-* locks lock3 refuses"] = 0
    counts["locks refused for a repeated key alone"] = 0

    def check(path: Path, schema: dict[str, Any], kind: str) -> None:
        problems.extend(validate_file(path, schema, root))
        counts[kind] += 1

    def no_rule(path: Path, rule: str) -> None:
        problems.append(f"{_rel(path, root)}: matches no rule of this check ({rule})")

    def document(path: Path) -> bool:
        if path.is_symlink():
            problems.append(f"{_rel(path, root)}: is a symbolic link; a checked document is a plain file in the tree")
            return False
        if not path.is_file():
            problems.append(f"{_rel(path, root)}: does not exist")
            return False
        return True

    for relpath in READ_RELPATHS:
        linked = linked_component(root, relpath)
        if linked:
            problems.append(f"{linked}: is a symbolic link on the way to {relpath}; every folder from the repository "
                            "root down, and what this check reads there, is plain")

    constants_path = root / CONSTANTS_RELPATH
    if document(constants_path):
        check(constants_path, load_schema("constants.schema.json", root), "constants")

    cases_schema = load_schema("cases.schema.json", root)
    http_schema = load_schema("http-script.schema.json", root)
    for corpus in (root / FIXTURES_RELDIR, root / FIXTURES_V2_RELDIR):
        cases_path = corpus / "cases.json"
        if document(cases_path):
            check(cases_path, cases_schema, "cases")
        for p in _plain_files(corpus / "http", "http script", root, problems):
            if p.name.endswith(".json"):
                check(p, http_schema, "http-script")
            else:
                no_rule(p, "an http script is a .json file")

    lock_schema = load_schema("lock3.schema.json", root)
    locks_dir = root / FIXTURES_RELDIR / "locks"
    for p in _plain_files(locks_dir, "lock", root, problems):
        parts = p.relative_to(locks_dir).parts
        if parts[0] not in ("inputs", "expected") or not p.name.endswith(".json"):
            no_rule(p, "a lock is a .json file under locks/inputs/ or locks/expected/")
        elif parts[0] == "inputs" and len(parts) == 2 and p.name in INVALID_LOCKS:
            # Deliberately not lock3-valid (see the module docstring), so held to
            # the opposite: strict JSON that lock3.schema.json refuses.
            try:
                validate(read_json(p), lock_schema, lock_schema)
            except (OSError, ValueError) as e:
                problems.append(f"{_rel(p, root)}: an exempt invalid-* lock that is not JSON this script reads: {e}")
            except SchemaError:
                counts["exempt invalid-* locks lock3 refuses"] += 1
            else:
                problems.append(f"{_rel(p, root)}: an exempt invalid-* lock that lock3.schema.json accepts, "
                                "so it no longer proves a refusal")
        elif parts[0] == "inputs" and len(parts) == 2 and p.name in REPEATED_KEY_LOCKS:
            try:
                read_json(p)
            except RepeatedKey:
                try:
                    validate(json.loads(p.read_text(encoding="utf-8")), lock_schema, lock_schema)
                except (OSError, ValueError, SchemaError) as e:
                    problems.append(f"{_rel(p, root)}: a repeated-key lock with another fault: {e}")
                else:
                    counts["locks refused for a repeated key alone"] += 1
            except (OSError, ValueError) as e:
                problems.append(f"{_rel(p, root)}: a repeated-key lock refused for another reason: {e}")
            else:
                problems.append(f"{_rel(p, root)}: a repeated-key lock that repeats no key")
        else:
            check(p, lock_schema, "lock3")
    if locks_dir.is_dir() and not locks_dir.is_symlink():
        for sub in ("inputs", "expected"):
            _plain_files(locks_dir / sub, f"lock in locks/{sub}/", root, problems)
        for name in sorted(INVALID_LOCKS | REPEATED_KEY_LOCKS):
            if not (locks_dir / "inputs" / name).is_file():
                problems.append(f"{_rel(locks_dir / 'inputs' / name, root)}: an exempt invalid-* lock is missing")

    verified_schema = load_schema("verified.schema.json", root)
    layouts_dir = root / FIXTURES_RELDIR / "layouts"
    if not layouts_dir.is_dir():
        problems.append(f"{_rel(layouts_dir, root)}: does not exist as a folder, so no verified record is checked")
        return problems, counts
    canonical = []
    for layout in sorted(layouts_dir.iterdir()):
        if layout.name in CANONICAL_LAYOUTS:
            canonical.append(layout)
        elif layout.name.lower().startswith(CANONICAL_LAYOUT):
            problems.append(f"{_rel(layout, root)}: named like a canonical-record layout, but not one of "
                            f"{sorted(CANONICAL_LAYOUTS)}")
    for name in sorted(CANONICAL_LAYOUTS - {layout.name for layout in canonical}):
        problems.append(f"{_rel(layouts_dir / name, root)}: a canonical-record layout is missing, so its record "
                        "is not checked")
    for layout in canonical:
        records = []
        unpacked = set()
        for p in _plain_files(layout, "verified record", root, problems):
            parts = p.relative_to(layout).parts
            if parts in (("oci-layout",), ("index.json",)):
                continue
            if len(parts) == 4 and parts[:2] == ("unpacked", "sha256") and HEX64.fullmatch(parts[2]):
                unpacked.add(parts[2])
                if parts[3] == "verified.json":
                    records.append(p)
                    continue
                if not parts[3].lower().endswith(".json"):
                    continue  # the unpacked library
            no_rule(p, "a canonical layout holds oci-layout, index.json and "
                       "unpacked/sha256/<hex>/{verified.json,<library>}")
        for hexdir in sorted(unpacked):
            if not (layout / "unpacked" / "sha256" / hexdir / "verified.json").is_file():
                problems.append(f"{_rel(layout / 'unpacked' / 'sha256' / hexdir, root)}: an unpacked library "
                                "without its verified.json")
        if not records:
            problems.append(f"{_rel(layout, root)}: a canonical-record layout carries no verified.json")
        for p in records:
            check(p, verified_schema, "verified")

    return problems, counts


# ------------------------------------------------------------------ selftest


def _copy_covered(dst: Path) -> None:
    """The folders run_checks reads, copied from the real tree into dst."""
    shutil.copytree(ROOT / SCHEMA_RELDIR, dst / SCHEMA_RELDIR)
    shutil.copy2(ROOT / CONSTANTS_RELPATH, dst / CONSTANTS_RELPATH)
    for rel in (FIXTURES_RELDIR, FIXTURES_V2_RELDIR):
        (dst / rel).mkdir(parents=True)
        shutil.copy2(ROOT / rel / "cases.json", dst / rel / "cases.json")
        shutil.copytree(ROOT / rel / "http", dst / rel / "http")
    shutil.copytree(ROOT / FIXTURES_RELDIR / "locks", dst / FIXTURES_RELDIR / "locks")
    for layout in sorted((ROOT / FIXTURES_RELDIR / "layouts").glob(f"{CANONICAL_LAYOUT}*")):
        shutil.copytree(layout, dst / FIXTURES_RELDIR / "layouts" / layout.name)


def _validate_refusals(doc: Any, schema: dict[str, Any]) -> list[str]:
    try:
        validate(doc, schema, schema)
    except SchemaError as e:
        return [str(e)]
    except Exception as e:  # noqa: BLE001 - a crash is the plant's failure, by its message
        return [f"validate crashed: {type(e).__name__}: {e}"]
    return []


def _load_refusals(text: str) -> list[str]:
    try:
        load_json(text)
    except ValueError as e:
        return [str(e)]
    return []


def _tree_refusals(base: Path, work: Path, plant: Any) -> list[str]:
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(base, work, symlinks=True)
    plant(work)
    try:
        problems, _ = run_checks(work)
    except SystemExit as e:
        return [str(e)]
    except Exception as e:  # noqa: BLE001 - a crash is this plant's failure, by its message
        return [f"run_checks crashed: {type(e).__name__}: {e}"]
    return problems


def selftest() -> int:
    failures: list[str] = []

    def expect(label: str, refusals: list[str], needle: str) -> None:
        hit = [r for r in refusals if needle in r]
        if hit:
            shown = hit[0] if len(hit[0]) <= 170 else f"{hit[0][:60]}…{hit[0][-100:]}"
            print(f"schema_check --selftest: refused {label}: {shown}")
        else:
            failures.append(f"{label} was not refused with {needle!r}; it said {refusals}")

    def accept(label: str, refusals: list[str]) -> None:
        if refusals:
            failures.append(f"{label} was refused: {refusals}")

    # 1. Documents against schemas, in memory. Each plant draws its own message.
    obj = {
        "type": "object",
        "additionalProperties": False,
        "required": ["schema", "id"],
        "properties": {"schema": {"const": 1}, "id": {"type": "string", "pattern": "^[a-z-]+$"}},
    }
    accept("a known-good document", _validate_refusals({"schema": 1, "id": "ok-case"}, obj))
    expect("a wrong const", _validate_refusals({"schema": 2, "id": "ok"}, obj), "expected const 1, got 2")
    expect("true for const 1", _validate_refusals(True, {"const": 1}), "expected const 1, got True")
    expect("1 for const true", _validate_refusals(1, {"const": True}), "expected const True, got 1")
    expect("a nested 1 for a nested const true",
           _validate_refusals([1, {"a": 1}], {"const": [1, {"a": True}]}), "expected const [1, {'a': True}]")
    expect("1.0 for const 1 (stricter than JSON Schema)", _validate_refusals(1.0, {"const": 1}), "expected const 1, got 1.0")
    expect("1.0 for enum [1]", _validate_refusals(1.0, {"enum": [1]}), "1.0 is not one of [1]")
    expect("true for type integer", _validate_refusals(True, {"type": "integer"}), "expected type 'integer', got bool")
    expect("true for type number", _validate_refusals(True, {"type": "number"}), "expected type 'number', got bool")
    expect("1.0 for type integer (stricter than JSON Schema)", _validate_refusals(1.0, {"type": "integer"}),
           "expected type 'integer', got float")
    expect("true for enum [1, 2]", _validate_refusals(True, {"enum": [1, 2]}), "True is not one of [1, 2]")
    expect("a wrong type", _validate_refusals("1", {"type": "integer"}), "expected type 'integer'")
    expect("an unknown type name", _validate_refusals(1, {"type": "decimal"}), "unsupported schema type 'decimal'")
    expect("a pattern violation", _validate_refusals({"schema": 1, "id": "Not Lowercase"}, obj),
           "'Not Lowercase' does not match pattern")
    expect("a final newline after a full match", _validate_refusals("ab\n", {"pattern": "^[a-f]{2}$"}),
           "'ab\\n' does not match pattern")
    expect("a line separator for .", _validate_refusals(" ", {"pattern": "^.$"}),
           "'\\u2028' does not match pattern")
    expect("a non-ASCII digit for \\d", _validate_refusals("٣", {"pattern": "^\\d$"}),
           "'٣' does not match pattern")
    expect("a short string", _validate_refusals("", {"minLength": 1}), "shorter than minLength 1")
    expect("a long string", _validate_refusals("ab", {"maxLength": 1}), "longer than maxLength 1")
    expect("a number under minimum", _validate_refusals(-1, {"minimum": 0}), "-1 < minimum 0")
    expect("a number over maximum", _validate_refusals(2, {"maximum": 1}), "2 > maximum 1")
    expect("a number at exclusiveMinimum", _validate_refusals(0, {"exclusiveMinimum": 0}), "0 <= exclusiveMinimum 0")
    expect("too few items", _validate_refusals([], {"minItems": 1}), "minItems is 1")
    expect("too many items", _validate_refusals([1, 2], {"maxItems": 1}), "maxItems is 1")
    expect("1 and 1.0 as items", _validate_refusals([1, 1.0], {"uniqueItems": True}), "items are not unique")
    expect("a repeated object item", _validate_refusals([{"a": 1}, {"a": 1}], {"uniqueItems": True}),
           "items are not unique")
    accept("1 and true as unique items", _validate_refusals([1, True], {"uniqueItems": True}))
    expect("an item against items", _validate_refusals([1, "x"], {"items": {"type": "integer"}}),
           "$[1]: expected type 'integer'")
    expect("a missing required property", _validate_refusals({"schema": 1}, obj), "missing required property: ['id']")
    expect("an additional property", _validate_refusals({"schema": 1, "id": "ok", "extra": 1}, obj),
           "additional property 'extra' is not allowed")
    expect("an additional property against its schema",
           _validate_refusals({"x": "s"}, {"additionalProperties": {"type": "integer"}}), "$.x: expected type 'integer'")
    one_of = {"oneOf": [{"type": "string"}, {"type": "integer"}]}
    accept("a value matching one oneOf branch", _validate_refusals(1, one_of))
    expect("a value matching no oneOf branch", _validate_refusals(1.5, one_of), "matched 0 of 2 oneOf branches")
    expect("a value matching two oneOf branches",
           _validate_refusals(1, {"oneOf": [{"type": "integer"}, {"minimum": 0}]}), "matched 2 of 2 oneOf branches")
    with_ref = {"$defs": {"leaf": {"enum": ["a", "b"]}}, "items": {"$ref": "#/$defs/leaf"}}
    accept("items through a $ref", _validate_refusals(["a", "b"], with_ref))
    expect("an item refused through a $ref", _validate_refusals(["c"], with_ref), "'c' is not one of ['a', 'b']")
    expect("a $ref that does not resolve", _validate_refusals(1, {"$ref": "#/$defs/none"}), "does not resolve")
    expect("a $ref that is not local", _validate_refusals(1, {"$ref": "other.json#/x"}), "only local #/... refs")
    expect("a pattern outside the subset, met while validating", _validate_refusals("a", {"pattern": "a++"}),
           "$: pattern 'a++' is outside the ECMA-262 subset this validator reads (a quantifier after a quantifier)")
    expect("a keyword beside $ref, applied", _validate_refusals({}, {"$defs": {"p": {}}, "$ref": "#/$defs/p", "required": ["x"]}),
           "missing required property: ['x']")
    expect("a keyword beside oneOf, applied", _validate_refusals({}, {"oneOf": [{}], "required": ["x"]}),
           "missing required property: ['x']")
    expect("a non-ASCII digit for [\\d]", _validate_refusals("\u0663", {"pattern": "^[\\d]$"}),
           "'\u0663' does not match pattern")
    # Arrays compare item by item AND by length, in const and in enum, both ways.
    expect("a const array with an extra item", _validate_refusals([1, 2, 3], {"const": [1, 2]}),
           "expected const [1, 2], got [1, 2, 3]")
    expect("a const array one item short", _validate_refusals([1, 2], {"const": [1, 2, 3]}),
           "expected const [1, 2, 3], got [1, 2]")
    expect("an enum array with an extra item", _validate_refusals([1, 2, 3], {"enum": [[1, 2]]}),
           "[1, 2, 3] is not one of [[1, 2]]")
    expect("an extra item inside a const object", _validate_refusals({"a": [1, 1]}, {"const": {"a": [1]}}),
           "expected const {'a': [1]}")
    # oneOf counts its branches as 2020-12 reads them: a stricter read of one
    # branch must not leave a value two branches match there matching one.
    expect("150.0 that an integer branch and a number branch both match under 2020-12",
           _validate_refusals(150.0, {"oneOf": [{"type": "integer", "minimum": 100, "maximum": 599},
                                                {"type": "number", "minimum": 100, "maximum": 199}]}),
           "matched 2 of 2 oneOf branches, as JSON Schema 2020-12 reads them")
    expect("1.0 that const 1 and a number branch both match under 2020-12",
           _validate_refusals(1.0, {"oneOf": [{"const": 1}, {"type": "number"}]}), "matched 2 of 2 oneOf branches")
    expect("1.0 that enum [1] and a number branch both match under 2020-12",
           _validate_refusals(1.0, {"oneOf": [{"enum": [1, "x"]}, {"type": "number"}]}), "matched 2 of 2 oneOf branches")
    expect("1.0 under a nested oneOf that 2020-12 refuses",
           _validate_refusals(1.0, {"oneOf": [{"oneOf": [{"type": "integer"}, {"type": "number"}]}, {"type": "string"}]}),
           "matched 0 of 2 oneOf branches")
    expect("1.0 for the one integer branch 2020-12 matches",
           _validate_refusals(1.0, {"oneOf": [{"type": "integer"}, {"type": "string"}]}),
           "oneOf branch 0, the one JSON Schema 2020-12 matches, fails this validator's stricter read: expected type "
           "'integer', got float")
    accept("an integer for the one integer branch", _validate_refusals(7, {"oneOf": [{"type": "integer"}, {"type": "string"}]}))
    # ... and 2020-12's reads reach every subschema a branch applies.
    expect("[1.0] that both items branches match under 2020-12",
           _validate_refusals([1.0], {"oneOf": [{"items": {"type": "integer"}}, {"items": {"type": "number"}}]}),
           "matched 2 of 2 oneOf branches")
    expect("{a: 1.0} that both properties branches match under 2020-12",
           _validate_refusals({"a": 1.0}, {"oneOf": [{"properties": {"a": {"type": "integer"}}},
                                                     {"properties": {"a": {"type": "number"}}}]}),
           "matched 2 of 2 oneOf branches")
    expect("{a: 1.0} that both additionalProperties branches match under 2020-12",
           _validate_refusals({"a": 1.0}, {"oneOf": [{"additionalProperties": {"type": "integer"}},
                                                     {"additionalProperties": {"type": "number"}}]}),
           "matched 2 of 2 oneOf branches")
    expect("1.0 that a $ref branch and a number branch both match under 2020-12",
           _validate_refusals(1.0, {"$defs": {"i": {"type": "integer"}},
                                    "oneOf": [{"$ref": "#/$defs/i"}, {"type": "number"}]}),
           "matched 2 of 2 oneOf branches")

    # 2. Reading JSON strictly.
    expect("NaN", _load_refusals('{"a": NaN}'), "NaN is not a JSON number")
    expect("Infinity", _load_refusals('{"a": Infinity}'), "Infinity is not a JSON number")
    expect("-Infinity", _load_refusals('{"a": -Infinity}'), "-Infinity is not a JSON number")
    expect("a number that overflows", _load_refusals('{"a": 1e400}'), "the number 1e400 is not finite")
    expect("a duplicate key", _load_refusals('{"a": 1, "a": 2}'), "the key 'a' appears twice")
    expect("an integer of 401 digits", _load_refusals('{"a": 1' + "0" * 400 + "}"), "(401 digits) is outside ±(2^53 - 1)")
    expect("2^53", _load_refusals(f'{{"a": {2**53}}}'), f"the integer {2**53} is outside")
    expect("-2^53", _load_refusals(f'{{"a": {-2**53}}}'), f"the integer {-2**53} is outside")
    accept("2^53 - 1", _load_refusals(f'{{"a": {2**53 - 1}, "b": {-(2**53 - 1)}}}'))
    expect("a raw tab inside a string", _load_refusals('{"a": "x\ty"}'), "Invalid control character")
    expect("a byte order mark", _load_refusals('\ufeff{"a": 1}'), "Unexpected UTF-8 BOM")
    expect("a lone high surrogate in a value", _load_refusals('{"a": "x\\ud800"}'), "U+D800, a lone surrogate")
    expect("a lone low surrogate in a key", _load_refusals('{"\\udfff": 1}'), "U+DFFF, a lone surrogate")
    expect("a lone surrogate in an array item", _load_refusals('[1, ["\\udbff"]]'), "U+DBFF, a lone surrogate")
    accept("a surrogate pair, one code point", _load_refusals('["\\ud83d\\ude00"]'))
    for what, pattern, text in [
        ("\\w and é", "^\\w$", "é"), ("[\\w] and é", "^[\\w]$", "é"),
        ("\\d and an Arabic-Indic digit", "^\\d$", "\u0663"),
    ]:
        expect(f"{what}, read as ECMA-262 does", _validate_refusals(text, {"pattern": pattern}), "does not match pattern")
    for what, pattern, text in [
        ("\\W and é", "^\\W$", "é"), ("\\D and an Arabic-Indic digit", "^\\D$", "\u0663"),
        ("[^\\w] and é", "^[^\\w]$", "é"),
        ("an unanchored pattern, searched", "ab", "x-ab"), ("& ~ | doubled in a class", "^[&&~~||]+$", "&&~~||"),
        ("[ in a class", "^[a[]+$", "a["),
    ]:
        accept(f"{what}, read as ECMA-262 does", _validate_refusals(text, {"pattern": pattern}))

    # 3. The schema walk: whatever validate() would ignore or misread is found.
    def walk(schema: Any) -> list[str]:
        return unsupported_keywords(schema)

    expect("an unknown keyword at the root", walk({"minProperties": 1}), "#: minProperties")
    expect("an unknown keyword under properties", walk({"properties": {"x": {"multipleOf": 2}}}),
           "#/properties/x: multipleOf")
    expect("an unknown keyword under $defs", walk({"$defs": {"d": {"not": {}}}}), "#/$defs/d: not")
    expect("an unknown keyword under items", walk({"items": {"contains": {}}}), "#/items: contains")
    expect("a name that propertyNames refuses",
           _validate_refusals({"x": 1, "y\n": 2}, {"propertyNames": {"pattern": "^[a-z]$"}}), "the name 'y\\n'")
    expect("an unknown keyword under propertyNames", walk({"propertyNames": {"minProperties": 1}}),
           "#/propertyNames: minProperties")
    expect("an unknown keyword under additionalProperties", walk({"additionalProperties": {"minProperties": 1}}),
           "#/additionalProperties: minProperties")
    expect("an unknown keyword under oneOf", walk({"oneOf": [{"dependentRequired": {}}]}),
           "#/oneOf/0: dependentRequired")
    accept("a property NAMED like a keyword", walk({"properties": {"multipleOf": {"type": "string"}}}))
    expect("a sibling beside $ref", walk({"$defs": {"p": {}}, "properties": {"x": {"$ref": "#/$defs/p", "required": ["y"]}}}),
           "['required'] beside $ref")
    expect("a sibling beside oneOf", walk({"oneOf": [{"type": "string"}], "required": ["y"]}), "['required'] beside oneOf")
    accept("annotations beside $ref and oneOf",
           walk({"$defs": {"p": {}}, "oneOf": [{"$ref": "#/$defs/p", "description": "d"}], "title": "t"}))
    expect("a $ref into an annotation", walk({"default": {}, "properties": {"x": {"$ref": "#/default"}}}),
           "$ref '#/default' is not #/$defs/<name>")
    expect("a $ref to a missing $defs entry", walk({"properties": {"x": {"$ref": "#/$defs/none"}}}),
           "$ref '#/$defs/none' names no entry")
    expect("a pattern outside the ECMA-262 subset", walk({"pattern": "^\\s+$"}), "is outside the ECMA-262 subset")
    expect("a pattern with a Python-only group", walk({"pattern": "(?P<x>a)"}), "is outside the ECMA-262 subset")
    expect("an enum that is a string", walk({"enum": "abc"}), "enum is 'abc', not a non-empty list")
    expect("additionalProperties as a string", walk({"additionalProperties": "false"}),
           "additionalProperties is 'false', not a boolean or a schema")
    expect("items as a list", walk({"items": [{"type": "string"}]}), "items is [{'type': 'string'}], not one schema")
    expect("an unknown type name in a schema", walk({"type": "decimal"}), "type is 'decimal', not one of")
    expect("a subschema that is not an object", walk({"properties": {"x": True}}), "properties is {'x': True}, not an object")
    expect("a schema document that is not an object", walk([1]), "#: a schema here is list, not an object")
    wrong_shapes = {
        "type": "decimal", "enum": "abc", "pattern": 5, "required": "id", "properties": [], "$defs": {"x": 1},
        "additionalProperties": "false", "propertyNames": [], "items": [], "oneOf": [], "$ref": 5, "uniqueItems": "true", "minItems": -1,
        "maxItems": 1.5, "minLength": True, "maxLength": "1", "minimum": "0", "maximum": None, "exclusiveMinimum": False,
    }
    if set(wrong_shapes) != set(VALUE_SHAPES):
        failures.append(f"the wrong-shape plants cover {sorted(wrong_shapes)}, not every shape {sorted(VALUE_SHAPES)}")
    for key, value in wrong_shapes.items():
        expect(f"{key} of the wrong shape", walk({key: value}), f"#: {key} is {value!r}, not ")
    expect("$id below the root", walk({"properties": {"x": {"$id": "https://example.invalid/x"}}}),
           "#/properties/x: $id below the schema root")
    expect("$schema below the root", walk({"$defs": {"x": {"$schema": "https://example.invalid/s"}}}),
           "#/$defs/x: $schema below the schema root")
    accept("$id and $schema at the root", walk({"$id": "https://example.invalid/r", "$schema": "https://example.invalid/s"}))
    expect("an empty type list", walk({"type": []}), "#: type is [], not one of")
    expect("a type list that repeats", walk({"type": ["string", "string"]}), "#: type is ['string', 'string'], not one of")
    expect("an empty enum", walk({"enum": []}), "#: enum is [], not a non-empty list")
    for bad, why in [
        ("[\\w-~]", "a - after a class escape in a character class"),
        ("[!-\\w]", "a - before a class escape in a character class"),
        ("[a-z-]++", "a quantifier after a quantifier"), ("a{16}+", "a quantifier after a quantifier"),
        ("a+??", "a quantifier after a quantifier"), ("*a", "a quantifier with nothing to repeat"),
        ("a|{2}", "a quantifier with nothing to repeat"),
        ("a\\", "a trailing backslash"), ("[a\\", "a trailing backslash in a character class"), ("[]a", "an empty character class"),
        ("[a", "an unterminated character class"), ("[a--b]", "-- in a character class"),
        ("a{,2}", "a { that is not a quantifier"), ("a}", "a lone }"), ("a]", "a lone ]"),
        ("[\\s]", "the escape \\s in a character class"), ("(?=a)", "a group that starts (? other than (?:"),
        ("\\b", "the escape \\b"),
    ]:
        expect(f"the pattern {bad!r}", walk({"pattern": bad}), f"is outside the ECMA-262 subset this validator reads ({why})")

    # 4. The fixture folders, in a temporary copy of what run_checks reads.
    with tempfile.TemporaryDirectory(prefix="schema-check-selftest-") as tmp:
        base = Path(tmp) / "base"
        work = Path(tmp) / "work"
        _copy_covered(base)
        problems, counts = run_checks(base)
        if problems or not all(counts[kind] for kind in KINDS):
            print(f"schema_check --selftest: FAIL — a copy of the real fixtures does not pass: {problems} {counts}",
                  file=sys.stderr)
            return 1
        print(f"schema_check --selftest: a copy of the real fixtures passes ({_counts_line(counts)})")

        v1, v2 = FIXTURES_RELDIR, FIXTURES_V2_RELDIR
        lock = f"{v1}/locks/expected/update-re-resolves.json"
        canonical = f"{v1}/layouts/{CANONICAL_LAYOUT}"

        def first_http(d: Path, rel: str = v1) -> Path:
            return sorted((d / rel / "http").glob("*.json"))[0]

        def rewrite(rel: str, edit: Any) -> Any:
            def plant(d: Path) -> None:
                p = d / rel
                text = p.read_text(encoding="utf-8")
                new = edit(text)
                if new == text:
                    raise SystemExit(f"schema_check --selftest: a plant changed nothing in {rel}")
                p.write_text(new, encoding="utf-8")
            return plant

        def remove(rel: str) -> Any:
            return lambda d: shutil.rmtree(d / rel)

        def empty(rel: str) -> Any:
            def plant(d: Path) -> None:
                shutil.rmtree(d / rel)
                (d / rel).mkdir()
            return plant

        def nested_broken_http(d: Path) -> None:
            src = first_http(d)
            (src.parent / "nested").mkdir()
            (src.parent / "nested" / src.name).write_text(
                src.read_text(encoding="utf-8").replace('"schema": 1', '"schema": 99', 1), encoding="utf-8")
            src.unlink()

        def http_upper_suffix(d: Path) -> None:
            src = first_http(d)
            src.rename(src.with_name(src.stem + ".JSON"))

        def http_symlink(d: Path) -> None:
            src = first_http(d, v2)
            (src.parent / "linked.json").symlink_to(src)

        def stray_in_locks(d: Path) -> None:
            shutil.copy2(d / lock, d / v1 / "locks" / "stray.json")

        def invalid_in_expected(d: Path) -> None:
            shutil.copy2(d / v1 / "locks" / "inputs" / "invalid-schema-2.json",
                         d / v1 / "locks" / "expected" / "invalid-schema-2.json")

        def misspelled_layout(d: Path) -> None:
            (d / canonical).rename(d / f"{v1}/layouts/Cache-Record-Canonical")

        def lock_renamed_invalid(d: Path) -> None:
            src = d / v1 / "locks/inputs/frozen-warm.json"
            data = load_json(src.read_text(encoding="utf-8"))
            data["schema"] = 99
            src.with_name("invalid-frozen-warm.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            src.unlink()

        def linked(rel: str) -> Any:
            def plant(d: Path) -> None:
                target = d.parent / ("linked-" + Path(rel).name)
                if target.is_dir():
                    shutil.rmtree(target)  # an earlier plant's, in the same temporary folder
                if (d / rel).is_dir():
                    shutil.copytree(d / rel, target)
                    shutil.rmtree(d / rel)
                else:
                    shutil.copy2(d / rel, target)
                    (d / rel).unlink()
                (d / rel).symlink_to(target)
            return plant

        def only_misspelled(d: Path) -> None:
            for layout in sorted((d / v1 / "layouts").iterdir()):
                layout.rename(layout.with_name(layout.name.upper()))

        def stray_record(d: Path) -> None:
            record = sorted((d / canonical).glob("unpacked/sha256/*/verified.json"))[0]
            record.rename(record.with_name("VERIFIED.JSON"))

        def a_record(d: Path) -> Path:
            return sorted((d / canonical).glob("unpacked/sha256/*/verified.json"))[0]

        def json_beside_record(d: Path) -> None:
            shutil.copy2(a_record(d), a_record(d).with_name("extra.json"))

        def record_moved(parts: tuple[str, ...]) -> Any:
            def plant(d: Path) -> None:
                record = a_record(d)
                dst = d / canonical / Path(*parts)
                dst.parent.mkdir(parents=True)
                record.rename(dst)
                shutil.rmtree(record.parent)
            return plant

        def no_unpacked(d: Path) -> None:
            shutil.rmtree(d / canonical / "unpacked")

        def lock_renamed(src: str, dst: str) -> Any:
            def plant(d: Path) -> None:
                (d / v1 / "locks" / dst).parent.mkdir(parents=True, exist_ok=True)
                (d / v1 / "locks" / src).rename(d / v1 / "locks" / dst)
            return plant

        def record_removed_beside_library(d: Path) -> None:
            records = sorted((d / canonical).glob("unpacked/sha256/*/verified.json"))
            new = d / canonical / "unpacked" / "sha256" / ("0" * 64)
            new.mkdir()
            shutil.copy2(sorted(records[0].parent.glob("lib*"))[0], new / "libchtypes.so")

        def schema_duplicate_key(d: Path) -> None:
            p = d / SCHEMA_RELDIR / "lock3.schema.json"
            text = p.read_text(encoding="utf-8")
            p.write_text(text.replace('"type": "object",', '"type": "array", "type": "object",', 1), encoding="utf-8")

        def raw_edit(rel: str, edit: Any) -> Any:
            def plant(d: Path) -> None:
                p = d / rel
                raw = p.read_bytes()
                new = edit(raw)
                if new == raw:
                    raise SystemExit(f"schema_check --selftest: a plant changed nothing in {rel}")
                p.write_bytes(new)
            return plant

        http_one = f"{v1}/http/{first_http(base).name}"

        def schema_unknown_keyword(d: Path) -> None:
            p = d / SCHEMA_RELDIR / "verified.schema.json"
            schema = load_json(p.read_text(encoding="utf-8"))
            schema["properties"]["library_bytes"]["multipleOf"] = 2
            p.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")

        for label, plant, needle, where in [
            ("constants.json removed", lambda d: (d / CONSTANTS_RELPATH).unlink(), "does not exist", CONSTANTS_RELPATH),
            ("constants.json with schema 2", rewrite(CONSTANTS_RELPATH, lambda t: t.replace('"schema": 1', '"schema": 2', 1)),
             "expected const 1, got 2", CONSTANTS_RELPATH),
            ("constants.json with schema true",
             rewrite(CONSTANTS_RELPATH, lambda t: t.replace('"schema": 1', '"schema": true', 1)),
             "expected const 1, got True", CONSTANTS_RELPATH),
            ("constants.json with a duplicate key",
             rewrite(CONSTANTS_RELPATH, lambda t: t.replace('"schema": 1', '"schema": 2, "schema": 1', 1)),
             "the key 'schema' appears twice", CONSTANTS_RELPATH),
            ("constants.json with NaN",
             rewrite(CONSTANTS_RELPATH, lambda t: re.sub(r'("first_wait_s": )[0-9.]+', r"\1NaN", t, count=1)),
             "NaN is not a JSON number", CONSTANTS_RELPATH),
            ("a lock digest with a final newline",
             rewrite(lock, lambda t: re.sub(r'("manifest": "sha256:[0-9a-f]{64})"', r'\1\\n"', t, count=1)),
             "does not match pattern '^sha256:[0-9a-f]{64}$'", lock),
            ("a lock request that is no tag",
             rewrite(lock, lambda t: re.sub(r'("requests": \{\s*")', r"\1../", t, count=1)), "the name '../", lock),
            ("cases.json removed", lambda d: (d / v2 / "cases.json").unlink(), "does not exist", f"{v2}/cases.json"),
            ("the http folder removed", remove(f"{v1}/http"), "does not exist as a folder", f"{v1}/http"),
            ("the generation-2 http folder emptied", empty(f"{v2}/http"), "holds no file", f"{v2}/http"),
            ("a broken http script in a subfolder", nested_broken_http, "expected const 1, got 99", "/http/nested/"),
            ("an http script saved as .JSON", http_upper_suffix, "matches no rule", ".JSON"),
            ("a symbolic link among the http scripts", http_symlink, "a symbolic link", f"{v2}/http/linked.json"),
            ("the locks folder removed", remove(f"{v1}/locks"), "does not exist as a folder", f"{v1}/locks"),
            ("locks/expected emptied", empty(f"{v1}/locks/expected"), "holds no file", f"{v1}/locks/expected"),
            ("a lock outside inputs/ and expected/", stray_in_locks, "matches no rule", f"{v1}/locks/stray.json"),
            ("an invalid-* lock in expected/", invalid_in_expected, "missing required properties",
             f"{v1}/locks/expected/invalid-schema-2.json"),
            ("the layouts folder removed", remove(f"{v1}/layouts"), "does not exist as a folder", f"{v1}/layouts"),
            ("a canonical layout renamed in another case", misspelled_layout, "named like a canonical-record layout",
             "Cache-Record-Canonical"),
            ("a third layout named like a canonical one",
             lambda d: shutil.copytree(d / canonical, d / f"{v1}/layouts/{CANONICAL_LAYOUT}-extra"),
             "named like a canonical-record layout, but not one of", f"{CANONICAL_LAYOUT}-extra"),
            ("no canonical layout left", only_misspelled, "a canonical-record layout is missing", f"{v1}/layouts/"),
            ("a canonical layout renamed out of the prefix",
             lambda d: (d / canonical).rename(d / f"{v1}/layouts/cache-record-renamed"),
             "a canonical-record layout is missing", canonical),
            ("a real lock renamed into the exemption, broken", lock_renamed_invalid, "expected const 3, got 99",
             f"{v1}/locks/inputs/invalid-frozen-warm.json"),
            ("an exempt lock that is not JSON", rewrite(f"{v1}/locks/inputs/invalid-abi-2.json", lambda t: "not json {"),
             "an exempt invalid-* lock that is not JSON", "invalid-abi-2.json"),
            ("an exempt lock that lock3 accepts",
             lambda d: shutil.copy2(d / v1 / "locks/inputs/frozen-warm.json", d / v1 / "locks/inputs/invalid-schema-2.json"),
             "lock3.schema.json accepts", "invalid-schema-2.json"),
            ("an exempt lock missing", lambda d: (d / v1 / "locks/inputs/invalid-abi-2.json").unlink(),
             "an exempt invalid-* lock is missing", "invalid-abi-2.json"),
            ("constants.json a symbolic link", linked(CONSTANTS_RELPATH), "is a symbolic link; a checked document", CONSTANTS_RELPATH),
            ("cases.json a symbolic link", linked(f"{v2}/cases.json"), "is a symbolic link; a checked document", f"{v2}/cases.json"),
            ("a schema a symbolic link", linked(f"{SCHEMA_RELDIR}/lock3.schema.json"), "lock3.schema.json is a symbolic link",
             "lock3.schema.json"),
            ("a covered folder a symbolic link", linked(f"{v1}/http"), "is a symbolic link; a covered folder", f"{v1}/http"),
            ("a record saved as VERIFIED.JSON", stray_record, "matches no rule", "VERIFIED.JSON"),
            ("an unpacked library without its record", record_removed_beside_library, "without its verified.json",
             "0" * 64),
            ("a schema with a duplicate key", schema_duplicate_key, "the key 'type' appears twice", "lock3.schema.json"),
            ("a schema with an unknown keyword", schema_unknown_keyword, "multipleOf", "verified.schema.json"),
            ("cases.json with schema 2", rewrite(f"{v1}/cases.json", lambda t: t.replace('"schema": 1', '"schema": 2', 1)),
             "expected const 1, got 2", f"{v1}/cases.json"),
            ("a lock input with schema 2",
             rewrite(f"{v1}/locks/inputs/frozen-warm.json", lambda t: t.replace('"schema": 3', '"schema": 2', 1)),
             "expected const 3, got 2", f"{v1}/locks/inputs/frozen-warm.json"),
            ("a lock saved as .JSON", lock_renamed("expected/update-re-resolves.json", "expected/update-re-resolves.JSON"),
             "matches no rule", "update-re-resolves.JSON"),
            ("a lock in a third locks/ folder", lock_renamed("expected/update-re-resolves.json", "other/update-re-resolves.json"),
             "matches no rule", f"{v1}/locks/other/"),
            ("an invalid-* lock one folder down in inputs/",
             lock_renamed("inputs/invalid-schema-2.json", "inputs/sub/invalid-schema-2.json"),
             "missing required properties", f"{v1}/locks/inputs/sub/invalid-schema-2.json"),
            ("a record with schema 2",
             lambda d: a_record(d).write_text(a_record(d).read_text(encoding="utf-8").replace('"schema": 1', '"schema": 2', 1),
                                              encoding="utf-8"),
             "expected const 1, got 2", "/verified.json"),
            ("a .json file beside a record", json_beside_record, "matches no rule", "/extra.json"),
            ("a record at a canonical layout's top", lambda d: shutil.copy2(a_record(d), d / canonical / "verified.json"),
             "matches no rule", f"{canonical}/verified.json"),
            ("a record under a folder that is not a sha256", record_moved(("unpacked", "sha256", "x" * 64, "verified.json")),
             "matches no rule", "x" * 64),
            ("a record outside unpacked/sha256/", record_moved(("unpacked", "sha512", "0" * 64, "verified.json")),
             "matches no rule", "unpacked/sha512/"),
            ("a record one folder down", record_moved(("unpacked", "sha256", "0" * 64, "sub", "verified.json")),
             "matches no rule", "/sub/verified.json"),
            ("a canonical layout with nothing unpacked", no_unpacked, "carries no verified.json", canonical),
            ("an http script with a byte order mark", raw_edit(http_one, lambda b: b"\xef\xbb\xbf" + b),
             "Unexpected UTF-8 BOM", http_one),
            ("an http script with a byte that is not UTF-8", raw_edit(http_one, lambda b: b.replace(b'"', b'"\xff', 1)),
             "UnicodeDecodeError", http_one),
            ("an http script with a raw tab in a string",
             raw_edit(http_one, lambda b: b.replace(b'"schema": 1', b'"schema": 1, "x\ty": 1', 1)),
             "Invalid control character", http_one),
            ("an http script with a lone surrogate",
             raw_edit(http_one, lambda b: b.replace(b'"schema": 1', b'"schema": 1, "\\ud800": 1', 1)),
             "a lone surrogate", http_one),
            ("a schema with a byte order mark",
             raw_edit(f"{SCHEMA_RELDIR}/lock3.schema.json", lambda b: b"\xef\xbb\xbf" + b),
             "Unexpected UTF-8 BOM", "lock3.schema.json"),
            ("a schema with a byte that is not UTF-8",
             raw_edit(f"{SCHEMA_RELDIR}/lock3.schema.json", lambda b: b.replace(b'"', b'"\xc3', 1)),
             "UnicodeDecodeError", "lock3.schema.json"),
            ("a lock with a lone surrogate",
             rewrite(lock, lambda t: t.replace('"schema": 3', '"schema": 3, "\\udc00": 1', 1)), "a lone surrogate", lock),
            ("the schema folder a symbolic link", linked(SCHEMA_RELDIR),
             "spec/fetch-v1/schema is a symbolic link on the way to", "constants.schema.json"),
            ("spec/ a symbolic link", linked("spec"), "spec is a symbolic link on the way to", "constants.schema.json"),
            ("tests/fixtures a symbolic link", linked("tests/fixtures"), "is a symbolic link on the way to",
             "tests/fixtures: "),
            ("the layouts folder a symbolic link", linked(f"{v1}/layouts"),
             f"is a symbolic link on the way to {v1}/layouts", f"{v1}/layouts: "),
            ("the generation-2 corpus a symbolic link", linked(v2), f"is a symbolic link on the way to {v2}/cases.json",
             f"{v2}: "),
        ]:
            refusals = _tree_refusals(base, work, plant)
            expect(label, [r for r in refusals if where in r], needle)

        # 5. The script itself, run as CI runs it, on a copy with the script
        # beside the fixtures: a clean copy exits 0 with its ok line, and a
        # planted fault exits non-zero with the verdict line and the fault.
        run_dir = Path(tmp) / "run"
        for label, plant, want_rc, lines in [
            ("a clean copy, run as a script", lambda d: None, 0,
             ["schema_check.py: every checked fixture matches its schema ("]),
            ("constants.json with schema 2, run as a script",
             rewrite(CONSTANTS_RELPATH, lambda t: t.replace('"schema": 1', '"schema": 2', 1)), 1,
             ["schema_check.py: fixtures do not match their schemas:", "expected const 1, got 2"]),
            ("an http script with a lone surrogate, run as a script",
             raw_edit(http_one, lambda b: b.replace(b'"schema": 1', b'"schema": 1, "\\ud800": 1', 1)), 1,
             ["schema_check.py: fixtures do not match their schemas:", "a lone surrogate"]),
            ("the schema folder a symbolic link, run as a script", linked(SCHEMA_RELDIR), 1,
             ["schema_check.py: spec/fetch-v1/schema is a symbolic link on the way to"]),
        ]:
            if run_dir.exists():
                shutil.rmtree(run_dir)
            shutil.copytree(base, run_dir, symlinks=True)
            (run_dir / "scripts" / "fetch-v1").mkdir(parents=True)
            shutil.copy2(Path(__file__), run_dir / "scripts" / "fetch-v1" / "schema_check.py")
            plant(run_dir)
            r = subprocess.run([sys.executable, "-I", str(run_dir / "scripts" / "fetch-v1" / "schema_check.py")],
                               capture_output=True, text=True, cwd=run_dir, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
            said = (r.stdout + r.stderr).splitlines()
            missing = [want for want in lines if not any(want in line for line in said)]
            if r.returncode != want_rc or missing:
                failures.append(f"{label}: exited {r.returncode}, not {want_rc}, or did not say {missing}: {said[-4:]}")
            else:
                print(f"schema_check --selftest: {label} exited {r.returncode} and said: {lines[-1]}")

    if failures:
        for f in failures:
            print(f"schema_check --selftest: FAIL — {f}", file=sys.stderr)
        print(f"schema_check --selftest: FAIL, {len(failures)} plant(s) not refused as required", file=sys.stderr)
        return 1
    print("schema_check --selftest: OK, every plant was refused with its own message, the real fixtures pass, and "
          "the script exits non-zero with its verdict on a planted fault")
    return 0


def _counts_line(counts: dict[str, int]) -> str:
    return ", ".join(f"{kind} {n}" for kind, n in counts.items())


def main() -> int:
    argv = sys.argv[1:]
    if argv == ["--selftest"]:
        return selftest()
    if argv:
        print(f"schema_check.py: unknown arguments: {argv}", file=sys.stderr)
        return 2

    problems, counts = run_checks()
    if problems:
        print("schema_check.py: fixtures do not match their schemas:", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 1
    print(f"schema_check.py: every checked fixture matches its schema ({_counts_line(counts)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
