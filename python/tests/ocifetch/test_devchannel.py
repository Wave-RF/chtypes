"""The ABI v2 dev channel (`chtypes._ocifetch._channel`; spec/abi-v2/docs.md, rules
r5 and r6), tested as a user's process speaks it: each test switches to it with
`use_dev_channel_for_tests` for its own duration, undoing this directory's v1
seam (conftest.py). Nothing here reaches the network: every refusal is proven to
come before the first request, and every cache read is offline.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

import chtypes._ocifetch._http as http_module
from _fetch_seams import (
    allow_overrides_for_tests,
    fixture_trusted_keys,
    forget_warnings_for_tests,
    restore_warnings_for_tests,
    use_dev_channel_for_tests,
    use_fetch_v1_for_tests,
    use_own_fingerprint_for_tests,
    use_prod_v2_for_tests,
)
from _fixture_keys import TEST_KEYS
from chtypes._abi2._decls import CHS_ABI_FINGERPRINT
from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import release_trusted_keys
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    _check_predicate_matches_request,
    _record_to_resolved,
    ensure,
    fetch_signed,
    list_installed,
    resolve_installed,
    verify_installed,
)
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactMissingError,
    ArtifactUnpublishedError,
    SourceUnreachableError,
)
from chtypes._ocifetch._http import Clock, HttpResponse
from chtypes._ocifetch._layout import VerifiedRecord, resolve_cache_root, search_roots

REPO = Path(__file__).resolve().parents[3]
V1_CACHE = REPO / "tests" / "fixtures" / "fetch-v1" / "layouts" / "cache-record-canonical"
OVERRIDE_ENV = (C.ENV_BASES_NAME, C.ENV_TRUSTED_KEYS_NAME, C.ENV_ALLOW_UNSIGNED_NAME)


@pytest.fixture(autouse=True)
def dev_channel(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    restore = use_dev_channel_for_tests()
    for name in (
        *OVERRIDE_ENV,
        C.ENV_CACHE_NAME,
        C.ENV_CACHE_STRICT_NAME,
        _channel.ENV_OFFLINE_NAME,
    ):
        monkeypatch.delenv(name, raising=False)
    try:
        yield
    finally:
        restore()


@pytest.fixture
def fresh_warnings() -> Iterator[None]:
    """Forget which ignored settings were already named, so a test sees exactly its own."""
    old = forget_warnings_for_tests()
    try:
        yield
    finally:
        restore_warnings_for_tests(old)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every request the fetch layer would make, recorded and refused."""
    requests: list[str] = []

    def refuse(*args, **kwargs):
        requests.append(str(args[0]) if args else repr(kwargs))
        raise AssertionError(f"a request was made: {args!r}")

    monkeypatch.setattr(http_module, "_single_request", refuse)
    monkeypatch.setattr(http_module, "_fetch_file", refuse)
    return requests


def test_the_dev_channel_pins_the_staging_base_and_key_alone() -> None:
    """r6: the base, the key and its id are the ones the rule pins, and the
    release key is not in the dev trust list."""
    assert _channel.DEV_CHANNEL_BASE == "https://registry-staging.wavehouse.dev/chtypes/v2-dev"
    key = bytes.fromhex(_channel.DEV_KEY_HEX)
    assert _channel.DEV_KEY_HEX == (
        "5cd30c53c65a1ebc2d85836a41deb06661bb0ae7b658adb9eb116ec2db8e9b1c"
    )
    # The id by the constants' own algorithm (sha256-first16hex), not copied.
    assert C.KEYID_ALGORITHM == "sha256-first16hex"
    assert hashlib.sha256(key).hexdigest()[:16] == _channel.DEV_KEY_ID == "824345f9bcf8e5bf"
    options = Options()
    assert options.resolved_bases() == (_channel.DEV_CHANNEL_BASE,)
    trust = options.resolved_trusted_keys()
    assert [(k.keyid, k.public_key) for k in trust] == [(_channel.DEV_KEY_ID, key)]
    release = {k["ed25519_hex"] for k in C.RELEASE_KEYS}
    assert not release & {k.public_key.hex() for k in trust}, "the release key is trusted"
    assert _channel.channel_name() == "v2-dev" and _channel.abi() == 2


# Written by hand, apart from every constant: a release key changes only with
# these pins and scripts/fetch-v1/gen-constants.py's PINNED_RELEASE_KEY_IDS.
STAGING_KEY_IDS = ["824345f9bcf8e5bf"]
RELEASE_KEY_IDS = ["deb275922dbff76e"]


def _key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:16]


def test_the_default_trust_is_the_pinned_keys() -> None:
    """The trust each channel's fetch path uses by default, against the key ids
    above: the dev channel trusts the staging key alone; the release list, the
    v1 contract and the production-v2 channel exactly the release key. Each
    channel is read as the fetch layer reads it at run time (its own key list,
    and the trust `Options().resolved_trusted_keys()` gives a call with no
    options); each id is derived from the key's bytes as well as read from the
    list; and each whole list is compared, so a key appended at load fails."""
    assert [k["keyid"] for k in C.RELEASE_KEYS] == RELEASE_KEY_IDS
    assert [_key_id(bytes.fromhex(k["ed25519_hex"])) for k in C.RELEASE_KEYS] == RELEASE_KEY_IDS
    release = release_trusted_keys()
    assert [k.keyid for k in release] == RELEASE_KEY_IDS
    assert [_key_id(k.public_key) for k in release] == RELEASE_KEY_IDS
    for name, use, want in (
        ("the dev channel", use_dev_channel_for_tests, STAGING_KEY_IDS),
        ("the v1 contract", use_fetch_v1_for_tests, RELEASE_KEY_IDS),
        ("the production-v2 channel", use_prod_v2_for_tests, RELEASE_KEY_IDS),
    ):
        restore = use()
        try:
            keys = _channel.active().keys
            trust = Options().resolved_trusted_keys()
        finally:
            restore()
        assert [k["keyid"] for k in keys] == want, f"{name}'s key list, as declared"
        assert [_key_id(bytes.fromhex(k["ed25519_hex"])) for k in keys] == want, (
            f"{name}'s key list, derived from its keys"
        )
        assert [k.keyid for k in trust] == want, (
            f"{name}'s trust for a call with no options, as declared"
        )
        assert [_key_id(k.public_key) for k in trust] == want, (
            f"{name}'s trust for a call with no options, derived from its keys"
        )
    # The production-v2 channel trusts exactly the release list, key for key.
    restore = use_prod_v2_for_tests()
    try:
        prod = [(k["keyid"], k["ed25519_hex"]) for k in _channel.active().keys]
    finally:
        restore()
    assert prod == [(k["keyid"], k["ed25519_hex"]) for k in C.RELEASE_KEYS]


def test_the_dev_channel_ignores_every_override_naming_each_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fresh_warnings
) -> None:
    """r6: no override. Every base, trust and unsigned setting, from the
    environment and from the options, is ignored, and each is named exactly once
    per process, however many calls see it."""
    test_key = TEST_KEYS[0]["ed25519_hex"]
    monkeypatch.setenv(C.ENV_BASES_NAME, "http://127.0.0.1:9/chtypes/v1")
    monkeypatch.setenv(C.ENV_TRUSTED_KEYS_NAME, str(test_key))
    monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, "1")
    options = Options(
        bases=("http://127.0.0.1:9/x",),
        trusted_keys=fixture_trusted_keys(),
        allow_unsigned=True,
        system_dirs=(),
    )
    for _ in range(3):
        _channel.enforce(options)
        assert options.resolved_bases() == (_channel.DEV_CHANNEL_BASE,)
        assert [k.keyid for k in options.resolved_trusted_keys()] == [_channel.DEV_KEY_ID]
        assert options.resolved_allow_unsigned() is False
        list_installed(options)  # a seam call names nothing twice
    want = sorted(
        [*OVERRIDE_ENV, "the allow_unsigned option", "the bases option", "the trusted_keys option"]
    )
    assert _channel.ignored_settings_warned() == want
    err = capsys.readouterr().err
    for setting in want:
        assert err.count(f"WARNING: {setting} is set and IGNORED") == 1, err
    assert _channel.DEV_CHANNEL_BASE in err and _channel.DEV_KEY_ID in err


@pytest.mark.parametrize(
    "pinning",
    [
        {"frozen": True},
        {"lock_write": True, "lock_path": "chtypes.lock"},
        {"update": True, "lock_path": "chtypes.lock"},
        {"lock_path": "chtypes.lock"},
        {"frozen": True, "offline": True},
    ],
    ids=["frozen", "lock-write", "update", "a-lock-path", "frozen-offline"],
)
def test_the_dev_channel_refuses_pinning_before_any_request(
    pinning: dict, no_network: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r6: a lock, frozen and update, as options, are refused before any network
    call, with the dev channel's reason, by every seam call; no lock is written."""
    monkeypatch.chdir(tmp_path)
    options = Options(platform="linux-amd64", cache_dir=tmp_path / "cache", **pinning)
    calls = (
        lambda: ensure(Request("26.8"), options),
        lambda: resolve_installed(Request("26.8"), "linux-amd64", options),
        lambda: list_installed(options),
        lambda: verify_installed(options),
        lambda: fetch_signed("", "sha256:" + "0" * 64, C.PREDICATE_TYPE_GOLDENS, options),
    )
    for call in calls:
        with pytest.raises(_channel.PinningRefusedError) as info:
            call()
        assert isinstance(info.value, ValueError)  # the caller's misuse, never an artifact error
        assert _channel.PINNING_REFUSED in str(info.value) and "14 days" in str(info.value)
    assert no_network == []
    assert not (tmp_path / "chtypes.lock").exists()
    assert not (tmp_path / "cache").exists()


def test_the_dev_channel_cache_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """r5: the default root, and an explicit cache from the environment or the
    option, each used through the v2-dev subroot, never as a whole layout; the
    system dirs are v2-dev dirs, never a 1.x one."""
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
    assert resolve_cache_root() == xdg / "chtypes" / "v2-dev"
    env = tmp_path / "env"
    monkeypatch.setenv(C.ENV_CACHE_NAME, str(env))
    assert resolve_cache_root() == env / "v2-dev"
    opt = tmp_path / "opt"
    assert resolve_cache_root(opt) == opt / "v2-dev"
    roots = search_roots(opt)
    assert roots[0] == opt / "v2-dev"
    assert roots[1:] and all(str(d).endswith("/v2-dev") for d in roots[1:])
    assert not set(map(str, roots[1:])) & set(C.SYSTEM_CACHE_DIRS)


def _record() -> VerifiedRecord:
    return VerifiedRecord(
        manifest="sha256:" + "b" * 64,
        layer="sha256:" + "c" * 64,
        platform="linux-amd64",
        version="26.8.15.10",
        build="20261001.000000",
        channel=None,
        predicate={"abi": 2},
        signed_by=_channel.DEV_KEY_ID,
        library="libchtypes.so",
        library_sha256="a" * 64,
        library_bytes=1,
    )


def test_the_dev_channel_writes_and_reads_only_schema_2_records() -> None:
    """r5: the dev channel writes schema-2 records and reads only those; a
    schema-1 record (every released 1.x writer's) is absent to it."""
    doc = _record().to_json()
    assert doc["schema"] == 2
    assert VerifiedRecord.from_json(json.loads(json.dumps(doc))).version == "26.8.15.10"
    with pytest.raises(ValueError, match="schema is not 2"):
        VerifiedRecord.from_json(dict(doc, schema=1))
    resolved = _record_to_resolved(
        Path("/d"), _record(), request_spelling="26.8", already_installed=True, source="cache"
    )
    assert resolved.abi_generation == 2


def test_the_dev_channel_predicate_must_say_abi_2() -> None:
    """r6: a signed predicate must say abi 2; an abi-1 one (a 1.x build) is
    refused even when every other field matches."""
    predicate = {
        "abi": 1,
        "os": "linux",
        "arch": "arm64",
        "clickhouse_version": "26.8.15.10",
        "build": "20261001.000000",
        "library": "libchtypes.so",
        "library_sha256": "a" * 64,
        "library_bytes": 1,
    }
    with pytest.raises(ArtifactCorruptError, match="want 2"):
        _check_predicate_matches_request(predicate, "linux-arm64", "26.8")
    _check_predicate_matches_request(dict(predicate, abi=2), "linux-arm64", "26.8")


def test_the_dev_channel_never_reads_a_1x_cache(tmp_path: Path) -> None:
    """r5, end to end: a cache a 1.x binding wrote is never what the dev channel
    reads, whether the cache names it (the dev channel reads its subroot) or the
    1.x layout sits in the subroot itself (its schema-1 records are absent). The
    control is the same cache read under the v1 contract."""
    if not V1_CACHE.is_dir():
        pytest.skip(f"SKIPPED: the fetch-v1 fixtures are not beside this checkout ({V1_CACHE})")
    cache = tmp_path / "cache"
    shutil.copytree(V1_CACHE, cache)
    shutil.copytree(V1_CACHE, cache / "v2-dev")
    options = Options(cache_dir=cache, system_dirs=())

    restore = use_fetch_v1_for_tests()
    try:
        v1 = list_installed(options)
    finally:
        restore()
    assert v1, "control: the v1 contract lists nothing; the fixture is not a 1.x cache"

    assert list_installed(options) == []
    for r in v1:
        assert resolve_installed(Request(r.version), r.platform, options) is None
    assert verify_installed(options) == []


def test_the_seams_are_test_only() -> None:
    """The v1 contract and the overrides are reachable only from the test
    suite: each seam is a function of tests/_fetch_seams.py, the shipped
    `_channel` has none of them, and each one's restore leaves this test on the
    dev channel again. test_seam_gate.py proves the same of a process that is
    not a test."""
    seams = (
        use_fetch_v1_for_tests,
        use_prod_v2_for_tests,
        allow_overrides_for_tests,
        use_dev_channel_for_tests,
        use_own_fingerprint_for_tests,
    )
    for seam in seams:
        assert seam.__module__ == "_fetch_seams", seam
        assert not hasattr(_channel, seam.__name__), f"_channel.{seam.__name__} ships"
    for select in (
        use_fetch_v1_for_tests,
        use_prod_v2_for_tests,
        allow_overrides_for_tests,
        lambda: use_own_fingerprint_for_tests("0" * 64),
    ):
        restore = select()
        try:
            assert _channel.active() != _channel.DEV_CHANNEL
        finally:
            restore()
        assert _channel.active() is _channel.DEV_CHANNEL
    assert _channel.channel_name() == "v2-dev"


def test_offline_env_alone_is_artifact_missing_with_zero_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_network: list[str]
) -> None:
    """#528: CHTYPES_OFFLINE=1 is the environment twin of the offline option. With
    nothing installed it is CHTYPES_ARTIFACT_MISSING, and not one request is made
    (the counter is `no_network`, as for the refusals above)."""
    monkeypatch.setenv(_channel.ENV_OFFLINE_NAME, "1")
    options = Options(cache_dir=tmp_path / "cache", system_dirs=(), platform="linux-arm64")
    assert options.offline is False and options.resolved_offline() is True
    with pytest.raises(ArtifactMissingError):
        ensure(Request("26.8"), options)
    assert no_network == []
    # The option explicitly false does not turn the variable off.
    off = Options(
        cache_dir=tmp_path / "cache", system_dirs=(), platform="linux-arm64", offline=False
    )
    with pytest.raises(ArtifactMissingError):
        ensure(Request("26.8"), off)
    assert no_network == []
    # The option alone, with the variable unset, is offline too.
    monkeypatch.delenv(_channel.ENV_OFFLINE_NAME)
    on = Options(cache_dir=tmp_path / "cache", system_dirs=(), platform="linux-arm64", offline=True)
    with pytest.raises(ArtifactMissingError):
        ensure(Request("26.8"), on)
    assert no_network == []


def test_offline_env_with_an_installed_build_loads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_network: list[str]
) -> None:
    from .test_cache_roots import _write_record

    monkeypatch.setenv(_channel.ENV_OFFLINE_NAME, "1")
    cache = tmp_path / "cache"
    options = Options(cache_dir=cache, system_dirs=(), platform="linux-arm64")
    entry = _write_record(
        resolve_cache_root(cache), "26.8.1.1", "20260801.000001", signed_by=_channel.DEV_KEY_ID
    )
    # A build of this SDK's own ABI: its predicate names the generated
    # fingerprint, as a dev artifact's signed predicate does, so the dev
    # channel's record filter sees it.
    record_path = entry / C.CACHE_VERIFIED_RECORD
    record = json.loads(record_path.read_text())
    record["predicate"]["abi_fingerprint"] = CHS_ABI_FINGERPRINT
    record_path.write_text(json.dumps(record))
    resolved = ensure(Request("26.8"), options)
    assert resolved.dir == entry
    assert no_network == []


def test_offline_env_only_one_is_on_and_the_two_are_ored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for value, want in (("1", True), ("0", False), ("", False), ("true", False)):
        monkeypatch.setenv(_channel.ENV_OFFLINE_NAME, value)
        assert Options().resolved_offline() is want, value
    monkeypatch.setenv(_channel.ENV_OFFLINE_NAME, "1")
    assert Options(offline=False).resolved_offline() is True
    monkeypatch.delenv(_channel.ENV_OFFLINE_NAME)
    assert Options(offline=True).resolved_offline() is True


def test_the_dev_channel_aliases_with_its_own_generated_fingerprint() -> None:
    """The alias step (docs/guides/fetch-v1.md §3): the dev channel names its alias
    with its OWN fingerprint, the ABI layer's generated constant, which is the
    header's; only a version spelling gets one; the v1 contract has none."""
    hex_fp = CHS_ABI_FINGERPRINT.removeprefix("sha256:")
    assert len(hex_fp) == 64 and all(ch in "0123456789abcdef" for ch in hex_fp)
    header = REPO / "include" / "v2" / "chtypes.h"
    if header.is_file():
        assert f'#define CHS_ABI_FINGERPRINT "{CHS_ABI_FINGERPRINT}"' in header.read_text()
    for tag in ("26.9", "26.9.8", "26.9.8.3"):
        assert _channel.alias_tag(tag) == f"{tag}--fp-{hex_fp}"
    assert len(_channel.alias_tag("26.9") or "") == 73
    assert _channel.alias_tag("latest") is None
    assert _channel.alias_tag("sha256-abc") is None
    restore = use_fetch_v1_for_tests()
    try:
        assert _channel.alias_tag("26.9") is None
    finally:
        restore()


class _NoSleep(Clock):
    def sleep(self, seconds: float) -> None:
        pass


@pytest.mark.parametrize(
    ("alias_status", "attempts", "error"),
    [(404, 1, ArtifactUnpublishedError), (503, 5, SourceUnreachableError)],
)
def test_the_dev_channel_requests_its_own_alias_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alias_status: int,
    attempts: int,
    error: type[Exception],
) -> None:
    """The dev channel itself, against a registry with no alias: the FIRST manifest
    request is its own alias, and the tag follows only on a 404; a 5xx on the alias
    is that failure, after the retry table, with the tag never requested."""
    api = "https://registry-staging.wavehouse.dev/v2/chtypes/v2-dev/manifests/"
    alias = api + "26.9--fp-" + CHS_ABI_FINGERPRINT.removeprefix("sha256:")
    seen: list[str] = []

    def registry(url: str, **_kwargs: object) -> HttpResponse:
        seen.append(url)
        status = alias_status if url == alias else 404
        return HttpResponse(status=status, headers={}, body=b"", url=url)

    monkeypatch.setattr(http_module, "_single_request", registry)
    options = Options(
        cache_dir=tmp_path / "cache", system_dirs=(), platform="linux-amd64", clock=_NoSleep()
    )
    with pytest.raises(error):
        ensure(Request("26.9"), options)
    want = [alias] * attempts + ([api + "26.9"] if alias_status == 404 else [])
    assert seen == want


def test_the_dev_channel_sees_only_its_own_fingerprints_records() -> None:
    """The record filter (docs/guides/fetch-v1.md §3): the dev channel sees only a
    record whose signed `abi_fingerprint` is its own generated fingerprint; the v1
    contract sees every record."""
    other = "sha256:" + "0" * 64
    assert _channel.visible({"abi_fingerprint": CHS_ABI_FINGERPRINT})
    assert not _channel.visible({"abi_fingerprint": other})
    assert not _channel.visible({})
    assert not _channel.visible({"abi_fingerprint": CHS_ABI_FINGERPRINT.removeprefix("sha256:")})
    restore = use_fetch_v1_for_tests()
    try:
        assert _channel.visible({"abi_fingerprint": other})
        assert _channel.visible({})
    finally:
        restore()
