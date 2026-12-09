"""The fetch layer's test-only seams, beside the suite and in no package.

The fixture test key is generated into `_fixture_keys.py`, here in `tests/`,
never into the shipped constants; this module turns it into trust-list
records for the cases that opt into it.
"""

from __future__ import annotations

from _fixture_keys import TEST_KEYS
from chtypes._ocifetch._dsse import TrustedKey, _hex_to_bytes


def fixture_trusted_keys() -> tuple[TrustedKey, ...]:
    """The fixture test key(s) — trusted ONLY when a conformance case opts in
    (`request.trust == "test"`); never part of the default trust list."""
    return tuple(
        TrustedKey(keyid=str(k["keyid"]), public_key=_hex_to_bytes(str(k["ed25519_hex"])))
        for k in TEST_KEYS
    )
