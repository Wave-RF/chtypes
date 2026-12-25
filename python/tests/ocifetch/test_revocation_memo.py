"""What a process keeps of an installed build's revocation check, and what it says
of one it could not make (docs/guides/fetch-v1.md, "What a process keeps of a
check"): what no case of the shared corpus holds."""

from __future__ import annotations

import functools
import json
import os
import shutil
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import chtypes.registry as registry_module
from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes import FetchOptions, Registry, errors
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _ensure, _revocation
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    Resolved,
    check_installed,
    ensure,
    resolve_installed,
)
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactMissingError,
    ArtifactRevokedError,
    ArtifactUntrustedError,
    FetchError,
    SourceRetiredError,
    SourceUnreachableError,
)
from chtypes._ocifetch._http import FetchPolicy, RetryPolicy
from chtypes._ocifetch._layout import resolve_cache_root
from chtypes._ocifetch._referrers import read_listing

from . import _registry_support
from ._bundle_support import build_bundle
from ._entry_support import (
    PLATFORM,
    UNKNOWN_KEYID,
    Host,
    entry_dir,
    options,
    plant,
    publish_revocation,
    revocation_bundle,
    trust,
)
from ._registry_support import BuiltTree, build_tree
from ._sign_support import generate_keypair, option_entry, trusted_key
from .test_transport import FakeClock, _resolver

NOT_CHECKED = "revocation status not checked for manifest "
BOUND = 20.0  # turns a hang into a failure, in seconds
MakeHost = Callable[..., Host]


@pytest.fixture(autouse=True)
def _prod_v2() -> Iterator[None]:
    restore = use_prod_v2_for_tests()
    reset_revocation_memo_for_tests()
    try:
        yield
    finally:
        reset_revocation_memo_for_tests()
        restore()


@pytest.fixture
def host() -> Iterator[MakeHost]:
    made: list[Host] = []

    def make(*args, **kwargs) -> Host:  # noqa: ANN002, ANN003
        made.append(Host(*args, **kwargs))
        return made[-1]

    yield make
    for h in made:
        h.stop()


@pytest.fixture
def tree(tmp_path: Path) -> BuiltTree:
    return build_tree(tmp_path / "registry", abi=2)


def _installed(tree: BuiltTree, opts: Options) -> Resolved:
    """`tree`'s build, installed in the cache of `opts` and looked up."""
    if not entry_dir(opts.cache_dir, tree).exists():
        plant(resolve_cache_root(opts.cache_dir), tree, tree.keyid, library=tree.library_bytes)
    found = resolve_installed(Request("26.8"), PLATFORM, opts)
    assert found is not None
    return found


def _refusing() -> str:
    """A base that refuses the connection."""
    gone = Host()
    gone.stop()
    return gone.base


def _bounded(call: Callable[[], object]) -> object:
    """What `call` returns or raises, on a thread of its own: a hang is a failure."""
    got: list[object] = []

    def run() -> None:
        try:
            got.append(call())
        except BaseException as exc:  # noqa: BLE001 - what ended it is the test's to judge
            got.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(BOUND)
    assert got, f"no answer after {BOUND:g}s"
    return got[0]


# --- the warning -----------------------------------------------------------------


def _replaced(tree: BuiltTree) -> str:
    """What an operation that trusts `tree`'s key instead of the default list prints."""
    return C.TEXT_WARNING_TRUST_REPLACED.format(
        n=1, source=C.TEXT_TRUST_LIST_OPTION, keyids=tree.keyid
    )


def test_every_registry_open_prints_that_the_status_is_unread(
    tree: BuiltTree,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    opts = options(tree, tmp_path / "cache", bases=(_refusing(),))
    _installed(tree, opts)
    capsys.readouterr()
    monkeypatch.setattr(registry_module, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setattr(registry_module, "open_image", lambda *_a: object())
    monkeypatch.setattr(registry_module, "_check_within_request", lambda *_a: None)
    fetch = FetchOptions(
        bases=opts.bases,
        cache_dir=opts.cache_dir,
        system_dirs=(),
        trusted_keys=(option_entry(tree.public_key),),
    )
    monkeypatch.setattr(FetchOptions, "_trusted_keys", lambda _self: trust(tree))
    for _ in range(3):
        Registry(fetch=fetch, autofetch=False).for_version("26.8")
        replaced, *lines = capsys.readouterr().err.splitlines()
        assert replaced == _replaced(tree)
        assert [NOT_CHECKED + tree.manifest_digest in line for line in lines] == [True], lines


def test_an_open_that_a_revocation_refuses_prints_what_the_check_said(
    tree: BuiltTree,
    tmp_path: Path,
    host: MakeHost,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A revocation nobody trusted signed is named and ignored, and the next refuses."""
    forged = publish_revocation(replace(tree, seed=generate_keypair()[0]))
    publish_revocation(tree)
    opts = options(tree, tmp_path / "cache", bases=(host(tree.root).base,))
    _installed(tree, opts)
    capsys.readouterr()
    monkeypatch.setattr(registry_module, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setattr(FetchOptions, "_trusted_keys", lambda _self: trust(tree))
    fetch = FetchOptions(bases=opts.bases, cache_dir=opts.cache_dir, system_dirs=())
    with pytest.raises(errors.ArtifactRevokedError):
        Registry(fetch=fetch, autofetch=False).for_version("26.8")
    replaced, line = capsys.readouterr().err.splitlines()
    assert replaced == _replaced(tree)
    assert f"revocation {forged} for manifest" in line and "is ignored" in line


# --- a server that was skipped ---------------------------------------------------


def test_a_fetch_past_a_server_that_refuses_the_connection_warns(
    tree: BuiltTree, tmp_path: Path, host: MakeHost
) -> None:
    first, second = _refusing(), host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(first, second.base))
    (warning,) = ensure(Request("26.8"), opts).warnings
    assert NOT_CHECKED + tree.manifest_digest in warning
    assert f"{first} gave no listing, and {second.base}, asked after it" in warning
    strict = replace(opts, cache_dir=tmp_path / "strict", require_revocation_check=True)
    with pytest.raises(SourceUnreachableError, match=NOT_CHECKED):
        ensure(Request("26.8"), strict)
    assert not entry_dir(strict.cache_dir, tree).exists()


def test_a_lock_written_past_a_skipped_server_warns(
    tree: BuiltTree, tmp_path: Path, host: MakeHost
) -> None:
    first, second = _refusing(), host(tree.root)
    lock = tmp_path / "chtypes.lock"
    opts = options(
        tree, tmp_path / "cache", bases=(first, second.base), lock_path=lock, lock_write=True
    )
    told = [w for w in ensure(Request("26.8"), opts).warnings if NOT_CHECKED in w]
    assert len(told) == 1 and first in told[0]
    assert tree.manifest_digest in lock.read_text()


@pytest.mark.parametrize("digest", ["sha512:" + "a" * 128, "no digest", None])
def test_a_listing_whose_signatures_have_no_sha256_name_is_an_answer(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, digest: str | None
) -> None:
    """It names no signature this client can ask for, so the next server is asked, and
    nobody was skipped: the check is complete and kept."""
    entry = {"mediaType": C.MEDIA_TYPE_MANIFEST, "artifactType": C.MEDIA_TYPE_BUNDLE, "size": 2}
    if digest is not None:
        entry["digest"] = digest
    listing = {"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_INDEX, "manifests": [entry]}
    first = host(answers={"referrers/": json.dumps(listing).encode()})
    second = host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(first.base, second.base))
    build = _installed(tree, opts)
    assert check_installed(build, opts) == []
    asked = len(first.requests), len(second.requests)
    assert asked[0] and asked[1]
    assert check_installed(build, replace(opts, require_revocation_check=True)) == []
    assert (len(first.requests), len(second.requests)) == asked, "the answer was kept"


def test_a_server_after_the_one_that_decides_is_not_skipped(
    tree: BuiltTree, monkeypatch: pytest.MonkeyPatch, host: MakeHost
) -> None:
    """The first server's name resolves at the second try, when the one after it has
    failed already."""
    asked = _resolver(monkeypatch, FakeClock(), 1)
    bases = (host(tree.root).base.replace("127.0.0.1", "registry.test"), _refusing())
    policy, retry = FetchPolicy(clock=FakeClock()), RetryPolicy(attempts=2)
    listing = read_listing(bases, tree.manifest_digest, policy=policy, retry=retry)
    assert len(asked) == 2 and listing.decided == bases[0]
    assert listing.skipped == [] and listing.failure is None


# --- the thirty seconds after a deadline -----------------------------------------


def _timed_out(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, monkeypatch: pytest.MonkeyPatch
) -> tuple[Host, Options, Resolved]:
    """A build whose check has just run into its deadline; the host answers again."""
    release = threading.Event()
    server = host(tree.root, answers={"referrers/": lambda: release.wait(BOUND) and None})
    opts = options(tree, tmp_path / "cache", bases=(server.base,))
    build = _installed(tree, opts)
    with monkeypatch.context() as short:
        short.setattr(_revocation, "_check_deadline_s", 0.3)
        (warning,) = check_installed(build, opts)
    assert "the check passed its 0.3s deadline" in warning
    server.answers.clear()
    release.set()
    server.requests.clear()
    return server, opts, build


def test_a_deadline_is_remembered_and_only_for_a_while(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert C.REVOCATION_RETRY_S == _revocation._check_retry_s == 30
    monkeypatch.setattr(_revocation, "_check_retry_s", 1.0)
    server, opts, build = _timed_out(tree, tmp_path, host, monkeypatch)
    for _ in range(2):
        (warning,) = check_installed(build, opts)
        assert "less than 1s ago, and they are not asked again yet" in warning
    assert server.requests == []
    time.sleep(1.05)
    assert check_installed(build, opts) == []
    assert server.requests


@pytest.mark.parametrize("record", ["gone", "unreadable", "of another build"])
def test_a_build_whose_record_is_gone_is_missing_while_a_deadline_is_remembered(
    tree: BuiltTree,
    tmp_path: Path,
    host: MakeHost,
    monkeypatch: pytest.MonkeyPatch,
    record: str,
) -> None:
    server, opts, build = _timed_out(tree, tmp_path, host, monkeypatch)
    path = build.dir / C.CACHE_VERIFIED_RECORD
    if record == "gone":
        path.unlink()
    elif record == "unreadable":
        path.write_text("{")
    else:
        text = path.read_text()
        path.write_text(text.replace(tree.manifest_digest, "sha256:" + "0" * 64))
    with pytest.raises(ArtifactMissingError, match="is not there any more"):
        check_installed(build, opts)
    assert server.requests == []


def test_a_strict_check_that_ends_in_time_ends_what_a_deadline_left(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever it answers: here a 503, which is no answer to keep either."""
    server, opts, build = _timed_out(tree, tmp_path, host, monkeypatch)
    server.answers["referrers/"] = 503
    with pytest.raises(SourceUnreachableError):
        check_installed(build, replace(opts, require_revocation_check=True))
    server.answers.clear()
    server.requests.clear()
    assert check_installed(build, opts) == [] and server.requests


# --- what ends a check -----------------------------------------------------------


def test_a_step_that_hangs_past_the_deadline_holds_no_call(
    tree: BuiltTree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = options(tree, tmp_path / "cache", bases=(_refusing(),))
    build = _installed(tree, opts)
    release = threading.Event()
    monkeypatch.setattr(_revocation, "_check_deadline_s", 0.2)
    monkeypatch.setattr(_revocation, "_check_by", lambda *_a: release.wait(2 * BOUND))
    try:
        (warning,) = _bounded(lambda: check_installed(build, opts))
    finally:
        release.set()
    assert NOT_CHECKED in warning and "the check passed its 0.2s deadline" in warning


@pytest.mark.parametrize("strict", [False, True])
def test_a_thread_that_cannot_start_leaves_the_status_unread(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    server = host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(server.base,), require_revocation_check=strict)
    build = _installed(tree, opts)
    start = threading.Thread.start

    def refused(thread: threading.Thread) -> None:
        if thread.name == "chtypes check":
            raise RuntimeError("can't start new thread")
        start(thread)

    with monkeypatch.context() as full:
        full.setattr(threading.Thread, "start", refused)
        got = _bounded(lambda: check_installed(build, opts))
    text = str(got) if strict else "".join(got)
    assert isinstance(got, SourceUnreachableError if strict else list), got
    assert "the check itself failed (RuntimeError)" in text and "can't start" not in text
    assert server.requests == []
    assert _bounded(lambda: check_installed(build, opts)) == [], "nothing was kept"


def test_a_check_that_ends_the_call_is_not_kept(
    tree: BuiltTree, tmp_path: Path, host: MakeHost
) -> None:
    """A repository that answers 410 is the call's error; the next call asks again."""
    server = host(tree.root, answers={"referrers/": 410})
    opts = options(tree, tmp_path / "cache", bases=(server.base,))
    build = _installed(tree, opts)
    for asked in (1, 2):
        with pytest.raises(SourceRetiredError):
            check_installed(build, opts)
        assert len(server.requests) == asked
    server.answers.clear()
    assert check_installed(build, opts) == []


@pytest.mark.parametrize("fault", [b"other bytes", 503], ids=["other-bytes", "server-error"])
@pytest.mark.parametrize("order", ["unread-first", "verified-first"])
def test_a_verified_revocation_is_kept_beside_one_that_cannot_be_read(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, order: str, fault: bytes | int
) -> None:
    """The build is in a system directory, where no record can be written beside it."""
    system = tmp_path / "system"
    server = host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(server.base,), system_dirs=(system,))
    plant(system, tree, tree.keyid, library=tree.library_bytes)
    build = resolve_installed(Request("26.8"), PLATFORM, opts)
    assert build is not None and build.dir.is_relative_to(system)
    digests = publish_revocation(tree), publish_revocation(tree, summary="another advisory")
    unread = digests[0] if order == "unread-first" else digests[1]
    server.answers[f"manifests/{unread}"] = fault
    with pytest.raises(ArtifactRevokedError):
        check_installed(build, opts)
    server.answers["referrers/"] = 503
    server.requests.clear()
    with pytest.raises(ArtifactRevokedError):
        check_installed(build, opts)
    assert server.requests == [] and not list(tmp_path.rglob(C.CACHE_REVOCATION_RECORD))


def test_a_kept_answer_is_one_trust_lists_own(
    tree: BuiltTree, tmp_path: Path, host: MakeHost
) -> None:
    """A trust list that has another key under the same id asks a question of its own."""
    server = host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(server.base,))
    build = _installed(tree, opts)
    seed, public_key = generate_keypair()
    publish_revocation(replace(tree, seed=seed))
    (ignored,) = check_installed(build, opts)
    assert "does not verify and is ignored" in ignored
    server.requests.clear()
    assert check_installed(build, opts) == [] and server.requests == []
    theirs = replace(opts, trusted_keys=(trusted_key(tree.keyid, public_key),))
    with pytest.raises(ArtifactRevokedError):
        check_installed(build, theirs)


def test_what_is_kept_prints_no_token_and_no_digest(
    tree: BuiltTree, tmp_path: Path, host: MakeHost
) -> None:
    opts = options(tree, tmp_path / "cache", bases=(host(tree.root).base,), token="kept-token-1")
    assert check_installed(_installed(tree, opts), opts) == []
    assert len(_revocation._memo) == 1
    (key,) = _revocation._memo
    for shown in (repr(_revocation._memo), str(key), repr(key)):
        assert "kept-token-1" not in shown and tree.manifest_digest not in shown
        assert key._digest.hex() not in shown and repr(key._digest) not in shown


def _in_a_child(call: Callable[[], object]) -> str:
    """What `call` answers in a forked child, as text."""
    read, write = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # a fork beside threads
        pid = os.fork()
    if pid == 0:
        try:
            threading.Thread(target=lambda: (time.sleep(BOUND), os._exit(1)), daemon=True).start()
            os.write(write, repr(_bounded(call)).encode())
        finally:
            os._exit(0)
    os.close(write)
    with os.fdopen(read, "rb") as answer:
        text = answer.read().decode()
    os.waitpid(pid, 0)
    return text


@pytest.mark.skipif(not hasattr(os, "fork"), reason="SKIPPED: this system has no fork")
def test_a_child_forked_during_a_check_makes_its_own(
    tree: BuiltTree, tmp_path: Path, host: MakeHost
) -> None:
    """The check's thread isn't in the child, which would wait for it, nor may the
    lock be, as another thread holds it."""
    reached, release, held = threading.Event(), threading.Event(), [True]

    def answer() -> None:
        if held:
            held.clear()
            reached.set()
            release.wait(BOUND)

    server = host(tree.root, answers={"referrers/": answer})
    opts = options(tree, tmp_path / "cache", bases=(server.base,))
    build = _installed(tree, opts)
    mine: list[object] = []
    parent = threading.Thread(target=lambda: mine.append(check_installed(build, opts)))
    parent.start()
    try:
        assert reached.wait(BOUND)
        with _revocation._memo_lock:
            assert _in_a_child(lambda: check_installed(build, opts)) == "[]"
        assert len(server.asked("referrers/")) == 2, "the child asked for itself"
    finally:
        release.set()
        parent.join(BOUND)
    assert mine == [[]], "the parent's own check goes on"


# --- the record is read again ----------------------------------------------------


@pytest.mark.parametrize("frozen", [False, True])
def test_a_fetch_whose_installed_build_is_gone_installs_it_again(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, monkeypatch: pytest.MonkeyPatch, frozen: bool
) -> None:
    """Another process may have removed the build since this call looked it up. A kept
    answer is no reason to use it, and the build goes through every check of a first
    install."""
    server = host(tree.root)
    lock = tmp_path / "chtypes.lock"
    opts = options(tree, tmp_path / "cache", bases=(server.base,), lock_path=lock)
    ensure(Request("26.8"), replace(opts, cache_dir=tmp_path / "locking", lock_write=True))
    if not frozen:
        lock.unlink()
    opts = replace(opts, frozen=frozen)
    _installed(tree, opts)
    assert ensure(Request("26.8"), opts).already_installed
    again = _ensure._as_its_record_says_now

    def removed_first(resolved: Resolved, policy) -> Resolved:  # noqa: ANN001
        shutil.rmtree(resolved.dir)
        return again(resolved, policy)

    monkeypatch.setattr(_ensure, "_as_its_record_says_now", removed_first)
    server.requests.clear()
    resolved = ensure(Request("26.8"), opts)
    assert not resolved.already_installed and resolved.signed_by == tree.keyid
    assert resolved.library_path.read_bytes() == tree.library_bytes
    asked = [f"blobs/{tree.layer_digest}", f"blobs/{tree.bundle_digest}"]
    assert [len(server.asked(route)) for route in asked] == [1, 1]
    assert server.asked("referrers/"), "the revocation status is read again"


def test_a_build_that_is_gone_twice_in_one_fetch_is_missing(
    tree: BuiltTree, tmp_path: Path, host: MakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = host(tree.root)
    opts = options(tree, tmp_path / "cache", bases=(server.base,))
    record = _installed(tree, opts).dir / C.CACHE_VERIFIED_RECORD
    again, text, looked = _ensure._as_its_record_says_now, record.read_text(), []

    def removed_and_installed(resolved: Resolved, policy) -> Resolved:  # noqa: ANN001
        looked.append(resolved)
        record.unlink()
        try:
            return again(resolved, policy)
        finally:
            record.write_text(text)

    monkeypatch.setattr(_ensure, "_as_its_record_says_now", removed_and_installed)
    with pytest.raises(ArtifactMissingError, match="is not there any more") as caught:
        ensure(Request("26.8"), opts)
    assert caught.value.code == "CHTYPES_ARTIFACT_MISSING" and len(looked) == 2


# --- a revocation of a build no signature verifies for ---------------------------


def _signed_by_another(tmp_path: Path) -> tuple[BuiltTree, BuiltTree]:
    """A build signed by a key the call does not trust, and the same build as a
    trusted key's revocation names it."""
    tree = build_tree(tmp_path / "other", abi=2, config_blob=True, keyid=UNKNOWN_KEYID)
    seed, public_key = generate_keypair()
    return tree, replace(tree, seed=seed, public_key=public_key, keyid="test-key")


def _fetch(named: BuiltTree, cache: Path, server: Host, **fields) -> FetchError:  # noqa: ANN003
    with pytest.raises(FetchError) as caught:
        ensure(Request("26.8"), options(named, cache, bases=(server.base,), **fields))
    return caught.value


def test_a_verified_revocation_answers_for_an_untrusted_build(
    tmp_path: Path, host: MakeHost
) -> None:
    tree, named = _signed_by_another(tmp_path)
    revocation = publish_revocation(named)
    server = host(tree.root)
    assert isinstance(_fetch(named, tmp_path / "cache", server), ArtifactRevokedError)
    assert not server.asked(f"blobs/{tree.layer_digest}")
    assert server.asked("referrers/") == [f"referrers/{tree.manifest_digest}"], "read once"

    # The override asks for the build all the same, and no signature verifies for it.
    server.requests.clear()
    allowed = _fetch(named, tmp_path / "allowed", server, allow_revoked=True)
    assert isinstance(allowed, ArtifactUntrustedError)
    assert not server.asked(f"manifests/{revocation}"), "no answer of it would count"

    # One that cannot be read, or that nobody trusted signed, is no revocation, and the
    # refusal has no word of it.
    server.answers[f"manifests/{revocation}"] = 503
    unread = _fetch(named, tmp_path / "unread", server)
    server.answers.clear()
    forged = _fetch(replace(named, public_key=generate_keypair()[1]), tmp_path / "forged", server)
    for refused in (unread, forged):
        assert isinstance(refused, ArtifactUntrustedError), refused
        assert "revo" not in str(refused)


def test_a_revocation_of_an_untrusted_entry_is_stored_beside_it(
    tmp_path: Path, host: MakeHost
) -> None:
    """The next call reads it there and asks for no build."""
    tree, named = _signed_by_another(tmp_path)
    published = json.loads((tree.root / "manifests" / publish_revocation(named)).read_bytes())
    server = host(tree.root)
    entry = plant(resolve_cache_root(tmp_path / "cache"), tree, UNKNOWN_KEYID)
    assert isinstance(_fetch(named, tmp_path / "cache", server), ArtifactRevokedError)
    bundle = tree.root / "blobs" / published["layers"][0]["digest"]
    assert (entry / C.CACHE_REVOCATION_RECORD).read_bytes() == bundle.read_bytes()


def test_a_revocation_is_looked_for_when_the_signature_cannot_be_read(
    tmp_path: Path, host: MakeHost
) -> None:
    """By a call that allows an unsigned build too, which goes no further without the
    revocation either."""
    tree, named = _signed_by_another(tmp_path)
    server = host(tree.root, answers={f"manifests/{tree.referrer_manifest_digest}": 503})
    unread = _fetch(named, tmp_path / "unread", server, allow_unsigned=True)
    assert isinstance(unread, SourceUnreachableError), unread
    publish_revocation(named)
    refused = _fetch(named, tmp_path / "cache", server, allow_unsigned=True)
    assert isinstance(refused, ArtifactRevokedError), refused
    assert not server.asked(f"blobs/{tree.layer_digest}")


def test_a_stored_revocation_answers_for_an_untrusted_build(tmp_path: Path, host: MakeHost) -> None:
    tree, named = _signed_by_another(tmp_path)
    entry = entry_dir(tmp_path / "cache", tree)
    entry.mkdir(parents=True)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(named))
    server = host(tree.root)
    assert isinstance(_fetch(named, tmp_path / "cache", server), ArtifactRevokedError)


# --- what a statement is about ---------------------------------------------------


def _of_another_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[BuiltTree, ...]:
    """A signed build, and the same one with the same signer's statement of another
    predicate type in place of its own."""
    seed, _ = generate_keypair()
    good = build_tree(tmp_path / "good", abi=2, seed=seed)
    other = functools.partial(build_bundle, predicate_type="https://example.com/other/v1")
    monkeypatch.setattr(_registry_support, "build_bundle", other)
    bad = build_tree(tmp_path / "bad", abi=2, seed=seed)
    assert bad.manifest_digest == good.manifest_digest and bad.bundle_digest != good.bundle_digest
    return good, bad


def test_a_pin_of_a_statement_about_something_else_is_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good, bad = _of_another_type(tmp_path, monkeypatch)
    lock = tmp_path / "chtypes.lock"
    ensure(Request("26.8"), options(good, tmp_path / "locking", lock_path=lock, lock_write=True))
    text = lock.read_text().replace(good.bundle_digest, bad.bundle_digest)
    lock.write_text(text.replace(good.referrer_manifest_digest, bad.referrer_manifest_digest))
    frozen = options(bad, tmp_path / "cache", lock_path=lock, frozen=True)
    with pytest.raises(ArtifactCorruptError, match="the pinned bundle's predicateType is"):
        ensure(Request("26.8"), frozen)
    assert not entry_dir(tmp_path / "cache", bad).exists()


def test_a_pre_seeded_build_needs_a_statement_about_an_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_entry_trust import _seed_layout

    for tree, found in zip(_of_another_type(tmp_path, monkeypatch), (True, False), strict=True):
        opts = options(tree, tmp_path / f"cache-{found}", offline=True)
        _seed_layout(resolve_cache_root(opts.cache_dir), tree)
        resolved = None
        try:
            resolved = resolve_installed(Request("26.8"), PLATFORM, opts)
        except ArtifactUntrustedError:
            assert not found
        assert (resolved is not None) is found
