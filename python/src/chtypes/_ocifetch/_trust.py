"""The keys one call trusts (docs/guides/fetch-v1.md §4).

A channel verifies one signature algorithm, and every key of a call is of that
algorithm. This module reads the two ways a caller names keys, the trusted-keys
option and the file `--trusted-keys` names, and `keys_of_call` settles the list of
one call: all of it before the call's first request, and with no request of its own.

Whatever is wrong with a key is the caller's `UsageError`, in the words every
binding prints. None of them holds any of the caller's text, only which entry it is.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable, Sequence

from chtypes._ocifetch import _channel, _strict_json
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._composite import require_composite, small_order_key
from chtypes._ocifetch._dsse import TrustedKey
from chtypes.errors import _misuse as misuse

__all__ = ["keys_of_call", "trusted_keys_from_entries", "trusted_keys_from_file"]

_KEY_BYTES = {str(a["name"]): int(str(a["public_key_bytes"])) for a in C.SIGNATURE_ALGORITHMS}
_HEX = re.compile(r"(?:[0-9A-Fa-f]{2})*")
_LOWER_HEX = re.compile(r"(?:[0-9a-f]{2})+")
_KEYID = re.compile(r"[0-9a-f]{16}")


def _key(raw: bytes, n: int, where: str, algorithm: str) -> TrustedKey:
    """Entry `n`'s raw key: of its algorithm's length, and not of small order."""
    want = _KEY_BYTES[algorithm]
    if len(raw) != want:
        raise misuse(
            C.TEXT_TRUST_WRONG_LENGTH.format(
                where=where, n=n, got=len(raw), algorithm=algorithm, want=want
            )
        )
    if small_order_key(raw):
        raise misuse(C.TEXT_TRUST_SMALL_ORDER.format(where=where, n=n))
    return TrustedKey(
        keyid=hashlib.sha256(raw).hexdigest()[:16], public_key=raw, algorithm=algorithm
    )


def _check_algorithm(got: str, n: int, where: str, want: str) -> None:
    if got not in _KEY_BYTES:
        raise misuse(C.TEXT_TRUST_UNKNOWN_ALGORITHM.format(where=where, n=n))
    if got != want:
        raise misuse(C.TEXT_TRUST_WRONG_ALGORITHM.format(where=where, n=n, got=got, want=want))


def trusted_keys_from_entries(entries: Iterable[str], algorithm: str) -> tuple[TrustedKey, ...]:
    """The keys the trusted-keys option names, each `[<algorithm>:]<hex>`, for a
    channel that verifies `algorithm`: an entry with no algorithm is of that one."""
    where = C.TEXT_TRUST_LIST_OPTION
    keys = []
    for n, entry in enumerate(entries, 1):
        if not isinstance(entry, str):
            raise misuse(C.TEXT_TRUST_NOT_HEX.format(where=where, n=n))
        named, colon, digits = entry.partition(":")
        if colon:
            _check_algorithm(named, n, where, algorithm)
        else:
            digits = entry
        if _HEX.fullmatch(digits) is None:
            raise misuse(C.TEXT_TRUST_NOT_HEX.format(where=where, n=n))
        keys.append(_key(bytes.fromhex(digits), n, where, algorithm))
    return tuple(keys)


def _is_entry(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {"keyid", "algorithm", "public_key_hex"}:
        return False
    keyid, algorithm, digits = value["keyid"], value["algorithm"], value["public_key_hex"]
    return (
        isinstance(keyid, str)
        and _KEYID.fullmatch(keyid) is not None
        and isinstance(algorithm, str)
        and isinstance(digits, str)
        and _LOWER_HEX.fullmatch(digits) is not None
    )


def _entries_of(doc: object) -> list[dict] | None:
    """The entries of a document of the file's shape, and None for any other. Its
    schema is the integer `1`: in Python `1.0` and `true` equal it too."""
    if not isinstance(doc, dict) or set(doc) != {"schema", "keys"}:
        return None
    schema, entries = doc["schema"], doc["keys"]
    if type(schema) is not int or schema != C.TRUSTED_KEYS_FILE_SCHEMA:
        return None
    if not isinstance(entries, list) or not all(_is_entry(entry) for entry in entries):
        return None
    return entries


def _read_file(path: str | os.PathLike[str]) -> bytes:
    """The file's bytes, of which no more than one past the limit is read."""
    where, limit = C.TEXT_TRUST_LIST_FILE, C.TRUSTED_KEYS_FILE_MAX_BYTES
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except (OSError, ValueError):  # ValueError: a path no file can have
        raise misuse(C.TEXT_TRUST_FILE_UNREADABLE.format(where=where)) from None
    if len(data) > limit:
        raise misuse(C.TEXT_TRUST_FILE_TOO_LARGE.format(where=where, limit=limit))
    return data


def trusted_keys_from_file(path: str | os.PathLike[str], algorithm: str) -> tuple[TrustedKey, ...]:
    """The keys the file `--trusted-keys` names holds
    (spec/fetch-v1/schema/trusted-keys.schema.json), for a channel that verifies
    `algorithm`. The whole document's shape comes first, then each entry in turn: its
    algorithm, its key's length, small order, and its keyid, which is its key's."""
    where = C.TEXT_TRUST_LIST_FILE
    try:
        doc = _strict_json.loads(_read_file(path))
    except _strict_json.NotJsonError:
        raise misuse(C.TEXT_TRUST_FILE_MALFORMED.format(where=where)) from None
    entries = _entries_of(doc)
    if entries is None:
        raise misuse(C.TEXT_TRUST_FILE_WRONG_SHAPE.format(where=where))
    if not entries:
        raise misuse(C.TEXT_TRUST_FILE_NO_KEYS.format(where=where))
    keys = []
    for n, entry in enumerate(entries, 1):
        _check_algorithm(entry["algorithm"], n, where, algorithm)
        key = _key(bytes.fromhex(entry["public_key_hex"]), n, where, algorithm)
        if entry["keyid"] != key.keyid:
            raise misuse(C.TEXT_TRUST_WRONG_KEYID.format(where=where, n=n))
        keys.append(key)
    return tuple(keys)


def _identities(keys: Iterable[TrustedKey]) -> set[tuple[str, bytes]]:
    return {(key.algorithm, key.public_key) for key in keys}


def keys_of_call(
    asked: Sequence[TrustedKey] | None, source: str, *, allow_unsigned: bool
) -> tuple[TrustedKey, ...]:
    """The keys a call under the active channel trusts: `asked`, from `source`, or the
    channel's default list with None. Refused here, before any request: a key of
    another algorithm than the channel's; no list at all, unless the call allows
    unsigned builds; and a channel whose algorithm this installation cannot verify. A
    list that replaces the default one is named on standard error."""
    channel = _channel.active()
    default = _channel.trusted_keys(channel)
    keys = default if asked is None else tuple(asked)
    for n, key in enumerate(keys, 1):
        _check_algorithm(key.algorithm, n, source, channel.signature_algorithm)
    if asked is None and not keys and not allow_unsigned:
        raise misuse(C.TEXT_TRUST_NO_DEFAULT)
    if channel.signature_algorithm != C.SIGNATURE_ALGORITHM_ED25519 and (
        keys or not allow_unsigned
    ):
        require_composite()
    if not channel.reads_trust_variable and _identities(keys) != _identities(default):
        _channel.say(
            C.TEXT_WARNING_TRUST_REPLACED.format(
                n=len(keys), source=source, keyids=", ".join(key.keyid for key in keys)
            )
        )
    return keys
