"""The composite signature check against RFC 10073's own vector, the shared case
table (tests/fixtures/signature-v2/cases.json) and Wycheproof's ML-DSA-65 file.
Each reader counts what it ran: a run that accepts nothing proves nothing about
its refusals."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from chtypes import _ed25519
from chtypes._ocifetch import _composite, _dsse
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._composite import (
    CompositeUnavailableError,
    require_composite,
    verify_composite,
)

DIR = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "signature-v2"


def _read(name: str) -> dict:
    path = DIR / name
    if not path.is_file():
        reason = f"the signature fixtures are not beside this checkout ({path})"
        if os.environ.get("CHTYPES_REQUIRE_FIXTURES") == "1":
            pytest.fail(f"CHTYPES_REQUIRE_FIXTURES=1: {reason}")
        pytest.skip(f"SKIPPED: {reason}")
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_cryptography_these_tests_load() -> None:
    """CI runs this file at the oldest supported and the newest cryptography,
    and names the version each run must have loaded."""
    import cryptography
    from cryptography.hazmat.backends.openssl import backend

    loaded = cryptography.__version__
    print(f"\nloaded cryptography {loaded}, {backend.openssl_version_text()}")
    expected = os.environ.get("CHTYPES_EXPECT_CRYPTOGRAPHY")
    assert expected is None or loaded == expected


def test_the_rfc_vector() -> None:
    doc = _read("vectors/rfc10073-mldsa65-ed25519.json")
    (vector,) = doc["tests"]
    message, context = base64.b64decode(doc["m"]), base64.b64decode(doc["ctx"])
    key = base64.b64decode(vector["pk"])
    with_context = base64.b64decode(vector["sWithContext"])
    assert verify_composite(key, message, base64.b64decode(vector["s"])) is True
    assert verify_composite(key, message, with_context) is False
    # The control: that second signature is a real one, under its own context.
    label = C.MLDSA65_ED25519_SHA512_LABEL.encode()
    framed = (
        C.MLDSA65_ED25519_SHA512_PREFIX.encode()
        + label
        + bytes([len(context)])
        + context
        + hashlib.sha512(message).digest()
    )
    assert _composite._verify_mldsa65(key[:1952], framed, with_context[:3309], label) is True
    assert _ed25519.verify(key[1952:], framed, with_context[3309:]) is True


def test_the_shared_cases() -> None:
    doc = _read("cases.json")
    assert doc["algorithm"] == C.SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512
    got = {
        c["name"]: verify_composite(
            *(base64.b64decode(c[k]) for k in ("public_key", "message", "signature"))
        )
        for c in doc["cases"]
    }
    assert got == {c["name"]: c["verifies"] for c in doc["cases"]}
    accepted = sum(got.values())
    assert (len(got), accepted, len(got) - accepted) == (47, 4, 43)


def test_trust_entries_of_small_order() -> None:
    """No trust list takes the Ed25519 half of a table key that has small order,
    and it takes the others."""
    taken = refused = 0
    for case in _read("cases.json")["cases"]:
        key = base64.b64decode(case["public_key"])
        if len(key) != C.MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES:
            continue
        entry = [key[C.MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES :].hex()]
        if case["refused_by"] == "key":
            with pytest.raises(ValueError, match="the option holds a bad key: .*small order"):
                _dsse.trusted_keys_from_hex(entry, "the option")
            refused += 1
        else:
            assert len(_dsse.trusted_keys_from_hex(entry, "the option")) == 1, case["name"]
            taken += 1
    print(f"\ntrust entries: {taken} taken, {refused} refused")
    assert taken > 0
    assert refused == 14


def test_wycheproof_mldsa65() -> None:
    doc = _read("vectors/wycheproof-mldsa-65-verify.json")
    accepted = refused = 0
    wrong = []
    for group in doc["testGroups"]:
        key = bytes.fromhex(group["publicKey"])
        for case in group["tests"]:
            context = bytes.fromhex(case.get("ctx", ""))
            args = (key, bytes.fromhex(case["msg"]), bytes.fromhex(case["sig"]), context)
            if len(context) > 255:
                # Not a context any caller here can pass: the library refuses it by name.
                with pytest.raises(ValueError, match="(?i)context"):
                    _composite._verify_mldsa65(*args)
                ok = False
            else:
                ok = _composite._verify_mldsa65(*args)
            if ok != (case["result"] == "valid"):
                wrong.append((case["tcId"], case["comment"], ok))
            accepted, refused = accepted + ok, refused + (not ok)
    assert wrong == []
    assert (doc["numberOfTests"], accepted, refused) == (210, 79, 131)


@pytest.fixture
def unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The state of a process that has not verified the known answer yet."""
    monkeypatch.setattr(_composite, "_checked", False)


def test_a_library_without_mldsa65_is_a_configuration_error(
    unchecked: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import mldsa

    class Unsupported:
        @staticmethod
        def from_public_bytes(data: bytes) -> object:
            raise UnsupportedAlgorithm("ML-DSA-65 is not supported by this backend.")

    with monkeypatch.context() as patch:
        patch.setattr(mldsa, "MLDSA65PublicKey", Unsupported)
        for _ in range(2):  # a failure is not remembered as an answer
            with pytest.raises(CompositeUnavailableError, match="no ML-DSA-65.*48.0.1 or later"):
                verify_composite(b"", b"", b"")
        monkeypatch.setattr(_composite, "_checked", True)
        with pytest.raises(CompositeUnavailableError):  # after a pass too
            verify_composite(b"\x02" * 1984, b"", bytes(3373))
    monkeypatch.setattr(_composite, "_checked", False)
    require_composite()
    assert _composite._checked is True


def test_a_missing_library_is_a_configuration_error(
    unchecked: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.asymmetric.mldsa", None)
    monkeypatch.delattr("cryptography.hazmat.primitives.asymmetric.mldsa", raising=False)
    with pytest.raises(CompositeUnavailableError, match="does not import"):
        require_composite()


def test_a_known_answer_that_does_not_verify_is_a_configuration_error(
    unchecked: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(C, "MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX", "00")
    for _ in range(2):
        with pytest.raises(CompositeUnavailableError, match="known answer does not verify"):
            require_composite()


@pytest.mark.parametrize("let_through", ["one-bit", "high-s"])
def test_a_library_that_accepts_a_changed_signature_is_a_configuration_error(
    unchecked: None, monkeypatch: pytest.MonkeyPatch, let_through: str
) -> None:
    signature = bytes.fromhex(C.MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX)
    high_s = bytes.fromhex(C.MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX)
    changed = {
        "one-bit": bytes([signature[0] ^ 1]) + signature[1:],
        "high-s": signature[:3341] + high_s,
    }[let_through]
    real = _composite._verify_parts
    monkeypatch.setattr(
        _composite, "_verify_parts", lambda key, message, s: s == changed or real(key, message, s)
    )
    for _ in range(2):
        with pytest.raises(CompositeUnavailableError, match="a changed copy of its known answer"):
            verify_composite(b"", b"", b"")


def test_importing_chtypes_does_not_import_cryptography() -> None:
    code = (
        "import sys, chtypes, chtypes._ocifetch._composite;"
        "sys.exit(any(m.split('.')[0] == 'cryptography' for m in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
