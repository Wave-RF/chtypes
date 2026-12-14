"""The three warnings an allow-unsigned call returns, pinned character for
character: the same text in every binding."""

from __future__ import annotations

from chtypes._ocifetch._ensure import (
    WARN_UNSIGNED_LOCKED,
    WARN_UNSIGNED_REFERRER,
    WARN_UNSIGNED_SIGNED,
)


def test_unsigned_warning_texts_are_exact() -> None:
    assert WARN_UNSIGNED_REFERRER == (
        "chtypes: no referrer signature verified under a trusted key; "
        "CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
    )
    assert WARN_UNSIGNED_LOCKED == (
        "chtypes: the locked bundle is unsigned or untrusted; "
        "CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
    )
    assert WARN_UNSIGNED_SIGNED == (
        "chtypes: no signature found; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
    )
