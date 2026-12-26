"""What ends a call, and that it does: a cancel at any request, and a proxy that goes
silent (docs/guides/fetch-v1.md §2 and §7). A cancel in Python is the
`KeyboardInterrupt` of a signal, which goes to the main thread."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    check_installed,
    detect_host_platform,
    ensure,
    fetch_signed,
    resolve_installed,
)
from chtypes._ocifetch._http import RetryPolicy
from chtypes._ocifetch._layout import resolve_cache_root
from chtypes._ocifetch._resolve import resolve

from ._bundle_support import build_bundle
from ._entry_support import _ROUTE, PLATFORM, entry_dir, options, plant, publish_revocation
from ._registry_support import BuiltTree, build_tree
from ._sign_support import generate_keypair
from .test_goldens_trust import SUBJECT, _Goldens
from .test_transport import SILENT_PROXIES, hosts

__all__ = ["hosts"]  # the fixture

TESTS = Path(__file__).parents[1]
BOUND = 20.0  # how long a server says nothing, which is how a test sees a hang
REQUEST = Request("26.8")


class _Stalled:
    """A registry that says nothing to a request for `route`: to that request itself, or,
    with `realm`, to the token server that its 401 names. `asked` is set by then."""

    def __init__(self, root: Path, route: str, *, realm: bool) -> None:
        self.asked, self._release = threading.Event(), threading.Event()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # noqa: D102
                pass

            def do_GET(self) -> None:  # noqa: N802
                match = _ROUTE.search(self.path)
                asked = match.group(1) if match else self.path
                fields: dict[str, str] = {}
                status, body = 404, b""
                if asked.startswith("/token") or (asked == route and not realm):
                    server.asked.set()
                    server._release.wait(BOUND)
                    return
                if asked == route:
                    status = 401
                    fields["WWW-Authenticate"] = f'Bearer realm="{server.origin}/token"'
                elif (root / asked).is_file():
                    status, body = 200, (root / asked).read_bytes()
                self.send_response(status)
                for name, value in fields.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(ConnectionError):
                    self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self.base = f"{self.origin}/chtypes/v1"
        threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True).start()

    def stop(self) -> None:
        self._release.set()
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(autouse=True)
def _prod_v2() -> Iterator[None]:
    restore = use_prod_v2_for_tests()
    reset_revocation_memo_for_tests()
    yield
    reset_revocation_memo_for_tests()
    restore()


def _cancel(call: Callable[[], object], asked: threading.Event) -> tuple[object, float]:
    """What `call` returns or raises when a signal interrupts it once `asked` is set, and
    how many seconds that took from there."""
    sent: list[float] = []
    main = threading.main_thread().ident
    assert main == threading.get_ident(), "only the main thread can be interrupted"

    def interrupt() -> None:
        if asked.wait(BOUND):
            time.sleep(0.05)
            sent.append(time.monotonic())
            signal.pthread_kill(main, signal.SIGINT)

    was = signal.signal(signal.SIGINT, signal.default_int_handler)
    other = threading.Thread(target=interrupt, daemon=True)
    other.start()
    got: object
    try:
        try:
            got = call()
        except BaseException as exc:  # noqa: BLE001 - what ended it is the test's to judge
            got = exc
        ended = time.monotonic()
        other.join(BOUND)
    finally:
        signal.signal(signal.SIGINT, was)
    assert sent, "the request was never made"
    return got, ended - sent[0]


SIGNATURE_REQUESTS: dict[str, Callable[[BuiltTree], str]] = {
    "the listing": lambda tree: f"referrers/{tree.manifest_digest}",
    "the signature's manifest": lambda tree: f"manifests/{tree.referrer_manifest_digest}",
    "the signature's bundle": lambda tree: f"blobs/{tree.bundle_digest}",
}


@pytest.mark.parametrize("route", SIGNATURE_REQUESTS.values(), ids=SIGNATURE_REQUESTS)
@pytest.mark.parametrize("realm", [False, True], ids=["", "in its token exchange"])
@pytest.mark.parametrize("allow_unsigned", [False, True], ids=["", "allow unsigned"])
def test_a_cancel_while_a_signature_is_asked_for_is_the_cancel(
    tmp_path: Path, route: Callable[[BuiltTree], str], realm: bool, allow_unsigned: bool
) -> None:
    """It says nothing of the build's signatures, and installs nothing."""
    tree = build_tree(tmp_path / "registry", abi=2, config_blob=True)
    server = _Stalled(tree.root, route(tree), realm=realm)
    opts = options(tree, tmp_path / "cache", bases=(server.base,), allow_unsigned=allow_unsigned)
    try:
        got, seconds = _cancel(lambda: ensure(REQUEST, opts), server.asked)
    finally:
        server.stop()
    assert type(got) is KeyboardInterrupt and seconds < BOUND / 4
    assert not entry_dir(opts.cache_dir, tree).exists()


GOLDENS_REQUESTS = ("the listing", "the signature's manifest", "the signature's bundle")


@pytest.mark.parametrize("asked", range(3), ids=GOLDENS_REQUESTS)
@pytest.mark.parametrize("realm", [False, True], ids=["", "in its token exchange"])
@pytest.mark.parametrize("allow_unsigned", [False, True], ids=["", "allow unsigned"])
def test_a_cancel_while_a_signature_of_goldens_is_asked_for_is_the_cancel(
    tmp_path: Path, asked: int, realm: bool, allow_unsigned: bool
) -> None:
    goldens = _Goldens(tmp_path / "registry")
    goldens.add("a", "good")
    document = goldens.listed[0]["digest"]
    listing = f"referrers/{document}"
    signature = json.loads((goldens.root / listing).read_text())["manifests"][0]["digest"]
    manifest = f"manifests/{signature}"
    bundle = json.loads((goldens.root / manifest).read_text())["layers"][0]["digest"]
    route = (listing, manifest, f"blobs/{bundle}")[asked]
    server = _Stalled(goldens.root, route, realm=realm)
    opts = Options(
        bases=(server.base,),
        cache_dir=tmp_path / "cache",
        system_dirs=(),
        trusted_keys=goldens.keys,
        allow_unsigned=allow_unsigned,
        retry=RetryPolicy(attempts=1),
    )
    try:
        got, seconds = _cancel(
            lambda: fetch_signed("", SUBJECT, C.PREDICATE_TYPE_GOLDENS, opts), server.asked
        )
    finally:
        server.stop()
    assert type(got) is KeyboardInterrupt and seconds < BOUND / 4


def _list_a_signature(tree: BuiltTree) -> None:
    """List a signature of `tree`'s build, by its seed, in its registry."""
    statement = build_bundle(
        tree.seed,
        "a-key-nobody-trusts",
        subject_sha256=tree.layer_digest.split(":", 1)[1],
        predicate=tree.predicate,
    )

    def put(kind: str, doc: dict) -> dict:
        body = json.dumps(doc).encode()
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        (tree.root / kind / digest).write_bytes(body)
        return {"digest": digest, "size": len(body)}

    layer = {"mediaType": C.MEDIA_TYPE_BUNDLE, **put("blobs", statement)}
    manifest = {"schemaVersion": 2, "mediaType": C.MEDIA_TYPE_MANIFEST, "layers": [layer]}
    entry = {
        "mediaType": C.MEDIA_TYPE_MANIFEST,
        "artifactType": C.MEDIA_TYPE_BUNDLE,
        **put("manifests", manifest),
    }
    listing = tree.root / "referrers" / tree.manifest_digest
    doc = json.loads(listing.read_bytes())
    doc["manifests"].append(entry)
    listing.write_text(json.dumps(doc))


def _revocation_routes(tree: BuiltTree) -> dict[str, str]:
    """The requests that read a revocation of `tree`'s build, which this publishes."""
    revocation = publish_revocation(tree)
    manifest = json.loads((tree.root / "manifests" / revocation).read_text())
    return {
        "the listing": f"referrers/{tree.manifest_digest}",
        "the revocation's manifest": f"manifests/{revocation}",
        "the revocation's bundle": f"blobs/{manifest['layers'][0]['digest']}",
    }


REVOCATION_REQUESTS = ("the listing", "the revocation's manifest", "the revocation's bundle")
OTHER_PLATFORM_REQUESTS = ("the manifest", *SIGNATURE_REQUESTS)


@pytest.mark.parametrize("asked", [*REVOCATION_REQUESTS, "the config blob"])
@pytest.mark.parametrize("realm", [False, True], ids=["", "in its token exchange"])
@pytest.mark.parametrize("allow_unsigned", [False, True], ids=["", "allow unsigned"])
def test_a_cancel_during_an_install_of_an_unsigned_build_is_the_cancel(
    tmp_path: Path, asked: str, realm: bool, allow_unsigned: bool
) -> None:
    if asked == "the config blob" and not allow_unsigned:
        pytest.skip("SKIPPED: a call that refuses the build does not read its config blob")
    tree = build_tree(tmp_path / "registry", abi=2, signed=False, config_blob=True)
    listing = tree.root / "referrers" / tree.manifest_digest
    listing.write_text(json.dumps({"schemaVersion": 2, "manifests": []}))
    routes = _revocation_routes(tree)
    # A listing that names no signature is no answer about the build at all.
    _list_a_signature(replace(tree, seed=generate_keypair()[0]))
    config = json.loads((tree.root / "manifests" / tree.manifest_digest).read_text())["config"]
    routes["the config blob"] = f"blobs/{config['digest']}"
    server = _Stalled(tree.root, routes[asked], realm=realm)
    opts = options(tree, tmp_path / "cache", bases=(server.base,), allow_unsigned=allow_unsigned)
    try:
        got, seconds = _cancel(lambda: ensure(REQUEST, opts), server.asked)
    finally:
        server.stop()
    assert type(got) is KeyboardInterrupt and seconds < BOUND / 4
    assert not entry_dir(opts.cache_dir, tree).exists()


@pytest.mark.parametrize("asked", REVOCATION_REQUESTS)
@pytest.mark.parametrize("realm", [False, True], ids=["", "in its token exchange"])
@pytest.mark.parametrize("installed", [True, False], ids=["installed", "not installed"])
def test_a_cancel_during_a_frozen_fetch_is_the_cancel(
    tmp_path: Path, asked: str, realm: bool, installed: bool
) -> None:
    tree = build_tree(tmp_path / "registry", abi=2)
    lock = tmp_path / "chtypes.lock"
    opts = options(tree, tmp_path / "cache", lock_path=lock)
    ensure(REQUEST, replace(opts, lock_write=True))
    if not installed:
        opts = replace(opts, cache_dir=tmp_path / "another-cache")
    server = _Stalled(tree.root, _revocation_routes(tree)[asked], realm=realm)
    opts = replace(opts, bases=(server.base,), frozen=True)
    try:
        got, seconds = _cancel(lambda: ensure(REQUEST, opts), server.asked)
    finally:
        server.stop()
    assert type(got) is KeyboardInterrupt and seconds < BOUND / 4


@pytest.mark.parametrize("asked", [*OTHER_PLATFORM_REQUESTS, *REVOCATION_REQUESTS[1:]])
@pytest.mark.parametrize("realm", [False, True], ids=["", "in its token exchange"])
@pytest.mark.parametrize("write", ["lock_write", "update"])
def test_a_cancel_while_a_lock_reads_another_platform_is_the_cancel(
    tmp_path: Path, asked: str, realm: bool, write: str
) -> None:
    """And the lock is as it was."""
    here = tmp_path / "registry"
    other = build_tree(here, abi=2, os_name="darwin")
    index = json.loads((other.root / "manifests" / "26.8").read_bytes())
    tree = build_tree(
        here,
        abi=2,
        seed=other.seed,
        library_bytes=b"the library of the host",
        extra_index_manifests=index["manifests"],
    )
    lock = tmp_path / "chtypes.lock"
    opts = options(tree, tmp_path / "cache", lock_path=lock)
    if write == "update":
        ensure(REQUEST, replace(opts, lock_write=True))
    before = lock.read_bytes() if lock.exists() else None
    routes = {name: route(other) for name, route in SIGNATURE_REQUESTS.items()}
    routes["the manifest"] = f"manifests/{other.manifest_digest}"
    routes |= _revocation_routes(other)
    server = _Stalled(tree.root, routes[asked], realm=realm)
    opts = replace(opts, bases=(server.base,), **{write: True})
    try:
        got, seconds = _cancel(lambda: ensure(REQUEST, opts), server.asked)
    finally:
        server.stop()
    assert type(got) is KeyboardInterrupt and seconds < BOUND / 4
    assert (lock.read_bytes() if lock.exists() else None) == before


def _check(opts: Options, tree: BuiltTree) -> object:
    plant(resolve_cache_root(opts.cache_dir), tree, tree.keyid)
    build = resolve_installed(REQUEST, PLATFORM, opts)
    assert build is not None
    return check_installed(build, opts)


CALLS: dict[str, tuple[Callable[[BuiltTree], str], Callable[[Options, BuiltTree], object]]] = {
    "a fetch": (lambda _tree: "manifests/26.8", lambda opts, _tree: ensure(REQUEST, opts)),
    "a resolve": (lambda _tree: "manifests/26.8", lambda opts, _tree: resolve(REQUEST, opts)),
    "a check": (SIGNATURE_REQUESTS["the listing"], _check),
}


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("realm", [True, False], ids=["a token exchange", "a request"])
def test_a_cancel_during_a_request_is_the_cancel(tmp_path: Path, call: str, realm: bool) -> None:
    """And not the 401, which a token could still have answered."""
    tree = build_tree(tmp_path / "registry", abi=2)
    route, make = CALLS[call]
    server = _Stalled(tree.root, route(tree), realm=realm)
    opts = options(tree, tmp_path / "cache", bases=(server.base,))
    try:
        got, seconds = _cancel(lambda: make(opts, tree), server.asked)
    finally:
        server.stop()
    # Before the check's own deadline.
    assert type(got) is KeyboardInterrupt and seconds < C.REVOCATION_CHECK_S / 2


# --- a process behind a proxy that goes silent -----------------------------------

CHILD = """
import sys, time
from dataclasses import replace
from _fetch_seams import use_prod_v2_for_tests
from ocifetch._sign_support import trusted_key
use_prod_v2_for_tests(trusting=(trusted_key(sys.argv[4], bytes.fromhex(sys.argv[5])),))
from chtypes import FetchOptions, Registry
from chtypes.__main__ import main
from chtypes._ocifetch import _ensure, _revocation, resolve
from chtypes._ocifetch._http import Clock
import chtypes.registry as registry_module

Clock.sleep = lambda self, seconds: None
connect, _revocation._check_deadline_s = float(sys.argv[2]), float(sys.argv[3])
policy = _ensure.Options.fetch_policy
_ensure.Options.fetch_policy = lambda self: replace(policy(self), connect_timeout_s=connect)
registry_module.open_image = lambda *_a: object()
registry_module._check_within_request = lambda *_a: None
request = _ensure.Request("26.8")

def told(call):
    try:
        call()
    except Exception as exc:
        print(getattr(exc, "code", type(exc).__name__))
    else:
        print("ok")

{
    "a fetch": lambda: told(lambda: Registry(fetch=FetchOptions()).fetch("26.8")),
    "a resolve": lambda: told(lambda: resolve(request, _ensure.Options())),
    "an open": lambda: told(lambda: Registry(autofetch=False).for_version("26.8")),
    "a command": lambda: sys.exit(main(["fetch", "26.8"])),
}[sys.argv[1]]()
"""


def _behind(proxy: str, tmp_path: Path, call: str, *limits: float) -> subprocess.Popen[str]:
    """A process that makes `call` through `proxy`; an open has its build installed."""
    os_name, arch = detect_host_platform().split("-")
    host = {"os_name": os_name, "arch": arch, "algorithm": C.PROD_V2_SIGNATURE_ALGORITHM}
    tree = build_tree(tmp_path / "registry", abi=2, **host)
    if call == "an open":
        cache = resolve_cache_root(tmp_path / "cache")
        plant(cache, tree, tree.keyid, platform=f"{os_name}-{arch}")
    env = {n: v for n, v in os.environ.items() if not n.upper().endswith("_PROXY")}
    env = {n: v for n, v in env.items() if not n.startswith(("CHTYPES_", "PYTHON"))}
    path = [str(TESTS), *filter(None, [os.environ.get("PYTHONPATH")])]
    env |= {
        "PYTHONPATH": os.pathsep.join(path),
        "https_proxy": proxy,
        C.ENV_BASES_NAME: "https://registry.test/r",
        C.ENV_CACHE_NAME: str(tmp_path / "cache"),
    }
    return subprocess.Popen(
        [
            *(sys.executable, "-c", CHILD, call, *map(str, limits)),
            *(tree.keyid, tree.public_key.hex()),
        ],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


UNREACHABLE = "CHTYPES_SOURCE_UNREACHABLE"
ENDS = {
    "a fetch": (0, f"{UNREACHABLE}\n", ""),
    "a resolve": (0, f"{UNREACHABLE}\n", ""),
    "an open": (0, "ok\n", "the check passed its 0.6s deadline"),
    "a command": (C.ERROR_EXIT_CODES[UNREACHABLE], "", UNREACHABLE),
}


@pytest.mark.parametrize("proxy", SILENT_PROXIES.values(), ids=SILENT_PROXIES)
@pytest.mark.parametrize("call", ENDS)
def test_a_process_behind_a_proxy_that_goes_silent_ends(
    hosts, tmp_path: Path, proxy, call: str
) -> None:
    """By the connect limit, and an open by its check's deadline, which comes first."""
    connect = 60.0 if call == "an open" else 0.3
    child = _behind(hosts(proxy).origin, tmp_path, call, connect, 0.6)
    try:
        out, err = child.communicate(timeout=BOUND)
    finally:
        child.kill()
    status, said, warned = ENDS[call]
    assert (child.returncode, out) == (status, said), err
    assert warned in err


@pytest.mark.parametrize("proxy", SILENT_PROXIES.values(), ids=SILENT_PROXIES)
@pytest.mark.parametrize("call", ENDS)
def test_a_cancel_ends_a_process_behind_a_proxy_that_goes_silent(
    hosts, tmp_path: Path, proxy, call: str
) -> None:
    host = hosts(proxy)
    child = _behind(host.origin, tmp_path, call, 60.0, 60.0)
    try:
        end = time.monotonic() + BOUND
        while not host.heads and time.monotonic() < end:
            time.sleep(0.01)
        assert host.heads, "the proxy was never asked"
        time.sleep(0.2)
        child.send_signal(signal.SIGINT)
        out, err = child.communicate(timeout=BOUND / 2)
    finally:
        child.kill()
    if call == "a command":
        assert (child.returncode, out, err) == (130, "", "chtypes: interrupted\n")
    else:
        assert (child.returncode, out) == (-signal.SIGINT, ""), err
        assert err.rstrip().endswith("KeyboardInterrupt")
