# ruff: noqa: ANN001, F811 - fixtures of another test, by their names
"""A proxy whose own address is `https://` is refused for every request it applies to,
before anything is connected to (docs/guides/fetch-v1.md §2)."""

from __future__ import annotations

import itertools
import json
import os
import socket
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes import __main__ as cli
from chtypes.__main__ import _published_tags
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _transport
from chtypes._ocifetch._ensure import Options, Request, check_installed, ensure, fetch_signed
from chtypes._ocifetch._errors import SourceIncompatibleError
from chtypes._ocifetch._http import RetryPolicy, SourceRefusedError, UnreachableHttpError
from chtypes._ocifetch._resolve import resolve, resolve_each

from ._entry_support import options, publish_revocation
from ._registry_support import BuiltTree, build_tree
from .test_goldens_trust import SUBJECT, _Goldens
from .test_transport import (  # noqa: F401 - the fixtures
    FakeClock,
    Host,
    _tls,
    certificate,
    get,
    hosts,
    no_proxy_settings,
    reply,
    told,
)

USER = "zz-user:zz-word"
ELSEWHERE = "elsewhere.test"
LATER = " names an https:// proxy, which Python cannot use yet: write http:// if the proxy "
TEXT = "{}" + LATER + "speaks plain HTTP"


@pytest.fixture(autouse=True)
def looked_up(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every host whose address is asked for: loopback has one and no other has."""
    asked: list[str] = []
    real = _transport._getaddrinfo

    def only_loopback(host: str, *rest: object) -> list:
        asked.append(host)
        if host != "127.0.0.1":
            raise socket.gaierror(-2, "unknown")
        return real(host, *rest)

    monkeypatch.setattr(_transport, "_getaddrinfo", only_loopback)
    return asked


@pytest.fixture
def proxy(hosts: Callable[..., Host]) -> Host:
    return hosts(reply(502))


# --- which variable is refused, and for which request ----------------------------

NAMES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
EVERY_NAME = tuple(n for name in NAMES for n in (name.upper(), name))
SETS = [
    names
    for size in range(len(EVERY_NAME) + 1)
    for names in itertools.combinations(EVERY_NAME, size)
]


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_every_combination_of_the_variables(
    monkeypatch: pytest.MonkeyPatch, proxy: Host, looked_up: list[str], scheme: str
) -> None:
    refused = 0
    for names in SETS:
        with monkeypatch.context() as env:
            for name in names:
                value = f"https://{USER}@127.0.0.1:{proxy.port}"
                env.setenv(name, ELSEWHERE if name.lower() == "no_proxy" else value)
            # The one in small letters wins, as in `urllib`, wherever it stands.
            applies = [n for n in (f"{scheme}_proxy", f"{scheme}_proxy".upper()) if n in names]
            if "no_proxy" in names or "NO_PROXY" in names:
                applies = []
            clock = FakeClock()
            looked_up.clear()
            with pytest.raises((SourceRefusedError, UnreachableHttpError)) as caught:
                get(f"{scheme}://{ELSEWHERE}/r", clock)
        if applies:
            refused += 1
            assert type(caught.value) is SourceRefusedError, names
            assert str(caught.value) == TEXT.format(applies[0]), names
            assert looked_up == [] and clock.sleeps == [], names
            assert "zz-" not in told(caught.value) and "127.0.0.1" not in told(caught.value)
        else:
            assert caught.value.kind == "dns" and set(looked_up) == {ELSEWHERE}, names
    assert len(SETS) == 256 and refused == 48
    assert proxy.connections == 0


@pytest.mark.parametrize(
    "value",
    [
        "https://{user}@{host}",
        "HTTPS://{user}@{host}",
        "https:{user}@{host}",
        "https:/{user}@{host}",
        "https:{host}",
        " https://{host}",
        '"https://{user}@{host}"',
    ],
)
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_however_the_address_is_written(
    monkeypatch: pytest.MonkeyPatch, proxy: Host, looked_up: list[str], value: str, scheme: str
) -> None:
    host = f"127.0.0.1:{proxy.port}"
    monkeypatch.setenv(f"{scheme}_proxy".upper(), value.format(user=USER, host=host))
    with pytest.raises(SourceRefusedError) as caught:
        get(f"{scheme}://{ELSEWHERE}/r", FakeClock())
    assert str(caught.value) == TEXT.format(f"{scheme}_proxy".upper())
    assert "zz-" not in told(caught.value) and looked_up == [] and proxy.connections == 0


def test_the_next_base_is_not_asked(monkeypatch, hosts, proxy: Host) -> None:
    monkeypatch.setenv("https_proxy", f"https://127.0.0.1:{proxy.port}")
    good = hosts(reply(200, b"ok"))
    with pytest.raises(SourceRefusedError):
        get((f"https://{ELSEWHERE}/r", good.base), FakeClock())
    assert good.connections == 0


# --- every kind of request --------------------------------------------------------


@pytest.fixture
def prod_v2() -> Iterator[None]:
    restore = use_prod_v2_for_tests()
    reset_revocation_memo_for_tests()
    yield
    reset_revocation_memo_for_tests()
    restore()


@pytest.fixture
def tree(tmp_path: Path) -> BuiltTree:
    return build_tree(tmp_path / "registry", abi=2, config_blob=True)


class Registry:
    """The registry at `root` on loopback. A request whose route starts with `away` is
    sent on to another host, or with `realm` gets a challenge that names one."""

    def __init__(self, root: Path, hosts, scheme: str) -> None:
        self.away = ""
        self.realm = ""
        self._target = f"{scheme}://{ELSEWHERE}/x?zz-query=1"
        self._root = root
        self.asked: list[str] = []
        self.host = hosts(self._answer)
        self.base = f"{self.host.origin}/chtypes/v1"

    def _answer(self, conn: socket.socket) -> None:
        path = self.host.heads[-1].split(" ")[1].partition("?")[0]
        route = path.removeprefix("/v2/chtypes/v1/")
        self.asked.append(route)
        if self.away and route.startswith(self.away):
            conn.sendall(reply(302, Location=self._target))
        elif self.realm and route.startswith(self.realm):
            conn.sendall(reply(401, WWW_Authenticate=f'Bearer realm="{self._target}"'))
        elif (self._root / route).is_file():
            conn.sendall(reply(200, (self._root / route).read_bytes()))
        else:
            conn.sendall(reply(404))


CALLS: dict[str, Callable[[BuiltTree, Options], object]] = {
    "ensure": lambda _t, o: ensure(Request("26.8"), o),
    "resolve": lambda _t, o: resolve(Request("26.8"), o),
    "fetch_signed": lambda t, o: fetch_signed(
        "", t.referrer_manifest_digest, C.PREDICATE_TYPE_ARTIFACT, o
    ),
    "tags": lambda _t, o: _published_tags(o),
}
REQUESTS: dict[str, tuple[str, Callable[[BuiltTree], str]]] = {
    "the index": ("ensure", lambda t: "manifests/26.8"),
    "the manifest": ("ensure", lambda t: f"manifests/{t.manifest_digest}"),
    "the listing": ("ensure", lambda t: f"referrers/{t.manifest_digest}"),
    "the signature's manifest": ("ensure", lambda t: f"manifests/{t.referrer_manifest_digest}"),
    "the signature's bundle": ("ensure", lambda t: f"blobs/{t.bundle_digest}"),
    "the layer": ("ensure", lambda t: f"blobs/{t.layer_digest}"),
    "the index, resolve": ("resolve", lambda t: "manifests/26.8"),
    "the listing, resolve": ("resolve", lambda t: f"referrers/{t.manifest_digest}"),
    "the bundle, resolve": ("resolve", lambda t: f"blobs/{t.bundle_digest}"),
    "a signed fetch": ("fetch_signed", lambda t: f"manifests/{t.referrer_manifest_digest}"),
    "the tags": ("tags", lambda t: "tags/list"),
}


@pytest.mark.parametrize(
    ("by", "scheme"),
    [("a redirect", "http"), ("a redirect", "https"), ("a realm", "https")],
    ids=["a redirect to http", "a redirect to https", "a realm"],
)
@pytest.mark.parametrize("request_of", REQUESTS)
@pytest.mark.parametrize("allowed", [True, False], ids=["unsigned allowed", "signed only"])
def test_every_kind_of_request(
    prod_v2: None,
    tree: BuiltTree,
    tmp_path: Path,
    hosts,
    proxy: Host,
    looked_up: list[str],
    monkeypatch: pytest.MonkeyPatch,
    request_of: str,
    by: str,
    scheme: str,
    allowed: bool,
) -> None:
    """The base is asked itself; what it sends on to the proxy's reach is refused, and
    that is the end of the call, whatever would take the place of another failure:
    another signature, the opt-in for an unsigned build, the next base."""
    call, route = REQUESTS[request_of]
    monkeypatch.setenv(f"{scheme}_proxy", f"https://{USER}@127.0.0.1:{proxy.port}")
    registry, second = Registry(tree.root, hosts, scheme), hosts(reply(404))
    setattr(registry, "away" if by == "a redirect" else "realm", route(tree))
    opts = options(
        tree, tmp_path / "cache", bases=(registry.base, second.base), allow_unsigned=allowed
    )
    with pytest.raises(SourceIncompatibleError) as caught:
        CALLS[call](tree, opts)
    assert TEXT.format(f"{scheme}_proxy") in str(caught.value)
    assert registry.asked[-1].startswith(route(tree))
    assert "zz-" not in told(caught.value)
    assert proxy.connections == 0 and ELSEWHERE not in looked_up and second.connections == 0


@pytest.mark.parametrize(
    "asked", ["the listing", "the manifest", "the signatures", "the signature", "the bundle", "it"]
)
def test_every_request_for_goldens(
    prod_v2: None,
    tmp_path: Path,
    hosts,
    proxy: Host,
    monkeypatch,
    asked: str,
) -> None:
    goldens = _Goldens(tmp_path / "goldens")
    goldens.add("one", "good")
    (document,) = goldens.listed
    signatures = json.loads((goldens.root / "referrers" / document["digest"]).read_bytes())
    signature = signatures["manifests"][0]["digest"]

    def blob_of(manifest: str) -> str:
        doc = json.loads((goldens.root / "manifests" / manifest).read_bytes())
        return f"blobs/{doc['layers'][0]['digest']}"

    registry = Registry(goldens.root, hosts, "https")
    registry.away = {
        "the listing": f"referrers/{SUBJECT}",
        "the manifest": f"manifests/{document['digest']}",
        "the signatures": f"referrers/{document['digest']}",
        "the signature": f"manifests/{signature}",
        "the bundle": blob_of(signature),
        "it": blob_of(document["digest"]),
    }[asked]
    monkeypatch.setenv("https_proxy", f"https://{USER}@127.0.0.1:{proxy.port}")
    opts = Options(
        bases=(registry.base,),
        cache_dir=tmp_path / "cache",
        system_dirs=(),
        trusted_keys=goldens.keys,
        allow_unsigned=True,
        retry=RetryPolicy(attempts=1),
    )
    with pytest.raises(SourceIncompatibleError) as caught:
        fetch_signed("", SUBJECT, C.PREDICATE_TYPE_GOLDENS, opts)
    assert TEXT.format("https_proxy") in str(caught.value) and "zz-" not in told(caught.value)
    assert registry.asked[-1] == registry.away and proxy.connections == 0


def test_the_base_itself_and_the_command_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, proxy: Host
) -> None:
    monkeypatch.setenv(C.ENV_CACHE_NAME, str(tmp_path))
    monkeypatch.setenv(C.ENV_BASES_NAME, f"http://{ELSEWHERE}/r")
    monkeypatch.setenv("HTTP_PROXY", f"https://{USER}@127.0.0.1:{proxy.port}")
    for command in (["fetch", "26.8"], ["fetch", "--all"], ["list"]):
        assert cli.main(command) == C.ERROR_EXIT_CODES["CHTYPES_SOURCE_INCOMPATIBLE"], command
        said = capsys.readouterr().err
        assert f"chtypes: {TEXT.format('HTTP_PROXY')}\n" in said and "zz-" not in said, command
        assert "chtypes: chtypes:" not in said
    assert proxy.connections == 0


def test_a_resolve_of_every_platform_says_it(
    prod_v2: None,
    tree: BuiltTree,
    tmp_path: Path,
    hosts,
    proxy: Host,
    monkeypatch,
) -> None:
    monkeypatch.setenv("https_proxy", f"https://127.0.0.1:{proxy.port}")
    registry = Registry(tree.root, hosts, "https")
    registry.away = f"referrers/{tree.manifest_digest}"
    opts = options(tree, tmp_path / "cache", bases=(registry.base,), platform=None)
    outcomes = resolve_each(Request("26.8"), opts)
    (error,) = [o.error for o in outcomes if o.error is not None]
    assert isinstance(error, SourceIncompatibleError)
    assert TEXT.format("https_proxy") in str(error) and proxy.connections == 0


# --- a revocation's status ----------------------------------------------------------


@pytest.mark.parametrize("strict", [False, True], ids=["warns", "strict"])
@pytest.mark.parametrize("away", ["the listing", "the revocation"])
@pytest.mark.parametrize("when", ["installed", "checked"])
def test_a_status_that_is_not_read_names_the_proxy(
    prod_v2: None,
    tree: BuiltTree,
    tmp_path: Path,
    hosts,
    proxy: Host,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
    away: str,
    strict: bool,
) -> None:
    """A status that cannot be read is a warning, and in strict mode the call's end. Both
    say why."""
    opts = options(tree, tmp_path / "cache")
    installed = ensure(Request("26.8"), opts)
    revoked_by = publish_revocation(tree)
    reset_revocation_memo_for_tests()
    monkeypatch.setenv("https_proxy", f"https://{USER}@127.0.0.1:{proxy.port}")
    registry = Registry(tree.root, hosts, "https")
    listing, revocation = f"referrers/{tree.manifest_digest}", f"manifests/{revoked_by}"
    registry.away = listing if away == "the listing" else revocation
    opts = replace(opts, bases=(registry.base,), require_revocation_check=strict)

    def call() -> list[str]:
        if when == "checked":
            return check_installed(installed, opts)
        return ensure(Request("26.8"), opts).warnings

    said = TEXT.format("https_proxy")
    if strict:
        with pytest.raises(SourceIncompatibleError) as caught:
            call()
        assert said in str(caught.value) and "zz-" not in told(caught.value)
    else:
        warnings = list(call())
        assert len(warnings) == 1 and said in warnings[0] and "zz-" not in warnings[0], warnings
    assert registry.asked[-1] == registry.away and proxy.connections == 0


# --- a certificate behind a proxy ---------------------------------------------------


@pytest.mark.parametrize("then", ["alone", "another base"])
def test_a_certificate_behind_a_proxy(monkeypatch, certificate, hosts, then: str) -> None:
    """The proxy opens its tunnel and the certificate at the end of it does not verify:
    asked once, no wait, and the next base is asked."""
    context = _tls(certificate)

    def tunnel(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        try:
            context.wrap_socket(conn, server_side=True).close()
        except OSError:
            pass

    through, clock, good = hosts(tunnel), FakeClock(), hosts(reply(200, b"ok"))
    monkeypatch.setenv("https_proxy", through.origin)
    base = f"https://{ELSEWHERE}/r"
    if then == "another base":
        assert get((base, good.base), clock) == b"ok"
    else:
        with pytest.raises(UnreachableHttpError) as caught:
            get(base, clock)
        assert caught.value.kind == "certificate"
    assert through.connections == 1 and clock.sleeps == []
    assert os.environ["https_proxy"] == through.origin
