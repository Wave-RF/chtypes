"""DSSE + in-toto statement verification for a key-only Sigstore bundle v0.3.

layout-v2 spec §4.2/§4.3: sigstore-python cannot verify a certificate-less
bundle, so each SDK implements the small verifier itself — a DSSE PAE
encoding plus one signature check, by the trusted key's own algorithm:
`chtypes._ed25519` for Ed25519, `_composite` for MLDSA65-Ed25519-SHA512. A key's
algorithm is its channel's (`_trust.py`), so a channel accepts signatures of
exactly one, whatever a bundle holds.

Trust is a brute-force check against every trusted key's raw bytes, not a
lookup by the envelope's own `keyid`/`publicKey.hint`: those are hints a
bundle author chooses, and whether the producer's hint derivation matches
this SDK's `KEYID_ALGORITHM` is still an open question on the delivery side
(layout-v2 spec §6 A15). A bundle that *names* an unrecognized hint but
verifies under a key we do trust is still trusted (the "hint-names-unknown-
key-but-valid" case) — the hint is never consulted for the trust decision,
only reported back as `signed_by` once a real verification succeeds.
"""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass, field

from chtypes import _ed25519
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _strict_json
from chtypes._ocifetch._composite import small_order_key, verify_composite
from chtypes._ocifetch._errors import ArtifactCorruptError, RepeatedKeyError
from chtypes._ocifetch._printed import signed_value
from chtypes.errors import _misuse as misuse

__all__ = [
    "SkippedReferrers",
    "Statement",
    "TrustedKey",
    "UnreadableBundle",
    "VerifiedBundle",
    "check_bundle",
    "check_bundle_bytes",
    "loads_no_duplicate_keys",
    "env_trusted_keys",
    "pae_encode",
    "release_trusted_keys",
    "skipped_detail",
    "verify_bundle",
]


@dataclass(frozen=True)
class TrustedKey:
    keyid: str
    public_key: bytes = field(repr=False)  # the raw key, as long as its algorithm's
    algorithm: str = C.SIGNATURE_ALGORITHM_ED25519

    def verifies(self, message: bytes, signature: bytes) -> bool:
        """Whether `signature` is this key's signature of `message`, in this key's
        algorithm. A check that cannot be made is a `UsageError`, never False."""
        if self.algorithm == C.SIGNATURE_ALGORITHM_ED25519:
            return _ed25519.verify(self.public_key, message, signature)
        if self.algorithm == C.SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512:
            return verify_composite(self.public_key, message, signature)
        raise misuse(f"chtypes: trusted key {self.keyid} is of no algorithm this package verifies")


@dataclass(frozen=True)
class Statement:
    statement_type: str
    predicate_type: str
    subject_sha256: tuple[str, ...]
    predicate: dict


@dataclass(frozen=True)
class VerifiedBundle:
    statement: Statement
    signed_by: str  # the TrustedKey.keyid that verified, never the bundle's own hint
    payload: bytes = b""  # the authenticated DSSE payload: the exact bytes the signature covers


@dataclass(frozen=True)
class UnreadableBundle:
    """A document that is not a signature bundle this fetcher reads, and why."""

    reason: str


@dataclass
class SkippedReferrers:
    """What a search for a verifying signature passed over.

    `unreadable` counts the referrers of the signature artifactType skipped
    before any signature check: ones that could not be fetched, are not one
    layer of the bundle media type, or hold no bundle this fetcher reads
    (docs/guides/fetch-v1.md §4). A readable bundle no trusted key signed is
    not counted.

    `unread` is the first lookup that read nothing, of the listing's and of each
    listed referrer's manifest and bundle: the transport error when no base
    answered, or the error for bytes that are not the document asked for. While it
    is set, nobody knows whether a signature verifies.
    """

    unreadable: int = 0
    unread: Exception | None = None


def skipped_detail(n: int) -> str:
    """What a CHTYPES_ARTIFACT_UNTRUSTED message ends with after `n` unreadable
    referrers were skipped; empty for 0."""
    return "" if n == 0 else f"; unreadable referrers skipped: {n}"


def _hex_to_bytes(s: str) -> bytes:
    b = bytes.fromhex(s)
    if len(b) != 32:
        raise ValueError(f"expected a 32-byte ed25519 key, got {len(b)} bytes")
    if small_order_key(b):
        raise ValueError("an ed25519 public key of small order: anyone can sign for it")
    return b


def release_trusted_keys() -> tuple[TrustedKey, ...]:
    """The v1 contract's default trust list: the release key(s) from the generated
    constants, and nothing else. A `test_keys` entry is never in here —
    `v1-constants` asserts that in the source JSON (PLAN §3.1)."""
    return tuple(
        TrustedKey(keyid=k["keyid"], public_key=_hex_to_bytes(k["ed25519_hex"]))
        for k in C.RELEASE_KEYS
    )


def env_trusted_keys() -> tuple[TrustedKey, ...] | None:
    """The v1 contract's `CHTYPES_TRUSTED_KEYS` (comma-separated 32-byte public
    keys, hex), which no other channel reads: when set and non-empty it REPLACES
    the default trust list, never extends it (docs/guides/fetch-v1.md section 4).
    Unset or blank returns None. The key id is the generated constants' algorithm,
    sha256-first16hex of the raw key."""
    raw = os.environ.get(C.ENV_TRUSTED_KEYS_NAME, "")
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        return None
    return trusted_keys_from_hex(items, C.ENV_TRUSTED_KEYS_NAME)


def trusted_keys_from_hex(items: Sequence[str], where: str) -> tuple[TrustedKey, ...]:
    """Raw 32-byte ed25519 public keys, each as 64 hex digits (the
    `CHTYPES_TRUSTED_KEYS` spelling), as trust-list records whose key id is the generated
    constants' algorithm, sha256-first16hex of the raw key. A bad key is a
    ValueError naming `where`."""
    keys = []
    for item in items:
        try:
            public = _hex_to_bytes(item.strip())
        except ValueError as exc:
            raise ValueError(f"chtypes: {where} holds a bad key: {exc}") from None
        keys.append(TrustedKey(keyid=hashlib.sha256(public).hexdigest()[:16], public_key=public))
    return tuple(keys)


def pae_encode(payload_type: str, payload: bytes) -> bytes:
    """DSSE's Pre-Authentication Encoding (secure-systems-lab/dsse):
    `"DSSEv1" SP LEN(type) SP type SP LEN(body) SP body`, all as raw bytes
    with a single ASCII space as separator, lengths spelled in decimal."""
    type_bytes = payload_type.encode("utf-8")
    return (
        b"DSSEv1 "
        + str(len(type_bytes)).encode("ascii")
        + b" "
        + type_bytes
        + b" "
        + str(len(payload)).encode("ascii")
        + b" "
        + payload
    )


def loads_no_duplicate_keys(data: bytes, what: str = "a signed statement") -> object:
    """`data` read as JSON with no key repeated anywhere in it
    (`_strict_json.loads`). `what` names the document in the error, which holds
    nothing of its text: `RepeatedKeyError`, or `ArtifactCorruptError`."""
    try:
        return _strict_json.loads(data)
    except _strict_json.NotJsonError as e:
        problem = str(e)
    if problem == _strict_json.DUPLICATE_KEY:
        raise RepeatedKeyError(f"{what}: {problem}")
    raise ArtifactCorruptError(f"{what} was {problem}")


def _parse_statement(payload: bytes) -> Statement:
    doc = loads_no_duplicate_keys(payload)
    if not isinstance(doc, dict):
        raise ArtifactCorruptError("a signed statement's payload was not a JSON object")
    statement_type = doc.get("_type")
    predicate_type = doc.get("predicateType")
    subject = doc.get("subject")
    predicate = doc.get("predicate")
    if statement_type != C.STATEMENT_TYPE:
        raise ArtifactCorruptError(
            f"a signed statement's _type was {signed_value('_type', statement_type)}, "
            f"want {C.STATEMENT_TYPE!r}"
        )
    if not isinstance(subject, list) or not subject:
        raise ArtifactCorruptError("a signed statement's subject was missing or empty")
    digests = []
    for entry in subject:
        digest = entry.get("digest") if isinstance(entry, dict) else None
        if not isinstance(digest, dict) or not isinstance(digest.get("sha256"), str):
            raise ArtifactCorruptError("a signed statement's subject entry had no sha256 digest")
        digests.append(digest["sha256"])
    if not isinstance(predicate_type, str):
        raise ArtifactCorruptError("a signed statement had no string predicateType")
    if not isinstance(predicate, dict):
        raise ArtifactCorruptError("a signed statement had no predicate object")
    return Statement(
        statement_type=statement_type,
        predicate_type=predicate_type,
        subject_sha256=tuple(digests),
        predicate=predicate,
    )


def check_bundle(
    bundle: object, trusted_keys: tuple[TrustedKey, ...]
) -> VerifiedBundle | UnreadableBundle | None:
    """Check a Sigstore bundle v0.3 JSON document against `trusted_keys`.

    Returns the `VerifiedBundle` when a signature in the envelope verifies
    under a trusted key and the payload it covers is a statement. Returns
    `None` when the bundle is readable and no signature in it verifies under
    any trusted key. Returns an `UnreadableBundle` when the document is not a
    bundle this fetcher reads: not a JSON object, no DSSE envelope, another
    payloadType, a payload that is not base64, or no signatures. In neither
    of the last two outcomes has the bundle verified, and a caller that has
    other referrer bundles tries the next one (docs/guides/fetch-v1.md §4).

    Raises `ArtifactCorruptError` when a signature verified under a trusted
    key and the payload it covers is not a statement, and a `UsageError` when this
    installation cannot check a trusted key's algorithm: that is never "does not
    verify", and no caller passes over it.
    """
    if not isinstance(bundle, dict):
        return UnreadableBundle("a signature bundle was not a JSON object")
    envelope = bundle.get("dsseEnvelope")
    if not isinstance(envelope, dict):
        return UnreadableBundle("a signature bundle had no dsseEnvelope")
    payload_type = envelope.get("payloadType")
    payload_b64 = envelope.get("payload")
    signatures = envelope.get("signatures")
    if payload_type != C.DSSE_PAYLOAD_TYPE:
        return UnreadableBundle(
            f"a signature bundle's payloadType was another than {C.DSSE_PAYLOAD_TYPE!r}"
        )
    if not isinstance(payload_b64, str):
        return UnreadableBundle("a signature bundle's DSSE payload was not a string")
    if not isinstance(signatures, list) or not signatures:
        return UnreadableBundle("a signature bundle's DSSE envelope had no signatures")
    if len(signatures) > C.DSSE_MAX_SIGNATURES:
        return UnreadableBundle(
            f"a signature bundle carried {len(signatures)} signatures, "
            f"more than the {C.DSSE_MAX_SIGNATURES} this fetcher accepts"
        )
    try:
        payload = base64.b64decode(payload_b64, validate=True)
    except ValueError:  # binascii.Error is a ValueError subclass
        return UnreadableBundle("a signature bundle's DSSE payload was not base64")

    pae = pae_encode(payload_type, payload)
    for sig_entry in signatures:
        if not isinstance(sig_entry, dict):
            continue
        sig_b64 = sig_entry.get("sig")
        if not isinstance(sig_b64, str):
            continue
        try:
            sig = base64.b64decode(sig_b64, validate=True)
        except ValueError:
            continue
        for key in trusted_keys:
            if key.verifies(pae, sig):
                statement = _parse_statement(payload)
                return VerifiedBundle(statement=statement, signed_by=key.keyid, payload=payload)
    return None


def check_bundle_bytes(
    data: bytes, trusted_keys: tuple[TrustedKey, ...]
) -> VerifiedBundle | UnreadableBundle | None:
    """`check_bundle` over a bundle's bytes: bytes that are not JSON, and JSON
    that repeats a key in any object, are an `UnreadableBundle` too."""
    try:
        bundle = loads_no_duplicate_keys(data, "a signature bundle")
    except ArtifactCorruptError as e:
        return UnreadableBundle(str(e))
    return check_bundle(bundle, trusted_keys)


def verify_bundle(bundle: object, trusted_keys: tuple[TrustedKey, ...]) -> VerifiedBundle | None:
    """`check_bundle`, for a caller that does not tell an unreadable bundle
    from one whose signatures do not verify: the `VerifiedBundle`, or `None`
    for both. Raises what `check_bundle` raises."""
    checked = check_bundle(bundle, trusted_keys)
    return checked if isinstance(checked, VerifiedBundle) else None
