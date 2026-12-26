"""Installed entries of any signer, and a registry over HTTP whose answers a test
can break, for the tests of which installed build a call may use."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import TrustedKey
from chtypes._ocifetch._ensure import Options, Resolved
from chtypes._ocifetch._http import RetryPolicy
from chtypes._ocifetch._layout import VerifiedRecord, resolve_cache_root

from ._bundle_support import build_bundle
from ._registry_support import BuiltTree
from ._sign_support import trusted_key

PLATFORM = "linux-arm64"
PLANTED = b"a library some other writer put here"
UNKNOWN_KEYID = "0123456789abcdef"  # 16 hex, in no trust list

NO_SIGNER_TEXT = C.TEXT_ENTRY_NO_SIGNER
UNKNOWN_SIGNER_TEXT = C.TEXT_ENTRY_UNKNOWN_SIGNER
BOTH_TEXT = C.TEXT_ENTRY_BOTH_SIGNERS


def refusal(detail: str, request: str = "26.8", platform: str = PLATFORM) -> str:
    """The whole text of a refusal of `request`, for `platform`."""
    text = C.TEXT_ENTRY_NOT_USED.format(entry=detail, request=request, platform=platform)
    return f"chtypes: {text}"


def trust(tree: BuiltTree) -> tuple[TrustedKey, ...]:
    return (trusted_key(tree.keyid, tree.public_key),)


def options(tree: BuiltTree, cache: Path, **overrides) -> Options:
    fields = {
        "bases": (tree.base_url,),
        "cache_dir": cache,
        "system_dirs": (),
        "platform": PLATFORM,
        "trusted_keys": trust(tree),
        "retry": RetryPolicy(attempts=1),
    }
    fields.update(overrides)
    return Options(**fields)


def entry_dir(cache: Path, tree: BuiltTree) -> Path:
    digest = tree.manifest_digest.split(":", 1)[1]
    return resolve_cache_root(cache) / C.CACHE_UNPACKED_DIR / digest


def plant(
    root: Path, tree: BuiltTree, signed_by: str | None, *, library: bytes = PLANTED, **edit
) -> Path:
    """Write `tree`'s build into the layout at `root` by hand: a readable record
    that agrees with the library beside it and names `signed_by`, whatever the
    library is. `edit` changes members of the record."""
    fields = {
        "manifest": tree.manifest_digest,
        "layer": tree.layer_digest,
        "platform": PLATFORM,
        "version": tree.predicate["clickhouse_version"],
        "build": tree.predicate["build"],
        "channel": tree.predicate["channel"],
        "predicate": tree.predicate,
        "signed_by": signed_by,
        "library": tree.library_name,
        "library_sha256": hashlib.sha256(library).hexdigest(),
        "library_bytes": len(library),
        "bundle": tree.bundle_digest,
        "bundle_manifest": tree.referrer_manifest_digest,
    }
    fields.update(edit)
    record = VerifiedRecord(**fields)
    entry = root / C.CACHE_UNPACKED_DIR / tree.manifest_digest.split(":", 1)[1]
    entry.mkdir(parents=True)
    (entry / tree.library_name).write_bytes(library)
    (entry / C.CACHE_VERIFIED_RECORD).write_text(json.dumps(record.to_json()))
    return entry


def write_record(res: Resolved) -> None:
    """The record an entry holds beside the build `res` says is installed there."""
    record = VerifiedRecord(
        manifest=res.digests["manifest"],
        layer=res.digests["layer"],
        platform=res.platform,
        version=res.version,
        build=res.build,
        channel=res.channel,
        predicate=res.predicate,
        signed_by=res.signed_by,
        library=res.library_path.name,
        library_sha256="0" * 64,
        library_bytes=0,
        bundle=res.digests["bundle"],
        bundle_manifest=None,
    )
    (res.dir / C.CACHE_VERIFIED_RECORD).write_text(json.dumps(record.to_json()))


def files(entry: Path) -> dict[str, bytes]:
    """Every file of an entry and its bytes."""
    return {p.name: p.read_bytes() for p in sorted(entry.iterdir())}


def revocation_bundle(tree: BuiltTree, **edit) -> bytes:
    """A revocation of `tree`'s build, signed with the key that signed the build."""
    predicate = {
        name: tree.predicate[name]
        for name in ("abi", "abi_fingerprint", "os", "arch", "clickhouse_version", "build")
    }
    predicate |= {
        "manifest": tree.manifest_digest,
        "advisory": {"id": "TEST-0001", "url": "https://example.com/TEST-0001"},
        "class": "crash",
        "summary": "a test advisory",
        "superseded_by": "",
        "revoked_at": "2026-01-01T00:00:00Z",
    }
    predicate |= edit
    bundle = build_bundle(
        tree.seed,
        tree.keyid,
        subject_sha256=tree.layer_digest.split(":", 1)[1],
        predicate=predicate,
        predicate_type=C.PREDICATE_TYPE_REVOCATION,
    )
    return json.dumps(bundle).encode()


def publish_revocation(tree: BuiltTree, **edit) -> str:
    """List a revocation of `tree`'s build beside its signature, in its registry.
    `edit` changes members of its predicate.
    Returns the digest of the revocation's manifest."""

    def blob(kind: str, body: bytes) -> dict:
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        (tree.root / kind / digest).write_bytes(body)
        return {"digest": digest, "size": len(body)}

    layer = {"mediaType": C.MEDIA_TYPE_BUNDLE, **blob("blobs", revocation_bundle(tree, **edit))}
    manifest = {"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_MANIFEST, "layers": [layer]}
    entry = {
        "mediaType": C.MEDIA_TYPE_MANIFEST,
        "artifactType": C.REVOCATION_ARTIFACT_TYPE,
        **blob("manifests", json.dumps(manifest).encode()),
    }
    listing = tree.root / "referrers" / tree.manifest_digest
    doc = json.loads(listing.read_bytes())
    doc["manifests"].append(entry)
    listing.write_text(json.dumps(doc))
    return entry["digest"]


_ROUTE = re.compile(r"/((?:manifests|blobs|referrers)/[^/?]+)(?:\?.*)?$")


class Host:
    """A registry host over HTTP. It serves the repository at `root` (none: every
    route is a 404) and logs each route asked for, `manifests/<ref>`,
    `blobs/<digest>` or `referrers/<digest>`. `answers` replaces the answer of
    every route that starts with a key by a status, by a 200 with that body, or by
    what a function returns, once it does."""

    def __init__(
        self,
        root: Path | None = None,
        answers: Mapping[str, int | bytes | Callable[[], int | bytes | None]] | None = None,
    ) -> None:
        self.requests: list[str] = []
        self.answers = dict(answers or {})
        host = self
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # noqa: D102
                pass

            def do_GET(self) -> None:  # noqa: N802
                match = _ROUTE.search(self.path)
                route = match.group(1) if match else self.path
                with lock:
                    host.requests.append(route)
                answer = next((a for k, a in host.answers.items() if route.startswith(k)), None)
                if callable(answer):
                    answer = answer()
                if answer is None:
                    path = None if root is None else root / route
                    answer = path.read_bytes() if path is not None and path.is_file() else 404
                status, body = (200, answer) if isinstance(answer, bytes) else (answer, b"")
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                # A client that stops reading a body over its cap closes early.
                with contextlib.suppress(ConnectionError):
                    self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        # The interval is how long `stop` may wait for the loop to notice it.
        threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def base(self) -> str:
        address, port = self._httpd.server_address[:2]
        return f"http://{address}:{port}/chtypes/v1"

    def asked(self, prefix: str) -> list[str]:
        return [route for route in self.requests if route.startswith(prefix)]

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
