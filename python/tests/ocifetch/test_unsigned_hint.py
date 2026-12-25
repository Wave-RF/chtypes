"""Where a refusal says how to allow an unsigned build (docs/guides/fetch-v1.md
§4): on the refusal of a build none of whose signatures verifies, by a call that
could have allowed it, and nowhere else."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from _fetch_seams import _select, use_prod_v2_for_tests
from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import Request, ensure, fetch_signed
from chtypes._ocifetch._errors import ArtifactUntrustedError
from chtypes._ocifetch._resolve import resolve, resolve_each

from ._entry_support import PLATFORM, options
from ._registry_support import BuiltTree, build_tree
from .test_goldens_trust import _Goldens

HINT = f" ({C.TEXT_HINT_ALLOW_UNSIGNED})"
REFUSED = f"chtypes: no trusted signature for 26.8 ({PLATFORM})"


@pytest.fixture(params=["v1", "v2"])
def tree(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[BuiltTree]:
    """An unsigned build, under each contract that honors the overrides."""
    if request.param == "v1":
        yield build_tree(tmp_path / "registry", signed=False, config_blob=True)
        return
    restore = use_prod_v2_for_tests()
    try:
        yield build_tree(tmp_path / "registry", signed=False, config_blob=True, abi=2)
    finally:
        restore()


def _untrusted(call) -> str:  # noqa: ANN001
    with pytest.raises(ArtifactUntrustedError) as caught:
        call()
    return str(caught.value)


def test_a_fetch_and_a_resolve_say_how(tree: BuiltTree, tmp_path: Path) -> None:
    opts = options(tree, tmp_path / "cache")
    assert _untrusted(lambda: ensure(Request("26.8"), opts)) == REFUSED + HINT
    assert _untrusted(lambda: resolve(Request("26.8"), opts)) == REFUSED + HINT
    (error,) = [o.error for o in resolve_each(Request("26.8"), opts) if o.error is not None]
    assert str(error) == REFUSED + HINT


def test_the_count_of_unreadable_referrers_ends_the_message(tmp_path: Path) -> None:
    signed = build_tree(tmp_path / "registry")
    digest = signed.bundle_digest
    (signed.root / "blobs" / digest).write_bytes(b"not a bundle")
    opts = options(signed, tmp_path / "cache")
    want = REFUSED + HINT + "; unreadable referrers skipped: 1"
    for call in (ensure, resolve):
        assert _untrusted(lambda c=call: c(Request("26.8"), opts)) == want


@pytest.mark.parametrize("field", ["lock_write", "update"])
def test_a_call_that_writes_a_lock_does_not(tree: BuiltTree, tmp_path: Path, field: str) -> None:
    """A lock never pins an unsigned build, so allowing one would not help."""
    lock = tmp_path / "chtypes.lock"
    opts = options(tree, tmp_path / "cache", lock_path=lock, **{field: True})
    assert _untrusted(lambda: ensure(Request("26.8"), opts)) == REFUSED
    assert not lock.exists()


def test_fixtures_and_goldens_do_not(tree: BuiltTree, tmp_path: Path) -> None:
    """No flag reaches them."""
    opts = options(tree, tmp_path / "cache")
    ref = tree.manifest_digest
    text = _untrusted(lambda: fetch_signed("", ref, C.PREDICATE_TYPE_FIXTURES, opts))
    assert text == f"chtypes: no trusted signature for @{ref}"
    goldens = _Goldens(tmp_path / "goldens")
    goldens.add("only", "none")
    text = _untrusted(lambda: goldens.fetch(tmp_path / "cache", False))
    assert "verifies under a trusted key" in text and C.TEXT_HINT_ALLOW_UNSIGNED not in text


def test_the_dev_channel_does_not(tmp_path: Path) -> None:
    """It ignores the option, so it never suggests it."""
    tree = build_tree(tmp_path / "registry", signed=False, config_blob=True, abi=2)
    restore = _select(replace(_channel.DEV_CHANNEL, bases=(tree.base_url,)))
    try:
        opts = options(tree, tmp_path / "cache", bases=(), trusted_keys=None)
        for call in (ensure, resolve):
            assert _untrusted(lambda c=call: c(Request("26.8"), opts)) == REFUSED
    finally:
        restore()
