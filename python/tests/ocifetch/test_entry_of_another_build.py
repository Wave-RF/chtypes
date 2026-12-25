"""A cache entry whose record names another manifest than the entry does is not the
build it is asked for: no call answers with it, and a fetch puts the build in its
place (docs/guides/fetch-v1.md §1 and §9)."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    Resolved,
    check_installed,
    ensure,
    resolve_installed,
)
from chtypes._ocifetch._errors import ArtifactMissingError
from chtypes._ocifetch._layout import resolve_cache_root

from ._entry_support import PLATFORM, entry_dir, options, plant, publish_revocation, trust
from ._registry_support import BuiltTree, build_tree
from ._sign_support import generate_keypair

LINE = "26.8"


@pytest.fixture(autouse=True)
def _prod_v2() -> Iterator[None]:
    restore = use_prod_v2_for_tests()
    reset_revocation_memo_for_tests()
    yield
    reset_revocation_memo_for_tests()
    restore()


@pytest.fixture
def builds(tmp_path: Path) -> tuple[BuiltTree, BuiltTree]:
    """The build asked for, and a newer one of another line, both signed by one key."""
    seed, _public = generate_keypair()
    here = tmp_path / "registry"
    mine = build_tree(here, abi=2, seed=seed)
    other = build_tree(
        here,
        abi=2,
        seed=seed,
        tag="26.9",
        version="26.9.1.1",
        build="20261101.000000",
        library_bytes=b"the library of the other build",
    )
    return mine, other


def _record(mine: Path, other: Path) -> None:
    shutil.copy(other / C.CACHE_VERIFIED_RECORD, mine / C.CACHE_VERIFIED_RECORD)


def _whole(mine: Path, other: Path) -> None:
    shutil.rmtree(mine)
    shutil.copytree(other, mine)


def _link(mine: Path, other: Path) -> None:
    shutil.rmtree(mine)
    mine.symlink_to(other, target_is_directory=True)


SWAPS = {"the record": _record, "the record and the library": _whole, "a link": _link}


@pytest.fixture(params=SWAPS.values(), ids=SWAPS)
def swapped(
    request: pytest.FixtureRequest, tmp_path: Path, builds: tuple[BuiltTree, BuiltTree]
) -> tuple[Options, Resolved]:
    """Both installed, and then the entry of the first holds the second. The options that
    pin the first by a lock, and what it was before."""
    mine, other = builds
    lock = tmp_path / "chtypes.lock"
    opts = options(mine, tmp_path / "cache", lock_path=lock)
    before = ensure(Request(LINE), replace(opts, lock_write=True))
    ensure(Request("26.9"), replace(opts, lock_path=None))
    request.param(entry_dir(opts.cache_dir, mine), entry_dir(opts.cache_dir, other))
    reset_revocation_memo_for_tests()
    return opts, before


ONLINE: dict[str, Callable[[Options], tuple[str, Options]]] = {
    "by its line": lambda o: (LINE, replace(o, lock_path=None)),
    "by its version": lambda o: ("26.8.15.10", replace(o, lock_path=None)),
    "by a lock": lambda o: (LINE, o),
    "frozen": lambda o: (LINE, replace(o, frozen=True)),
}


@pytest.mark.parametrize("asked", ONLINE.values(), ids=ONLINE)
def test_a_fetch_installs_the_build_again(
    swapped: tuple[Options, Resolved], builds: tuple[BuiltTree, BuiltTree], asked
) -> None:
    opts, before = swapped
    mine, other = builds
    if asked is ONLINE["by its version"]:
        manifests = mine.root / "manifests"
        shutil.copy(manifests / LINE, manifests / "26.8.15.10")
    spelling, opts = asked(opts)
    got = ensure(Request(spelling), opts)
    assert (got.version, got.digests["manifest"]) == (before.version, mine.manifest_digest)
    assert not got.already_installed and got.warnings == ()
    entry = entry_dir(opts.cache_dir, mine)
    assert got.dir == entry and not entry.is_symlink()
    assert got.library_path.read_bytes() == mine.library_bytes
    assert check_installed(got, opts) == []
    again = resolve_installed(Request("26.9"), PLATFORM, opts)
    assert again is not None and again.library_path.read_bytes() == other.library_bytes


@pytest.mark.parametrize("frozen", [False, True], ids=["", "frozen"])
def test_offline_the_build_is_not_installed(
    swapped: tuple[Options, Resolved], frozen: bool
) -> None:
    opts, before = swapped
    opts = replace(opts, frozen=frozen, lock_path=opts.lock_path if frozen else None)
    with pytest.raises(ArtifactMissingError):
        ensure(Request(LINE), replace(opts, offline=True))
    assert resolve_installed(Request(LINE), PLATFORM, opts) is None
    with pytest.raises(ArtifactMissingError, match="names another build"):
        check_installed(before, opts)


def test_only_its_own_entry_answers_for_the_other_build(
    swapped: tuple[Options, Resolved], builds: tuple[BuiltTree, BuiltTree]
) -> None:
    opts, _before = swapped
    entry = entry_dir(opts.cache_dir, builds[1])
    got = resolve_installed(Request("26.9"), PLATFORM, opts)
    assert got is not None and got.dir == entry


def test_a_system_directory_answers_in_place_of_such_an_entry(
    swapped: tuple[Options, Resolved], builds: tuple[BuiltTree, BuiltTree], tmp_path: Path
) -> None:
    opts, _before = swapped
    system = tmp_path / "system"
    entry = plant(system, builds[0], builds[0].keyid)
    got = resolve_installed(Request(LINE), PLATFORM, replace(opts, system_dirs=(system,)))
    assert got is not None and got.dir == entry


def test_the_revocation_of_the_build_a_link_leads_to_stays(
    tmp_path: Path, builds: tuple[BuiltTree, BuiltTree]
) -> None:
    mine, other = builds
    opts = options(mine, tmp_path / "cache", trusted_keys=trust(mine))
    publish_revocation(other)
    revoked = ensure(Request("26.9"), replace(opts, allow_revoked=True)).dir
    stored = (revoked / C.CACHE_REVOCATION_RECORD).read_bytes()
    entry = entry_dir(opts.cache_dir, mine)
    entry.symlink_to(revoked, target_is_directory=True)
    assert ensure(Request(LINE), opts).dir == entry
    assert (revoked / C.CACHE_REVOCATION_RECORD).read_bytes() == stored
    assert not (entry / C.CACHE_REVOCATION_RECORD).exists()
    assert resolve_cache_root(opts.cache_dir) in entry.parents
