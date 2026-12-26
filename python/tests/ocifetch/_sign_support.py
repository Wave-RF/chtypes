"""A test-only SIGNER, used only to build signed fixtures for this test suite: Ed25519
(RFC 8032 §5.1.6), and the composite MLDSA65-Ed25519-SHA512 (RFC 10073), whose seed is
the ML-DSA-65 seed and then the Ed25519 one. A seed's length says which.

`chtypes._ed25519` is verify-only, on purpose, forever (production code never
signs; the private half of any real key is held offline). This module is the
other half of RFC 8032's arithmetic, reusing the curve operations
`chtypes._ed25519` already implements (`_add`, `_mul`, the base point `_B`,
the group order `_L`) rather than re-deriving them, so these tests are
signing with the exact same curve the binding verifies against — not a
second, independently-sourced implementation that could disagree with it by
coincidence.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from chtypes._ed25519 import _B, _L, _P, _mul, verify
from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._composite import _framed, verify_composite
from chtypes._ocifetch._dsse import TrustedKey

__all__ = [
    "COMPOSITE",
    "ED25519",
    "generate_keypair",
    "option_entry",
    "sign",
    "trusted_key",
    "write_trusted_keys",
]

ED25519 = C.SIGNATURE_ALGORITHM_ED25519
COMPOSITE = C.SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512


def _encode_point(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _t = point
    z_inv = pow(z, -1, _P)
    x = (x * z_inv) % _P
    y = (y * z_inv) % _P
    out = bytearray(y.to_bytes(32, "little"))
    if x & 1:
        out[31] |= 0x80
    return bytes(out)


def _clamp(seed_hash_first_half: bytes) -> int:
    a = bytearray(seed_hash_first_half)
    a[0] &= 248
    a[31] &= 127
    a[31] |= 64
    return int.from_bytes(bytes(a), "little")


def _mldsa(seed: bytes):  # noqa: ANN202 - `cryptography` is imported by who signs
    from cryptography.hazmat.primitives.asymmetric import mldsa

    return mldsa.MLDSA65PrivateKey.from_seed_bytes(seed)


def _public_key_for(seed: bytes) -> bytes:
    if len(seed) == 64:
        return _mldsa(seed[:32]).public_key().public_bytes_raw() + _public_key_for(seed[32:])
    h = hashlib.sha512(seed).digest()
    a = _clamp(h[:32])
    return _encode_point(_mul(a, _B))


def generate_keypair(algorithm: str = "") -> tuple[bytes, bytes]:
    """Returns `(seed, public_key)`, raw bytes, of `algorithm`, or else of the one the
    active channel verifies."""
    algorithm = algorithm or _channel.active().signature_algorithm
    seed = os.urandom({ED25519: 32, COMPOSITE: 64}[algorithm])
    return seed, _public_key_for(seed)


def _algorithm_of(public_key: bytes) -> str:
    return ED25519 if len(public_key) == C.ED25519_PUBLIC_KEY_BYTES else COMPOSITE


def trusted_key(keyid: str, public_key: bytes) -> TrustedKey:
    """`public_key` as a trust list's record, of the algorithm its length says."""
    return TrustedKey(keyid=keyid, public_key=public_key, algorithm=_algorithm_of(public_key))


def option_entry(public_key: bytes) -> str:
    """`public_key` as an entry of the trusted-keys option."""
    return f"{_algorithm_of(public_key)}:{public_key.hex()}"


def write_trusted_keys(path: Path, *public_keys: bytes) -> Path:
    """`public_keys` as the file `--trusted-keys` names, written to `path`."""
    keys = [
        {
            "keyid": hashlib.sha256(raw).hexdigest()[:16],
            "algorithm": _algorithm_of(raw),
            "public_key_hex": raw.hex(),
        }
        for raw in public_keys
    ]
    path.write_text(json.dumps({"schema": 1, "keys": keys}))
    return path


def sign(seed: bytes, message: bytes) -> bytes:
    """The signature of `message` under `seed`.

    Self-checks with the package's own verifier before returning, so a bug
    here fails the test that calls it rather than silently producing a bundle
    that would pass for the wrong reason.
    """
    if len(seed) == 64:
        framed, label = _framed(message), C.MLDSA65_ED25519_SHA512_LABEL.encode()
        both = _mldsa(seed[:32]).sign(framed, label) + sign(seed[32:], framed)
        assert verify_composite(_public_key_for(seed), message, both), "self-check of the signer"
        return both
    h = hashlib.sha512(seed).digest()
    a = _clamp(h[:32])
    prefix = h[32:]
    public_key = _encode_point(_mul(a, _B))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_point_enc = _encode_point(_mul(r, _B))
    k = int.from_bytes(hashlib.sha512(r_point_enc + public_key + message).digest(), "little") % _L
    s = (r + k * a) % _L
    signature = r_point_enc + s.to_bytes(32, "little")
    assert verify(public_key, message, signature), "internal: self-check of the test signer failed"
    return signature
