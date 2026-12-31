"""The fetch layer's test-only seams, beside the suite and in no package.

The shipped `chtypes._ocifetch._channel.active()` returns its version's own
channel, with no state and no selector. Every reader in the package looks it up as the module
attribute `_channel.active` each time it reads, so each switch here replaces
that attribute with a function returning the contract it selects, and returns
the function that puts the previous one back. Switches nest: a restore undoes
only its own switch. `tests/conftest.py` proves, before any test runs, that
every switch reaches the package's readers (`_seams_sentinel.py`).

The fixture test key is generated into `_fixture_keys.py`, here in `tests/`,
never into the shipped constants; `fixture_trusted_keys` turns it into
trust-list records for the cases that opt into it.

This module imports nothing from pytest: a test that imports it is a test, and
nothing a user installs can import it.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path

from _fixture_keys import TEST_KEYS
from chtypes._ocifetch import _channel, _revocation
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import TrustedKey, _hex_to_bytes

# The v1 contract the fetch-v1 conformance cases specify, from the generated
# constants. Only `use_fetch_v1_for_tests` selects it.
FETCH_V1_CHANNEL = _channel.Channel(
    name="v1",
    abi=C.ABI_GENERATION,
    record_schema=C.SCHEMA_VERSION,
    root_leaf="v1",
    subroot="",
    system_dirs=C.SYSTEM_CACHE_DIRS,
    bases=C.DEFAULT_BASES,
    keys=C.RELEASE_KEYS,
    overridable=True,
    pinnable=True,
    reads_trust_variable=True,
)

_lock = threading.Lock()


def _select(channel: _channel.Channel) -> Callable[[], None]:
    """Make `_channel.active()` return `channel` until the returned function runs."""

    def selected() -> _channel.Channel:
        return channel

    with _lock:
        previous = _channel.active
        _channel.active = selected

    def restore() -> None:
        with _lock:
            _channel.active = previous

    return restore


def use_fetch_v1_for_tests() -> Callable[[], None]:
    """Make this test run speak the v1 fetch contract (docs/guides/fetch-v1.md):
    overrides, locks, schema-1 records and abi-1 predicates. The fetch-v1
    conformance cases and the v1-protocol tests run under it; every case names
    its own fixture registry and the test key. Returns the function that
    restores the previous contract."""
    return _select(FETCH_V1_CHANNEL)


def use_prod_v2_for_tests(*, trusting: Iterable[TrustedKey] = ()) -> Callable[[], None]:
    """Make this test run speak the production generation-2 channel
    (`_channel.PROD_V2_CHANNEL`): the v1 contract with abi 2, schema-2 records
    and the `v2` subroot. `trusting`, when given, is its default trust list, for a
    test of a build that names no key of production. Returns the restore function."""
    keys = tuple(
        {"keyid": k.keyid, "algorithm": k.algorithm, "public_key_hex": k.public_key.hex()}
        for k in trusting
    )
    channel = _channel.PROD_V2_CHANNEL
    return _select(replace(channel, keys=keys) if keys else channel)


def allow_overrides_for_tests() -> Callable[[], None]:
    """Make this test run's dev channel honor the base, trust and unsigned
    overrides, so a test can reach a fixture registry signed with the test key;
    everything else stays the dev channel's (abi 2, schema-2 records, the v2-dev
    cache, no pinning). Returns the restore function."""
    return _select(replace(_channel.DEV_CHANNEL, overridable=True))


_FINGERPRINT_HEX = re.compile(r"[0-9a-f]{64}")


def use_own_fingerprint_for_tests(fingerprint: str) -> Callable[[], None]:
    """Make this test run's active contract speak `fingerprint` (64 lowercase
    hex) as the dev channel speaks its own: a version request resolves that
    fingerprint's alias tag first, and the cache lookups see only records
    signed with it. The fetch-v1 conformance cases that carry
    `request.own_fingerprint` run under it, against fixtures that name a
    fixture fingerprint. Everything else stays the active contract's, read
    once, now. Returns the restore function; raises ValueError on a fingerprint
    that is not 64 lowercase hex."""
    if not _FINGERPRINT_HEX.fullmatch(fingerprint):
        raise ValueError(f"use_own_fingerprint_for_tests: {fingerprint!r} is not 64 lowercase hex")
    return _select(replace(_channel.active(), own_fingerprint=fingerprint))


def use_signature_algorithm_for_tests(algorithm: str) -> Callable[[], None]:
    """Make this test run's active contract verify signatures of `algorithm`, as a
    channel of that algorithm does. Everything else stays the active contract's,
    read once, now. Returns the restore function; raises ValueError on an algorithm
    no channel can have."""
    if algorithm not in [a["name"] for a in C.SIGNATURE_ALGORITHMS]:
        raise ValueError(f"use_signature_algorithm_for_tests: no channel verifies {algorithm!r}")
    return _select(replace(_channel.active(), signature_algorithm=algorithm))


def use_dev_channel_for_tests() -> Callable[[], None]:
    """Make this test run speak the dev channel exactly as a user's process does
    (undoing any switch above, for a test of the dev channel itself). Returns
    the restore function."""
    return _select(_channel.DEV_CHANNEL)


def reset_revocation_memo_for_tests() -> None:
    """Forget every kept revocation outcome, as a new process would. A
    conformance runner calls it before every case, because the cases reuse
    manifests across cache directories, which one process never sees in use."""
    with _revocation._memo_lock:
        _revocation._memo.clear()


def forget_warnings_for_tests() -> set[str]:
    """Forget which ignored settings were named, returning the old set, so a
    test sees exactly its own warnings."""
    with _channel._warn_lock:
        old, _channel._warned = _channel._warned, set()
    return old


def restore_warnings_for_tests(old: set[str]) -> None:
    """Put back the set `forget_warnings_for_tests` returned."""
    with _channel._warn_lock:
        _channel._warned = old


def corpus_trusted_keys(fixtures_root: Path) -> tuple[TrustedKey, ...]:
    """A conformance corpus's own test key, from its `test-key/public.hex`: the
    key its bundles are signed with, whatever the corpus. Trusted ONLY when a
    case opts in (`request.trust == "test"`)."""
    return (public_key_file(fixtures_root / "test-key" / "public.hex"),)


def public_key_file(path: Path) -> TrustedKey:
    """The raw public key a corpus's `public.hex` holds, as a trust list's record, of
    the algorithm whose keys are of its length."""
    raw = bytes.fromhex(path.read_text(encoding="ascii"))
    (algorithm,) = [a["name"] for a in C.SIGNATURE_ALGORITHMS if a["public_key_bytes"] == len(raw)]
    keyid = hashlib.sha256(raw).hexdigest()[:16]
    return TrustedKey(keyid=keyid, public_key=raw, algorithm=str(algorithm))


def fixture_trusted_keys() -> tuple[TrustedKey, ...]:
    """The generated table's test key(s), for a test that signs its own tree
    with the fetch-v1 corpus's key; never part of the default trust list."""
    return tuple(
        TrustedKey(keyid=str(k["keyid"]), public_key=_hex_to_bytes(str(k["ed25519_hex"])))
        for k in TEST_KEYS
    )
