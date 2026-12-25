"""What a message may hold of what a server sent (docs/guides/fetch-v1.md §8,
"What an error may print"), and an object that holds a call's options, when it is
printed ("What a printed object shows").

A value no signature vouches for is named by its length and hash, unless it has
one of the few forms that can be printed. A signed one is printed when it has its
field's form, and named by its kind otherwise. The config blob's values have the
rule of §4 (`printable_value`), and a 410's the one of §2 (`_retired.sanitize`).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import fields

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._checked import NOT_SHOWN, is_digest, printable_address

__all__ = [
    "clipped",
    "is_digest",
    "json_kind",
    "length_and_hash",
    "options_repr",
    "printable_digest",
    "printable_value",
    "signed_value",
]

_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){3}")
_BUILD = re.compile(r"[0-9]{8}\.[0-9]{6}")
_FINGERPRINT = re.compile(r"(?:sha256:)?[0-9a-f]{64}")
_HEX = re.compile(r"[0-9a-f]{64}")
_BARE = re.compile(r"[A-Za-z0-9._+-]*")

# The longest version that is printed as one: four parts of ten digits.
_VERSION_MAX = 43
_CLIP_BYTES = 200


def length_and_hash(text: str | bytes) -> str:
    """`text` named without any of it: `(<N> bytes, sha256 <16 hex>)`."""
    raw = text if isinstance(text, bytes) else text.encode("utf-8", "surrogatepass")
    return f"({len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()[:16]})"


def printable_value(value: object) -> str:
    """A value of the config blob, of the lock file, or of a document a lock's pin
    disagrees with, as a refusal may print it (§4).

    It prints bare only when its text (a string's contents, or the compact
    JSON of anything else) is at most 64 characters, all from
    `[A-Za-z0-9._+-]`. Anything else prints as `(<N> bytes, sha256 <16 hex>)`
    over its UTF-8 bytes, so a value can never carry a control sequence into a
    message. An absent or null value prints as `null`.
    """
    if value is None:
        return "null"
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if len(text) <= 64 and _BARE.fullmatch(text):
        return text
    return length_and_hash(text)


def printable_digest(value: object) -> str:
    """A descriptor's digest: whole when it is one."""
    if is_digest(value):
        return str(value)
    return length_and_hash(value) if isinstance(value, str) else json_kind(value)


def _is_version(text: str) -> bool:
    return len(text) <= _VERSION_MAX and _VERSION.fullmatch(text) is not None


_TYPES = frozenset(
    {
        C.STATEMENT_TYPE,
        C.PREDICATE_TYPE_ARTIFACT,
        C.PREDICATE_TYPE_GOLDENS,
        C.PREDICATE_TYPE_FIXTURES,
        C.PREDICATE_TYPE_CHANNEL,
        C.PREDICATE_TYPE_REVOCATION,
    }
)


def _has_signed_form(field: str, text: str) -> bool:
    if field in ("_type", "predicateType"):
        return text in _TYPES
    if field == "manifest":
        return is_digest(text)
    if field == "library_sha256":
        return _HEX.fullmatch(text) is not None
    if field == "abi_fingerprint":
        return _FINGERPRINT.fullmatch(text) is not None
    if field == "clickhouse_version":
        return _is_version(text)
    if field == "build":
        return _BUILD.fullmatch(text) is not None
    if field in ("os", "arch"):
        key = "os" if field == "os" else "architecture"
        return any(text == p[key] for p in C.PLATFORMS)
    return False


def json_kind(value: object) -> str:
    """What a message calls a signed value it does not print."""
    if value is None:
        return "absent or null"
    if isinstance(value, str):
        return "a string of another form"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number of another form"
    return "an array" if isinstance(value, list) else "an object"


def signed_value(field: str, value: object) -> str:
    """A signed statement's field: itself when it has the field's form, else its
    kind. A field with no form here is never printed."""
    if isinstance(value, str) and _has_signed_form(field, value):
        return value
    if field in ("abi", "library_bytes") and isinstance(value, int) and not isinstance(value, bool):
        if value.bit_length() <= 64:
            return str(value)
    return json_kind(value)


def clipped(text: str) -> str:
    """`text` cut at 200 bytes, the rest replaced by the whole value's length and
    hash."""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= _CLIP_BYTES:
        return text
    return raw[:_CLIP_BYTES].decode("utf-8", "ignore") + "… " + length_and_hash(raw)


def options_repr(options: object) -> str:
    """The `repr` of a dataclass that holds a call's options: a `token` shows that it is
    set, each of the `bases` as a message shows it, and `trusted_keys` how many there
    are. These fields are `repr=False`, so that a dataclass derived from it, whose
    `repr` is made for it, has none of them."""
    shown = []
    for f in fields(options):  # type: ignore[arg-type]
        value = getattr(options, f.name)
        if f.name == "token":
            shown.append(f"token={'(set)' if value else repr(value)}")
        elif f.name == "bases":
            shown.append(f"bases={_shown_bases(value)}")
        elif f.name == "trusted_keys":
            shown.append(f"trusted_keys={_shown_keys(value)}")
        elif f.repr:
            shown.append(f"{f.name}={value!r}")
    return f"{type(options).__qualname__}({', '.join(shown)})"


def _shown_keys(keys: object) -> str:
    if keys is None:
        return "None"
    return f"({len(keys)} set)" if isinstance(keys, (tuple, list)) else NOT_SHOWN


def _shown_bases(bases: object) -> str:
    # One string is no sequence of bases, and what else it may be is not looked into.
    if not isinstance(bases, (tuple, list)):
        return NOT_SHOWN
    return repr(
        type(bases)(printable_address(b) if isinstance(b, str) else NOT_SHOWN for b in bases)
    )
