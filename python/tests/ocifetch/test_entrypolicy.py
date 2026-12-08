"""The cache-entry rule (docs/guides/fetch-v1.md section 1): an installed entry
is served to a call only if that call's own trust list holds the signer its
record names, or the call allows unsigned artifacts, with the unsigned warning
every time.

Each test installs from the shared fetch fixtures through the fixture server
(scripts/fetch-v1/server.py), once under the v1 contract and once under the
production generation-2 channel. Without the corpus (a copy of this package
alone) every test here skips, loudly.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import TrustedKey, trusted_keys_from_hex
from chtypes._ocifetch._ensure import (
    Clock,
    Options,
    Request,
    Resolved,
    check_installed,
    ensure,
    reset_revocation_memo_for_tests,
    resolve_installed,
)
from chtypes._ocifetch._entrypolicy import entry_not_used
from chtypes._ocifetch._errors import ArtifactUntrustedError
from chtypes._ocifetch._layout import read_verified_record
from chtypes._ocifetch._resolve import resolve

REPO = Path(__file__).resolve().parents[3]
SERVER = REPO / "scripts" / "fetch-v1" / "server.py"

# The shared cases whose trees these tests install from: one build signed by
# the fixtures' test key, one signed by their other key, one with no signature.
CASE_SIGNED, SPELLING_SIGNED = "line-ok", "26.8"
CASE_OTHER, SPELLING_OTHER = "untrusted-key", "t-untrusted-key"
CASE_UNSIGNED, SPELLING_UNSIGNED = "no-bundle-allow-unsigned", "t-no-bundle-allow-unsigned"
PLATFORM = "linux-arm64"

NO_SIGNATURE = "an entry installed without a signature was not used"
NOT_TRUSTED = "an entry whose signer this call does not trust was not used"

RUNS = {
    "v1": ("fetch-v1", "use_fetch_v1_for_tests"),
    "v2": ("fetch-v2", "use_prod_v2_for_tests"),
}


class _NoSleepClock(Clock):
    def sleep(self, seconds: float) -> None:
        return None


@dataclass
class Rig:
    port: int
    tmp: Path
    test_keys: tuple[TrustedKey, ...]
    other_keys: tuple[TrustedKey, ...]
    dirs: int = 0

    def cache(self) -> Path:
        self.dirs += 1
        d = self.tmp / f"cache-{self.dirs}"
        d.mkdir()
        return d

    def options(self, cache: Path, case_id: str, **over) -> Options:
        """A call against `case_id`'s tree that trusts the test key alone."""
        kw: dict = dict(
            platform=PLATFORM,
            bases=(f"http://127.0.0.1:{self.port}/s-{case_id}/chtypes/v1",),
            cache_dir=cache,
            system_dirs=(),
            trusted_keys=self.test_keys,
            clock=_NoSleepClock(),
        )
        kw.update(over)
        return Options(**kw)


@pytest.fixture(params=list(RUNS))
def rig(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Rig]:
    corpus, selector = RUNS[request.param]
    fixtures = REPO / "tests" / "fixtures" / corpus
    if not (fixtures / "cases.json").is_file() or not SERVER.is_file():
        pytest.skip(
            f"SKIPPED: the shared fetch fixtures ({fixtures}) or {SERVER} are not beside this "
            "package; the cache-entry tests did not run"
        )
    proc = subprocess.Popen(
        [sys.executable, str(SERVER), "--fixtures", str(fixtures), "--port", "0"],
        stdout=subprocess.PIPE,
        text=True,
    )
    restore = getattr(_channel, selector)()
    try:
        line = proc.stdout.readline() if proc.stdout else ""
        parts = line.split()
        assert len(parts) == 3 and parts[0] == "LISTENING", f"server.py printed {line!r}"
        assert _channel.channel_name() == request.param
        yield Rig(
            port=int(parts[1]),
            tmp=tmp_path,
            test_keys=_keys(fixtures / "test-key"),
            other_keys=_keys(fixtures / "other-key"),
        )
    finally:
        restore()
        proc.kill()
        proc.wait()


def _keys(key_dir: Path) -> tuple[TrustedKey, ...]:
    return trusted_keys_from_hex([(key_dir / "public.hex").read_text().strip()], str(key_dir))


def _ensure(spelling: str, options: Options) -> Resolved:
    reset_revocation_memo_for_tests()
    return ensure(Request(spelling), options)


def _resolve_installed(spelling: str, options: Options) -> Resolved | None:
    reset_revocation_memo_for_tests()
    return resolve_installed(Request(spelling), PLATFORM, options)


def _check_installed(resolved: Resolved, options: Options) -> list[str]:
    reset_revocation_memo_for_tests()
    return check_installed(resolved, options)


def _entry_files(entry: Path) -> dict[str, str]:
    """Every file under `entry`, by relative path, as its sha256."""
    out = {
        str(p.relative_to(entry)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(entry.rglob("*"))
        if p.is_file()
    }
    assert out, f"the entry {entry} holds no file"
    return out


def _rewrite_record(entry: Path, change: Callable[[dict], None]) -> None:
    """Changes the record of the entry at `entry` in place."""
    path = entry / C.CACHE_VERIFIED_RECORD
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))
    assert read_verified_record(entry) is not None, "the rewritten record is not readable"


def _record_signer(entry: Path) -> str | None:
    record = read_verified_record(entry)
    assert record is not None
    return record.signed_by


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _want_untrusted(what: str, call: Callable[[], object], detail: str = "") -> None:
    """Fails unless `call` raises CHTYPES_ARTIFACT_UNTRUSTED; with `detail` it
    must also be a passed-over entry's, naming that kind."""
    with pytest.raises(ArtifactUntrustedError) as raised:
        call()
    if detail:
        assert entry_not_used(raised.value) and detail in str(raised.value), (
            f"{what} = {raised.value!r}; want the entry reported as not used, with {detail!r}"
        )


def _one_unsigned_warning(what: str, warnings) -> None:
    n = list(warnings).count(C.WARNING_UNSIGNED)
    assert n == 1, f"{what} carries the unsigned warning {n} time(s), want 1: {list(warnings)}"


def _want_unsigned_serve(what: str, resolved: Resolved | None) -> Resolved:
    """Fails unless `resolved` is a serve under the unsigned allowance: no
    signer named, and the unsigned warning exactly once."""
    assert resolved is not None, f"{what}: want the entry served"
    _one_unsigned_warning(what, resolved.warnings)
    assert resolved.signed_by == "", f"{what} names the signer {resolved.signed_by!r}; want none"
    return resolved


def test_entry_with_no_signer(rig: Rig) -> None:
    """An entry installed without a signature is refused by a call that does
    not allow unsigned artifacts, online, offline, in resolve_installed and in
    check_installed, and is left as it was; a call that allows them is served
    it with the unsigned warning every time."""
    cache = rig.cache()
    strict = rig.options(cache, CASE_UNSIGNED)
    allowing = replace(strict, allow_unsigned=True)

    installed = _want_unsigned_serve("the unsigned install", _ensure(SPELLING_UNSIGNED, allowing))
    assert _record_signer(installed.dir) is None
    version = installed.version
    before = _entry_files(installed.dir)

    _want_untrusted("online, unsigned not allowed", lambda: _ensure(SPELLING_UNSIGNED, strict))
    _want_untrusted(
        "offline, unsigned not allowed",
        lambda: _ensure(version, replace(strict, offline=True)),
        NO_SIGNATURE,
    )
    _want_untrusted(
        "resolve_installed, unsigned not allowed",
        lambda: _resolve_installed(version, strict),
        NO_SIGNATURE,
    )
    _want_untrusted(
        "check_installed, unsigned not allowed",
        lambda: _check_installed(installed, strict),
        NO_SIGNATURE,
    )
    _want_untrusted(
        "resolve offline, unsigned not allowed",
        lambda: resolve(Request(version), replace(strict, offline=True)),
        NO_SIGNATURE,
    )
    assert _entry_files(installed.dir) == before, "the refused entry changed on disk"

    # Served under the allowance, with the warning on every serve.
    for i in (1, 2):
        served = _want_unsigned_serve(f"online serve {i}", _ensure(SPELLING_UNSIGNED, allowing))
        assert served.already_installed and served.dir == installed.dir
        _want_unsigned_serve(
            f"offline serve {i}", _ensure(version, replace(allowing, offline=True))
        )
        served = _want_unsigned_serve(
            f"resolve_installed serve {i}", _resolve_installed(version, allowing)
        )
        _one_unsigned_warning(f"check_installed serve {i}", _check_installed(served, allowing))
        _resolutions, warnings = resolve(Request(version), replace(allowing, offline=True))
        _one_unsigned_warning(f"resolve offline serve {i}", warnings)
    assert _entry_files(installed.dir) == before, (
        "the entry served under the allowance changed on disk"
    )


def test_entry_with_a_signer_the_call_does_not_trust(rig: Rig) -> None:
    """An entry whose record names a signer outside the call's trust list is
    the same case as one with no signer. The same entry is served, with no
    warning, to a call that trusts that signer."""
    cache = rig.cache()
    trusts_test = rig.options(cache, CASE_OTHER)
    trusts_other = replace(trusts_test, trusted_keys=rig.other_keys)
    other_id = rig.other_keys[0].keyid

    installed = _ensure(SPELLING_OTHER, trusts_other)
    assert installed.signed_by == other_id and installed.warnings == ()
    version = installed.version
    before = _entry_files(installed.dir)

    _want_untrusted("online, signer not trusted", lambda: _ensure(SPELLING_OTHER, trusts_test))
    _want_untrusted(
        "offline, signer not trusted",
        lambda: _ensure(version, replace(trusts_test, offline=True)),
        NOT_TRUSTED,
    )
    _want_untrusted(
        "resolve_installed, signer not trusted",
        lambda: _resolve_installed(version, trusts_test),
        NOT_TRUSTED,
    )
    _want_untrusted(
        "check_installed, signer not trusted",
        lambda: _check_installed(installed, trusts_test),
        NOT_TRUSTED,
    )
    assert _entry_files(installed.dir) == before, "the refused entry changed on disk"

    # The control: a call that trusts the recorded signer is served it.
    calls: dict[str, Callable[[], Resolved | None]] = {
        "online": lambda: _ensure(SPELLING_OTHER, trusts_other),
        "offline": lambda: _ensure(version, replace(trusts_other, offline=True)),
        "resolve_installed": lambda: _resolve_installed(version, trusts_other),
    }
    for what, call in calls.items():
        served = call()
        assert served is not None, what
        assert (served.already_installed, served.dir, served.signed_by, served.warnings) == (
            True,
            installed.dir,
            other_id,
            (),
        ), what
    assert C.WARNING_UNSIGNED not in _check_installed(installed, trusts_other)

    # A call that allows unsigned artifacts is served it as an unsigned one.
    allowing = replace(trusts_test, allow_unsigned=True)
    _want_unsigned_serve(
        "online, signer not trusted, unsigned allowed", _ensure(SPELLING_OTHER, allowing)
    )
    _want_unsigned_serve(
        "resolve_installed, signer not trusted, unsigned allowed",
        _resolve_installed(version, allowing),
    )
    assert _entry_files(installed.dir) == before, (
        "the entry served under the allowance changed on disk"
    )


def test_a_signer_is_recorded_only_for_checked_content(rig: Rig) -> None:
    """Online, an entry with no signer counts as not installed. When a
    signature verifies under the call's trust list, the build is installed
    again from a layer checked against the signed subject, so the record names
    the signer for exactly that content. The entry planted here holds other
    library bytes: they must never end up recorded as signed."""
    cache = rig.cache()
    options = rig.options(cache, CASE_SIGNED)
    test_id = rig.test_keys[0].keyid

    first = _ensure(SPELLING_SIGNED, options)
    assert first.signed_by == test_id
    signed_sha = _sha(first.library_path)
    signed_bundle = first.digests["bundle"]

    # Plant: the same entry, with no signer and other library bytes.
    planted = b"library bytes the signed statement does not cover"
    planted_sha = hashlib.sha256(planted).hexdigest()
    Path(first.library_path).write_bytes(planted)

    def unsign(doc: dict) -> None:
        doc["signed_by"] = None
        doc["digests"]["bundle"] = None
        doc["digests"]["bundle_manifest"] = None
        doc["library_sha256"] = planted_sha
        doc["library_bytes"] = len(planted)

    _rewrite_record(first.dir, unsign)
    assert planted_sha != signed_sha and _sha(first.library_path) == planted_sha
    assert _record_signer(first.dir) is None, "the plant did not change the entry"

    resolved = _ensure(SPELLING_SIGNED, options)
    assert (resolved.signed_by, resolved.digests["bundle"], resolved.warnings) == (
        test_id,
        signed_bundle,
        (),
    )
    record = read_verified_record(resolved.dir)
    assert record is not None
    on_disk = _sha(resolved.library_path)
    print(
        f"after the call: record signed_by {record.signed_by!r}, record library_sha256 "
        f"{record.library_sha256}, library on disk {on_disk} (signed {signed_sha}, "
        f"planted {planted_sha})"
    )
    assert record.signed_by == test_id
    assert on_disk == signed_sha and record.library_sha256 == signed_sha, (
        "the record names a signer for content that is not the signed library: on disk "
        f"{on_disk}, recorded {record.library_sha256}, signed {signed_sha}"
    )

    # The entry is now one the call trusts: served offline with no warning.
    again = _ensure(first.version, replace(options, offline=True))
    assert (again.signed_by, again.warnings, _sha(again.library_path)) == (test_id, (), signed_sha)


def test_a_newer_installed_entry_counts_only_when_served(rig: Rig) -> None:
    """The newer-installed substitution keeps only an entry the call's policy
    serves."""
    cache = rig.cache()
    options = rig.options(cache, CASE_SIGNED)
    first = _ensure(SPELLING_SIGNED, options)

    # A newer build of the same line, installed without a signature.
    newer = hashlib.sha256(b"a newer build of the line, installed without a signature").hexdigest()
    newer_dir = first.dir.parent / newer
    shutil.copytree(first.dir, newer_dir)

    def as_newer(doc: dict) -> None:
        doc["signed_by"] = None
        doc["digests"]["manifest"] = f"sha256:{newer}"
        doc["digests"]["bundle"] = None
        doc["digests"]["bundle_manifest"] = None
        doc["build"] = "99990101.000000"
        doc["predicate"] = {**doc["predicate"], "build": "99990101.000000"}

    _rewrite_record(newer_dir, as_newer)

    resolved = _ensure(SPELLING_SIGNED, options)
    assert (resolved.dir, resolved.warnings) == (first.dir, ())
    resolved = _ensure(SPELLING_SIGNED, replace(options, allow_unsigned=True))
    assert resolved.dir == newer_dir
    _one_unsigned_warning("the newer build kept under the allowance", resolved.warnings)


def test_a_frozen_install_under_policy(rig: Rig) -> None:
    """An entry the lock pins is served to a frozen call only under that
    call's policy. Offline it is refused; online the pinned bundle is verified
    and the build installed again. A lock pins a signed bundle, so the unsigned
    allowance never applies: offline the entry is still refused, and online a
    pinned bundle that does not verify under the call's trust list is
    CHTYPES_ARTIFACT_UNTRUSTED."""
    cache = rig.cache()
    lock = rig.tmp / "chtypes.lock"
    options = rig.options(cache, CASE_SIGNED, lock_path=lock)
    test_id, other_id = rig.test_keys[0].keyid, rig.other_keys[0].keyid

    first = _ensure(SPELLING_SIGNED, replace(options, lock_write=True))
    signed_sha = _sha(first.library_path)
    frozen = replace(options, frozen=True)

    # Online, a call that trusts only the other key: the pinned bundle does
    # not verify, and allowing unsigned artifacts does not help, whether the
    # pinned entry is installed or the cache is empty.
    signed = _entry_files(first.dir)
    other_allowing = replace(frozen, trusted_keys=rig.other_keys, allow_unsigned=True)
    _want_untrusted(
        "frozen online, the pinned bundle not verifying, unsigned allowed",
        lambda: _ensure(SPELLING_SIGNED, other_allowing),
    )
    assert _entry_files(first.dir) == signed, "the pinned entry changed on disk"
    _want_untrusted(
        "frozen online into an empty cache, the pinned bundle not verifying, unsigned allowed",
        lambda: _ensure(SPELLING_SIGNED, replace(other_allowing, cache_dir=rig.cache())),
    )

    # The pinned entry, as a call that trusted another key left it.
    def other_signer(doc: dict) -> None:
        doc["signed_by"] = other_id

    _rewrite_record(first.dir, other_signer)
    before = _entry_files(first.dir)

    _want_untrusted(
        "frozen and offline, signer not trusted",
        lambda: _ensure(SPELLING_SIGNED, replace(frozen, offline=True)),
        NOT_TRUSTED,
    )
    assert _entry_files(first.dir) == before, "the refused entry changed on disk"
    _want_untrusted(
        "frozen and offline, unsigned allowed",
        lambda: _ensure(SPELLING_SIGNED, replace(frozen, offline=True, allow_unsigned=True)),
        NOT_TRUSTED,
    )
    assert _entry_files(first.dir) == before, "the refused entry changed on disk"

    resolved = _ensure(SPELLING_SIGNED, frozen)
    assert (resolved.signed_by, resolved.already_installed) == (test_id, False)
    assert _record_signer(resolved.dir) == test_id
    assert _sha(resolved.library_path) == signed_sha


def test_a_system_dir_entry_under_policy(rig: Rig) -> None:
    """A read-only system directory's records are under the same rule, and are
    never written to."""
    seed = rig.cache()
    installed = _ensure(SPELLING_UNSIGNED, rig.options(seed, CASE_UNSIGNED, allow_unsigned=True))
    system = installed.dir.parents[2]
    before = _entry_files(installed.dir)
    options = rig.options(rig.cache(), CASE_UNSIGNED, system_dirs=(system,))

    _want_untrusted(
        "resolve_installed over a system directory",
        lambda: _resolve_installed(installed.version, options),
        NO_SIGNATURE,
    )
    _want_untrusted(
        "offline over a system directory",
        lambda: _ensure(installed.version, replace(options, offline=True)),
        NO_SIGNATURE,
    )
    _want_unsigned_serve(
        "resolve_installed over a system directory, unsigned allowed",
        _resolve_installed(installed.version, replace(options, allow_unsigned=True)),
    )
    assert _entry_files(installed.dir) == before, "the system directory's entry changed on disk"
