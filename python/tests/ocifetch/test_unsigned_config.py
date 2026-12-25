"""The config blob that identifies an unsigned build: reading it, and the
checks every unsigned path makes against it and the request.

An unserved config (a 503 retried, a 410 retired) is not tested again here:
it takes the digest-fetch path of `fetch_blob_bytes`, whose retry and error
mapping `test_http.py` (`test_http_digest_404_on_only_base_is_retried_then_unreachable`)
and `test_retired.py` already pin; `_read_config_blob` has no fallback around it.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from chtypes._ocifetch import _channel, _ensure
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import (
    _check_pin_matches,
    _check_predicate_matches_request,
    _read_config_blob,
)
from chtypes._ocifetch._errors import ArtifactCorruptError, ArtifactPinnedError
from chtypes._ocifetch._lock import LockPin
from chtypes._ocifetch._unpack import printable_value, unpack_tar_zst

from .test_unpack import LIBRARY_BYTES, LIBRARY_NAME, _basic_tar_bytes, _compress

PLATFORM = "linux-arm64"
DIGEST = "sha256:" + "a" * 64
MISSING = "no trusted signature and no config blob to identify the library"


def _predicate(**edit) -> dict:
    doc = {
        "abi": _channel.abi(),
        "os": "linux",
        "arch": "arm64",
        "clickhouse_version": "26.9.1.8",
        "build": "20260901.000008",
        "library": LIBRARY_NAME,
        "library_sha256": hashlib.sha256(LIBRARY_BYTES).hexdigest(),
        "library_bytes": len(LIBRARY_BYTES),
    }
    doc.update(edit)
    return {k: v for k, v in doc.items() if v is not ...}


def _check(predicate: dict, what: str = "config blob", spelling: str = "26.9.1.8") -> None:
    _check_predicate_matches_request(predicate, PLATFORM, spelling, what=what)


def _blob(monkeypatch, body: bytes):
    monkeypatch.setattr(_ensure, "fetch_blob_bytes", lambda *a, **k: body)


def _read(manifest_doc: dict) -> dict:
    return _read_config_blob((), manifest_doc, policy=None, retry=None)


def _manifest(media_type="application/vnd.oci.image.config.v1+json", digest=DIGEST) -> dict:
    config = {"mediaType": media_type, "size": 2}
    if digest is not ...:
        config["digest"] = digest
    return {"config": config}


# --- reading ---------------------------------------------------------------


@pytest.mark.parametrize(
    "manifest_doc",
    [
        {},
        {"config": None},
        _manifest(media_type=C.MEDIA_TYPE_EMPTY_CONFIG),
        _manifest(digest=...),
        _manifest(digest=""),
    ],
    ids=["no-member", "null-member", "empty-media-type", "no-digest", "empty-digest"],
)
def test_missing_config_is_corrupt(manifest_doc) -> None:
    with pytest.raises(ArtifactCorruptError) as e:
        _read(manifest_doc)
    assert str(e.value) == MISSING


@pytest.mark.parametrize(
    "body",
    [
        b"not json\n",
        b"\xff\xfe{}",
        b"[" * 100000,
        b'{"a":NaN}',
        b'{"build":"x","build":"y"}',
        b"",
        b'{"build":"\\ud800"}',
        b'{"other":[{"\\udc00":1}]}',
    ],
    ids=[
        "text",
        "bad-utf8",
        "deep-nesting",
        "nan",
        "duplicate-key",
        "empty",
        "half-a-pair",
        "half-a-pair-in-a-key",
    ],
)
def test_unparseable_config_is_corrupt(monkeypatch, body) -> None:
    _blob(monkeypatch, body)
    with pytest.raises(ArtifactCorruptError) as e:
        _read(_manifest())
    assert str(e.value).startswith("config blob is not valid JSON: ")


def test_a_repeated_key_is_named_by_its_class_only(monkeypatch) -> None:
    _blob(monkeypatch, b'{"build":"x","build":"y"}')
    with pytest.raises(ArtifactCorruptError) as e:
        _read(_manifest())
    assert str(e.value) == "config blob is not valid JSON: duplicate key"


@pytest.mark.parametrize("body", [b"[{}]", b"null", b'"s"', b"3"])
def test_config_that_is_not_an_object_is_corrupt(monkeypatch, body) -> None:
    _blob(monkeypatch, body)
    with pytest.raises(ArtifactCorruptError) as e:
        _read(_manifest())
    assert str(e.value) == "config blob is not a JSON object"


def test_a_good_config_is_returned(monkeypatch) -> None:
    _blob(monkeypatch, json.dumps(_predicate()).encode())
    assert _read(_manifest()) == _predicate()


# --- the request check: every text, in full ---------------------------------


@pytest.mark.parametrize("what", ["config blob", "signed predicate"])
def test_request_check_texts(monkeypatch, what) -> None:
    WANT_ABI = _channel.abi()
    signed = what == "signed predicate"  # a signed value is printed in its field's form only
    cases = [
        (_predicate(abi=WANT_ABI + 5), f"{what} abi={WANT_ABI + 5}, want {WANT_ABI}"),
        (_predicate(abi=True), f"{what} abi is not an integer"),
        (_predicate(abi=float(WANT_ABI)), f"{what} abi is not an integer"),
        (_predicate(abi=...), f"{what} abi is not an integer"),
        (_predicate(abi="2"), f"{what} abi is not an integer"),
        (
            _predicate(os="darwin"),
            f"{what} platform darwin-arm64 disagreed with requested linux-arm64",
        ),
        (
            _predicate(clickhouse_version="26.7.1.1"),
            f"{what} version 26.7.1.1 does not lie within requested 26.9.1.8",
        ),
        (
            _predicate(clickhouse_version="not-a-number"),
            f"{what} version {'a string of another form' if signed else 'not-a-number'} "
            "does not lie within requested 26.9.1.8",
        ),
        (
            _predicate(clickhouse_version=...),
            f"{what} version {'absent or null' if signed else 'null'} "
            "does not lie within requested 26.9.1.8",
        ),
        (_predicate(build=...), f"{what} missing string field build"),
        (_predicate(library=7), f"{what} missing string field library"),
        (_predicate(library_sha256=...), f"{what} missing string field library_sha256"),
        (_predicate(build=""), f"{what} missing string field build"),
        (_predicate(library=""), f"{what} missing string field library"),
        (_predicate(library_sha256=""), f"{what} missing string field library_sha256"),
        (_predicate(library_bytes=...), f"{what} missing integer field library_bytes"),
        (_predicate(library_bytes=-1), f"{what} missing integer field library_bytes"),
        (_predicate(library_bytes=True), f"{what} missing integer field library_bytes"),
        (_predicate(library_bytes="3"), f"{what} missing integer field library_bytes"),
    ]
    for predicate, text in cases:
        if not signed:
            _blob(monkeypatch, json.dumps(predicate).encode())
            predicate = _read(_manifest())
        with pytest.raises(ArtifactCorruptError) as e:
            _check(predicate, what)
        assert str(e.value) == text


def test_a_matching_config_passes() -> None:
    _check(_predicate())
    _check(_predicate(library_bytes=0), spelling="26.9")


def test_a_value_with_a_terminal_escape_prints_as_length_and_checksum() -> None:
    build = "20260902.000021\x1b[31m"
    with pytest.raises(ArtifactPinnedError) as e:
        _check_pin_matches(
            _predicate(build=build),
            LockPin("26.9.1.8", "20260901.000008", "m", "l", "b"),
        )
    raw = build.encode()
    shown = f"({len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()[:16]})"
    assert str(e.value) == (
        "chtypes: --frozen: the signed predicate's version/build "
        f"26.9.1.8/{shown} disagreed with the lock's 26.9.1.8/20260901.000008"
    )
    assert "\x1b" not in str(e.value)


def test_pin_disagreement_is_pinned() -> None:
    pin = LockPin("26.9.1.19", "20260901.000019", "m", "l", "b")
    with pytest.raises(ArtifactPinnedError) as e:
        _check_pin_matches(_predicate(), pin)
    assert str(e.value) == (
        "chtypes: --frozen: the signed predicate's version/build 26.9.1.8/20260901.000008 "
        "disagreed with the lock's 26.9.1.19/20260901.000019"
    )
    _check_pin_matches(_predicate(), LockPin("26.9.1.8", "20260901.000008", "m", "l", "b"))


# --- printing a server value ------------------------------------------------


def test_printable_value_forms_and_edge() -> None:
    assert printable_value("26.9.1.8") == "26.9.1.8"
    assert printable_value(None) == "null"
    assert printable_value(True) == "true"
    assert printable_value(2.0) == "2.0"
    assert printable_value(-1) == "-1"
    assert printable_value("a" * 64) == "a" * 64
    over = "a" * 65
    assert (
        printable_value(over)
        == f"(65 bytes, sha256 {hashlib.sha256(over.encode()).hexdigest()[:16]})"
    )
    assert printable_value("a b").startswith("(3 bytes, sha256 ")
    assert printable_value({"a": 1}).startswith("(7 bytes, sha256 ")
    # N counts UTF-8 bytes, not characters.
    assert printable_value("é").startswith("(2 bytes, sha256 ")


# --- the library against the config -----------------------------------------


@pytest.mark.parametrize(
    ("edit", "text"),
    [
        (
            {"library_sha256": "b" * 64},
            "library sha256 {actual} disagreed with the config blob's " + "b" * 64,
        ),
        (
            {"library_bytes": len(LIBRARY_BYTES) + 1},
            f"library size {len(LIBRARY_BYTES)} disagreed with the config blob's "
            f"{len(LIBRARY_BYTES) + 1}",
        ),
    ],
    ids=["sha256", "size"],
)
def test_library_texts_name_their_source(tmp_path, edit, text) -> None:
    layer = tmp_path / "layer.tar.zst"
    layer.write_bytes(_compress(_basic_tar_bytes()))
    predicate = _predicate(**edit)
    with pytest.raises(ArtifactCorruptError) as e:
        unpack_tar_zst(
            str(layer),
            str(tmp_path / "out"),
            library_name=predicate["library"],
            library_sha256=predicate["library_sha256"],
            library_bytes=predicate["library_bytes"],
            what="config blob",
        )
    assert str(e.value) == text.format(actual=hashlib.sha256(LIBRARY_BYTES).hexdigest())


def test_library_sha256_is_checked_before_size(tmp_path) -> None:
    layer = tmp_path / "layer.tar.zst"
    layer.write_bytes(_compress(_basic_tar_bytes()))
    with pytest.raises(ArtifactCorruptError) as e:
        unpack_tar_zst(
            str(layer),
            str(tmp_path / "out"),
            library_name=LIBRARY_NAME,
            library_sha256="b" * 64,
            library_bytes=len(LIBRARY_BYTES) + 1,
            what="config blob",
        )
    assert str(e.value) == (
        f"library sha256 {hashlib.sha256(LIBRARY_BYTES).hexdigest()} "
        f"disagreed with the config blob's {'b' * 64}"
    )


def test_library_text_defaults_to_the_signed_predicate(tmp_path) -> None:
    layer = tmp_path / "layer.tar.zst"
    layer.write_bytes(_compress(_basic_tar_bytes()))
    with pytest.raises(ArtifactCorruptError, match="disagreed with the signed predicate's 99$"):
        unpack_tar_zst(
            str(layer),
            str(tmp_path / "out"),
            library_name=LIBRARY_NAME,
            library_sha256=hashlib.sha256(LIBRARY_BYTES).hexdigest(),
            library_bytes=99,
        )


@pytest.mark.parametrize(
    ("member", "text"),
    [
        ('"clickhouse_version": 1e2', "version 1e2 does not lie within requested 26.9.1.8"),
        ('"clickhouse_version": 1.50', "version 1.50 does not lie within requested 26.9.1.8"),
        ('"abi": -0', "abi=-0, want 2"),
        ('"abi": 123456789012345678901', "abi=123456789012345678901, want 2"),
        ('"abi": 2e0', "abi is not an integer"),
    ],
)
def test_a_config_value_is_printed_as_it_was_received(monkeypatch, member: str, text: str) -> None:
    name = member.split(":")[0].strip('"')
    rest = json.dumps({k: v for k, v in _predicate().items() if k != name})
    _blob(monkeypatch, ("{" + member + ", " + rest[1:]).encode())
    with pytest.raises(ArtifactCorruptError) as e:
        _check(_read(_manifest()))
    assert str(e.value) == "config blob " + text.replace("want 2", f"want {_channel.abi()}")
