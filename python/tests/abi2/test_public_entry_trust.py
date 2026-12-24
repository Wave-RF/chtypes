"""A registry opens only a build its own trust list covers, or any build when it
allows unsigned ones (docs/guides/fetch-v1.md §9): real opens of the stub library,
through the real fetch derivation."""

from __future__ import annotations

import json

import pytest

from chtypes import ArtifactUntrustedError, FetchOptions, Registry
from chtypes._ocifetch._ensure import (
    WARN_UNSIGNED_REFERRER,
    detect_host_platform,
    list_installed,
)

from ._stub_tree import StubTree, build_stub_tree

NOT_USED = {
    None: "an entry installed without a signature was not used",
    "0123456789abcdef": "an entry whose signer this call does not trust was not used",
}
SIGNERS = pytest.mark.parametrize("signer", list(NOT_USED), ids=["no-signer", "unknown-signer"])


@pytest.fixture
def make_tree(stub_copy, tmp_path):
    def make(name: str = "route", *, signed: bool = True) -> StubTree:
        path, predicate = stub_copy()
        return build_stub_tree(
            tmp_path / name, path, predicate, tag=predicate["clickhouse_minor"], signed=signed
        )

    return make


def _options(tree: StubTree, tmp_path, **overrides) -> FetchOptions:
    fields = {
        "bases": (tree.base_url,),
        "cache_dir": tmp_path / "cache",
        "system_dirs": (),
        "trusted_keys": (tree.trusted.public_key.hex(),),
    }
    fields.update(overrides)
    return FetchOptions(**fields)


def _install_as(tree: StubTree, tmp_path, signer: str | None):
    """Install the build, then make its record name `signer`: an entry another
    call's policy let in. The library beside it is the one it describes."""
    resolved = Registry(fetch=_options(tree, tmp_path)).fetch(tree.predicate["clickhouse_minor"])
    path = resolved.dir / "verified.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["signed_by"] = signer
    path.write_text(json.dumps(record), encoding="utf-8")
    return resolved.dir


@SIGNERS
def test_without_autofetch_an_untrusted_entry_is_refused(make_tree, tmp_path, signer) -> None:
    tree = make_tree()
    _install_as(tree, tmp_path, signer)
    minor = tree.predicate["clickhouse_minor"]
    with pytest.raises(ArtifactUntrustedError) as caught:
        Registry(fetch=_options(tree, tmp_path), autofetch=False).for_version(minor)
    assert str(caught.value) == (
        f"chtypes: {NOT_USED[signer]}, and no other installed artifact satisfies {minor} "
        f"for {detect_host_platform()}"
    )
    assert caught.value.code == "CHTYPES_ARTIFACT_UNTRUSTED"


@SIGNERS
def test_autofetch_fetches_past_an_untrusted_entry(make_tree, tmp_path, signer, capfd) -> None:
    """The library on disk is not the published one, so loading it would show."""
    tree = make_tree()
    entry = _install_as(tree, tmp_path, signer)
    library = entry / "libchtypes.so"
    library.unlink()
    library.write_bytes(b"not a library")
    registry = Registry(fetch=_options(tree, tmp_path), autofetch=True)
    lib = registry.for_version(tree.predicate["clickhouse_minor"])
    assert lib.resolved.signed_by == tree.trusted.keyid
    assert lib.resolved.library_path.read_bytes() == tree.library_bytes
    assert lib.validate_type("UInt8")
    assert WARN_UNSIGNED_REFERRER not in capfd.readouterr().err
    (listed,) = list_installed(registry._fetch._to_options())
    assert listed.signed_by == tree.trusted.keyid


@pytest.mark.parametrize("branch", ["cache", "fetch"])
def test_an_open_prints_its_warnings_once_per_load(make_tree, tmp_path, branch, capfd) -> None:
    """Both branches of a load print the warning once, whether the cache answered
    or a fetch did, and a memoized open prints nothing."""
    tree = make_tree(signed=False)
    minor = tree.predicate["clickhouse_minor"]
    opted = _options(tree, tmp_path, allow_unsigned=True)
    if branch == "cache":
        Registry(fetch=opted).fetch(minor)
        capfd.readouterr()
    registry = Registry(fetch=opted, autofetch=branch == "fetch")
    lib = registry.for_version(minor)
    lines = capfd.readouterr().err.splitlines()
    assert lines.count(WARN_UNSIGNED_REFERRER) == 1, lines
    assert all(line.startswith("chtypes: ") for line in lines), lines
    assert lib.resolved.signed_by == "" and lib.resolved.warnings[0] == WARN_UNSIGNED_REFERRER
    assert registry.for_version(minor) is lib
    assert capfd.readouterr().err == ""


def test_the_opt_in_opens_without_a_request(make_tree, tmp_path, capfd) -> None:
    """An installed build the opt-in may use is opened as it is: no registry is
    asked, though one is configured and autofetch is on."""
    tree = make_tree()
    entry = _install_as(tree, tmp_path, None)
    opts = _options(tree, tmp_path, allow_unsigned=True, bases=("file:///nonexistent/chtypes/v2",))
    lib = Registry(fetch=opts, autofetch=True).for_version(tree.predicate["clickhouse_minor"])
    assert lib.resolved.dir == entry and lib.resolved.signed_by == ""
    assert capfd.readouterr().err.splitlines().count(WARN_UNSIGNED_REFERRER) == 1
