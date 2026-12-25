"""A revocation reaches a build the call takes unsigned (docs/guides/fetch-v1.md,
"Build-level revocation"): matched by the build's two digests alone, since nobody
the call trusts signed the document that names its version and build."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    check_installed,
    ensure,
    resolve_installed,
    verify_installed,
)
from chtypes._ocifetch._errors import ArtifactRevokedError, SourceUnreachableError
from chtypes._ocifetch._layout import read_verified_record, resolve_cache_root
from chtypes._ocifetch._revocation import Subject, revoked_text, verify_revocation

from ._entry_support import (
    PLATFORM,
    UNKNOWN_KEYID,
    Host,
    options,
    plant,
    publish_revocation,
    revocation_bundle,
    trust,
)
from ._registry_support import BuiltTree, build_tree
from ._sign_support import generate_keypair

# What the registry's config blob and what the revocation call the same build.
CONFIG_BUILD, REVOKED_BUILD = "20990101.000000", "20261001.183455"
NOT_CHECKED = "chtypes: revocation status not checked for manifest "


@pytest.fixture(autouse=True)
def _prod_v2() -> Iterator[None]:
    restore = use_prod_v2_for_tests()
    reset_revocation_memo_for_tests()
    try:
        yield
    finally:
        reset_revocation_memo_for_tests()
        restore()


@pytest.fixture
def host() -> Iterator[Callable[[Path], Host]]:
    made: list[Host] = []

    def make(root: Path) -> Host:
        made.append(Host(root))
        return made[-1]

    yield make
    for h in made:
        h.stop()


def _unsigned(tmp_path: Path, *, signed: bool = True) -> tuple[BuiltTree, BuiltTree]:
    """A registry whose build is signed by a key the call does not trust (or by
    none), and the same build as the trusted key's revocation names it."""
    tree = build_tree(
        tmp_path / "registry",
        abi=2,
        config_blob=True,
        signed=signed,
        build=CONFIG_BUILD,
        keyid=UNKNOWN_KEYID,
    )
    seed, public_key = generate_keypair()
    named = replace(
        tree,
        seed=seed,
        public_key=public_key,
        keyid="test-key",
        predicate={**tree.predicate, "build": REVOKED_BUILD},
    )
    return tree, named


def _message(named: BuiltTree) -> str:
    return (
        f"26.8.15.10 {PLATFORM} build {REVOKED_BUILD} (manifest {named.manifest_digest}) is "
        "revoked: TEST-0001 https://example.com/TEST-0001 (crash): a test advisory"
    )


def test_a_revoked_build_is_refused_before_its_layer(tmp_path: Path, host) -> None:  # noqa: ANN001
    """By its digests, whatever build its config blob names; the message and the
    advisory have the build the revocation signs, and the check reads no second
    listing."""
    tree, named = _unsigned(tmp_path)
    publish_revocation(named)
    server = host(tree.root)
    opts = options(named, tmp_path / "cache", bases=(server.base,), allow_unsigned=True)
    with pytest.raises(ArtifactRevokedError) as caught:
        ensure(Request("26.8"), opts)
    assert str(caught.value) == "chtypes: " + _message(named)
    assert caught.value.revocation is not None
    assert caught.value.revocation.advisories[0].build == REVOKED_BUILD
    assert server.asked("referrers/") == [f"referrers/{tree.manifest_digest}"]
    assert not server.asked(f"blobs/{tree.layer_digest}")

    # The override lets it through, its warning beside the unsigned one, and the
    # stored revocation refuses the next call with no request.
    allowed = ensure(Request("26.8"), replace(opts, allow_revoked=True))
    assert allowed.build == CONFIG_BUILD and allowed.signed_by == ""
    assert allowed.warnings == (
        C.TEXT_WARNING_UNSIGNED,
        "chtypes: allowing a revoked build: " + _message(named),
    )
    server.requests.clear()
    with pytest.raises(ArtifactRevokedError):
        ensure(Request("26.8"), replace(opts, offline=True))
    assert server.requests == []


def test_a_listing_that_names_no_signature_leaves_the_status_unread(tmp_path: Path, host) -> None:  # noqa: ANN001
    tree, named = _unsigned(tmp_path, signed=False)
    server = host(tree.root)
    opts = options(named, tmp_path / "cache", bases=(server.base,), allow_unsigned=True)
    strict = replace(opts, require_revocation_check=True)
    with pytest.raises(SourceUnreachableError, match="the listing names no signature"):
        ensure(Request("26.8"), strict)
    assert not server.asked(f"blobs/{tree.layer_digest}")
    server.requests.clear()
    resolved = ensure(Request("26.8"), opts)
    unsigned, not_checked = resolved.warnings
    assert unsigned == C.TEXT_WARNING_UNSIGNED and not_checked.startswith(
        NOT_CHECKED + tree.manifest_digest
    )
    assert server.asked("referrers/") == [f"referrers/{tree.manifest_digest}"]


@pytest.mark.parametrize("order", ["signed-first", "unsigned-first"])
def test_a_signed_and_an_unsigned_call_keep_their_own_answers(
    tmp_path: Path,
    host,  # noqa: ANN001
    order: str,
) -> None:
    """The answer kept for the process is filed by the manifest and by how the call
    judged the build. Both calls are made in one process, in both orders. Each has a
    cache of its own: the refused call stores the revocation, and in a shared one that
    could answer the other."""
    tree, named = _unsigned(tmp_path)
    publish_revocation(named)
    server = host(tree.root)
    fields = {"bases": (server.base,), "allow_unsigned": True}
    unsigned = options(named, tmp_path / "unsigned", **fields)
    signed = options(named, tmp_path / "signed", **fields)
    signed = replace(signed, trusted_keys=(*trust(named), *trust(tree)))
    for opts in (signed, unsigned):
        plant(resolve_cache_root(opts.cache_dir), tree, tree.keyid, library=tree.library_bytes)

    def call(opts: Options) -> list[str]:
        """What a registry does to open an installed build."""
        found = resolve_installed(Request("26.8"), PLATFORM, opts)
        assert found is not None
        return check_installed(found, opts)

    seen = []
    first = [signed, unsigned] if order == "signed-first" else [unsigned, signed]
    for opts in first * 2:
        if opts is unsigned:
            with pytest.raises(ArtifactRevokedError) as caught:
                call(opts)
            assert str(caught.value) == "chtypes: " + _message(named)
        else:
            warnings = call(opts)
            assert all("does not verify and is ignored" in w for w in warnings), warnings
        seen.append(len(server.asked("referrers/")))
    assert seen == [1, 2, 2, 2], "each kind of call reads the status once"


def _subject(named: BuiltTree, **edit) -> Subject:  # noqa: ANN003
    fields = {
        "manifest": named.manifest_digest,
        "layer": named.layer_digest,
        "predicate": None,
        "platform": PLATFORM,
        "request": "26.8",
        "dir": None,
        "writable": False,
    }
    return Subject(**{**fields, **edit})


@pytest.mark.parametrize(
    ("edit", "subject", "reason"),
    [
        ({"abi": "2"}, {}, "predicate abi is not an integer"),
        ({"abi": True}, {}, "predicate abi is not an integer"),
        ({"abi_fingerprint": None}, {}, "predicate abi_fingerprint is not a string"),
        ({"os": 1}, {}, "predicate os is not a string"),
        ({"arch": []}, {}, "predicate arch is not a string"),
        ({"clickhouse_version": 26.8}, {}, "predicate clickhouse_version is not a string"),
        ({"build": 20261001}, {}, "predicate build is not a string"),
        ({"superseded_by": None}, {}, "predicate superseded_by is not a string"),
        ({"advisory": {}}, {}, "predicate advisory does not name an id and a URL"),
        ({"manifest": "sha256:" + "0" * 64}, {}, "predicate manifest "),
        ({}, {"layer": "sha256:" + "0" * 64}, "no subject digest is the build's layer "),
    ],
)
def test_what_a_revocation_of_an_unsigned_build_still_needs(
    tmp_path: Path, edit: dict, subject: dict, reason: str
) -> None:
    """Its identity is not compared, and must still be one."""
    _tree, named = _unsigned(tmp_path)
    good, _ = verify_revocation(revocation_bundle(named), trust(named), _subject(named))
    assert good is not None and good.advisories[0].build == REVOKED_BUILD
    body = revocation_bundle(named, **edit)
    rev, why = verify_revocation(body, trust(named), _subject(named, **subject))
    assert rev is None and why.startswith(reason), why


def test_the_version_and_build_are_made_safe_to_print(tmp_path: Path) -> None:
    _tree, named = _unsigned(tmp_path)
    escaped = {"clickhouse_version": "26.8.15.10\x1b[31m", "build": "2026\u202e1001\n"}
    body = revocation_bundle(named, **escaped)
    sub = _subject(named)
    rev, why = verify_revocation(body, trust(named), sub)
    assert rev is not None, why
    assert rev.advisories[0].build == "20261001"
    assert revoked_text(sub, rev).startswith(f"26.8.15.10[31m {PLATFORM} build 20261001 (manifest ")


@pytest.mark.parametrize("signer", [None, UNKNOWN_KEYID, "test-key"])
def test_verify_asks_the_trust_list_not_the_record(tmp_path: Path, signer: str | None) -> None:
    """`chtypes verify` reports a record as it is, its signer included. A signer this
    call does not trust vouches for nothing: the build is unsigned, and a revocation
    reaches it whatever build its record names. A trusted signer's record does name
    the build, and a revocation of another one is not about it."""
    tree, named = _unsigned(tmp_path)
    cache = tmp_path / "cache"
    entry = plant(resolve_cache_root(cache), tree, signer, library=tree.library_bytes)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(named))
    (result,) = verify_installed(Options(**_only_trust(named, cache)))
    record = read_verified_record(entry)
    assert record is not None and record.signed_by == signer
    if signer == "test-key":
        assert result.revocation is None and result.ok
        return
    assert result.revocation is not None and result.detail == _message(named)
    assert result.build == CONFIG_BUILD, "the record itself is reported as it is"


def _only_trust(named: BuiltTree, cache: Path) -> dict:
    return {"cache_dir": cache, "system_dirs": (), "trusted_keys": trust(named)}


def test_the_fixture_is_what_it_says(tmp_path: Path) -> None:
    """The two documents name one manifest and two builds."""
    tree, named = _unsigned(tmp_path)
    manifest = json.loads((tree.root / "manifests" / tree.manifest_digest).read_bytes())
    config = json.loads((tree.root / "blobs" / manifest["config"]["digest"]).read_bytes())
    assert config["build"] == CONFIG_BUILD and named.predicate["build"] == REVOKED_BUILD
    assert named.manifest_digest == tree.manifest_digest
