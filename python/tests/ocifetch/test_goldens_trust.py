"""A goldens document with a signature that verified is never an unsigned one
(docs/guides/fetch-v1.md §9): when the signature is about something else, the call
is corrupt, in any order and whatever the call allows."""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path

import pytest

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import TrustedKey
from chtypes._ocifetch._ensure import Options, fetch_signed
from chtypes._ocifetch._errors import ArtifactCorruptError, ArtifactUntrustedError
from chtypes._ocifetch._http import RetryPolicy

from ._bundle_support import build_bundle
from ._sign_support import generate_keypair

SUBJECT = "sha256:" + "5" * 64
KEYID = "test-key"


class _Goldens:
    """A repository of goldens documents for one platform manifest."""

    def __init__(self, root: Path) -> None:
        self.root = root / "v2" / "chtypes" / "v1"
        self.seed, public = generate_keypair()
        self.keys = (TrustedKey(keyid=KEYID, public_key=public),)
        self.listed: list[dict] = []
        for name in ("manifests", "blobs", "referrers"):
            (self.root / name).mkdir(parents=True)

    def _put(self, kind: str, body: bytes) -> dict:
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        (self.root / kind / digest).write_bytes(body)
        return {"digest": digest, "size": len(body)}

    def _manifest(self, artifact_type: str, layer: dict) -> dict:
        doc = {
            "schemaVersion": 2,
            "mediaType": C.MEDIA_TYPE_MANIFEST,
            "artifactType": artifact_type,
            "layers": [layer],
        }
        entry = self._put("manifests", json.dumps(doc).encode())
        return {**entry, "mediaType": C.MEDIA_TYPE_MANIFEST, "artifactType": artifact_type}

    def _list(self, subject: str, entries: list[dict]) -> None:
        doc = {"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_INDEX, "manifests": entries}
        (self.root / "referrers" / subject).write_text(json.dumps(doc))

    def add(self, name: str, signature: str) -> None:
        """One document; `signature` is "none", "good", "subject" (over another
        document) or "type" (of another kind)."""
        blob = self._put("blobs", f"goldens document {name}".encode())
        entry = self._manifest(C.GOLDENS_ARTIFACT_TYPE, {"mediaType": "application/json", **blob})
        self.listed.append(entry)
        self._list(SUBJECT, self.listed)
        if signature == "none":
            return
        subject = "6" * 64 if signature == "subject" else blob["digest"].split(":", 1)[1]
        kind = C.PREDICATE_TYPE_ARTIFACT if signature == "type" else C.PREDICATE_TYPE_GOLDENS
        bundle = build_bundle(
            self.seed,
            KEYID,
            subject_sha256=subject,
            predicate={"revision": 1},
            predicate_type=kind,
        )
        bundle_blob = self._put("blobs", json.dumps(bundle).encode())
        signed = self._manifest(
            C.MEDIA_TYPE_BUNDLE, {"mediaType": C.MEDIA_TYPE_BUNDLE, **bundle_blob}
        )
        self._list(entry["digest"], [signed])

    def fetch(self, cache: Path, allow_unsigned: bool) -> dict:
        options = Options(
            bases=(f"file://{self.root}",),
            cache_dir=cache,
            system_dirs=(),
            trusted_keys=self.keys,
            allow_unsigned=allow_unsigned,
            retry=RetryPolicy(attempts=1),
        )
        return fetch_signed("", SUBJECT, C.PREDICATE_TYPE_GOLDENS, options)


def _orders(*signatures: str) -> list[tuple[str, ...]]:
    return sorted(set(itertools.permutations(signatures)))


@pytest.mark.parametrize("opt_in", [False, True], ids=["strict", "opt-in"])
@pytest.mark.parametrize(
    "signatures",
    [
        *_orders("subject"),
        *_orders("type"),
        *_orders("none", "subject"),
        *_orders("none", "type"),
        *_orders("none", "none", "subject"),
    ],
    ids="-".join,
)
def test_a_signature_over_something_else_is_corrupt(
    tmp_path: Path, signatures: tuple[str, ...], opt_in: bool
) -> None:
    goldens = _Goldens(tmp_path / "registry")
    for i, signature in enumerate(signatures):
        goldens.add(str(i), signature)
    with pytest.raises(ArtifactCorruptError, match="^signed "):
        goldens.fetch(tmp_path / "cache", opt_in)


@pytest.mark.parametrize("opt_in", [False, True], ids=["strict", "opt-in"])
@pytest.mark.parametrize("signatures", _orders("none", "subject", "good"), ids="-".join)
def test_the_document_its_own_signature_covers_wins(
    tmp_path: Path, signatures: tuple[str, ...], opt_in: bool
) -> None:
    goldens = _Goldens(tmp_path / "registry")
    for i, signature in enumerate(signatures):
        goldens.add(str(i), signature)
    out = goldens.fetch(tmp_path / "cache", opt_in)
    want = f"goldens document {signatures.index('good')}".encode()
    assert Path(out["path"]).read_bytes() == want
    assert out["warnings"] == [] and out["statement"] == {"revision": 1}


def test_one_unsigned_document_still_needs_the_opt_in(tmp_path: Path) -> None:
    goldens = _Goldens(tmp_path / "registry")
    goldens.add("only", "none")
    with pytest.raises(ArtifactUntrustedError):
        goldens.fetch(tmp_path / "cache", False)
    out = goldens.fetch(tmp_path / "cache", True)
    assert out["warnings"] == [C.TEXT_WARNING_UNSIGNED] and out["statement"] is None


def test_a_signature_manifest_that_cannot_be_read_is_a_warning(tmp_path: Path) -> None:
    goldens = _Goldens(tmp_path / "registry")
    goldens.add("only", "good")
    document = goldens.listed[0]["digest"]
    listing = goldens.root / "referrers" / document
    good = json.loads(listing.read_text())["manifests"]
    broken = {**good[0], **goldens._put("manifests", b'{"layers":[],"layers":[]}')}
    goldens._list(document, [broken, *good])
    out = goldens.fetch(tmp_path / "cache", False)
    assert out["statement"] == {"revision": 1}
    assert out["warnings"] == [
        f"chtypes: signature {broken['digest']} for manifest {document} could not be read "
        "and is ignored"
    ]
