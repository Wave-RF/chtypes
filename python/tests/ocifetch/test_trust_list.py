"""The keys one call trusts (docs/guides/fetch-v1.md §4): what an entry may be, that a
call settles all of its list before it asks a server for anything or reads its cache,
that one call names a list of its own once, and that no text holds a key entry."""

from __future__ import annotations

import json
import re
import traceback
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import chtypes.registry as registry_module
from _fetch_seams import (
    allow_overrides_for_tests,
    forget_warnings_for_tests,
    public_key_file,
    restore_warnings_for_tests,
    use_dev_channel_for_tests,
    use_fetch_v1_for_tests,
    use_prod_v2_for_tests,
    use_signature_algorithm_for_tests,
)
from chtypes import FetchOptions, Registry, UsageError
from chtypes._ocifetch import _composite, _ensure, _trust, list_installed
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import VerifiedBundle, check_bundle
from chtypes._ocifetch._ensure import Options
from chtypes._ocifetch._errors import ArtifactUntrustedError, FetchError
from chtypes.errors import ChtypesError

from ._bundle_support import build_bundle, sha256_hex
from ._entry_support import PLATFORM, publish_revocation
from ._judging import JUDGING, REQUEST, World, production, resign, revoke, world, write_lock
from ._sign_support import (
    COMPOSITE,
    ED25519,
    _mldsa,
    _public_key_for,
    generate_keypair,
    option_entry,
    sign,
    trusted_key,
)

BOTH = pytest.mark.parametrize("algorithm", [ED25519, COMPOSITE])
CORPUS = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "fetch-v2"


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (C.ENV_BASES_NAME, C.ENV_TRUSTED_KEYS_NAME, C.ENV_ALLOW_UNSIGNED_NAME):
        monkeypatch.delenv(name, raising=False)
    old = forget_warnings_for_tests()
    yield
    restore_warnings_for_tests(old)


def _replaced(*keyids: str, source: str = C.TEXT_TRUST_LIST_OPTION) -> str:
    return C.TEXT_WARNING_TRUST_REPLACED.format(
        n=len(keyids), source=source, keyids=", ".join(keyids)
    )


def _files(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


# --- before any request -----------------------------------------------------------


@BOTH
@pytest.mark.parametrize("name", JUDGING)
def test_no_call_goes_on_without_a_key(tmp_path: Path, algorithm: str, name: str) -> None:
    """A channel with no key of its own and a call that names none: refused, with no
    request made and nothing in the cache changed."""
    with production(algorithm), world(tmp_path, algorithm) as w:
        write_lock(w)
        w.host.requests.clear()
        opts = w.options("cache", trusted_keys=None)
        with pytest.raises(UsageError) as caught:
            JUDGING[name](w, opts)
        assert str(caught.value) == C.TEXT_TRUST_NO_DEFAULT
        assert not w.host.requests
        library = [b for n, b in _files(tmp_path / "cache").items() if n.endswith(".so")]
        planted = any(w in name for w in ("installed", "prune")) and "pre-seeded" not in name
        assert bool(library) == planted, "no build is removed, and none is unpacked"


@BOTH
@pytest.mark.parametrize("name", JUDGING)
def test_no_call_goes_on_with_a_key_of_another_algorithm(
    tmp_path: Path, algorithm: str, name: str
) -> None:
    other = ED25519 if algorithm == COMPOSITE else COMPOSITE
    with production(algorithm), world(tmp_path, algorithm) as w:
        write_lock(w)
        w.host.requests.clear()
        opts = w.options("cache", trusted_keys=(trusted_key("other", generate_keypair(other)[1]),))
        with pytest.raises(UsageError) as caught:
            JUDGING[name](w, opts)
        assert str(caught.value) == C.TEXT_TRUST_WRONG_ALGORITHM.format(
            where=C.TEXT_TRUST_LIST_OPTION, n=1, got=other, want=algorithm
        )
        assert not w.host.requests


@pytest.mark.parametrize("name", JUDGING)
def test_no_call_goes_on_when_the_known_answer_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with production(COMPOSITE), world(tmp_path, COMPOSITE) as w:
        write_lock(w)
        w.host.requests.clear()
        monkeypatch.setattr(_composite, "_checked", False)
        monkeypatch.setattr(_composite, "_verify_mldsa65", lambda *_a: False)
        with pytest.raises(_composite.CompositeUnavailableError, match="known answer") as caught:
            JUDGING[name](w, w.options("cache"))
        assert isinstance(caught.value, UsageError)
        assert not isinstance(caught.value, (ValueError, FetchError))
        assert not w.host.requests


def test_the_known_answer_is_asked_of_no_ed25519_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never() -> None:
        raise AssertionError("the known answer was checked")

    monkeypatch.setattr(_trust, "require_composite", never)
    with production(ED25519), world(tmp_path, ED25519) as w:
        JUDGING["ensure"](w, w.options("cache"))


@BOTH
def test_a_listing_needs_no_key(tmp_path: Path, algorithm: str) -> None:
    with production(algorithm), world(tmp_path, algorithm) as w:
        opts = w.options("cache")
        JUDGING["ensure"](w, opts)
        (found,) = list_installed(replace(opts, trusted_keys=None))
        assert found.version == w.tree.predicate["clickhouse_version"]


@BOTH
def test_a_call_that_allows_an_unsigned_build_needs_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, algorithm: str
) -> None:
    """Nor a known answer, with none to check with."""
    monkeypatch.setattr(_composite, "_checked", False)
    monkeypatch.setattr(_composite, "_verify_mldsa65", lambda *_a: False)
    with production(algorithm):
        opts = Options(allow_unsigned=True)
        assert opts.resolved_trusted_keys() == ()
        with pytest.raises(UsageError, match=re.escape(C.TEXT_TRUST_NO_DEFAULT)):
            Options().resolved_trusted_keys()


# --- a signature counts for its channel's algorithm, whole, by one key ------------


def _signatures(algorithm: str) -> tuple[list[bytes], dict[str, object]]:
    """The seeds of two trusted keys of `algorithm`, and what signs a message in a way no such
    channel takes, by name."""
    a_seed, b_seed = generate_keypair(algorithm)[0], generate_keypair(algorithm)[0]

    def whole(m: bytes) -> bytes:
        return sign(a_seed, m)

    ways: dict[str, object] = {
        "one byte shorter": lambda m: whole(m)[:-1],
        "one byte longer": lambda m: whole(m) + b"\0",
        "empty": lambda _m: b"",
        "of another message": lambda m: whole(m + b"."),
    }
    if algorithm == ED25519:
        composite = generate_keypair(COMPOSITE)[0][:32] + a_seed
        ways["a composite one with this key in it"] = lambda m: sign(composite, m)
        ways["the Ed25519 half of a composite one"] = lambda m: sign(composite, m)[-64:]
        return [a_seed, b_seed], ways
    split = C.MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES
    flip = lambda s, i: s[:i] + bytes([s[i] ^ 1]) + s[i + 1 :]  # noqa: E731
    ways |= {
        "Ed25519 alone": lambda m: sign(a_seed[32:], m),
        "the ML-DSA half alone": lambda m: whole(m)[:split],
        "the Ed25519 half alone": lambda m: whole(m)[split:],
        "the halves swapped": lambda m: whole(m)[split:] + whole(m)[:split],
        "the ML-DSA half changed": lambda m: flip(whole(m), 7),
        "the Ed25519 half changed": lambda m: flip(whole(m), split + 7),
        "the ML-DSA half of zeros": lambda m: bytes(split) + whole(m)[split:],
        "the Ed25519 half of zeros": lambda m: whole(m)[:split] + bytes(64),
        "halves over the unframed message": lambda m: (
            _mldsa_alone(a_seed, m) + sign(a_seed[32:], m)
        ),
        "one half of each of two trusted keys": lambda m: (
            whole(m)[:split] + sign(b_seed, m)[split:]
        ),
        "one half of each, the other way": lambda m: sign(b_seed, m)[:split] + whole(m)[split:],
    }
    return [a_seed, b_seed], ways


def _mldsa_alone(seed: bytes, message: bytes) -> bytes:
    return _mldsa(seed[:32]).sign(message)


WAYS = [(a, name) for a in (ED25519, COMPOSITE) for name in _signatures(a)[1]]


@pytest.mark.parametrize(("algorithm", "way"), WAYS)
def test_no_other_signature_counts(algorithm: str, way: str) -> None:
    seeds, ways = _signatures(algorithm)
    trusted = tuple(trusted_key(str(n), _public_key_for(seed)) for n, seed in enumerate(seeds))
    bundle = build_bundle(seeds[0], "0", subject_sha256=sha256_hex(b"x"))
    resign(bundle, ways[way])  # type: ignore[arg-type]
    assert check_bundle(bundle, trusted) is None
    resign(bundle, lambda m: sign(seeds[0], m))
    assert check_bundle(bundle, trusted), "the control: a whole signature by a trusted key"


@BOTH
def test_a_whole_signature_counts_beside_others(algorithm: str) -> None:
    """In an envelope with a signature of the other algorithm, in either order, and by
    either of two trusted keys."""
    seeds = {a: generate_keypair(a)[0] for a in (ED25519, COMPOSITE)}
    keys = {a: trusted_key(a, _public_key_for(seed)) for a, seed in seeds.items()}
    another = trusted_key("another", generate_keypair(algorithm)[1])
    for order in ((ED25519, COMPOSITE), (COMPOSITE, ED25519)):
        first, second = (
            build_bundle(seeds[a], keys[a].keyid, subject_sha256=sha256_hex(b"x")) for a in order
        )
        first["dsseEnvelope"]["signatures"] += second["dsseEnvelope"]["signatures"]
        checked = check_bundle(first, (another, keys[algorithm]))
        assert isinstance(checked, VerifiedBundle) and checked.signed_by == algorithm


def _crossed(w: World) -> tuple[object, tuple]:
    """What signs with the first half of the tree's key and the second of another's,
    and a trust list of both keys."""
    other_seed, other = generate_keypair(COMPOSITE)
    split = C.MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES
    trusted = (
        trusted_key(w.tree.keyid, w.tree.public_key),
        trusted_key("other-key", other),
    )
    return (lambda m: sign(w.tree.seed, m)[:split] + sign(other_seed, m)[split:]), trusted


@pytest.mark.parametrize("name", ["ensure", "resolve", "fetch_signed, goldens", "fixtures"])
def test_two_trusted_keys_make_no_signature_between_them(tmp_path: Path, name: str) -> None:
    with production(COMPOSITE), world(tmp_path, COMPOSITE) as w:
        crossed, trusted = _crossed(w)
        opts = w.options("cache", trusted_keys=trusted)
        build = build_bundle(
            w.tree.seed,
            w.tree.keyid,
            subject_sha256=w.tree.layer_digest.split(":", 1)[1],
            predicate=w.tree.predicate,
        )
        resign(build, crossed)  # type: ignore[arg-type]
        w.list(w.tree.manifest_digest, [w.signature(build)])
        w.document(C.PREDICATE_TYPE_GOLDENS, crossed)  # type: ignore[arg-type]
        w.document(C.PREDICATE_TYPE_FIXTURES, crossed)  # type: ignore[arg-type]
        with pytest.raises(ArtifactUntrustedError):
            JUDGING[name if name in JUDGING else "fetch_signed, fixtures"](w, opts)


def test_two_trusted_keys_make_no_revocation_between_them(tmp_path: Path) -> None:
    with production(COMPOSITE), world(tmp_path, COMPOSITE) as w:
        crossed, trusted = _crossed(w)
        opts = w.options("cache", trusted_keys=trusted)
        digest = publish_revocation(w.tree)
        manifest = json.loads((w.tree.root / "manifests" / digest).read_bytes())
        blob = w.tree.root / "blobs" / manifest["layers"][0]["digest"]
        bundle = json.loads(blob.read_bytes())
        resign(bundle, crossed)  # type: ignore[arg-type]
        listing = json.loads((w.tree.root / "referrers" / w.tree.manifest_digest).read_bytes())[
            "manifests"
        ]
        forged = {**w.signature(bundle), "artifactType": C.REVOCATION_ARTIFACT_TYPE}
        w.list(w.tree.manifest_digest, [listing[0], forged])
        resolved = _ensure.ensure(REQUEST, opts)
        assert any("does not verify and is ignored" in line for line in resolved.warnings)


# --- a list that replaces the default one is named, once an operation -------------


@BOTH
@pytest.mark.parametrize("name", JUDGING)
def test_a_call_names_its_own_list_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], algorithm: str, name: str
) -> None:
    with production(algorithm), world(tmp_path, algorithm) as w:
        write_lock(w)
        capsys.readouterr()
        JUDGING[name](w, w.options("cache"))
        out, err = capsys.readouterr()
        assert (out, err.splitlines().count(_replaced(w.tree.keyid))) == ("", 1), err


@BOTH
def test_a_registry_names_it_once_an_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    algorithm: str,
) -> None:
    """An open that looks the build up, fetches it, looks again and checks it is one
    operation, and so is each later one. A version already open is none."""
    monkeypatch.setattr(registry_module, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setattr(_ensure, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setattr(registry_module, "open_image", lambda *_a: object())
    monkeypatch.setattr(registry_module, "_check_within_request", lambda *_a: None)
    monkeypatch.setenv(C.ENV_TRUSTED_KEYS_NAME, "not a key")
    with production(algorithm), world(tmp_path, algorithm) as w:
        fetch = FetchOptions(
            bases=(w.host.base,),
            cache_dir=tmp_path / "cache",
            system_dirs=(),
            trusted_keys=[option_entry(w.tree.public_key)],
        )
        keyid = w.options("cache").resolved_trusted_keys()[0].public_key
        said = _replaced(sha256_hex(keyid)[:16])
        not_read = C.TEXT_WARNING_VARIABLE_NOT_READ.format(name=C.ENV_TRUSTED_KEYS_NAME)
        forget_warnings_for_tests()
        capsys.readouterr()
        registry = Registry(fetch=fetch, autofetch=True)
        registry.for_version("26.8")
        assert w.host.asked("blobs/"), "the first open fetched nothing"
        assert capsys.readouterr().err.splitlines() == [not_read, said]
        registry.for_version("26.8.15")
        assert capsys.readouterr().err.splitlines() == [said]
        registry.for_version("26.8")
        assert capsys.readouterr().err == ""
        registry.fetch("26.8")
        assert capsys.readouterr().err.splitlines() == [said]
        Registry(fetch=fetch, autofetch=False).for_version("26.8")
        assert capsys.readouterr().err.splitlines() == [said]


def test_the_default_list_given_again_is_not_named(capsys: pytest.CaptureFixture[str]) -> None:
    """The same keys in another order replace nothing."""
    keys = tuple(trusted_key(str(n), generate_keypair(ED25519)[1]) for n in range(2))
    undo = [use_prod_v2_for_tests(trusting=keys), use_signature_algorithm_for_tests(ED25519)]
    try:
        assert Options(trusted_keys=keys[::-1]).resolved_trusted_keys() == keys[::-1]
        assert capsys.readouterr().err == ""
        Options(trusted_keys=keys[:1]).resolved_trusted_keys()
        assert capsys.readouterr().err.splitlines() == [_replaced("0")]
    finally:
        for restore in reversed(undo):
            restore()


def test_the_v1_contract_reads_the_variable_and_says_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = generate_keypair(ED25519)[1]
    monkeypatch.setenv(C.ENV_TRUSTED_KEYS_NAME, raw.hex())
    restore = use_fetch_v1_for_tests()
    try:
        assert [k.public_key for k in Options().resolved_trusted_keys()] == [raw]
    finally:
        restore()
    assert capsys.readouterr().err == ""


# --- what an entry of the option may be -------------------------------------------


def _entry_text(template: str, **fields: object) -> str:
    return template.format(where=C.TEXT_TRUST_LIST_OPTION, **fields)


GOOD = generate_keypair(ED25519)[1].hex()
LOW = "01" + "00" * 31  # the group's neutral element


@pytest.mark.parametrize(
    ("entries", "text"),
    [
        ([f"sha256:{GOOD}"], _entry_text(C.TEXT_TRUST_UNKNOWN_ALGORITHM, n=1)),
        ([f":{GOOD}"], _entry_text(C.TEXT_TRUST_UNKNOWN_ALGORITHM, n=1)),
        ([f"ed25519:{GOOD}"], _entry_text(C.TEXT_TRUST_UNKNOWN_ALGORITHM, n=1)),
        ([f" Ed25519:{GOOD}"], _entry_text(C.TEXT_TRUST_UNKNOWN_ALGORITHM, n=1)),
        (["sha256:zz"], _entry_text(C.TEXT_TRUST_UNKNOWN_ALGORITHM, n=1)),
        (
            [f"{COMPOSITE}:zz"],
            _entry_text(C.TEXT_TRUST_WRONG_ALGORITHM, n=1, got=COMPOSITE, want=ED25519),
        ),
        ([GOOD, f"{GOOD} "], _entry_text(C.TEXT_TRUST_NOT_HEX, n=2)),
        ([f"Ed25519:Ed25519:{GOOD}"], _entry_text(C.TEXT_TRUST_NOT_HEX, n=1)),
        ([GOOD[:-1]], _entry_text(C.TEXT_TRUST_NOT_HEX, n=1)),
        ([GOOD + "\n"], _entry_text(C.TEXT_TRUST_NOT_HEX, n=1)),
        (["١" * 64], _entry_text(C.TEXT_TRUST_NOT_HEX, n=1)),
        ([bytes.fromhex(GOOD)], _entry_text(C.TEXT_TRUST_NOT_HEX, n=1)),
        ([""], _entry_text(C.TEXT_TRUST_WRONG_LENGTH, n=1, got=0, algorithm=ED25519, want=32)),
        (
            [f"Ed25519:{GOOD}00"],
            _entry_text(C.TEXT_TRUST_WRONG_LENGTH, n=1, got=33, algorithm=ED25519, want=32),
        ),
        ([GOOD, GOOD, LOW], _entry_text(C.TEXT_TRUST_SMALL_ORDER, n=3)),
    ],
)
def test_an_entry_that_is_no_key_is_refused(entries: list, text: str) -> None:
    with production(ED25519), pytest.raises(UsageError) as caught:
        FetchOptions(trusted_keys=entries)._to_options(PLATFORM)
    assert str(caught.value) == text


def test_a_composite_key_whose_ed25519_half_has_small_order_is_refused() -> None:
    raw = generate_keypair(COMPOSITE)[1][:-32] + bytes.fromhex(LOW)
    with production(COMPOSITE), pytest.raises(UsageError) as caught:
        FetchOptions(trusted_keys=[raw.hex()])._to_options(PLATFORM)
    assert str(caught.value) == _entry_text(C.TEXT_TRUST_SMALL_ORDER, n=1)


@BOTH
def test_an_entry_names_its_algorithm_or_has_the_channels(algorithm: str) -> None:
    raw = generate_keypair(algorithm)[1]
    forms = [raw.hex(), raw.hex().upper(), f"{algorithm}:{raw.hex()}"]
    with production(algorithm):
        keys = FetchOptions(trusted_keys=forms)._to_options(PLATFORM).trusted_keys
    assert keys is not None
    assert [(k.public_key, k.algorithm, k.keyid) for k in keys] == [
        (raw, algorithm, sha256_hex(raw)[:16])
    ] * 3


# --- no key entry is printed ------------------------------------------------------


@BOTH
def test_no_object_and_no_error_prints_a_key_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, algorithm: str
) -> None:
    raw = generate_keypair(algorithm)[1]
    entry = option_entry(raw)
    monkeypatch.setenv(C.ENV_TRUSTED_KEYS_NAME, "feedfacefeedface")
    with production(algorithm):
        fetch = FetchOptions(trusted_keys=[entry], cache_dir=tmp_path)
        opts = fetch._to_options(PLATFORM).with_trust()
        made = [fetch, opts, opts.trusted_keys, opts.settled_keys, opts.revocation_context()]
        made += [Registry(fetch=fetch, autofetch=False), opts.entry_policy()]
        for x in made:
            assert raw.hex()[:16] not in repr(x) + str(x), type(x)
            assert repr(raw)[2:20] not in repr(x) + str(x), type(x)
        assert "trusted_keys=(1 set)" in repr(fetch) and "trusted_keys=(1 set)" in repr(opts)
        for bad in ("zz-secret-zz", "zz-secret-zz:00", "abcdabcd", "abcdabcd\n", f"{entry}00"):
            with pytest.raises(UsageError) as caught:
                FetchOptions(trusted_keys=[bad])._to_options(PLATFORM)
            text = "".join(traceback.format_exception(caught.value))
            assert not [w for w in ("secret", "abcdabcd", raw.hex()[:16]) if w in text], text


# --- the shared corpus's own keys -------------------------------------------------


def test_the_corpus_key_is_of_the_channels_algorithm() -> None:
    if not CORPUS.is_dir():
        pytest.skip(f"SKIPPED: the shared fetch fixtures ({CORPUS}) are not beside this package")
    assert public_key_file(CORPUS / "test-key" / "public.hex").algorithm == (
        C.PROD_V2_SIGNATURE_ALGORITHM
    )


def test_a_dev_channel_ignores_a_list_whatever_it_holds(
    capsys: pytest.CaptureFixture[str],
) -> None:
    restore = use_dev_channel_for_tests()
    try:
        opts = FetchOptions(trusted_keys=["zz"])._to_options(PLATFORM)
        assert [k.keyid for k in opts.resolved_trusted_keys()] == [C.DEV_V2_KEYS[0]["keyid"]]
    finally:
        restore()
    assert "trusting" not in capsys.readouterr().err
    restore = allow_overrides_for_tests()
    try:
        with pytest.raises(ChtypesError):
            FetchOptions(trusted_keys=["zz"])._to_options(PLATFORM)
    finally:
        restore()


def test_a_revoked_build_is_refused_by_a_key_of_the_calls_own(tmp_path: Path) -> None:
    """The control of the cases above: whole signatures by one trusted key count."""
    for n, algorithm in enumerate((ED25519, COMPOSITE)):
        with production(algorithm), world(tmp_path / str(n), algorithm) as w:
            assert JUDGING["ensure"](w, w.options("before")).signed_by == w.tree.keyid  # type: ignore[attr-defined]
            for name in ("fetch_signed, goldens", "fetch_signed, fixtures"):
                assert JUDGING[name](w, w.options("documents"))["statement"]  # type: ignore[index]
            revoke(w)
            with pytest.raises(FetchError) as caught:
                JUDGING["ensure"](w, w.options("after"))
            assert caught.value.code == "CHTYPES_ARTIFACT_REVOKED"


def test_a_signature_of_another_length_is_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its length alone refuses it, whatever either half's check would say of the rest."""
    seed, public = generate_keypair(COMPOSITE)
    whole = sign(seed, b"m")
    _composite.require_composite()
    monkeypatch.setattr(_composite, "_verify_halves", lambda *_a: True)
    key = trusted_key("a", public)
    assert key.verifies(b"m", whole)
    for signature in (whole[:-1], whole + b"\0", whole[:-64], whole[-64:], b"", whole * 2):
        assert not key.verifies(b"m", signature), len(signature)


# --- an installed build and a call with no key ------------------------------------


@BOTH
@pytest.mark.parametrize("given", [None, ()], ids=["no list", "an empty list"])
def test_a_call_with_no_key_trusts_no_installed_record(
    tmp_path: Path, algorithm: str, given: tuple | None
) -> None:
    """Allowed an unsigned build, it is served the installed one as unsigned, whoever its
    record names as the signer: no signer, no bundle, one warning."""
    with production(algorithm), world(tmp_path, algorithm) as w:
        signed = JUDGING["ensure"](w, w.options("cache"))
        assert signed.signed_by == w.tree.keyid  # type: ignore[attr-defined]
        w.host.requests.clear()
        opts = w.options("cache", trusted_keys=given, allow_unsigned=True, offline=True)
        for resolved in (
            _ensure.resolve_installed(REQUEST, PLATFORM, opts),
            _ensure.ensure(REQUEST, opts),
        ):
            assert resolved is not None and resolved.dir == signed.dir  # type: ignore[attr-defined]
            assert resolved.signed_by == ""
            assert resolved.digests["bundle"] is None
            assert resolved.warnings == (C.TEXT_WARNING_UNSIGNED,)
        assert not w.host.requests
