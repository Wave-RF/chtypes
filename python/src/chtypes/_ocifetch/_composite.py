"""Verification of the composite signature MLDSA65-Ed25519-SHA512 (RFC 10073,
id-MLDSA65-Ed25519-SHA512).

ML-DSA-65 comes from the `cryptography` package and Ed25519 from
`chtypes._ed25519`, as for every other signature here. What this module adds is
only the combining: split the key and the signature, frame the message, and
require both parts.

`cryptography` is imported by the first check, never when chtypes is imported.
Nothing calls this module yet: every channel still verifies Ed25519 (`_dsse.py`).
"""

from __future__ import annotations

import hashlib
import threading

from chtypes import _ed25519
from chtypes._ocifetch import _constants as C

__all__ = [
    "CompositeUnavailableError",
    "require_composite",
    "small_order_key",
    "verify_composite",
]


class CompositeUnavailableError(ValueError):
    """This installation cannot verify composite signatures at all: a
    configuration error, never "this signature does not verify"."""

    def __init__(self, missing: str) -> None:
        super().__init__(
            f"chtypes: cannot verify {C.SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512} signatures: "
            f"{missing}; install cryptography 48.0.1 or later from its published wheels, or build "
            "it against OpenSSL 3.5 or later"
        )


_lock = threading.Lock()
_checked = False


def require_composite() -> None:
    """The capability check: the known answer in the constants must verify
    through the code that verifies artifacts. A caller runs it before any
    request. Only a pass is remembered; a failure is raised every time."""
    global _checked
    with _lock:
        if _checked:
            return
        if not _verify_parts(
            bytes.fromhex(C.MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX),
            bytes.fromhex(C.MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX),
            bytes.fromhex(C.MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX),
        ):
            raise CompositeUnavailableError("its known answer does not verify")
        _checked = True


def verify_composite(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Whether `signature` is a composite signature of `message` by
    `public_key`. A key or signature of the wrong length, and a key whose
    Ed25519 half has small order, do not verify.
    Raises only `CompositeUnavailableError`."""
    require_composite()
    return _verify_parts(public_key, message, signature)


def small_order_key(public_key: bytes) -> bool:
    """Whether the Ed25519 key that ends a raw public key, a whole Ed25519 key or
    a composite one, names a point of small order. Anyone can sign for such a
    key, so no trust list may hold one."""
    return public_key[-C.ED25519_PUBLIC_KEY_BYTES :].hex() in C.ED25519_REFUSED_PUBLIC_KEYS_HEX


def _verify_parts(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != C.MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES or small_order_key(public_key):
        return False
    if len(signature) != C.MLDSA65_ED25519_SHA512_SIGNATURE_BYTES:
        return False
    key_split = C.MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES
    signature_split = C.MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES
    framed = _framed(message)
    label = C.MLDSA65_ED25519_SHA512_LABEL.encode("ascii")
    return _verify_mldsa65(
        public_key[:key_split], framed, signature[:signature_split], label
    ) and _ed25519.verify(public_key[key_split:], framed, signature[signature_split:])


def _framed(message: bytes) -> bytes:
    """RFC 10073's M', what both parts sign: Prefix || Label || len(ctx) || ctx
    || SHA-512(message), with the empty context every channel uses."""
    return (
        C.MLDSA65_ED25519_SHA512_PREFIX.encode("ascii")
        + C.MLDSA65_ED25519_SHA512_LABEL.encode("ascii")
        + b"\x00"
        + hashlib.sha512(message).digest()
    )


def _verify_mldsa65(public_key: bytes, message: bytes, signature: bytes, context: bytes) -> bool:
    """One ML-DSA-65 verification. A `cryptography` without ML-DSA-65 imports
    cleanly and raises `UnsupportedAlgorithm` from the call, which is a
    configuration error here and never "does not verify"."""
    if len(public_key) != C.MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES:
        return False
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric import mldsa
    except ImportError as e:
        raise CompositeUnavailableError(f"cryptography's ML-DSA does not import ({e})") from e
    try:
        key = mldsa.MLDSA65PublicKey.from_public_bytes(public_key)
        key.verify(signature, message, context)
    except InvalidSignature:
        return False
    except UnsupportedAlgorithm as e:
        raise CompositeUnavailableError(f"the installed cryptography has no ML-DSA-65 ({e})") from e
    return True
