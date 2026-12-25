"""Which installed build a call may use (docs/guides/fetch-v1.md §9): one whose
recorded signer is in that call's own trust list, or any build when the call
allows unsigned ones, with one warning.

Every entry is on disk, most of them written by hand with a library of their own,
so each test reads the library's bytes back, not only the record beside them.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import shutil
import tarfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from _fetch_seams import (
    reset_revocation_memo_for_tests,
    use_dev_channel_for_tests,
    use_own_fingerprint_for_tests,
    use_prod_v2_for_tests,
)
from chtypes._abi2._decls import CHS_ABI_FINGERPRINT
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _ensure, _unpack
from chtypes._ocifetch._dsse import TrustedKey
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    check_installed,
    ensure,
    fetch_signed,
    list_installed,
    resolve_installed,
    verify_installed,
)
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactMissingError,
    ArtifactPinnedError,
    ArtifactRevokedError,
    ArtifactUnpublishedError,
    ArtifactUntrustedError,
    CacheUnusableError,
    FetchError,
    SourceForbiddenError,
    SourceRetiredError,
    SourceUnauthorizedError,
    SourceUnreachableError,
)
from chtypes._ocifetch._layout import _install_dir, read_verified_record, resolve_cache_root
from chtypes._ocifetch._lock import LockPin, load_lock, new_lock, save_lock
from chtypes._ocifetch._prune import prune
from chtypes._ocifetch._resolve import resolve

from . import _registry_support
from ._entry_support import (
    BOTH_TEXT,
    NO_SIGNER_TEXT,
    PLANTED,
    PLATFORM,
    UNKNOWN_KEYID,
    UNKNOWN_SIGNER_TEXT,
    Host,
    entry_dir,
    files,
    options,
    plant,
    publish_revocation,
    refusal,
    revocation_bundle,
    trust,
)
from ._registry_support import BuiltTree, build_tree
from ._sign_support import generate_keypair

NEWER = {"version": "26.8.16.1", "build": "20261101.000000"}
NEWEST = {"version": "26.8.17.1", "build": "20261201.000000"}
SIGNERS = pytest.mark.parametrize(
    ("signer", "detail"),
    [(None, NO_SIGNER_TEXT), (UNKNOWN_KEYID, UNKNOWN_SIGNER_TEXT)],
    ids=["no-signer", "unknown-signer"],
)
OPT_IN = pytest.mark.parametrize("opt_in", [False, True], ids=["strict", "opt-in"])


@pytest.fixture(autouse=True)
def _no_ambient_options(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        C.ENV_BASES_NAME,
        C.ENV_TRUSTED_KEYS_NAME,
        C.ENV_ALLOW_UNSIGNED_NAME,
        C.ENV_CACHE_NAME,
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def prod_v2() -> Iterator[None]:
    """The generation-2 contract, which has revocations."""
    restore = use_prod_v2_for_tests()
    reset_revocation_memo_for_tests()
    try:
        yield
    finally:
        reset_revocation_memo_for_tests()
        restore()


@pytest.fixture
def host() -> Iterator[Callable[..., Host]]:
    made: list[Host] = []

    def make(*args, **kwargs) -> Host:  # noqa: ANN002, ANN003
        made.append(Host(*args, **kwargs))
        return made[-1]

    yield make
    for h in made:
        h.stop()


def _library(entry: Path, tree: BuiltTree) -> bytes:
    return (entry / tree.library_name).read_bytes()


def _other(tmp_path: Path, name: str, seed: bytes | None = None, **build) -> BuiltTree:  # noqa: ANN003
    """Another build, in a registry no call here reads: something to plant."""
    return build_tree(
        tmp_path / f"other-{name}", seed=seed, library_bytes=f"library {name}".encode(), **build
    )


# --- the installed lookup --------------------------------------------------


@SIGNERS
def test_an_untrusted_entry_is_not_used(tmp_path: Path, signer: str | None, detail: str) -> None:
    """The lookup and an offline fetch refuse it with the whole text, and the
    listing and `verify` still show the record as it is."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, signer)
    before = files(entry)
    for call in (
        lambda: resolve_installed(Request("26.8"), PLATFORM, options(tree, cache)),
        lambda: ensure(Request("26.8"), options(tree, cache, offline=True)),
    ):
        with pytest.raises(ArtifactUntrustedError) as caught:
            call()
        assert str(caught.value) == refusal(detail)
        assert caught.value.code == "CHTYPES_ARTIFACT_UNTRUSTED"
    assert files(entry) == before
    (listed,) = list_installed(options(tree, cache))
    assert listed.signed_by == (signer or "")
    assert listed.digests["bundle"] == tree.bundle_digest
    (checked,) = verify_installed(options(tree, cache))
    assert checked.dir == entry and checked.version == listed.version


def test_both_kinds_of_untrusted_entry_are_named(tmp_path: Path) -> None:
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    plant(cache, tree, None)
    plant(cache, _other(tmp_path, "newer", **NEWER), UNKNOWN_KEYID)
    with pytest.raises(ArtifactUntrustedError) as caught:
        resolve_installed(Request("26.8"), PLATFORM, options(tree, cache))
    assert str(caught.value) == refusal(BOTH_TEXT)


def test_nothing_installed_is_still_a_miss(tmp_path: Path) -> None:
    """An entry of another line or platform was never going to answer, so it is
    not what the refusal is about."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    plant(cache, tree, None)
    assert resolve_installed(Request("26.9"), PLATFORM, options(tree, cache)) is None
    assert resolve_installed(Request("26.8"), "darwin-arm64", options(tree, cache)) is None


@SIGNERS
def test_the_opt_in_serves_it_with_one_warning(
    tmp_path: Path, signer: str | None, detail: str
) -> None:
    """It reports no signer and no bundle, even when its record names them."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, signer)
    opted = options(tree, cache, allow_unsigned=True)
    for resolved in (
        resolve_installed(Request("26.8"), PLATFORM, opted),
        ensure(Request("26.8"), options(tree, cache, allow_unsigned=True, offline=True)),
    ):
        assert resolved is not None and resolved.dir == entry
        assert resolved.signed_by == ""
        assert resolved.digests["bundle"] is None and resolved.digests["bundle_manifest"] is None
        assert resolved.digests["layer"] == tree.layer_digest
        assert resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)


@OPT_IN
def test_a_trusted_install_answers_before_a_newer_untrusted_one(
    tmp_path: Path, opt_in: bool
) -> None:
    """Wherever the newer one is: here in a system directory."""
    tree = build_tree(tmp_path / "registry")
    cache, system = tmp_path / "cache", tmp_path / "system"
    mine = plant(cache, tree, tree.keyid, library=tree.library_bytes)
    plant(system, _other(tmp_path, "newer", **NEWER), None)
    opts = options(tree, cache, system_dirs=(system,), allow_unsigned=opt_in)
    resolved = resolve_installed(Request("26.8"), PLATFORM, opts)
    assert resolved is not None and resolved.dir == mine
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()


def test_the_opt_in_serves_the_newest_untrusted_install(tmp_path: Path) -> None:
    tree = build_tree(tmp_path / "registry")
    cache, system = tmp_path / "cache", tmp_path / "system"
    plant(cache, tree, None)
    newest = plant(system, _other(tmp_path, "newer", **NEWER), UNKNOWN_KEYID)
    opts = options(tree, cache, system_dirs=(system,))
    with pytest.raises(ArtifactUntrustedError):
        resolve_installed(Request("26.8"), PLATFORM, opts)
    opts = options(tree, cache, system_dirs=(system,), allow_unsigned=True)
    resolved = resolve_installed(Request("26.8"), PLATFORM, opts)
    assert resolved is not None and resolved.dir == newest
    assert resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)


def test_the_development_channel_ignores_the_opt_in(tmp_path: Path) -> None:
    tree = build_tree(tmp_path / "registry", abi=2)
    cache = tmp_path / "cache"
    restore = use_dev_channel_for_tests()
    try:
        predicate = {**tree.predicate, "abi_fingerprint": CHS_ABI_FINGERPRINT}
        plant(resolve_cache_root(cache), tree, None, predicate=predicate)
        opts = Options(
            cache_dir=cache, system_dirs=(), platform=PLATFORM, offline=True, allow_unsigned=True
        )
        with pytest.raises(ArtifactUntrustedError) as caught:
            ensure(Request("26.8"), opts)
        assert str(caught.value) == refusal(NO_SIGNER_TEXT)
    finally:
        restore()


# --- builds already in a layout --------------------------------------------


def _seed_layout(cache: Path, tree: BuiltTree) -> None:
    """Copy `tree`'s build and its signature into the layout at `cache`, as a tool
    that copies an image into an OCI layout leaves them, with no record."""
    blobs = cache / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    descriptors = []
    for digest, artifact_type in (
        (tree.manifest_digest, C.ARTIFACT_TYPE),
        (tree.referrer_manifest_digest, C.MEDIA_TYPE_BUNDLE),
    ):
        body = (tree.root / "manifests" / digest).read_bytes()
        (blobs / digest.split(":", 1)[1]).write_bytes(body)
        descriptors.append(
            {
                "mediaType": C.MEDIA_TYPE_MANIFEST,
                "digest": digest,
                "size": len(body),
                "artifactType": artifact_type,
            }
        )
    for blob in (tree.root / "blobs").iterdir():
        shutil.copyfile(blob, blobs / blob.name.split(":", 1)[1])
    (cache / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    (cache / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_INDEX, "manifests": descriptors})
    )


@SIGNERS
@OPT_IN
def test_a_signed_build_in_the_layout_replaces_an_untrusted_record(
    tmp_path: Path, signer: str | None, detail: str, opt_in: bool
) -> None:
    """The scan passes over an entry only for a record this call trusts, so a
    record beside the signed blobs never hides them."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    _seed_layout(cache, tree)
    entry = plant(cache, tree, signer)
    opts = options(tree, cache, allow_unsigned=opt_in)
    resolved = resolve_installed(Request("26.8"), PLATFORM, opts)
    assert resolved is not None and resolved.signed_by == tree.keyid
    assert resolved.warnings == ()
    assert _library(entry, tree) == tree.library_bytes


@pytest.mark.parametrize("lookup", ["fetch", "resolve-installed"])
@pytest.mark.parametrize("seeded", ["cache", "system"])
def test_a_build_unpacked_from_a_layout_is_reported_already_installed(
    tmp_path: Path, seeded: str, lookup: str
) -> None:
    """This call unpacks it, but it was on the machine and no layer is downloaded.
    An offline fetch that a lock pins then says the same of the entry."""
    tree = build_tree(tmp_path / "registry")
    cache, entry = tmp_path / "cache", entry_dir(tmp_path / "cache", tree)
    _seed_layout(tmp_path / seeded, tree)
    assert not entry.exists()
    opts = options(tree, cache, offline=True, system_dirs=(tmp_path / "system",))
    if lookup == "fetch":
        resolved = ensure(Request("26.8"), opts)
    else:
        resolved = resolve_installed(Request("26.8"), PLATFORM, opts)
    assert resolved is not None and resolved.dir == entry
    assert _library(entry, tree) == tree.library_bytes
    assert resolved.already_installed and resolved.source == "cache"
    pinned = ensure(Request("26.8"), replace(opts, frozen=True, lock_path=_locked(tree, tmp_path)))
    assert pinned.dir == entry
    assert pinned.already_installed and pinned.source == "cache"


# --- the installed check ---------------------------------------------------


@SIGNERS
def test_the_installed_check_judges_the_signer(
    tmp_path: Path, signer: str | None, detail: str
) -> None:
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    plant(cache, tree, signer)
    (listed,) = list_installed(options(tree, cache))  # the record as it is
    listed = replace(listed, request="26.8")
    with pytest.raises(ArtifactUntrustedError) as caught:
        check_installed(listed, options(tree, cache))
    assert str(caught.value) == refusal(detail)
    opted = options(tree, cache, allow_unsigned=True)
    assert check_installed(listed, opted) == [C.TEXT_WARNING_UNSIGNED]
    served = resolve_installed(Request("26.8"), PLATFORM, opted)
    assert served is not None and check_installed(served, opted) == [], "the warning came twice"


# --- a fetch over an untrusted entry ---------------------------------------


@SIGNERS
@OPT_IN
def test_a_fetch_replaces_an_untrusted_entry_with_the_signed_build(
    tmp_path: Path, signer: str | None, detail: str, opt_in: bool
) -> None:
    """Whatever the call allows, the signature is looked for first."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, signer)
    resolved = ensure(Request("26.8"), options(tree, cache, allow_unsigned=opt_in))
    assert resolved.dir == entry and not resolved.already_installed
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()
    assert _library(entry, tree) == tree.library_bytes
    record = read_verified_record(entry)
    assert record is not None and record.signed_by == tree.keyid
    assert record.library_sha256 == tree.predicate["library_sha256"]
    assert sorted(p.name for p in entry.parent.iterdir()) == [entry.name]


@SIGNERS
def test_an_entry_stays_as_it_is_when_no_signature_verifies(
    tmp_path: Path, host, signer: str | None, detail: str
) -> None:
    tree = build_tree(tmp_path / "registry", signed=False, config_blob=True)
    cache = tmp_path / "cache"
    entry = plant(cache, tree, signer)
    before = files(entry)
    server = host(tree.root)
    opts = options(tree, cache, bases=(server.base,))
    with pytest.raises(ArtifactUntrustedError) as caught:
        ensure(Request("26.8"), opts)
    assert str(caught.value) == (
        f"chtypes: no trusted signature for 26.8 ({PLATFORM}) ({C.TEXT_HINT_ALLOW_UNSIGNED})"
    )
    assert files(entry) == before
    assert server.asked("referrers/"), "the signature was not looked for"
    assert not server.asked("blobs/")


def test_the_opt_in_serves_the_entry_when_no_signature_verifies(tmp_path: Path, host) -> None:
    tree = build_tree(tmp_path / "registry", signed=False, config_blob=True)
    cache = tmp_path / "cache"
    entry = plant(cache, tree, UNKNOWN_KEYID)
    before = files(entry)
    server = host(tree.root)
    resolved = ensure(
        Request("26.8"), options(tree, cache, bases=(server.base,), allow_unsigned=True)
    )
    assert resolved.dir == entry and resolved.already_installed
    assert resolved.signed_by == "" and resolved.digests["bundle"] is None
    assert resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
    assert files(entry) == before
    assert server.asked("referrers/") and not server.asked("blobs/")


@OPT_IN
def test_a_trusted_entry_is_served_without_a_signature_lookup(
    tmp_path: Path, host, opt_in: bool
) -> None:
    """And nothing untrusted is kept over it, however new."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    cache = tmp_path / "cache"
    entry = plant(cache, tree, tree.keyid, library=tree.library_bytes)
    plant(cache, _other(tmp_path, "newer", **NEWER), None)
    server = host(tree.root)
    resolved = ensure(
        Request("26.8"), options(tree, cache, bases=(server.base,), allow_unsigned=opt_in)
    )
    assert resolved.dir == entry and resolved.already_installed
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()
    assert server.requests == ["manifests/26.8"]


@OPT_IN
def test_a_trusted_entry_keeps_its_revocation_check(
    tmp_path: Path, host, prod_v2: None, opt_in: bool
) -> None:
    """A listing that names no signature leaves the status unread: one warning, or
    a refusal for a call that requires the check."""
    tree = build_tree(tmp_path / "registry", abi=2, signed=False, config_blob=True)
    cache = tmp_path / "cache"
    plant(resolve_cache_root(cache), tree, tree.keyid, library=tree.library_bytes)
    server = host(tree.root)
    resolved = ensure(
        Request("26.8"), options(tree, cache, bases=(server.base,), allow_unsigned=opt_in)
    )
    (warning,) = resolved.warnings
    assert f"revocation status not checked for manifest {tree.manifest_digest}" in warning
    assert resolved.signed_by == tree.keyid
    with pytest.raises(SourceUnreachableError, match="revocation status not checked"):
        ensure(
            Request("26.8"),
            options(
                tree,
                cache,
                bases=(server.base,),
                allow_unsigned=opt_in,
                require_revocation_check=True,
            ),
        )


# --- a signature source that cannot be read --------------------------------


def _unsigned(tmp_path: Path) -> BuiltTree:
    return build_tree(tmp_path / "registry", signed=False, config_blob=True)


UNKNOWN_DIGEST = "sha256:" + "e" * 64


def _listing(*artifact_types: str) -> bytes:
    """A referrers listing that names one referrer of each type."""
    entries = [
        {"mediaType": C.MEDIA_TYPE_MANIFEST, "digest": UNKNOWN_DIGEST, "size": 2, "artifactType": t}
        for t in artifact_types
    ]
    doc = {"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_INDEX, "manifests": entries}
    return json.dumps(doc).encode()


EMPTY_LISTING = _listing()
# More than any document of a signature lookup may be.
OVER_THE_CAP = b" " * (max(C.MANIFEST_MAX_BYTES, C.BUNDLE_MAX_BYTES) + 1)
ENTRY = pytest.mark.parametrize("installed", [False, True], ids=["first-install", "over-an-entry"])


def _opted_fetch(tmp_path: Path, tree: BuiltTree, installed: bool, *hosts: Host):  # noqa: ANN202
    cache = tmp_path / "cache"
    if installed:
        plant(cache, tree, None)
    bases = tuple(h.base for h in hosts)
    return ensure(Request("26.8"), options(tree, cache, bases=bases, allow_unsigned=True))


@ENTRY
@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (503, SourceUnreachableError),
        (b"not a listing", SourceUnreachableError),
        (OVER_THE_CAP, ArtifactCorruptError),
    ],
    ids=["unavailable", "unreadable", "over-the-cap"],
)
def test_an_unread_listing_fails_whatever_the_fallback_tag_answers(
    tmp_path: Path, host, installed: bool, answer: int | bytes, error: type[FetchError]
) -> None:
    """The fallback tag's 404 says there is no such tag, not what the referrers
    API would have listed."""
    tree = _unsigned(tmp_path)
    server = host(tree.root, {"referrers/": answer})
    with pytest.raises(error):
        _opted_fetch(tmp_path, tree, installed, server)
    assert server.asked("manifests/sha256-"), "the fallback tag was not asked"
    assert not server.asked(f"blobs/{tree.layer_digest}")


@ENTRY
def test_an_unread_fallback_tag_fails(tmp_path: Path, host, installed: bool) -> None:
    tree = _unsigned(tmp_path)
    server = host(tree.root, {"manifests/sha256-": 503})
    with pytest.raises(SourceUnreachableError):
        _opted_fetch(tmp_path, tree, installed, server)


@ENTRY
@pytest.mark.parametrize("down_first", [False, True], ids=["mirror-first", "down-first"])
def test_one_base_that_answers_is_enough(
    tmp_path: Path, host, installed: bool, down_first: bool
) -> None:
    """A mirror that says there is no signature is believed while another base is
    unreachable."""
    tree = _unsigned(tmp_path)
    mirror = host(tree.root)
    down = host(tree.root, {"referrers/": 503, "manifests/sha256-": 503})
    hosts = (down, mirror) if down_first else (mirror, down)
    resolved = _opted_fetch(tmp_path, tree, installed, *hosts)
    assert resolved.already_installed is installed
    assert resolved.signed_by == "" and resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
    expected = PLANTED if installed else tree.library_bytes
    assert resolved.library_path.read_bytes() == expected


PART = pytest.mark.parametrize("part", ["manifest", "bundle"])


def _route(tree: BuiltTree, part: str) -> str:
    """The route of the one listed signature's manifest, or of its bundle."""
    if part == "manifest":
        return f"manifests/{tree.referrer_manifest_digest}"
    return f"blobs/{tree.bundle_digest}"


@ENTRY
@PART
def test_an_unread_listed_signature_fails(tmp_path: Path, host, installed: bool, part: str) -> None:
    """The listing names a signature this call could not read, so it does not know
    that none verifies."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    route = _route(tree, part)
    server = host(tree.root, {route: 503})
    with pytest.raises(SourceUnreachableError):
        _opted_fetch(tmp_path, tree, installed, server)
    assert server.asked(route)


@ENTRY
@PART
@pytest.mark.parametrize(
    "answers", [(503, 404), (404, 503), (404,), (403, 404), (404, 401)], ids=str
)
def test_a_listed_signature_one_base_does_not_have_is_skipped(
    tmp_path: Path, host, installed: bool, part: str, answers: tuple[int, ...]
) -> None:
    tree = build_tree(tmp_path / "registry", config_blob=True)
    hosts = [host(tree.root, {_route(tree, part): status}) for status in answers]
    resolved = _opted_fetch(tmp_path, tree, installed, *hosts)
    assert resolved.signed_by == "" and resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
    assert all(h.asked(_route(tree, part)) for h in hosts)


LISTING_STEP = pytest.mark.parametrize(
    "route", ["referrers/", "manifests/sha256-"], ids=["api", "fallback-tag"]
)


@LISTING_STEP
@pytest.mark.parametrize(
    ("answers", "error"),
    [
        ((403,), SourceForbiddenError),
        ((403, 503), SourceForbiddenError),
        ((503, 403), SourceForbiddenError),
        ((401, 403), SourceUnauthorizedError),
        ((b"a page", 403), SourceForbiddenError),
        ((OVER_THE_CAP, 503), ArtifactCorruptError),
        ((503, OVER_THE_CAP), ArtifactCorruptError),
        ((OVER_THE_CAP, 403), ArtifactCorruptError),
        ((403, OVER_THE_CAP), SourceForbiddenError),
        ((503, 503), SourceUnreachableError),
        ((503, b"a page"), SourceUnreachableError),
    ],
    ids=[
        "403",
        "403-503",
        "503-403",
        "401-403",
        "page-403",
        "cap-503",
        "503-cap",
        "cap-403",
        "403-cap",
        "503-503",
        "503-page",
    ],
)
def test_a_listing_no_base_answers_fails_with_the_first_lasting_failure(
    tmp_path: Path, host, route: str, answers: tuple[int | bytes, ...], error: type[FetchError]
) -> None:
    """A refusal or a body over the cap is the code, whichever base gave it, and a
    failure that may pass only when every base's is one."""
    tree = _unsigned(tmp_path)
    hosts = [host(tree.root, {route: answer}) for answer in answers]
    with pytest.raises(error):
        _opted_fetch(tmp_path, tree, False, *hosts)
    assert all(h.asked(route) for h in hosts)


@LISTING_STEP
@pytest.mark.parametrize("answered", [404, EMPTY_LISTING], ids=["404", "empty"])
@pytest.mark.parametrize("failed", [503, 403, OVER_THE_CAP], ids=["503", "403", "over-the-cap"])
@pytest.mark.parametrize("answered_first", [True, False], ids=["answered-first", "failed-first"])
def test_a_listing_one_base_answers_and_another_fails_is_answered(
    tmp_path: Path, host, route: str, answered: int | bytes, failed: int | bytes, answered_first
) -> None:
    tree = _unsigned(tmp_path)
    answers = (answered, failed) if answered_first else (failed, answered)
    hosts = [host(tree.root, {route: answer}) for answer in answers]
    resolved = _opted_fetch(tmp_path, tree, False, *hosts)
    refused = f" answered {failed}" if failed == 403 else ""
    assert resolved.signed_by == "" and len(resolved.warnings) == 1
    assert resolved.warnings[0].startswith(C.TEXT_WARNING_UNSIGNED)
    assert resolved.warnings[0].endswith(refused or C.TEXT_WARNING_UNSIGNED)
    assert ("; the signature listing at " in resolved.warnings[0]) == bool(refused)
    assert all(h.asked(route) for h in hosts)


@LISTING_STEP
def test_every_unsigned_warning_names_a_refused_listing(tmp_path: Path, host, route: str) -> None:
    """An installed entry's, a lookup's and a signed document's as a fetch's."""
    tree = _unsigned(tmp_path)
    first, second = host(tree.root, {route: 403}), host(tree.root, {route: EMPTY_LISTING})
    warnings = [_opted_fetch(tmp_path, tree, True, first, second).warnings]
    opts = options(tree, tmp_path / "other", bases=(first.base, second.base), allow_unsigned=True)
    warnings.append(resolve(Request("26.8"), opts)[1])
    out = fetch_signed("", tree.manifest_digest, C.PREDICATE_TYPE_ARTIFACT, opts)
    warnings.append(out["warnings"])
    listing = first.base.replace("/chtypes/", "/v2/chtypes/") + f"/{route[:-1]}"
    for said in warnings:
        assert len(said) == 1 and said[0].startswith(
            f"{C.TEXT_WARNING_UNSIGNED}; the signature listing at {listing}"
        )
        assert said[0].endswith(" answered 403")


def test_the_first_unread_lookup_names_the_failure(tmp_path: Path, host) -> None:
    """Two lookups fail here, the listing's API and the one signature the fallback
    tag lists: the call fails with the first one's answer."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    route = f"manifests/{tree.referrer_manifest_digest}"
    server = host(tree.root, {"referrers/": 503, route: 503})
    with pytest.raises(SourceUnreachableError) as caught:
        _opted_fetch(tmp_path, tree, False, server)
    assert "/referrers/" in str(caught.value) and tree.referrer_manifest_digest not in str(
        caught.value
    )


def test_resolve_and_a_lock_fail_on_an_unread_source_too(tmp_path: Path, host) -> None:
    tree = _unsigned(tmp_path)
    server = host(tree.root, {"referrers/": 503})
    opts = options(tree, tmp_path / "cache", bases=(server.base,), allow_unsigned=True)
    with pytest.raises(SourceUnreachableError):
        resolve(Request("26.8"), opts)
    # The host platform's build is signed, and another platform's cannot be read.
    both = tmp_path / "both"
    darwin = build_tree(both, os_name="darwin", signed=False, config_blob=True)
    index = json.loads((darwin.root / "manifests" / "26.8").read_bytes())
    mine = build_tree(
        both, library_bytes=b"the other library", extra_index_manifests=index["manifests"]
    )
    server = host(mine.root, {f"referrers/{darwin.manifest_digest}": 503})
    lock = tmp_path / "chtypes.lock"
    opts = options(
        mine,
        tmp_path / "cache-lock",
        bases=(server.base,),
        allow_unsigned=True,
        lock_path=lock,
        lock_write=True,
    )
    with pytest.raises(SourceUnreachableError):
        ensure(Request("26.8"), opts)
    assert not lock.exists()


def test_without_the_opt_in_an_unread_source_is_untrusted(tmp_path: Path, host) -> None:
    tree = _unsigned(tmp_path)
    server = host(tree.root, {"referrers/": 503})
    with pytest.raises(ArtifactUntrustedError, match="no trusted signature for 26.8"):
        ensure(Request("26.8"), options(tree, tmp_path / "cache", bases=(server.base,)))


# --- which base answers a signature lookup ----------------------------------


NO_SIGNATURE = pytest.mark.parametrize(
    "answer",
    [EMPTY_LISTING, _listing(C.GOLDENS_ARTIFACT_TYPE), 404, 401, 403, 503, b"a page", OVER_THE_CAP],
    ids=["empty", "goldens-only", "404", "401", "403", "503", "unreadable", "over-the-cap"],
)


def _two_bases(tmp_path: Path, tree: BuiltTree, *hosts: Host, **fields):  # noqa: ANN003, ANN202
    return options(tree, tmp_path / "cache", bases=tuple(h.base for h in hosts), **fields)


@OPT_IN
@NO_SIGNATURE
def test_a_listing_that_names_no_signature_goes_on_to_the_next_base(
    tmp_path: Path, host, opt_in: bool, answer: int | bytes
) -> None:
    """Every base's referrers API is asked before any base's fallback tag, so a
    second base that has the API alone is enough."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    first = host(tree.root, {"referrers/": answer, "manifests/sha256-": 404})
    second = host(tree.root, {"manifests/sha256-": 404})
    opts = _two_bases(tmp_path, tree, first, second, allow_unsigned=opt_in)
    resolved = ensure(Request("26.8"), opts)
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()
    assert first.asked("referrers/") and second.asked("referrers/")
    assert not first.asked("manifests/sha256-") and not second.asked("manifests/sha256-")


@OPT_IN
@NO_SIGNATURE
def test_a_fallback_tag_that_names_no_signature_goes_on_to_the_next_base(
    tmp_path: Path, host, opt_in: bool, answer: int | bytes
) -> None:
    tree = build_tree(tmp_path / "registry", config_blob=True)
    first = host(tree.root, {"referrers/": EMPTY_LISTING, "manifests/sha256-": answer})
    second = host(tree.root, {"referrers/": 404})
    opts = _two_bases(tmp_path, tree, first, second, allow_unsigned=opt_in)
    resolved = ensure(Request("26.8"), opts)
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()


def test_resolve_and_a_lock_ask_the_next_base_too(tmp_path: Path, host) -> None:
    """The listings of both platforms' builds are empty at the first base."""
    both = tmp_path / "registry"
    darwin = build_tree(both, os_name="darwin")
    index = json.loads((darwin.root / "manifests" / "26.8").read_bytes())
    tree = build_tree(
        both,
        seed=darwin.seed,
        library_bytes=b"the other library",
        extra_index_manifests=index["manifests"],
    )
    first = host(tree.root, {"referrers/": EMPTY_LISTING, "manifests/sha256-": 404})
    second = host(tree.root, {"manifests/sha256-": 404})
    lock = tmp_path / "chtypes.lock"
    opts = _two_bases(tmp_path, tree, first, second)
    resolutions, warnings = resolve(Request("26.8"), opts)
    assert len(resolutions) == 2 and warnings == []
    ensure(Request("26.8"), replace(opts, lock_path=lock, lock_write=True))
    pins = json.loads(lock.read_bytes())["requests"]["26.8"]
    assert {pin["bundle"] for pin in pins.values()} == {tree.bundle_digest, darwin.bundle_digest}


@OPT_IN
@NO_SIGNATURE
def test_a_signed_document_asks_the_next_base_too(
    tmp_path: Path, host, opt_in: bool, answer: int | bytes
) -> None:
    """A document fetched by its own digest, not as a build, has the same lookup."""
    tree = build_tree(tmp_path / "registry")
    first = host(tree.root, {"referrers/": answer, "manifests/sha256-": 404})
    second = host(tree.root, {"manifests/sha256-": 404})
    opts = _two_bases(tmp_path, tree, first, second, allow_unsigned=opt_in)
    out = fetch_signed("", tree.manifest_digest, C.PREDICATE_TYPE_ARTIFACT, opts)
    assert out["digests"]["bundle"] == tree.bundle_digest
    assert out["statement"] == tree.predicate and out["warnings"] == []


API, TAG = "referrers/", "manifests/sha256-"


@pytest.mark.parametrize(
    ("answers", "error"),
    [
        ({API: 503, TAG: 404}, SourceUnreachableError),
        ({API: EMPTY_LISTING, TAG: 403}, SourceForbiddenError),
        ({API: OVER_THE_CAP, TAG: 404}, ArtifactCorruptError),
        ({"manifest": 503}, SourceUnreachableError),
        ({"manifest": b"a page"}, ArtifactCorruptError),
        ({"bundle": 403}, SourceForbiddenError),
        ({"bundle": b"a page"}, ArtifactCorruptError),
        ({"bundle": OVER_THE_CAP}, ArtifactCorruptError),
    ],
    ids=[
        "api-503",
        "tag-403",
        "api-over-the-cap",
        "manifest-503",
        "manifest-wrong-bytes",
        "bundle-403",
        "bundle-wrong-bytes",
        "bundle-over-the-cap",
    ],
)
def test_a_signed_document_fails_when_its_signature_is_unread(
    tmp_path: Path, host, answers: dict[str, int | bytes], error: type[FetchError]
) -> None:
    """The opt-in takes one with no signature, never one whose signature, or the
    listing that would name it, could not be read."""
    tree = build_tree(tmp_path / "registry")
    routes = {r if r in (API, TAG) else _route(tree, r): a for r, a in answers.items()}
    server = host(tree.root, routes)
    for opt_in, expected in ((False, ArtifactUntrustedError), (True, error)):
        opts = _two_bases(tmp_path, tree, server, allow_unsigned=opt_in)
        with pytest.raises(expected):
            fetch_signed("", tree.manifest_digest, C.PREDICATE_TYPE_ARTIFACT, opts)
    assert not server.asked(f"blobs/{tree.layer_digest}")


@pytest.mark.parametrize(
    "answers",
    [{API: 404, TAG: 404}, {API: EMPTY_LISTING, TAG: 404}, {"manifest": 404}, {"bundle": 404}],
    ids=["no-listing", "empty-listing", "no-manifest", "no-bundle"],
)
def test_a_signed_document_no_base_has_a_signature_for_needs_the_opt_in(
    tmp_path: Path, host, answers: dict[str, int | bytes]
) -> None:
    tree = build_tree(tmp_path / "registry")
    routes = {r if r in (API, TAG) else _route(tree, r): a for r, a in answers.items()}
    opts = _two_bases(tmp_path, tree, host(tree.root, routes))
    with pytest.raises(ArtifactUntrustedError, match="no trusted signature for"):
        fetch_signed("", tree.manifest_digest, C.PREDICATE_TYPE_ARTIFACT, opts)
    opts = replace(opts, allow_unsigned=True)
    out = fetch_signed("", tree.manifest_digest, C.PREDICATE_TYPE_ARTIFACT, opts)
    assert out["warnings"] == [C.TEXT_WARNING_UNSIGNED] and out["statement"] is None


def test_a_signed_document_is_signed_whatever_else_is_unread(tmp_path: Path, host) -> None:
    """The referrers API answers nowhere, and the fallback tag names a signature
    that verifies."""
    tree = build_tree(tmp_path / "registry")
    opts = _two_bases(tmp_path, tree, host(tree.root, {API: 503}), allow_unsigned=True)
    out = fetch_signed("", tree.manifest_digest, C.PREDICATE_TYPE_ARTIFACT, opts)
    assert out["statement"] == tree.predicate and out["warnings"] == []


@OPT_IN
@PART
@pytest.mark.parametrize("status", [404, 401, 403, 503])
def test_a_signature_one_base_does_not_serve_is_asked_of_the_next(
    tmp_path: Path, host, opt_in: bool, part: str, status: int
) -> None:
    tree = build_tree(tmp_path / "registry", config_blob=True)
    first, second = host(tree.root, {_route(tree, part): status}), host(tree.root)
    opts = _two_bases(tmp_path, tree, first, second, allow_unsigned=opt_in)
    resolved = ensure(Request("26.8"), opts)
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()


@PART
@pytest.mark.parametrize(
    ("answers", "error"),
    [
        ((403, 503), SourceForbiddenError),
        ((503, 403), SourceForbiddenError),
        ((401, 403), SourceUnauthorizedError),
        ((403, 401), SourceForbiddenError),
    ],
    ids=["403-503", "503-403", "401-403", "403-401"],
)
def test_a_signature_no_base_serves_fails_with_the_first_refusal(
    tmp_path: Path, host, part: str, answers: tuple[int, int], error: type[FetchError]
) -> None:
    tree = build_tree(tmp_path / "registry", config_blob=True)
    hosts = [host(tree.root, {_route(tree, part): status}) for status in answers]
    with pytest.raises(error):
        _opted_fetch(tmp_path, tree, False, *hosts)
    assert all(h.asked(_route(tree, part)) for h in hosts)


WRONG = pytest.mark.parametrize(
    "wrong",
    [b'{"mediaType": "another document"}', b"<p>a page</p>", OVER_THE_CAP],
    ids=["another-document", "a-page", "over-the-cap"],
)


@PART
@WRONG
@pytest.mark.parametrize(
    "before",
    [(), (404,), (503,), (403,)],
    ids=["first", "after-404", "after-503", "after-403"],
)
def test_wrong_bytes_for_a_signature_end_its_lookup(
    tmp_path: Path, host, part: str, wrong: bytes, before: tuple[int, ...]
) -> None:
    """No base after the one that served them is asked, and the signature counts as
    never read: the call does not go on to take the build unsigned."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    route = _route(tree, part)
    hosts = [host(tree.root, {route: answer}) for answer in (*before, wrong)]
    after = host(tree.root)
    for opt_in, error in ((False, ArtifactUntrustedError), (True, ArtifactCorruptError)):
        opts = _two_bases(tmp_path, tree, *hosts, after, allow_unsigned=opt_in)
        with pytest.raises(error):
            ensure(Request("26.8"), opts)
    assert len(hosts[-1].asked(route)) == 2 and not after.asked(route)
    assert not any(h.asked(f"blobs/{tree.layer_digest}") for h in (*hosts, after))
    assert not entry_dir(tmp_path / "cache", tree).exists()


@PART
@WRONG
@pytest.mark.parametrize("absent_first", [True, False], ids=["404-first", "wrong-first"])
def test_a_signature_one_base_lacks_and_another_garbles_is_corrupt(
    tmp_path: Path, host, part: str, wrong: bytes, absent_first: bool
) -> None:
    """One base says it has no such document, and the other shows there is one."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    answers = (404, wrong) if absent_first else (wrong, 404)
    hosts = [host(tree.root, {_route(tree, part): answer}) for answer in answers]
    with pytest.raises(ArtifactCorruptError):
        _opted_fetch(tmp_path, tree, False, *hosts)
    assert not any(h.asked(f"blobs/{tree.layer_digest}") for h in hosts)


@OPT_IN
def test_a_signature_served_as_wrong_bytes_is_passed_over(
    tmp_path: Path, host, opt_in: bool
) -> None:
    """The next one listed verifies, so the build is signed."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    doc = json.loads((tree.root / "referrers" / tree.manifest_digest).read_bytes())
    doc["manifests"] = json.loads(_listing(C.MEDIA_TYPE_BUNDLE))["manifests"] + doc["manifests"]
    server = host(
        tree.root,
        {"referrers/": json.dumps(doc).encode(), f"manifests/{UNKNOWN_DIGEST}": b"a page"},
    )
    resolved = ensure(Request("26.8"), _two_bases(tmp_path, tree, server, allow_unsigned=opt_in))
    assert server.asked(f"manifests/{UNKNOWN_DIGEST}")
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()


@pytest.mark.parametrize("route", ["referrers/", "manifest", "bundle"])
def test_a_retired_base_ends_a_signature_lookup(tmp_path: Path, host, route: str) -> None:
    tree = build_tree(tmp_path / "registry", config_blob=True)
    route = route if route.endswith("/") else _route(tree, route)
    first, second = host(tree.root, {route: 410}), host(tree.root)
    for opt_in in (False, True):
        with pytest.raises(SourceRetiredError):
            ensure(
                Request("26.8"),
                _two_bases(tmp_path, tree, first, second, allow_unsigned=opt_in),
            )
    assert not second.requests


@pytest.mark.parametrize("status", [404, 401, 403, 503])
def test_a_locked_bundle_one_base_does_not_serve_is_asked_of_the_next(
    tmp_path: Path, host, status: int
) -> None:
    tree = build_tree(tmp_path / "registry")
    lock = _locked(tree, tmp_path)
    route = _route(tree, "bundle")
    first, second = host(tree.root, {route: status}), host(tree.root)
    opts = _two_bases(tmp_path, tree, first, second, lock_path=lock, frozen=True)
    assert ensure(Request("26.8"), opts).signed_by == tree.keyid
    # Bytes that are not the bundle end the lookup.
    wrong, after = host(tree.root, {route: b"a page"}), host(tree.root)
    opts = replace(opts, cache_dir=tmp_path / "other-cache", bases=(wrong.base, after.base))
    with pytest.raises(ArtifactCorruptError):
        ensure(Request("26.8"), opts)
    assert not after.asked(route)


@pytest.mark.parametrize("installed", [False, True], ids=["candidate", "installed"])
@pytest.mark.parametrize("at", ["listing", "manifest", 403, 401])
def test_a_revocation_only_the_next_base_has_is_found(
    tmp_path: Path, host, prod_v2: None, installed: bool, at: str | int
) -> None:
    """The first base lists nothing, or lists the revocation and does not serve it."""
    tree = build_tree(tmp_path / "registry", abi=2)
    revocation = publish_revocation(tree)
    if at == "listing":
        answers = {"referrers/": EMPTY_LISTING, "manifests/sha256-": 404}
    else:
        answers = {f"manifests/{revocation}": 404 if at == "manifest" else at}
    first, second = host(tree.root, answers), host(tree.root, {"manifests/sha256-": 404})
    if installed:
        plant(resolve_cache_root(tmp_path / "cache"), tree, tree.keyid, library=tree.library_bytes)
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        ensure(Request("26.8"), _two_bases(tmp_path, tree, first, second))


# --- a newer install beside the candidate ----------------------------------


@SIGNERS
@OPT_IN
def test_a_signed_candidate_installs_beside_a_newer_untrusted_install(
    tmp_path: Path, signer: str | None, detail: str, opt_in: bool
) -> None:
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    plant(cache, _other(tmp_path, "newer", **NEWER), signer)
    resolved = ensure(Request("26.8"), options(tree, cache, allow_unsigned=opt_in))
    assert resolved.dir == entry_dir(cache, tree) and resolved.signed_by == tree.keyid
    assert resolved.warnings == ()
    assert resolved.library_path.read_bytes() == tree.library_bytes


def test_a_newer_trusted_install_is_kept_over_an_unsigned_candidate(tmp_path: Path, host) -> None:
    """The newest trusted one, even beside a newer untrusted one, and with no
    warning about a signature."""
    tree = _unsigned(tmp_path)
    cache = tmp_path / "cache"
    signed = _other(tmp_path, "signed", seed=tree.seed, **NEWER)
    kept = plant(cache, signed, tree.keyid, library=signed.library_bytes)
    plant(cache, _other(tmp_path, "newest", **NEWEST), None)
    server = host(tree.root)
    resolved = ensure(
        Request("26.8"), options(tree, cache, bases=(server.base,), allow_unsigned=True)
    )
    assert resolved.dir == kept and resolved.signed_by == tree.keyid
    (warning,) = resolved.warnings
    assert warning != C.TEXT_WARNING_UNSIGNED and NEWER["version"] in warning
    assert not server.asked(f"blobs/{tree.layer_digest}")


def test_a_newer_untrusted_install_is_kept_over_an_unsigned_candidate(tmp_path: Path, host) -> None:
    tree = _unsigned(tmp_path)
    cache = tmp_path / "cache"
    plant(cache, _other(tmp_path, "newer", **NEWER), None)
    kept = plant(cache, _other(tmp_path, "newest", **NEWEST), UNKNOWN_KEYID)
    server = host(tree.root)
    opts = options(tree, cache, bases=(server.base,), allow_unsigned=True)
    resolved = ensure(Request("26.8"), opts)
    assert resolved.dir == kept and resolved.signed_by == ""
    first, second = resolved.warnings
    assert first == C.TEXT_WARNING_UNSIGNED and NEWEST["version"] in second
    assert not server.asked(f"blobs/{tree.layer_digest}")
    # The same beside an untrusted entry at the candidate's own manifest.
    plant(cache, tree, None)
    assert ensure(Request("26.8"), opts).warnings == (first, second)


def test_a_newer_unsigned_candidate_installs_beside_an_older_signed_install(
    tmp_path: Path,
) -> None:
    tree = build_tree(tmp_path / "registry", signed=False, config_blob=True, **NEWER)
    cache = tmp_path / "cache"
    older = _other(tmp_path, "older", seed=tree.seed)
    plant(cache, older, tree.keyid, library=older.library_bytes)
    resolved = ensure(Request("26.8"), options(tree, cache, allow_unsigned=True))
    assert resolved.dir == entry_dir(cache, tree) and resolved.signed_by == ""
    assert resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
    assert resolved.library_path.read_bytes() == tree.library_bytes


# --- prune -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("signers", "keep", "removed"),
    [
        # Oldest first, "t" trusted, "u" not.
        ("tu", 1, []),
        ("ut", 1, [0]),
        ("uu", 1, [0]),
        ("tt", 1, [0]),
        ("ttu", 1, [0]),
        ("ttu", 2, []),
        ("tut", 1, [0, 1]),
        ("tut", 2, []),
        ("uut", 2, [0]),
        ("tuu", 1, [1]),
    ],
)
def test_prune_keeps_a_build_no_equally_trusted_one_supersedes(
    tmp_path: Path, signers: str, keep: int, removed: list[int]
) -> None:
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entries = [
        plant(
            cache,
            _other(tmp_path, str(i), version=f"26.8.{i + 1}.1", build=f"2026010{i}.000000"),
            tree.keyid if signer == "t" else None,
        )
        for i, signer in enumerate(signers)
    ]
    out = prune(options(tree, cache), keep=keep)
    assert sorted(entries.index(s.dir) for s in out) == removed
    assert [i for i, e in enumerate(entries) if not e.exists()] == removed


# --- the install step ------------------------------------------------------


class _Renames:
    """Runs a step of the test's own right before a chosen rename of `entry`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, entry: Path) -> None:
        self.entry = entry
        self.before_install: list[Callable[[], object]] = []  # a rename onto `entry`
        self.before_aside: list[Callable[[], object]] = []  # a rename of `entry` away
        self.moved_aside = 0
        self._lock = threading.Lock()
        real = os.rename

        def rename(src, dst, **kwargs):  # noqa: ANN001, ANN003, ANN202
            with self._lock:
                steps = []
                if Path(src) == entry:
                    self.moved_aside += 1
                    steps = self.before_aside
                elif Path(dst) == entry:
                    steps = self.before_install
                step = steps.pop(0) if steps else None
            if step is not None:
                step()
            return real(src, dst, **kwargs)

        monkeypatch.setattr(os, "rename", rename)


def test_an_entry_that_lands_before_the_rename_is_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer's entry appears after the first look, so the rename fails:
    an untrusted one is replaced, and a trusted one is kept."""
    tree = build_tree(tmp_path / "registry")
    for signer, kept in ((None, tree.library_bytes), (tree.keyid, PLANTED)):
        cache = tmp_path / f"cache-{signer}"
        entry = entry_dir(cache, tree)
        with monkeypatch.context() as patch:
            renames = _Renames(patch, entry)
            renames.before_install.append(lambda c=cache, s=signer: plant(c, tree, s))
            resolved = ensure(Request("26.8"), options(tree, cache))
        assert renames.moved_aside == (signer is None)
        assert resolved.dir == entry and resolved.signed_by == tree.keyid
        assert _library(entry, tree) == kept
        assert sorted(p.name for p in entry.parent.iterdir()) == [entry.name]


def test_an_entry_moved_aside_is_judged_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another installer replaces the untrusted entry after the second look and
    before the move: what was moved is trusted, so it goes back, revocation and
    all, and the result is read from it."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)

    def another_installer() -> None:
        shutil.rmtree(entry)
        plant(cache, tree, tree.keyid, library=b"another installer's copy", build="20269999.0")
        (entry / C.CACHE_REVOCATION_RECORD).write_bytes(b"theirs")

    renames = _Renames(monkeypatch, entry)
    renames.before_aside.append(another_installer)
    resolved = ensure(Request("26.8"), options(tree, cache))
    assert renames.moved_aside == 1
    assert _library(entry, tree) == b"another installer's copy"
    assert (entry / C.CACHE_REVOCATION_RECORD).read_bytes() == b"theirs"
    assert resolved.build == "20269999.0", "the result is not the entry in place"
    assert sorted(p.name for p in entry.parent.iterdir()) == [entry.name]


def test_a_replaced_entry_passes_on_its_revocation_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Byte for byte, in the entry from the moment it is in place, and also when
    another installer's build takes the place first."""
    tree = build_tree(tmp_path / "registry")
    stored = b'{"kept": "byte for byte"}\n'

    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(stored)
    seen: list[set[str]] = []
    real = os.rename

    def rename(src, dst, **kwargs):  # noqa: ANN001, ANN003, ANN202
        real(src, dst, **kwargs)
        if Path(dst) == entry:
            seen.append({p.name for p in entry.iterdir()})

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        ensure(Request("26.8"), options(tree, cache))
    assert _library(entry, tree) == tree.library_bytes
    assert (entry / C.CACHE_REVOCATION_RECORD).read_bytes() == stored
    assert len(seen) == 1 and C.CACHE_REVOCATION_RECORD in seen[0]

    for own in (None, b"theirs"):  # one the other installer's entry has is its own
        cache = tmp_path / f"raced-{own}"
        entry = plant(cache, tree, None)
        (entry / C.CACHE_REVOCATION_RECORD).write_bytes(stored)

        def another_installer(cache: Path = cache, own: bytes | None = own) -> None:
            there = plant(cache, tree, tree.keyid, library=b"another installer's copy")
            if own is not None:
                (there / C.CACHE_REVOCATION_RECORD).write_bytes(own)

        with monkeypatch.context() as patch:
            renames = _Renames(patch, entry)
            # The first try fails on the entry there.
            renames.before_install += [lambda: None, another_installer]
            ensure(Request("26.8"), options(tree, cache))
        assert _library(entry, tree) == b"another installer's copy"
        assert (entry / C.CACHE_REVOCATION_RECORD).read_bytes() == (own or stored)


def test_a_replaced_entry_passes_on_a_revocation_record_it_cannot_read(tmp_path: Path) -> None:
    """The record moves with its entry, unread: what this call could not read is
    still there for a reader that can. A directory in its place is one no reader
    can."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    (entry / C.CACHE_REVOCATION_RECORD).mkdir()
    (entry / C.CACHE_REVOCATION_RECORD / "inside").write_bytes(b"stored")
    ensure(Request("26.8"), options(tree, cache))
    assert _library(entry, tree) == tree.library_bytes
    assert (entry / C.CACHE_REVOCATION_RECORD / "inside").read_bytes() == b"stored"


def test_an_entry_whose_revocation_record_cannot_move_is_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install fails, and the entry is back where it was, record and all."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(b"stored")
    before = files(entry)
    src = entry.parent / "unpacked-by-this-call"
    src.mkdir()

    def nothing_moves_into_src() -> None:
        # A link to itself: nothing can be moved into it, whoever is asking.
        shutil.rmtree(src)
        src.symlink_to(src)

    renames = _Renames(monkeypatch, entry)
    renames.before_aside.append(nothing_moves_into_src)
    with pytest.raises(OSError):
        _install_dir(src, entry, lambda record: False)
    assert renames.moved_aside == 1
    assert files(entry) == before
    assert sorted(p.name for p in entry.parent.iterdir()) == sorted([entry.name, src.name])


def test_a_revocation_record_goes_to_an_entry_that_is_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install takes the record of the first entry it moves aside. Another
    installer's entry that it then moves aside and puts back gets that record."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(b"stored")

    def another_installer() -> None:
        shutil.rmtree(entry)
        plant(cache, tree, tree.keyid, library=b"another installer's copy")

    renames = _Renames(monkeypatch, entry)
    renames.before_install += [lambda: None, lambda: plant(cache, tree, None)]
    renames.before_aside += [lambda: None, another_installer]
    ensure(Request("26.8"), options(tree, cache))
    assert renames.moved_aside == 2
    assert _library(entry, tree) == b"another installer's copy"
    assert (entry / C.CACHE_REVOCATION_RECORD).read_bytes() == b"stored"


def test_a_plain_file_in_an_entrys_place_is_replaced(tmp_path: Path) -> None:
    """It is no entry and holds no revocation record."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = entry_dir(cache, tree)
    entry.parent.mkdir(parents=True)
    entry.write_bytes(b"not a directory")
    ensure(Request("26.8"), options(tree, cache))
    assert _library(entry, tree) == tree.library_bytes


def _at_once(n: int, call: Callable[[int], object]) -> list[object]:
    """`call(i)` on n threads; what each returned or raised."""
    out: list[object] = [None] * n

    def run(i: int) -> None:
        try:
            out[i] = call(i)
        except BaseException as exc:  # noqa: BLE001 - the caller asserts on it
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def test_installers_of_one_unsigned_build_do_not_replace_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All of them reach the install step with nothing installed. Each ends with a
    usable build, and the first one in place stays in place."""
    tree = _unsigned(tmp_path)
    cache = tmp_path / "cache"
    n = 8
    barrier = threading.Barrier(n)
    real = _ensure.write_verified_install

    def together(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        barrier.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(_ensure, "write_verified_install", together)
    renames = _Renames(monkeypatch, entry_dir(cache, tree))
    opts = options(tree, cache, allow_unsigned=True)
    results = _at_once(n, lambda _i: ensure(Request("26.8"), opts))
    for resolved in results:
        assert not isinstance(resolved, BaseException), resolved
        assert resolved.library_path.read_bytes() == tree.library_bytes
        assert resolved.signed_by == "" and resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
    assert renames.moved_aside == 0


def test_signed_and_unsigned_installers_at_once_each_end_with_a_usable_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half of them trust the signer and half do not and allow unsigned builds:
    every one ends with a usable build, a trusting one with the signed one."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    cache = tmp_path / "cache"
    n = 8
    barrier = threading.Barrier(n)
    real = _ensure.write_verified_install
    arrived = threading.local()

    def together(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if not hasattr(arrived, "once"):  # an install that goes in again does not wait
            arrived.once = True
            barrier.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(_ensure, "write_verified_install", together)
    signed = options(tree, cache)
    opted = options(tree, cache, allow_unsigned=True, trusted_keys=())
    results = _at_once(n, lambda i: ensure(Request("26.8"), signed if i % 2 else opted))
    for i, resolved in enumerate(results):
        assert not isinstance(resolved, BaseException), resolved
        assert resolved.library_path.read_bytes() == tree.library_bytes
        assert resolved.signed_by == (tree.keyid if i % 2 else "")


def test_an_unsigned_install_reports_the_trusted_build_it_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signed install of the same build lands first: the answer is that one,
    with its signer and no warning."""
    tree = _unsigned(tmp_path)
    cache = tmp_path / "cache"
    real = _ensure.write_verified_install

    def late(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        plant(cache, tree, tree.keyid)
        return real(*args, **kwargs)

    monkeypatch.setattr(_ensure, "write_verified_install", late)
    resolved = ensure(Request("26.8"), options(tree, cache, allow_unsigned=True))
    assert resolved.signed_by == tree.keyid and resolved.warnings == ()
    assert resolved.library_path.read_bytes() == PLANTED


def test_a_signed_build_another_installer_moved_away_goes_in_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host
) -> None:
    """Two calls that trust the signer, and an unsigned installer. The slow call
    looks at an untrusted entry; before it moves that entry, the quick one replaces
    it, so what the slow one moves is the quick one's signed build. The unsigned
    installer takes the free place before the slow one can put that back, and the
    quick one reads its entry back at that moment."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    server = host(tree.root)
    opts = options(tree, cache, bases=(server.base,))
    looked, placed, taken, read = (threading.Event() for _ in range(4))
    real_rename, real_read_back = os.rename, _ensure._installed_record
    out: dict[str, object] = {}

    def on(event: threading.Event) -> None:
        assert event.wait(30), "the interleaving did not happen"

    def rename(src, dst, **kwargs):  # noqa: ANN001, ANN003, ANN202
        if threading.current_thread().name == "slow" and not read.is_set():
            if Path(src) == entry:
                looked.set()
                on(placed)
            elif Path(dst) == entry and Path(src).name == "old":
                plant(cache, tree, None)
                taken.set()
                on(read)
        return real_rename(src, dst, **kwargs)

    def read_back(dest: Path):  # noqa: ANN202
        if threading.current_thread().name != "quick" or placed.is_set():
            return real_read_back(dest)
        placed.set()
        on(taken)
        try:
            return real_read_back(dest)
        finally:
            read.set()

    def call(name: str) -> threading.Thread:
        def run() -> None:
            try:
                out[name] = ensure(Request("26.8"), opts)
            except BaseException as exc:  # noqa: BLE001 - asserted on below
                out[name] = exc

        thread = threading.Thread(target=run, name=name)
        thread.start()
        return thread

    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(_ensure, "_installed_record", read_back)
    slow = call("slow")
    on(looked)
    quick = call("quick")
    slow.join()
    quick.join()
    assert read.is_set()
    for name in ("quick", "slow"):
        resolved = out[name]
        assert not isinstance(resolved, BaseException), (name, resolved)
        assert resolved.signed_by == tree.keyid and resolved.warnings == ()
        assert not resolved.already_installed
    assert len(server.asked("blobs/" + tree.layer_digest)) == 2, "one download each"
    assert _library(entry, tree) == tree.library_bytes
    record = read_verified_record(entry)
    assert record is not None and record.signed_by == tree.keyid
    assert sorted(p.name for p in entry.parent.iterdir()) == [entry.name]


CONTENDED = (
    "chtypes: {} is unusable as a cache: contended. Other processes kept putting their own "
    "build in its place; try again, or use another cache directory (CHTYPES_CACHE)."
)


def _taken_after_installs(
    monkeypatch: pytest.MonkeyPatch, times: int, take: Callable[[], object]
) -> list[int]:
    """Runs `take` after each of the first `times` installs; the installs so far."""
    installs = [0]
    real = _ensure.write_verified_install

    def install(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        dest = real(*args, **kwargs)
        installs[0] += 1
        if installs[0] <= times:
            shutil.rmtree(dest)
            take()
        return dest

    monkeypatch.setattr(_ensure, "write_verified_install", install)
    return installs


@SIGNERS
@pytest.mark.parametrize(
    "kind", ["fetch", "pinned", "pinned-opt-in", "pre-seeded", "pre-seeded-opt-in"]
)
def test_a_signed_build_an_untrusted_one_replaced_goes_in_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host,
    kind: str,
    signer: str | None,
    detail: str,
) -> None:
    """Up to seven times, from the one layer this call downloaded; the eighth time
    is an error of its own, and the untrusted build is never the answer: not to a
    pinned call that allows unsigned builds either."""
    tree = build_tree(tmp_path / "registry")
    server = host(tree.root)
    lock = {}
    if kind.startswith("pinned"):
        lock = {"lock_path": _locked(tree, tmp_path), "frozen": True}
    for times in (1, 7, 8):
        cache = tmp_path / f"cache-{times}"
        entry = entry_dir(cache, tree)
        opt_in, seeded = kind.endswith("-opt-in"), kind.startswith("pre-seeded")
        opts = options(tree, cache, bases=(server.base,), allow_unsigned=opt_in, **lock)
        server.requests.clear()
        if seeded:
            _seed_layout(cache, tree)
        with monkeypatch.context() as patch:
            installs = _taken_after_installs(
                patch, times, lambda c=cache, s=signer: plant(c, tree, s)
            )
            if seeded:
                if times == 8 and opt_in:  # the lookup goes on, and may use the untrusted one
                    resolved = resolve_installed(Request("26.8"), PLATFORM, opts)
                    assert resolved is not None and resolved.signed_by == ""
                    assert resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
                    continue
                if times == 8:  # the lookup goes on, and answers as with no such blobs
                    with pytest.raises(ArtifactUntrustedError) as caught:
                        resolve_installed(Request("26.8"), PLATFORM, opts)
                    assert str(caught.value) == refusal(detail)
                    continue
                resolved = resolve_installed(Request("26.8"), PLATFORM, opts)
            elif times == 8:
                with pytest.raises(CacheUnusableError) as contended:
                    ensure(Request("26.8"), opts)
                assert str(contended.value) == CONTENDED.format(entry)
                error = contended.value
                assert (error.path, error.reason, error.os_error) == (str(entry), "contended", None)
                assert _library(entry, tree) == PLANTED and installs[0] == 8
                continue
            else:
                resolved = ensure(Request("26.8"), opts)
        assert installs[0] == times + 1
        assert resolved is not None and resolved.dir == entry
        assert resolved.signed_by == tree.keyid and resolved.warnings == ()
        assert _library(entry, tree) == tree.library_bytes
        assert len(server.asked("blobs/" + tree.layer_digest)) == (not seeded)


def test_a_signed_build_removed_before_it_is_read_back_goes_in_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host
) -> None:
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    server = host(tree.root)
    installs = _taken_after_installs(monkeypatch, 1, lambda: None)
    monkeypatch.setattr(_ensure, "_READ_BACK_S", 0.05)
    resolved = ensure(Request("26.8"), options(tree, cache, bases=(server.base,)))
    assert installs[0] == 2 and resolved.signed_by == tree.keyid
    assert _library(entry_dir(cache, tree), tree) == tree.library_bytes
    assert len(server.asked("blobs/" + tree.layer_digest)) == 1


def test_a_signed_build_removed_every_time_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing took its place, so it is not contended: the error says it is gone."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    installs = _taken_after_installs(monkeypatch, 8, lambda: None)
    monkeypatch.setattr(_ensure, "_READ_BACK_S", 0.05)
    with pytest.raises(ArtifactMissingError) as caught:
        ensure(Request("26.8"), options(tree, cache))
    entry = entry_dir(cache, tree)
    assert str(caught.value) == f"chtypes: the build installed at {entry} was removed"
    assert installs[0] == 8


def test_a_build_that_goes_in_again_is_the_calls_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host, prod_v2: None
) -> None:
    """The first time, the call keeps another installer's signed entry, which is
    removed before it is read back. The second time it installs its own build
    into the empty place, so it makes no installed-build revocation check, which
    is for another installer's: the listing is asked for once, to find the
    signature."""
    tree = build_tree(tmp_path / "registry", abi=2)
    server = host(tree.root)
    cache = tmp_path / "cache"
    entry = entry_dir(cache, tree)
    installs = _taken_after_installs(monkeypatch, 1, lambda: None)
    monkeypatch.setattr(_ensure, "_READ_BACK_S", 0.05)
    other = resolve_cache_root(cache)
    _Renames(monkeypatch, entry).before_install.append(lambda: plant(other, tree, tree.keyid))
    resolved = ensure(Request("26.8"), options(tree, cache, bases=(server.base,)))
    assert installs[0] == 2 and resolved.signed_by == tree.keyid
    assert _library(entry, tree) == tree.library_bytes
    assert [r.split("/")[0] for r in server.requests].count("referrers") == 1


def _denies_moves(entry: Path) -> None:
    """Take away the right to move `entry`, for a caller that gives it back."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("running as root, which a mode cannot deny")
    entry.chmod(0o555)


@pytest.mark.parametrize("readable", [True, False], ids=["untrusted", "unreadable-record"])
def test_an_entry_that_cannot_be_moved_is_unwritable(tmp_path: Path, readable: bool) -> None:
    """It must be replaced, and no other process is about: the error says that the
    cache cannot be written, and why."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    if not readable:
        (entry / C.CACHE_VERIFIED_RECORD).write_text("{")
    before = files(entry)
    _denies_moves(entry)
    try:
        with pytest.raises(CacheUnusableError) as caught:
            ensure(Request("26.8"), options(tree, cache))
    finally:
        entry.chmod(0o755)
    error = caught.value
    assert (error.path, error.reason, error.os_error) == (str(entry), "unwritable", "EACCES")
    assert str(error) == f"chtypes: {entry} is unusable as a cache: unwritable (EACCES)"
    assert files(entry) == before
    assert [p.name for p in entry.parent.iterdir()] == [entry.name]


@pytest.mark.parametrize("case", ["cannot-be-moved-at-first", "moved-by-another-at-last"])
def test_the_last_attempt_says_whether_an_entry_is_contended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Others kept taking its place, whatever happened to one of the moves."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    renames = _Renames(monkeypatch, entry)

    def another() -> None:
        if entry.exists():
            entry.chmod(0o755)
        plant(cache, tree, None)

    renames.before_install += [lambda: None] + [another] * 7
    if case == "cannot-be-moved-at-first":
        _denies_moves(entry)
    else:
        renames.before_aside += [lambda: None] * 7 + [lambda: shutil.rmtree(entry)]
    with pytest.raises(CacheUnusableError) as caught:
        ensure(Request("26.8"), options(tree, cache))
    assert renames.moved_aside == 8
    assert str(caught.value) == CONTENDED.format(entry)


def test_a_file_in_place_of_the_entries_directory_is_unwritable(tmp_path: Path) -> None:
    """Not contended: no entry stood there."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entries = entry_dir(cache, tree).parent
    entries.parent.mkdir(parents=True)
    entries.write_text("")
    with pytest.raises(CacheUnusableError) as caught:
        ensure(Request("26.8"), options(tree, cache))
    error = caught.value
    assert (error.path, error.reason, error.os_error) == (str(entries), "unwritable", "EEXIST")


ENTRY_NAMES = ["a", "sub/a", "a b", "a\x1b[31m", "é", "a" * 200]


def _layer_of(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Every tree built from here on has a layer of the library, then `names`: a file
    each, or a directory for one that ends in a slash."""

    def layer(library_name: str, library_bytes: bytes) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name in (library_name, *names):
                member = tarfile.TarInfo(name.rstrip("/"))
                data = library_bytes if name == library_name else b"x"
                if name.endswith("/"):
                    member.type, data = tarfile.DIRTYPE, b""
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        return _registry_support.zstd.compress(buffer.getvalue())

    monkeypatch.setattr(_registry_support, "_tar_zst", layer)


@pytest.mark.parametrize("name", ENTRY_NAMES)
@pytest.mark.parametrize("then", ["{}/b", "{}/b/c", "./{}/", "a directory first"])
def test_a_layer_whose_entries_clash_is_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, then: str
) -> None:
    """A file where a directory is needed, or the reverse. The error names the layer
    and no entry, in no field and no wrapped error."""
    if then == "a directory first":
        _layer_of(monkeypatch, f"{name}/", f"./{name}")
    else:
        _layer_of(monkeypatch, name, then.format(name))
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    with pytest.raises(ArtifactCorruptError) as caught:
        ensure(Request("26.8"), options(tree, cache))
    error = caught.value
    assert str(error) == f"chtypes: layer {tree.layer_digest} could not be unpacked"
    assert error.__cause__ is None and error.__context__ is None
    assert not entry_dir(cache, tree).exists()


@pytest.mark.parametrize("name", [*ENTRY_NAMES, "a" * 300])
def test_an_entry_that_cannot_be_written_is_not_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The cache is at fault, and the error names the directory unpacked into."""
    _layer_of(monkeypatch, name)
    tree = build_tree(tmp_path / "registry")
    code = "ENAMETOOLONG"
    if len(name) < 255:
        code = "ENOSPC"

        def full(path, mode="r", *args):  # noqa: ANN001, ANN002, ANN202
            if "w" in mode and str(path).endswith(name):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), path)
            return open(path, mode, *args)

        monkeypatch.setattr(_unpack, "open", full, raising=False)
    with pytest.raises(CacheUnusableError) as caught:
        ensure(Request("26.8"), options(tree, tmp_path / "cache"))
    error = caught.value
    assert (error.reason, error.os_error) == ("unwritable", code)
    assert Path(error.path).name == "unpacked"
    assert str(error) == f"chtypes: {error.path} is unusable as a cache: unwritable ({code})"
    wrapped = error.__cause__
    assert isinstance(wrapped, OSError) and wrapped.filename == error.path
    assert wrapped.__cause__ is None and wrapped.__context__ is None


@pytest.mark.parametrize("times", [7, 8])
def test_an_untrusted_entry_that_keeps_taking_the_place_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, times: int
) -> None:
    """Before each rename of a signed build: the install tries eight times, and
    then says that the entry is contended."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    entry = entry_dir(cache, tree)
    renames = _Renames(monkeypatch, entry)
    renames.before_install += [lambda: plant(cache, tree, None)] * times
    if times == 7:
        assert ensure(Request("26.8"), options(tree, cache)).signed_by == tree.keyid
        assert _library(entry, tree) == tree.library_bytes
    else:
        with pytest.raises(CacheUnusableError) as caught:
            ensure(Request("26.8"), options(tree, cache))
        assert str(caught.value) == CONTENDED.format(entry)


@pytest.mark.parametrize("pinned", [False, True], ids=["fetch", "pinned"])
@pytest.mark.parametrize("lands", ["before-the-look", "after-the-rename"])
def test_a_kept_entry_is_not_reported_already_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: bool, lands: str
) -> None:
    """The call downloaded the layer, and then another installer's copy is the one
    in place and returned. The next call finds it installed and downloads nothing."""
    tree = build_tree(tmp_path / "registry")
    cache, entry = tmp_path / "cache", entry_dir(tmp_path / "cache", tree)
    fields = {"lock_path": _locked(tree, tmp_path), "frozen": True} if pinned else {}
    opts = options(tree, cache, **fields)
    real = _ensure.write_verified_install

    def install(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if lands == "after-the-rename":
            real(*args, **kwargs)
            shutil.rmtree(entry)
        plant(cache, tree, tree.keyid)
        return entry if lands == "after-the-rename" else real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_ensure, "write_verified_install", install)
        resolved = ensure(Request("26.8"), opts)
    assert _library(entry, tree) == PLANTED and resolved.dir == entry
    assert not resolved.already_installed and resolved.source == opts.resolved_bases()[0]
    again = ensure(Request("26.8"), opts)
    assert again.already_installed and again.dir == entry


@pytest.mark.parametrize(
    "lands", ["before-the-look", "before-the-rename", "before-the-move", "after-the-rename"]
)
def test_a_kept_entry_is_checked_for_a_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prod_v2: None, lands: str
) -> None:
    """An unsigned build is being installed when another installer puts a signed,
    revoked copy there. The call would answer with that copy, a build it did not
    install, so it is checked as any installed build is, and refused."""
    tree = build_tree(tmp_path / "registry", abi=2, signed=False, config_blob=True)
    cache = tmp_path / "cache"
    root, entry = resolve_cache_root(cache), entry_dir(cache, tree)

    def another_installer() -> None:
        shutil.rmtree(entry, ignore_errors=True)
        plant(root, tree, tree.keyid)
        (entry / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(tree))

    if lands == "before-the-look":
        real = _ensure.unpack_tar_zst

        def unpack(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            another_installer()
            return real(*args, **kwargs)

        monkeypatch.setattr(_ensure, "unpack_tar_zst", unpack)
    elif lands == "before-the-rename":
        _Renames(monkeypatch, entry).before_install.append(another_installer)
    elif lands == "after-the-rename":
        install = _ensure.write_verified_install

        def replaced(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            dest = install(*args, **kwargs)
            another_installer()
            return dest

        monkeypatch.setattr(_ensure, "write_verified_install", replaced)
    else:
        # An entry with no readable record is there first, so it is moved aside.
        (plant(root, tree, None) / C.CACHE_VERIFIED_RECORD).write_text("{}")
        _Renames(monkeypatch, entry).before_aside.append(another_installer)
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        ensure(Request("26.8"), options(tree, cache, allow_unsigned=True))
    assert _library(entry, tree) == PLANTED, "the other installer's copy was not kept"


@pytest.mark.parametrize("case", ["refused", "allowed", "already-known"])
def test_a_pinned_fetch_checks_the_entry_it_keeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prod_v2: None, case: str
) -> None:
    """The same for a pinned fetch, here of a copy whose record is the one this
    call would write. With the override one warning says so, also when a system
    directory already told the call before its download."""
    tree = build_tree(tmp_path / "registry", abi=2)
    lock = _locked(tree, tmp_path)
    cache, other, system = tmp_path / "cache", tmp_path / "other", tmp_path / "system"
    ensure(Request("26.8"), options(tree, other, lock_path=lock, frozen=True))
    entry = entry_dir(cache, tree)

    def another_installer() -> None:
        shutil.copytree(entry_dir(other, tree), entry)
        (entry / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(tree))

    _Renames(monkeypatch, entry).before_install.append(another_installer)
    if case == "already-known":
        known = plant(system, tree, None)
        (known / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(tree))
    opts = options(tree, cache, system_dirs=(system,), lock_path=lock, frozen=True)
    if case == "refused":
        with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
            ensure(Request("26.8"), opts)
        return
    resolved = ensure(Request("26.8"), replace(opts, allow_revoked=True))
    assert sum("TEST-0001" in w for w in resolved.warnings) == 1, resolved.warnings


def test_a_pinned_fetch_whose_kept_entry_is_gone_installs_the_build_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prod_v2: None
) -> None:
    tree = build_tree(tmp_path / "registry", abi=2)
    lock = _locked(tree, tmp_path)
    cache, other = tmp_path / "cache", tmp_path / "other"
    ensure(Request("26.8"), options(tree, other, lock_path=lock, frozen=True))
    entry = entry_dir(cache, tree)
    renames = _Renames(monkeypatch, entry)
    renames.before_install.append(lambda: shutil.copytree(entry_dir(other, tree), entry))
    again, removed = _ensure._as_its_record_says_now, []

    def removed_first(resolved, policy):  # noqa: ANN001, ANN202
        removed.append(resolved.dir)
        shutil.rmtree(resolved.dir)
        return again(resolved, policy)

    monkeypatch.setattr(_ensure, "_as_its_record_says_now", removed_first)
    resolved = ensure(Request("26.8"), options(tree, cache, lock_path=lock, frozen=True))
    assert removed == [entry] and not resolved.already_installed
    assert _library(entry, tree) == tree.library_bytes


# --- locks -----------------------------------------------------------------


@pytest.mark.parametrize("case", ["no-signer", "unknown-signer", "installed", "newer-installed"])
def test_a_lock_never_pins_an_unsigned_host_build(tmp_path: Path, host, case: str) -> None:
    """No signer, or one this call does not trust: refused before the layer is
    requested, and the lock file is left as it was."""
    tree = build_tree(
        tmp_path / "registry",
        config_blob=True,
        signed=case == "unknown-signer",
    )
    _seed, other_key = generate_keypair()
    trusted = trust(tree)
    if case == "unknown-signer":
        trusted = (TrustedKey(keyid=UNKNOWN_KEYID, public_key=other_key),)
    cache = tmp_path / "cache"
    if case == "installed":
        plant(cache, tree, None)
    if case == "newer-installed":
        plant(cache, _other(tmp_path, "newer", **NEWER), None)
    server = host(tree.root)
    lock = tmp_path / "chtypes.lock"
    with pytest.raises(ArtifactUntrustedError) as caught:
        ensure(
            Request("26.8"),
            options(
                tree,
                cache,
                bases=(server.base,),
                trusted_keys=trusted,
                allow_unsigned=True,
                lock_path=lock,
                lock_write=True,
            ),
        )
    assert str(caught.value) == (
        f"chtypes: --lock: no trusted signature covers the build for {PLATFORM}, "
        "and a lock never pins an unsigned build"
    )
    assert not lock.exists()
    assert not server.asked(f"blobs/{tree.layer_digest}")


def _locked(tree: BuiltTree, tmp_path: Path) -> Path:
    lock = tmp_path / "chtypes.lock"
    ensure(
        Request("26.8"),
        options(tree, tmp_path / "locking-cache", lock_path=lock, lock_write=True),
    )
    return lock


OTHER_LAYER = {"layer": "sha256:" + "c" * 64}


@pytest.mark.parametrize(
    ("cached", "system", "want"),
    [
        # (signer, record edit) in each root: "t" trusted, None no signer.
        ((None, {}), ("t", {}), "system"),
        (("t", OTHER_LAYER), ("t", {}), "system"),
        (("t", {}), (None, {}), "cache"),
        (("t", OTHER_LAYER), (None, {}), ArtifactPinnedError),
        ((None, OTHER_LAYER), ("t", OTHER_LAYER), ArtifactPinnedError),
        ((None, {}), None, NO_SIGNER_TEXT),
        ((None, OTHER_LAYER), None, NO_SIGNER_TEXT),
        (None, (UNKNOWN_KEYID, {}), UNKNOWN_SIGNER_TEXT),
        ((None, {}), (UNKNOWN_KEYID, {}), BOTH_TEXT),
        (None, None, ArtifactMissingError),
    ],
)
@pytest.mark.parametrize("opt_in", [False, True], ids=["", "opt-in"])
def test_the_lookup_by_lock_pin_asks_for_trust_first(
    tmp_path: Path,
    cached,  # noqa: ANN001
    system,  # noqa: ANN001
    want,  # noqa: ANN001
    opt_in: bool,
) -> None:
    """For trust, never for what the call allows: the opt-in changes no answer."""
    tree = build_tree(tmp_path / "registry")
    lock = _locked(tree, tmp_path)
    roots = {"cache": tmp_path / "cache", "system": tmp_path / "system"}
    for name, spec in (("cache", cached), ("system", system)):
        if spec is not None:
            signer, edit = spec
            plant(roots[name], tree, tree.keyid if signer == "t" else signer, **edit)
    opts = options(
        tree,
        roots["cache"],
        system_dirs=(roots["system"],),
        lock_path=lock,
        frozen=True,
        offline=True,
        allow_unsigned=opt_in,
    )
    if want in roots:
        resolved = ensure(Request("26.8"), opts)
        assert resolved.dir.is_relative_to(roots[want]) and resolved.signed_by == tree.keyid
        return
    error = ArtifactUntrustedError if isinstance(want, str) else want
    with pytest.raises(error) as caught:
        ensure(Request("26.8"), opts)
    if isinstance(want, str):
        assert str(caught.value) == refusal(want)


@SIGNERS
def test_a_pinned_fetch_replaces_an_untrusted_entry(
    tmp_path: Path, signer: str | None, detail: str
) -> None:
    tree = build_tree(tmp_path / "registry")
    lock = _locked(tree, tmp_path)
    cache = tmp_path / "cache"
    entry = plant(cache, tree, signer)
    resolved = ensure(Request("26.8"), options(tree, cache, lock_path=lock, frozen=True))
    assert resolved.dir == entry and resolved.signed_by == tree.keyid
    assert _library(entry, tree) == tree.library_bytes


@SIGNERS
def test_a_pin_lookup_asks_for_trust_even_of_a_call_that_allows_unsigned_builds(
    tmp_path: Path, signer: str | None, detail: str
) -> None:
    """The lookup itself, before any caller has dropped the allowance."""
    tree = build_tree(tmp_path / "registry")
    lock = load_lock(_locked(tree, tmp_path))
    pin = lock.pin_for("26.8", PLATFORM)
    assert pin is not None
    cache = tmp_path / "cache"
    plant(cache, tree, signer)
    opts = options(tree, cache, allow_unsigned=True)
    found, mismatch, passed = _ensure._lookup_by_pin(Request("26.8"), PLATFORM, opts, pin)
    assert found is None and not mismatch and passed.detail() == detail


PINNED_NOT_VERIFIED = f"chtypes: {C.TEXT_PINNED_BUNDLE_NOT_VERIFIED}"


@pytest.mark.parametrize("installed", ["cold", "no-signer", "signer-of-the-lock"])
@pytest.mark.parametrize("opt_in", [False, True], ids=["", "opt-in"])
@pytest.mark.parametrize("frozen", [False, True], ids=["follows-the-lock", "frozen"])
def test_a_pin_is_never_taken_unsigned(
    tmp_path: Path, host, frozen: bool, opt_in: bool, installed: str
) -> None:
    """A plain fetch that follows a lock's pin, and `--frozen`, by a call that does
    not trust the pinned bundle's signer: refused whatever the call allows, with no
    hint, before the config blob or the layer is requested, and an entry already
    installed is neither the answer nor changed."""
    tree = build_tree(tmp_path / "registry", config_blob=True)
    lock = _locked(tree, tmp_path)
    before_lock = lock.read_bytes()
    cache = tmp_path / "cache"
    entry = None
    if installed != "cold":
        entry = plant(cache, tree, None if installed == "no-signer" else tree.keyid)
    before = files(entry) if entry else {}
    _seed, other_key = generate_keypair()
    server = host(tree.root)
    opts = options(
        tree,
        cache,
        bases=(server.base,),
        trusted_keys=(TrustedKey(keyid=UNKNOWN_KEYID, public_key=other_key),),
        lock_path=lock,
        frozen=frozen,
        allow_unsigned=opt_in,
    )
    with pytest.raises(ArtifactUntrustedError) as caught:
        ensure(Request("26.8"), opts)
    assert str(caught.value) == PINNED_NOT_VERIFIED
    assert server.requests == [f"manifests/{tree.manifest_digest}", f"blobs/{tree.bundle_digest}"]
    assert lock.read_bytes() == before_lock
    assert (files(entry) if entry else {}) == before
    assert entry is not None or not entry_dir(cache, tree).exists()


def test_a_fetch_that_follows_a_lock_replaces_an_untrusted_entry_under_the_opt_in(
    tmp_path: Path,
) -> None:
    """The option could have served the entry: a pinned call installs the signed
    build in its place instead."""
    tree = build_tree(tmp_path / "registry")
    lock = _locked(tree, tmp_path)
    cache = tmp_path / "cache"
    entry = plant(cache, tree, None)
    resolved = ensure(Request("26.8"), options(tree, cache, lock_path=lock, allow_unsigned=True))
    assert resolved.dir == entry and resolved.signed_by == tree.keyid
    assert resolved.warnings == () and _library(entry, tree) == tree.library_bytes


# --- this SDK's own fingerprint --------------------------------------------


@SIGNERS
def test_the_own_build_lookup_passes_over_an_untrusted_entry(
    tmp_path: Path, signer: str | None, detail: str
) -> None:
    """The message for an SDK ahead of the registry names a cached build only when
    an open would use it."""
    own = "e" * 64
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"

    def mine(name: str, signed_by: str | None, build: str) -> None:
        other = _other(tmp_path, name, build=build)
        predicate = {**other.predicate, "abi_fingerprint": f"sha256:{own}"}
        plant(cache, other, signed_by, predicate=predicate)

    restore = use_own_fingerprint_for_tests(own)
    try:
        mine("newer", signer, "20261109.000002")
        with pytest.raises(ArtifactUnpublishedError) as caught:
            ensure(Request("26.8"), options(tree, cache))
        assert "still usable by open" not in str(caught.value)
        mine("older", tree.keyid, "20261108.000001")
        with pytest.raises(ArtifactUnpublishedError) as caught:
            ensure(Request("26.8"), options(tree, cache))
        assert "(build 20261108.000001) is still usable by open" in str(caught.value)
    finally:
        restore()


# --- offline resolve -------------------------------------------------------


def test_offline_resolve_passes_over_a_platform_it_may_not_answer(tmp_path: Path) -> None:
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    plant(cache, _other(tmp_path, "darwin"), None, platform="darwin-arm64")
    plant(cache, _other(tmp_path, "amd64"), UNKNOWN_KEYID, platform="linux-amd64")
    strict = options(tree, cache, offline=True)
    with pytest.raises(ArtifactUntrustedError) as caught:
        resolve(Request("26.8"), strict)
    # Nothing answers, so the refusal is the first platform's in the table's order.
    assert str(caught.value) == refusal(UNKNOWN_SIGNER_TEXT, platform="linux-amd64")

    plant(cache, tree, tree.keyid)
    rows, warnings = resolve(Request("26.8"), strict)
    assert [r.platform for r in rows] == [PLATFORM] and warnings == []

    opted = options(tree, cache, offline=True, allow_unsigned=True)
    rows, warnings = resolve(Request("26.8"), opted)
    assert [r.platform for r in rows] == ["linux-amd64", PLATFORM, "darwin-arm64"]
    assert warnings == [C.TEXT_WARNING_UNSIGNED] * 2

    with pytest.raises(ArtifactMissingError):
        resolve(Request("26.9"), strict)


# --- the config blob of an unsigned build ----------------------------------


def _with_config_size(tree: BuiltTree, size: object) -> None:
    """Edit the served manifest's config descriptor (`...` drops the size), and
    serve it under its new digest."""
    index_path = tree.root / "manifests" / "26.8"
    index = json.loads(index_path.read_bytes())
    manifest = json.loads((tree.root / "manifests" / tree.manifest_digest).read_bytes())
    if size is ...:
        del manifest["config"]["size"]
    else:
        manifest["config"]["size"] = size
    body = json.dumps(manifest).encode()
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    (tree.root / "manifests" / digest).write_bytes(body)
    index["manifests"][0] |= {"digest": digest, "size": len(body)}
    index_path.write_text(json.dumps(index))


def _config_digest(tree: BuiltTree) -> str:
    manifest = json.loads((tree.root / "manifests" / tree.manifest_digest).read_bytes())
    return manifest["config"]["digest"]


def test_a_config_blob_over_the_cap_is_refused_before_a_request(tmp_path: Path, host) -> None:
    tree = _unsigned(tmp_path)
    config = _config_digest(tree)
    _with_config_size(tree, 4194305)
    server = host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(server.base,), allow_unsigned=True)
    with pytest.raises(ArtifactCorruptError) as caught:
        ensure(Request("26.8"), opts)
    assert str(caught.value) == (
        f"config blob {config}'s descriptor names 4194305 bytes, over the 4194304-byte cap"
    )
    assert not server.asked("blobs/")
    _with_config_size(tree, 4194304)  # at the cap: read
    assert ensure(Request("26.8"), opts).signed_by == ""
    assert server.asked(f"blobs/{config}")


def test_a_config_blob_of_no_stated_size_is_read_under_the_cap(tmp_path: Path, host) -> None:
    tree = _unsigned(tmp_path)
    config = _config_digest(tree)
    _with_config_size(tree, ...)
    server = host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(server.base,), allow_unsigned=True)
    assert ensure(Request("26.8"), opts).signed_by == ""
    big = host(tree.root, {f"blobs/{config}": b" " * 4194305})
    opts = options(tree, tmp_path / "cache-big", bases=(big.base,), allow_unsigned=True)
    with pytest.raises(ArtifactCorruptError, match="4194304"):
        ensure(Request("26.8"), opts)
    assert not big.asked(f"blobs/{tree.layer_digest}")


# --- revocations already stored --------------------------------------------


def _revocable(tmp_path: Path, **build) -> BuiltTree:  # noqa: ANN003
    return build_tree(tmp_path / "registry", abi=2, **build)


@pytest.mark.parametrize("beside", ["nothing", "another-build", "the-build"])
def test_a_revocation_stored_in_another_root_refuses_the_build(
    tmp_path: Path, prod_v2: None, beside: str
) -> None:
    """The trusted build is in the cache and its revocation only in a system
    directory, whatever record lies beside it there: it is verified against the
    build that answers."""
    tree = _revocable(tmp_path)
    cache, system = tmp_path / "cache", tmp_path / "system"
    plant(resolve_cache_root(cache), tree, tree.keyid, library=tree.library_bytes)
    edit = {}
    if beside == "another-build":
        wrong = {**tree.predicate, "build": "20200101.000000"}
        edit = {"build": "20200101.000000", "predicate": wrong}
    entry = plant(system, tree, None, **edit)
    if beside == "nothing":
        (entry / C.CACHE_VERIFIED_RECORD).unlink()
    stored = revocation_bundle(tree)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(stored)
    before = files(entry)

    opts = options(tree, cache, system_dirs=(system,), offline=True)
    served = resolve_installed(Request("26.8"), PLATFORM, opts)
    assert served is not None and served.signed_by == tree.keyid
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        check_installed(served, opts)
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        ensure(Request("26.8"), opts)
    in_cache = next(
        r for r in verify_installed(opts) if r.dir.is_relative_to(resolve_cache_root(cache))
    )
    assert in_cache.revocation is not None and "TEST-0001" in in_cache.detail
    # Nothing is copied out of, or changed in, the system directory.
    assert files(entry) == before
    assert not (entry_dir(cache, tree) / C.CACHE_REVOCATION_RECORD).exists()

    allowed = options(tree, cache, system_dirs=(system,), offline=True, allow_revoked=True)
    assert any("TEST-0001" in w for w in ensure(Request("26.8"), allowed).warnings)


@pytest.mark.parametrize("pinned", [False, True], ids=["fetch", "pinned"])
def test_a_stored_revocation_stops_an_install_before_the_download(
    tmp_path: Path, host, prod_v2: None, pinned: bool
) -> None:
    """The registry lists no revocation and the build is not installed. A system
    directory knows it is revoked, so its layer is never requested."""
    tree = _revocable(tmp_path)
    lock = _locked(tree, tmp_path)
    cache, system = tmp_path / "cache", tmp_path / "system"
    entry = plant(system, tree, None)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(tree))
    server = host(tree.root)
    fields = {"bases": (server.base,), "system_dirs": (system,)}
    if pinned:
        fields |= {"lock_path": lock, "frozen": True}
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        ensure(Request("26.8"), options(tree, cache, **fields))
    # A fetch has read the listing for the signature; a pin needs none, and the
    # stored revocation decides before the listed ones are looked for.
    assert bool(server.asked("referrers/")) is not pinned
    assert not server.asked(f"blobs/{tree.layer_digest}")
    assert not entry_dir(cache, tree).exists()
    resolved = ensure(Request("26.8"), options(tree, cache, allow_revoked=True, **fields))
    assert resolved.signed_by == tree.keyid
    assert any("TEST-0001" in w for w in resolved.warnings)


@pytest.mark.parametrize("pinned", [False, True], ids=["fetch", "pinned"])
def test_a_stored_revocation_decides_before_the_listed_ones_are_read(
    tmp_path: Path, host, prod_v2: None, pinned: bool
) -> None:
    """The registry lists the revocation too. The stored one decides, so the
    listed one is not requested."""
    tree = _revocable(tmp_path)
    lock = _locked(tree, tmp_path)
    listed = publish_revocation(tree)
    cache, system = tmp_path / "cache", tmp_path / "system"
    server = host(tree.root)
    fields = {"lock_path": lock, "frozen": True} if pinned else {}
    opts = options(tree, cache, bases=(server.base,), system_dirs=(system,), **fields)
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        ensure(Request("26.8"), opts)
    assert server.asked(f"manifests/{listed}")
    reset_revocation_memo_for_tests()
    entry = plant(system, tree, None)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(tree))
    again = host(tree.root)
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        ensure(Request("26.8"), replace(opts, bases=(again.base,)))
    assert not again.asked(f"manifests/{listed}")


def test_a_replaced_entry_keeps_a_real_revocation(tmp_path: Path, prod_v2: None) -> None:
    """An untrusted entry that holds a verifying revocation: with the override the
    signed build replaces it and the revocation still decides the next call."""
    tree = _revocable(tmp_path)
    cache = tmp_path / "cache"
    entry = plant(resolve_cache_root(cache), tree, None)
    stored = revocation_bundle(tree)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(stored)
    ensure(Request("26.8"), options(tree, cache, allow_revoked=True))
    assert _library(entry, tree) == tree.library_bytes
    assert (entry / C.CACHE_REVOCATION_RECORD).read_bytes() == stored
    with pytest.raises(ArtifactRevokedError, match="TEST-0001"):
        ensure(Request("26.8"), options(tree, cache))


@pytest.mark.parametrize("allow", [False, True], ids=["", "opt-in"])
@pytest.mark.parametrize("pinned", [False, True], ids=["fetch", "pinned"])
@pytest.mark.parametrize("over", [0, 1], ids=["at-the-limit", "one-over"])
def test_a_signature_bundle_has_a_size_limit(
    tmp_path: Path, over: int, pinned: bool, allow: bool
) -> None:
    """A signature's bundle has one size limit, for a listed one and for the one
    a lock pins: at the limit it verifies, and one byte over it is never read,
    though its bytes are the ones listed."""
    tree = build_tree(tmp_path / "registry", bundle_size=C.BUNDLE_MAX_BYTES + over)
    fields = {}
    if pinned:
        lock = tmp_path / "chtypes.lock"
        pin = LockPin(
            version=tree.predicate["clickhouse_version"],
            build=tree.predicate["build"],
            manifest=tree.manifest_digest,
            layer=tree.layer_digest,
            bundle=tree.bundle_digest,
        )
        save_lock(lock, new_lock().with_pin("26.8", "linux-arm64", pin))
        fields = {"lock_path": lock, "frozen": True}
    opts = options(tree, tmp_path / "cache", allow_unsigned=allow, **fields)
    if over:
        error = ArtifactCorruptError if pinned or allow else ArtifactUntrustedError
        with pytest.raises(error):
            ensure(Request("26.8"), opts)
        return
    resolved = ensure(Request("26.8"), opts)
    assert (resolved.signed_by, resolved.warnings) == (tree.keyid, ())


def test_a_signed_install_replaced_by_an_untrusted_entry_is_warned_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process's entry, by a key this call does not trust, takes the place
    of the build whose signature verified, just before this call reads it back.
    Under the opt-in it is served as what it is, unless a lock pins the build
    (test_a_signed_build_an_untrusted_one_replaced_goes_in_again)."""
    tree = build_tree(tmp_path / "registry")
    cache = tmp_path / "cache"
    install = _ensure.write_verified_install

    def replaced(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        entry = install(*args, **kwargs)
        shutil.rmtree(entry)
        plant(cache, tree, UNKNOWN_KEYID)
        return entry

    monkeypatch.setattr(_ensure, "write_verified_install", replaced)
    resolved = ensure(Request("26.8"), options(tree, cache, allow_unsigned=True))
    assert resolved.signed_by == ""
    assert resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
