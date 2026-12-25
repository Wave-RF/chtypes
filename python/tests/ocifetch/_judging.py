"""One signed build, its documents, and every public call that judges a signature or a
stored record against the trust list, for the tests of the trust list itself."""

from __future__ import annotations

import base64
import contextlib
import json
import shutil
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from _fetch_seams import (
    reset_revocation_memo_for_tests,
    use_prod_v2_for_tests,
    use_signature_algorithm_for_tests,
)
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import fetch_signed, prune, resolve, resolve_each
from chtypes._ocifetch._dsse import pae_encode
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    Resolved,
    check_installed,
    ensure,
    resolve_installed,
    verify_installed,
)
from chtypes._ocifetch._layout import resolve_cache_root

from ._bundle_support import build_bundle
from ._entry_support import PLATFORM, Host, options, plant, publish_revocation
from ._registry_support import BuiltTree, _digest, build_tree
from .test_goldens_trust import SUBJECT

REQUEST = Request("26.8")


@contextlib.contextmanager
def production(algorithm: str) -> Iterator[None]:
    """The production channel with no default key, verifying `algorithm`."""
    undo = [use_prod_v2_for_tests(), use_signature_algorithm_for_tests(algorithm)]
    reset_revocation_memo_for_tests()
    try:
        yield
    finally:
        reset_revocation_memo_for_tests()
        for restore in reversed(undo):
            restore()


@dataclass
class World:
    """A registry over HTTP with a build signed by one key, a revocation of it when
    asked, and one goldens and one fixtures document."""

    tree: BuiltTree
    host: Host
    tmp: Path
    fixtures: str = ""

    def options(self, name: str, **more) -> Options:  # noqa: ANN003
        return options(self.tree, self.tmp / name, bases=(self.host.base,), **more)

    def add(self, kind: str, body: bytes) -> dict:
        (self.tree.root / kind / _digest(body)).write_bytes(body)
        return {"digest": _digest(body), "size": len(body)}

    def document(
        self, predicate_type: str, signed_by: Callable[[bytes], bytes] | None = None
    ) -> dict:
        """A document of `predicate_type`, signed by the build's key, or with
        `signed_by`'s signature: its manifest's descriptor."""
        body = b"the document of " + predicate_type.encode()
        blob = self.add("blobs", body)
        doc = {
            "schemaVersion": 2,
            "mediaType": C.MEDIA_TYPE_MANIFEST,
            "artifactType": C.GOLDENS_ARTIFACT_TYPE,
            "layers": [{"mediaType": "application/json", **blob}],
        }
        entry = {
            "mediaType": C.MEDIA_TYPE_MANIFEST,
            "artifactType": C.GOLDENS_ARTIFACT_TYPE,
            **self.add("manifests", json.dumps(doc).encode()),
        }
        bundle = build_bundle(
            self.tree.seed,
            self.tree.keyid,
            subject_sha256=blob["digest"].split(":", 1)[1],
            predicate={"revision": 1},
            predicate_type=predicate_type,
        )
        if signed_by is not None:
            resign(bundle, signed_by)
        self.list(entry["digest"], [self.signature(bundle)])
        return entry

    def signature(self, bundle: dict) -> dict:
        layer = {"mediaType": C.MEDIA_TYPE_BUNDLE, **self.add("blobs", json.dumps(bundle).encode())}
        doc = {"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_MANIFEST, "layers": [layer]}
        return {
            "mediaType": C.MEDIA_TYPE_MANIFEST,
            "artifactType": C.MEDIA_TYPE_BUNDLE,
            **self.add("manifests", json.dumps(doc).encode()),
        }

    def list(self, subject: str, entries: Sequence[dict]) -> None:
        doc = {"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_INDEX, "manifests": list(entries)}
        (self.tree.root / "referrers" / subject).write_text(json.dumps(doc))


def resign(bundle: dict, signed_by: Callable[[bytes], bytes]) -> None:
    """Replace the one signature of `bundle` with `signed_by`'s of the same message."""
    envelope = bundle["dsseEnvelope"]
    message = pae_encode(envelope["payloadType"], base64.b64decode(envelope["payload"]))
    envelope["signatures"][0]["sig"] = base64.b64encode(signed_by(message)).decode()


@contextlib.contextmanager
def world(tmp: Path, algorithm: str) -> Iterator[World]:
    tree = build_tree(tmp / "registry", abi=2, algorithm=algorithm)
    made = World(tree, Host(tree.root), tmp)
    made.fixtures = made.document(C.PREDICATE_TYPE_FIXTURES)["digest"]
    made.list(SUBJECT, [made.document(C.PREDICATE_TYPE_GOLDENS)])
    try:
        yield made
    finally:
        made.host.stop()


def _installed(w: World, opts: Options) -> Path:
    """`w`'s build, planted in the cache of `opts` with no call made."""
    root = resolve_cache_root(opts.cache_dir)
    shutil.rmtree(root, ignore_errors=True)
    return plant(root, w.tree, w.tree.keyid)


def _preseeded(w: World, opts: Options) -> None:
    """`w`'s build as a layout with its blobs and nothing unpacked."""
    root = resolve_cache_root(opts.cache_dir)
    shutil.rmtree(root, ignore_errors=True)
    blobs = root / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    for kind in ("manifests", "blobs"):
        for path in (w.tree.root / kind).glob("sha256:*"):
            shutil.copyfile(path, blobs / path.name.split(":", 1)[1])
    index = json.loads((w.tree.root / "manifests" / "26.8").read_bytes())
    referrers = json.loads((w.tree.root / "referrers" / w.tree.manifest_digest).read_bytes())
    index["manifests"] += referrers["manifests"]
    index["manifests"][0]["annotations"] = {"org.opencontainers.image.ref.name": "26.8"}
    (root / "index.json").write_text(json.dumps(index))
    (root / "oci-layout").write_text(json.dumps({"imageLayoutVersion": "1.0.0"}))
    for entry in referrers["manifests"]:
        path = blobs / entry["digest"].split(":", 1)[1]
        doc = json.loads(path.read_bytes())
        assert doc.get("subject", {}).get("digest") == w.tree.manifest_digest


def _resolved(w: World, opts: Options) -> Resolved:
    """The build a lookup of `opts` would find, without a lookup: a check takes it."""
    entry = _installed(w, opts)
    t = w.tree
    return Resolved(
        abi_generation=2,
        platform=PLATFORM,
        request=REQUEST.spelling,
        version=t.predicate["clickhouse_version"],
        channel=t.predicate["channel"],
        build=t.predicate["build"],
        library_path=entry / t.library_name,
        dir=entry,
        digests={
            "manifest": t.manifest_digest,
            "layer": t.layer_digest,
            "index": None,
            "bundle": t.bundle_digest,
        },
        predicate=t.predicate,
        signed_by=t.keyid,
        source="cache",
        already_installed=True,
    )


Call = Callable[[World, Options], object]


def _then(before: Callable[[World, Options], object], call: Callable[[Options], object]) -> Call:
    def run(w: World, opts: Options) -> object:
        before(w, opts)
        return call(opts)

    return run


def _goldens(opts: Options) -> object:
    return fetch_signed("", SUBJECT, C.PREDICATE_TYPE_GOLDENS, opts)


# Every public call that judges a signature or a stored record.
JUDGING: dict[str, Call] = {
    "ensure": lambda _w, o: ensure(REQUEST, o),
    "ensure, installed": _then(_installed, lambda o: ensure(REQUEST, o)),
    "ensure, installed, offline": _then(
        _installed, lambda o: ensure(REQUEST, replace(o, offline=True))
    ),
    "ensure, pre-seeded, offline": _then(
        _preseeded, lambda o: ensure(REQUEST, replace(o, offline=True))
    ),
    "ensure, writing a lock": lambda w, o: ensure(
        REQUEST, replace(o, lock_path=w.tmp / "new.lock", lock_write=True)
    ),
    "ensure, updating a lock": lambda w, o: ensure(
        REQUEST, replace(o, lock_path=w.tmp / "updated.lock", update=True)
    ),
    "ensure, frozen": lambda w, o: ensure(
        REQUEST, replace(o, lock_path=w.tmp / "chtypes.lock", frozen=True)
    ),
    "ensure, frozen, installed": _then(
        _installed,
        lambda o: ensure(
            REQUEST, replace(o, lock_path=Path(o.cache_dir).parent / "chtypes.lock", frozen=True)
        ),
    ),
    "resolve": lambda _w, o: resolve(REQUEST, o),
    "resolve_each": lambda _w, o: resolve_each(REQUEST, o),
    "resolve_installed": _then(_installed, lambda o: resolve_installed(REQUEST, PLATFORM, o)),
    "resolve_installed, pre-seeded": _then(
        _preseeded, lambda o: resolve_installed(REQUEST, PLATFORM, o)
    ),
    "check_installed": lambda w, o: check_installed(_resolved(w, o), o),
    "check_installed, offline": lambda w, o: check_installed(
        _resolved(w, o), replace(o, offline=True)
    ),
    "verify_installed": _then(_installed, verify_installed),
    "verify_installed, pre-seeded": _then(_preseeded, verify_installed),
    "prune": _then(_installed, lambda o: prune(o, keep=1)),
    "fetch_signed, goldens": lambda _w, o: _goldens(o),
    "fetch_signed, fixtures": lambda w, o: fetch_signed(
        "", w.fixtures, C.PREDICATE_TYPE_FIXTURES, o
    ),
}


def write_lock(w: World) -> None:
    """The lock the frozen calls follow, written by a call that trusts the key."""
    lock = w.tmp / "chtypes.lock"
    ensure(REQUEST, w.options("lock-cache", lock_path=lock, lock_write=True))


def revoke(w: World) -> str:
    return publish_revocation(w.tree)
