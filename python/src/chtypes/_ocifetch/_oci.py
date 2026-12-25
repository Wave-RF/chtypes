"""Resolve: image index -> platform manifest, plus OCI descriptor shapes
shared with `_referrers.py` (layout-v2 spec §5.1, §7.1).
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._checked import is_digest, is_known_platform, is_platform, platform_name
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactUnpublishedError,
    SourceIncompatibleError,
)
from chtypes._ocifetch._http import (
    AliasNotFoundError,
    FetchPolicy,
    RetryPolicy,
    fetch_from_bases,
    get_json,
    json_object,
)
from chtypes._ocifetch._printed import length_and_hash, printable_digest

__all__ = [
    "Descriptor",
    "WrongBytesError",
    "copy_blob_verified",
    "descriptor_of",
    "fetch_blob_bytes",
    "fetch_blob_to_path",
    "fetch_manifest_by_digest",
    "fetch_manifest_by_tag",
    "fetch_referrer_manifest",
    "manifest_config_descriptor",
    "manifest_layer_descriptor",
    "manifest_single_layer",
    "parse_digest",
    "resolve_platform_manifest",
    "spelling_components",
    "verify_body_matches_digest",
    "verify_json_descriptor",
    "version_within_request",
]


@dataclass(frozen=True)
class Descriptor:
    media_type: str
    digest: str  # "sha256:<hex>"
    size: int
    artifact_type: str | None = None
    platform: dict | None = None
    annotations: dict | None = None


def parse_digest(digest: str) -> str:
    """Validate `sha256:<64 hex>` and return the raw hex part."""
    if not is_digest(digest):
        raise ArtifactCorruptError(
            f"malformed digest {printable_digest(digest)}, want sha256:<64 hex>"
        )
    return digest.removeprefix("sha256:")


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _object(value: object) -> dict | None:
    return value if isinstance(value, dict) else None


def descriptor_of(entry: object) -> Descriptor:
    """The descriptor a server's document holds, each member of its own type: one
    that is missing or of another type is empty, and the size -1, so that no request
    is made for it and nothing matches it."""
    doc = _object(entry) or {}
    size = doc.get("size")
    return Descriptor(
        media_type=_text(doc.get("mediaType")),
        digest=_text(doc.get("digest")),
        size=size if isinstance(size, int) and not isinstance(size, bool) else -1,
        artifact_type=_text(doc.get("artifactType")) or None,
        platform=_object(doc.get("platform")),
        annotations=_object(doc.get("annotations")),
    )


def spelling_components(spelling: str) -> tuple[int, ...]:
    return tuple(int(p) for p in spelling.split("."))


def version_within_request(predicate_version: str, requested_spelling: str) -> bool:
    """layout-v2 spec §7.2 / PLAN M4: the predicate's version must lie
    within a floating request (a component prefix) and equal an exact one.
    A four-part request is exact; fewer parts is a prefix match.

    A request that is not itself a recognizable N/N.N/N.N.N/N.N.N.N spelling
    (an opaque tag — see `_checked.asked_tag`) has no numeric structure to
    cross-check against, so this returns `True` unconditionally: trust for
    an opaque tag rests entirely on the signature, exactly as it does for a
    digest-pinned `fetch_signed` ref."""
    if not re.fullmatch(C.SPELLING_REGEX, requested_spelling):
        return True
    pred = spelling_components(predicate_version)
    req = spelling_components(requested_spelling)
    if len(req) == 4:
        return pred == req
    return pred[: len(req)] == req


class WrongBytesError(ArtifactCorruptError):
    """What a base served for a digest is not the document of that digest. No other
    base is asked for it (docs/guides/fetch-v1.md §2)."""


def verify_json_descriptor(body: bytes, descriptor: Descriptor, *, what: str) -> None:
    """Check a downloaded JSON document's bytes against its own descriptor,
    BEFORE any further parsing — size and sha256, exactly as §7.3 requires
    for the layer, applied here to the smaller JSON objects too. Use this
    only when `descriptor.size` came from an independent source (an
    index's manifest descriptor, a layer descriptor) — never construct a
    descriptor from the body being checked, which would make the size check
    vacuous."""
    if len(body) != descriptor.size:
        raise WrongBytesError(
            f"{what}: size {len(body)} disagreed with the descriptor's {descriptor.size}"
        )
    actual = hashlib.sha256(body).hexdigest()
    expected = parse_digest(descriptor.digest)
    if actual != expected:
        raise WrongBytesError(f"{what}: sha256 {actual} disagreed with {expected}")


def verify_body_matches_digest(body: bytes, digest: str, *, what: str) -> None:
    """Content-addressing check with no separately known size: the fetch was
    BY that digest, so the only thing to confirm is that the bytes actually
    hash to it."""
    actual = hashlib.sha256(body).hexdigest()
    expected = parse_digest(digest)
    if actual != expected:
        raise WrongBytesError(f"{what}: sha256 {actual} disagreed with the requested {expected}")


def copy_blob_verified(src_path: str, descriptor: Descriptor, dest_path: str, *, what: str) -> None:
    """Copy a LOCAL blob file (a pre-seeded layout's `blobs/sha256/<hex>`)
    to `dest_path`, streaming, and check the copy's size and sha256 against
    `descriptor` BEFORE the caller does anything else with it — the local
    counterpart of `fetch_blob_to_path`, with the same §7.3 rule ("check
    size and sha256 before decompressing"). The caller unpacks the copy it
    verified, never the source file, so the bytes checked are the bytes
    used. Reads at most `descriptor.size + 1` bytes; removes `dest_path` on
    any failure."""
    expected = parse_digest(descriptor.digest)
    hasher = hashlib.sha256()
    size = 0
    try:
        with open(src_path, "rb") as src, open(dest_path, "wb") as dst:
            while size <= descriptor.size:
                chunk = src.read(min(1 << 20, descriptor.size + 1 - size))
                if not chunk:
                    break
                hasher.update(chunk)
                dst.write(chunk)
                size += len(chunk)
        if size > descriptor.size:
            raise ArtifactCorruptError(
                f"{what}: larger than the descriptor's size {descriptor.size}"
            )
        if size != descriptor.size:
            raise ArtifactCorruptError(
                f"{what}: size {size} disagreed with the descriptor's {descriptor.size}"
            )
        actual = hasher.hexdigest()
        if actual != expected:
            raise ArtifactCorruptError(f"{what}: sha256 {actual} disagreed with {expected}")
    except BaseException:
        try:
            os.unlink(dest_path)
        except OSError:
            pass
        raise


def _index_manifests(index_doc: dict) -> dict[str, list[Descriptor]]:
    """The manifests an OCI image index lists, by the name of their platform. A digest
    or a platform anywhere in it that is malformed is `ArtifactCorruptError`
    (docs/guides/fetch-v1.md §3, "Checked names"), and a well-formed platform this SDK
    does not know is one like another."""
    media_type = index_doc.get("mediaType")
    if media_type != C.MEDIA_TYPE_INDEX:
        raise SourceIncompatibleError(
            f"the document's mediaType is not a recognized image index ({C.MEDIA_TYPE_INDEX!r})"
        )
    manifests = index_doc.get("manifests")
    if not isinstance(manifests, list):
        raise ArtifactCorruptError("image index had no manifests array")
    listed: dict[str, list[Descriptor]] = {}
    for entry in map(descriptor_of, manifests):
        platform = entry.platform or {}
        name = platform_name(platform.get("os"), platform.get("architecture"))
        if not is_platform(name):
            raise ArtifactCorruptError(
                f"image index listed a malformed platform {length_and_hash(name)}"
            )
        parse_digest(entry.digest)
        listed.setdefault(name, []).append(entry)
    return listed


def resolve_platform_manifest(index_doc: dict, platform_key: str) -> Descriptor:
    """Pick the one manifest descriptor in an OCI image index matching
    `platform_key` (e.g. "linux-arm64"), refusing a duplicate or absent
    platform (layout-v2 spec §7.1; PLAN §3.2 "index-duplicate-platform")."""
    listed = _index_manifests(index_doc)
    matches = listed.get(platform_key, [])
    if not matches:
        offered = sorted({p if is_known_platform(p) else "another platform" for p in listed})
        raise ArtifactUnpublishedError(
            f"no manifest for platform {platform_key!r}; index offers {offered}"
        )
    if len(matches) > 1:
        raise ArtifactCorruptError(
            f"image index listed {len(matches)} manifests for platform {platform_key!r}"
        )
    return matches[0]


def manifest_single_layer(
    manifest_doc: dict, *, expected_media_type: str | None = None
) -> Descriptor:
    """The single layer of any OCI image manifest — a platform artifact
    manifest (one tar+zstd layer) or a referrer manifest (one bundle/JSON
    layer carrying its actual payload). `expected_media_type` is checked
    only when given; a referrer's layer media type is not pinned by the
    generated constants, so callers that accept more than one shape pass
    `None`."""
    media_type = manifest_doc.get("mediaType")
    if media_type != C.MEDIA_TYPE_MANIFEST:
        raise SourceIncompatibleError(
            f"the document's mediaType is not a recognized image manifest "
            f"({C.MEDIA_TYPE_MANIFEST!r})"
        )
    layers = manifest_doc.get("layers")
    if not isinstance(layers, list) or len(layers) != 1:
        raise ArtifactCorruptError(
            f"manifest had {len(layers) if isinstance(layers, list) else 'no'} "
            f"layers, want exactly 1"
        )
    layer = descriptor_of(layers[0])
    if expected_media_type is not None and layer.media_type != expected_media_type:
        raise SourceIncompatibleError(f"the layer's mediaType is not {expected_media_type!r}")
    parse_digest(layer.digest)
    config = manifest_doc.get("config")
    if isinstance(config, dict) and "digest" in config:
        parse_digest(config["digest"])
    return layer


def manifest_layer_descriptor(manifest_doc: dict) -> Descriptor:
    """The single tar+zstd layer of a platform artifact manifest
    (layout-v2 spec §0: "one layer per platform manifest")."""
    return manifest_single_layer(manifest_doc, expected_media_type=C.MEDIA_TYPE_LAYER)


def manifest_config_descriptor(manifest_doc: dict) -> Descriptor | None:
    """The config blob descriptor, or `None` for the empty-config shape."""
    config = manifest_doc.get("config")
    if not isinstance(config, dict):
        return None
    if config.get("mediaType") == C.MEDIA_TYPE_EMPTY_CONFIG:
        return None
    return descriptor_of(config)


def fetch_manifest_by_tag(
    bases,
    tag: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    max_bytes: int = C.MANIFEST_MAX_BYTES,
    alias: str | None = None,
) -> tuple[dict, bytes, str, bool]:
    """GET manifests/<tag>; returns (doc, raw_bytes, resolved_digest, alias_absent).

    With `alias` (the dev channel's `<tag>--fp-<fingerprint>`, from
    `_channel.alias_tag`), GET manifests/<alias> first, and the tag only when
    every base answered the alias 404 (docs/guides/fetch-v1.md §3); any other
    failure of the alias request is raised as it is. What is returned is then
    trusted exactly as the tag's own answer would be. `alias_absent` reports
    that fallback: the alias was asked for and every base answered it 404, so
    the registry has no build at this SDK's fingerprint, and the build the tag
    names is checked against it (`_channel.ahead_of_registry`)."""
    accept = (C.MEDIA_TYPE_INDEX, C.MEDIA_TYPE_MANIFEST)
    alias_absent = False
    if alias is not None:
        try:
            doc, resp = get_json(
                bases,
                f"/manifests/{alias}",
                mode="alias",
                accept=accept,
                max_bytes=max_bytes,
                policy=policy,
                retry=retry,
            )
        except AliasNotFoundError:
            alias_absent = True
        else:
            return doc, resp.body, f"sha256:{hashlib.sha256(resp.body).hexdigest()}", False
    doc, resp = get_json(
        bases,
        f"/manifests/{tag}",
        mode="tag",
        accept=accept,
        max_bytes=max_bytes,
        policy=policy,
        retry=retry,
    )
    digest = f"sha256:{hashlib.sha256(resp.body).hexdigest()}"
    return doc, resp.body, digest, alias_absent


def fetch_blob_to_path(
    bases,
    descriptor: Descriptor,
    dest_path: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    max_bytes: int,
    described: bool = True,
) -> None:
    """`GET blobs/<digest>`, read no further than the size `descriptor` states, and
    never past `max_bytes` (which alone counts with `described` false: a
    signature's bundle); a body that goes on is `OversizeHttpError`, and no other
    base is asked. It is verified against `descriptor` (size and
    sha256) BEFORE the caller does anything else with the bytes — in
    particular, before any decompression (layout-v2 spec §7.3: "Check size
    and sha256 before decompressing").

    Writes to `dest_path` by temp-then-rename within the same directory,
    and removes the temp file on any verification failure, so a tampered
    download never leaves a partial artifact for a later step to trip over
    (PLAN §3.2 "tampered-layer": "the temp is removed")."""
    parse_digest(descriptor.digest)
    if described:
        max_bytes = min(max_bytes, max(descriptor.size, 0))
    resp = fetch_from_bases(
        bases,
        f"/blobs/{descriptor.digest}",
        mode="digest",
        accept=None,
        max_bytes=max_bytes,
        policy=policy,
        retry=retry,
    )
    directory = os.path.dirname(os.path.abspath(dest_path)) or "."
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=".ocifetch-blob-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(resp.body)
        verify_json_descriptor(resp.body, descriptor, what=f"blob {descriptor.digest}")
        os.replace(tmp_name, dest_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def fetch_blob_bytes(
    bases, digest: str, *, policy: FetchPolicy, retry: RetryPolicy, max_bytes: int
) -> bytes:
    """`GET blobs/<digest>`, verified by content hash alone (no separately
    known size — used for `--frozen`, where the lock pins only the digest,
    never a size)."""
    parse_digest(digest)
    resp = fetch_from_bases(
        bases,
        f"/blobs/{digest}",
        mode="digest",
        accept=None,
        max_bytes=max_bytes,
        policy=policy,
        retry=retry,
    )
    verify_body_matches_digest(resp.body, digest, what=f"blob {digest}")
    return resp.body


def fetch_manifest_by_digest(
    bases,
    digest: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    max_bytes: int = C.MANIFEST_MAX_BYTES,
) -> tuple[dict, bytes]:
    """GET manifests/<digest>, verified against the digest requested before it is
    parsed."""
    parse_digest(digest)
    accept = (C.MEDIA_TYPE_INDEX, C.MEDIA_TYPE_MANIFEST)
    resp = fetch_from_bases(
        bases,
        f"/manifests/{digest}",
        mode="digest",
        accept=accept,
        max_bytes=max_bytes,
        policy=policy,
        retry=retry,
    )
    verify_body_matches_digest(resp.body, digest, what="manifest")
    return json_object(resp.body, f"manifest {digest}"), resp.body


def fetch_referrer_manifest(
    bases, digest: str, *, policy: FetchPolicy, retry: RetryPolicy
) -> tuple[dict, bytes]:
    """The manifest of a listed signature or revocation, by digest. Its bytes are
    checked before they are parsed, so a page that is not this document is
    `WrongBytesError` whether or not it is JSON, and one that is and does not read
    as one JSON object is `UnreadableDocumentError`."""
    parse_digest(digest)
    resp = fetch_from_bases(
        bases,
        f"/manifests/{digest}",
        mode="digest",
        accept=(C.MEDIA_TYPE_INDEX, C.MEDIA_TYPE_MANIFEST),
        max_bytes=C.MANIFEST_MAX_BYTES,
        policy=policy,
        retry=retry,
    )
    verify_body_matches_digest(resp.body, digest, what="manifest")
    return json_object(resp.body, f"manifest {digest}"), resp.body
