"""The shared texts about unsigned builds, spelled out here once, character for
character: the same in every binding. Every other test compares with the
generated constants."""

from __future__ import annotations

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._entrypolicy import PassedOver


def test_the_unsigned_texts_are_exact() -> None:
    assert C.TEXT_WARNING_UNSIGNED == (
        "chtypes: WARNING: no signature verified under a trusted key; this artifact is used "
        "unsigned because the call allows unsigned artifacts"
    )
    assert C.TEXT_WARNING_VARIABLE_NOT_READ == (
        "chtypes: WARNING: {name} is set, and this channel does not read it; it is ignored"
    )
    assert C.TEXT_HINT_ALLOW_UNSIGNED == (
        "to use it unsigned anyway, pass --allow-unsigned or set the allow-unsigned option of "
        "the call"
    )
    assert C.TEXT_PINNED_BUNDLE_NOT_VERIFIED == (
        "the bundle the lock pins does not verify under a trusted key; re-lock with fetch --lock"
    )


def test_an_entry_refusal_is_exact() -> None:
    kinds = {
        (None,): "an entry installed without a signature was not used",
        ("k",): "an entry whose signer this call does not trust was not used",
        (None, "k"): (
            "an entry installed without a signature and an entry whose signer this call does "
            "not trust were not used"
        ),
    }
    for signers, detail in kinds.items():
        passed = PassedOver()
        for signer in signers:
            passed.add(signer)
        assert str(passed.error("26.8", "linux-arm64")) == (
            f"chtypes: {detail}, and no other installed artifact satisfies 26.8 for linux-arm64"
        )
