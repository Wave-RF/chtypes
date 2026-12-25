"""One request on the wire (docs/guides/fetch-v1.md §2, "Redirects and
credentials", and §7): what a failure means, which failure is asked for again, and
where a credential goes. Loopback only."""

from __future__ import annotations

import json
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from chtypes.__main__ import _published_tags
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _http, _transport, _urls
from chtypes._ocifetch._ensure import Options, Request, ensure, fetch_signed
from chtypes._ocifetch._errors import SourceUnreachableError
from chtypes._ocifetch._http import (
    Clock,
    FetchPolicy,
    ForbiddenHttpError,
    NotFoundHttpError,
    RetryPolicy,
    TransportError,
    UnauthorizedHttpError,
    UnreachableHttpError,
    fetch_from_bases,
)
from chtypes._ocifetch._resolve import resolve

SECRET = "Zq7Marker"
TABLES = json.loads(
    (Path(__file__).parents[3] / "tests/fixtures/redirect-rules/cases.json").read_text("utf-8")
)


class FakeClock(Clock):
    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self.time = 1_700_000_000.0

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds


Answer = bytes | Callable[[socket.socket], None]


def reply(status: int, body: bytes = b"", **fields: str) -> bytes:
    head = "".join(f"{k.replace('_', '-')}: {v}\r\n" for k, v in fields.items())
    return f"HTTP/1.1 {status} X\r\n{head}Content-Length: {len(body)}\r\n\r\n".encode() + body


class Host:
    """A listener that gives each connection the next of `answers`, the last one
    again and again, keeps each request's head, and counts the connections."""

    def __init__(self, *answers: Answer, context: ssl.SSLContext | None = None) -> None:
        self.answers = list(answers)
        self.heads: list[str] = []
        self.connections = 0
        self._context = context
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.origin = f"{'https' if context else 'http'}://127.0.0.1:{self.port}"
        self.base = f"{self.origin}/chtypes"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn: socket.socket) -> None:
        try:
            if self._context is not None:
                conn = self._context.wrap_socket(conn, server_side=True)
            with conn:
                head = b""
                while b"\r\n\r\n" not in head:
                    more = conn.recv(65536)
                    if not more:
                        return
                    head += more
                self.heads.append(head.decode("latin-1"))
                answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
                if callable(answer):
                    answer(conn)
                else:
                    conn.sendall(answer)
        except OSError:
            pass  # the client went away

    def close(self) -> None:
        self._listener.close()


@pytest.fixture
def hosts() -> Iterator[Callable[..., Host]]:
    made: list[Host] = []

    def make(*answers: Answer, context: ssl.SSLContext | None = None) -> Host:
        made.append(Host(*answers, context=context))
        return made[-1]

    yield make
    for host in made:
        host.close()


@pytest.fixture(autouse=True)
def no_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("http_proxy", "https_proxy", "no_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


def get(base: str | tuple[str, ...], clock: Clock, *, attempts: int = 3, **policy: object) -> bytes:
    bases = (base,) if isinstance(base, str) else base
    return fetch_from_bases(
        bases,
        "/manifests/26.9",
        mode="tag",
        max_bytes=100_000,
        policy=FetchPolicy(clock=clock, **policy),
        retry=RetryPolicy(attempts=attempts, first_wait_s=4.0, multiplier=2.0),
    ).body


def told(error: BaseException) -> str:
    return "".join(traceback.format_exception(error)) + repr(error) + repr(error.__dict__)


# --- a refused URL reaches nothing -------------------------------------------

_WATCHED = frozenset({"open", "socket.connect", "socket.getaddrinfo", "urllib.Request"})
_seen: list[tuple[str, str]] | None = None


def _watch(event: str, args: tuple) -> None:
    if _seen is not None and event in _WATCHED:
        _seen.append((event, repr(args)))


sys.addaudithook(_watch)


@pytest.fixture
def reached() -> Iterator[list[tuple[str, str]]]:
    global _seen
    _seen = []
    yield _seen
    _seen = None


def _refused(table: str, key: str) -> list:
    rows = [r for r in TABLES[table] if key in r and r[key] is not True]
    assert rows, table
    return [pytest.param(r, id=r["name"]) for r in rows]


@pytest.mark.parametrize("row", _refused("locations", "refused"))
def test_no_part_of_a_refused_location_reaches_a_transport(
    monkeypatch: pytest.MonkeyPatch, reached: list[tuple[str, str]], row: dict
) -> None:
    asked: list[str] = []

    def once(url: str, **_kwargs: object) -> _http.HttpResponse:
        asked.append(url)
        if len(asked) > 1:
            return real(url, **_kwargs)
        return _http.HttpResponse(302, {"Location": row["location"]}, b"", url)

    real = _http._single_request
    monkeypatch.setattr(_http, "_single_request", once)
    # As the table has it: the spaces around a field are gone before this is read.
    monkeypatch.setattr(_transport, "header_values", lambda *_a: [row["location"]])
    del reached[:]
    with pytest.raises(TransportError):
        _http._chain(
            _urls.parse_url(row["from"]), None, accept=None, max_bytes=9, policy=FetchPolicy()
        )
    assert asked == [row["from"]]
    assert [r for r in reached if r[0] != "open" or "passwd" in r[1]] == []


@pytest.mark.parametrize("row", _refused("realms", "allowed"))
def test_no_part_of_a_refused_realm_reaches_a_transport(
    monkeypatch: pytest.MonkeyPatch, reached: list[tuple[str, str]], row: dict
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(_http, "_single_request", lambda url, **_k: asked.append(url))
    origin = _urls.parse_url(row["from"])
    header = f'Bearer realm="{row["realm"]}"'
    resp = _http.HttpResponse(401, {"WWW-Authenticate": header}, b"", row["from"])
    del reached[:]
    token, _unread = _http._anonymous_token(
        _http._Answer(resp, origin, elsewhere=False, left=False), FetchPolicy()
    )
    assert token is None and asked == [] and reached == []


def test_a_file_url_cannot_be_opened_as_a_request(tmp_path: Path) -> None:
    """The opener has http and https, whatever asks it."""
    (tmp_path / "x").write_bytes(b"x")
    with pytest.raises(UnreachableHttpError):
        _http._single_request(f"file://{tmp_path}/x", headers={}, policy=FetchPolicy(), max_bytes=9)


# --- the classes of failure --------------------------------------------------


def _close(conn: socket.socket) -> None:
    conn.shutdown(socket.SHUT_RDWR)


def test_a_connection_closed_before_any_answer_is_asked_for_again(hosts) -> None:
    clock = FakeClock()
    host = hosts(_close, reply(200, b"ok"))
    assert get(host.base, clock) == b"ok"
    assert clock.sleeps == [4.0]


CUT = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
CUT_CHUNKS = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nabc"


@pytest.mark.parametrize(
    ("answer", "kind", "retried"),
    [
        (_close, "reset", True),
        (CUT, "reset", True),
        (CUT_CHUNKS, "reset", True),
        (b"SSH-2.0-" + SECRET.encode() + b"\r\n", "protocol", False),
        (
            b"HTTP/1.1 200 OK\r\nX: a\r" + SECRET.encode() + b": b\r\nContent-Length: 0\r\n\r\n",
            "protocol",
            False,
        ),
        (lambda conn: time.sleep(2), "read-timeout", True),
    ],
    ids=["closed", "cut", "cut-chunks", "not-http", "bare-cr", "silent"],
)
def test_what_a_broken_answer_is(hosts, answer: Answer, kind: str, retried: bool) -> None:
    clock = FakeClock()
    host = hosts(answer)
    with pytest.raises(UnreachableHttpError) as caught:
        get(host.base, clock, idle_timeout_s=0.2)
    assert caught.value.kind == kind
    assert _transport.failure_text(kind) in str(caught.value)
    assert clock.sleeps == ([4.0, 8.0] if retried else [])
    assert len(host.heads) == (3 if retried else 1)
    assert SECRET not in told(caught.value)


def test_a_refused_connection_is_not_asked_for_again() -> None:
    clock = FakeClock()
    free = socket.create_server(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    with pytest.raises(UnreachableHttpError) as caught:
        get(f"http://127.0.0.1:{port}/chtypes", clock)
    assert caught.value.kind == "refused" and clock.sleeps == []


def test_a_connection_not_made_in_time_is_asked_for_again() -> None:
    clock = FakeClock()
    held = [socket.socket()]
    held[0].bind(("127.0.0.1", 0))
    held[0].listen(1)  # macOS takes 0 for its largest queue
    port = held[0].getsockname()[1]
    try:
        while len(held) < 9:  # until its queue is full, and a connection waits
            held.append(socket.socket())
            held[-1].setblocking(False)
            held[-1].connect_ex(("127.0.0.1", port))
            if not select.select([], [held[-1]], [], 0.5)[1]:
                break
        else:
            pytest.fail("the queue of the listener is never full")
        with pytest.raises(UnreachableHttpError) as caught:
            get(f"http://127.0.0.1:{port}/chtypes", clock, connect_timeout_s=0.2)
    finally:
        for sock in held:
            sock.close()
    assert caught.value.kind == "connect-timeout" and clock.sleeps == [4.0, 8.0]


def test_a_failure_with_no_class_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()

    def broken(*_args: object) -> socket.socket:
        raise OSError(5, f"{SECRET} broke")

    monkeypatch.setattr(_transport, "_dial", broken)
    with pytest.raises(UnreachableHttpError) as caught:
        get("http://127.0.0.1:1/chtypes", clock)
    assert caught.value.kind == "other" and SECRET not in told(caught.value)
    assert clock.sleeps == [4.0, 8.0]


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("tls")
    made = subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1", "-addext",
         "subjectAltName=IP:127.0.0.1", "-keyout", path / "all.pem", "-out", path / "cert.pem"],
        capture_output=True,
        check=False,
    )  # fmt: skip
    if made.returncode:
        pytest.skip("SKIPPED: openssl cannot make a certificate here")
    (path / "all.pem").write_bytes(
        (path / "all.pem").read_bytes() + (path / "cert.pem").read_bytes()
    )
    return path


def _tls(certificate: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate / "all.pem")
    return context


def test_a_certificate_that_does_not_verify_is_not_asked_for_again(hosts, certificate) -> None:
    clock = FakeClock()
    with pytest.raises(UnreachableHttpError) as caught:
        get(hosts(reply(200, b"ok"), context=_tls(certificate)).base, clock)
    assert caught.value.kind == "certificate" and clock.sleeps == []


def test_a_certificate_the_system_trusts(hosts, certificate, monkeypatch) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate / "cert.pem"))
    assert get(hosts(reply(200, b"ok"), context=_tls(certificate)).base, FakeClock()) == b"ok"


def test_a_failed_handshake(hosts) -> None:
    """A server that answers a handshake with something else."""
    clock = FakeClock()

    def answer() -> None:
        while True:
            conn, _ = listener.accept()
            with conn:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")

    listener = socket.create_server(("127.0.0.1", 0))
    threading.Thread(target=answer, daemon=True).start()
    with pytest.raises(UnreachableHttpError) as caught:
        get(f"https://127.0.0.1:{listener.getsockname()[1]}/chtypes", clock)
    assert caught.value.kind == "tls"
    assert clock.sleeps == []


# --- a proxy, and a credential -------------------------------------------------


def test_a_proxy_that_refuses_is_the_proxys_failure(hosts, monkeypatch) -> None:
    clock = FakeClock()
    proxy = hosts(reply(407))
    monkeypatch.setenv("https_proxy", f"http://{SECRET}:{SECRET}@127.0.0.1:{proxy.port}")
    with pytest.raises(UnreachableHttpError) as caught:
        get("https://registry.test/chtypes", clock)
    assert proxy.heads[0].startswith("CONNECT registry.test:443 ")
    assert caught.value.kind == "proxy" and SECRET not in told(caught.value)
    assert clock.sleeps == [4.0, 8.0]


@pytest.mark.parametrize("setting", [f"http://[{SECRET}", f"socks9://{SECRET}@x"])
def test_a_proxy_setting_that_cannot_be_used_is_not_printed(monkeypatch, setting: str) -> None:
    monkeypatch.setenv("http_proxy", setting)
    with pytest.raises(UnreachableHttpError) as caught:
        get("http://registry.test/chtypes", FakeClock(), attempts=1)
    assert SECRET not in told(caught.value)


def test_a_credential_over_http_goes_through_no_proxy(hosts, monkeypatch) -> None:
    _resolver(monkeypatch, FakeClock(), 0)
    proxy, host = hosts(reply(200, b"proxied")), hosts(reply(200, b"direct"))
    base = f"http://registry.test:{host.port}/chtypes"
    monkeypatch.setenv("http_proxy", proxy.origin)
    assert get(base, FakeClock()) == b"proxied"
    assert get(base, FakeClock(), token=SECRET) == b"direct"
    assert SECRET not in "".join(proxy.heads)
    assert f"Authorization: Bearer {SECRET}" in host.heads[0]


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("asked", ["a base", "a redirect's target", "a realm"])
def test_loopback_is_never_asked_through_a_proxy(
    hosts, monkeypatch, certificate, scheme: str, asked: str
) -> None:
    """Whatever NO_PROXY says, and with no credential in the request."""
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate / "cert.pem"))
    context = _tls(certificate) if scheme == "https" else None
    proxy = hosts(reply(502))
    for name in ("http_proxy", "https_proxy"):
        monkeypatch.setenv(name, proxy.origin)
    monkeypatch.setenv("no_proxy", "registry.test")
    if asked == "a realm":
        realm = hosts(reply(200, b'{"token":"t"}'), context=context)
        challenge = f'Bearer realm="{realm.origin}/token"'
        host = hosts(reply(401, WWW_Authenticate=challenge), reply(200, b"ok"), context=context)
    else:
        host = hosts(reply(200, b"ok"), context=context)
    base = host.base
    if asked == "a redirect's target":
        base = hosts(reply(302, Location=f"{host.origin}/x"), context=context).base
    assert get(base, FakeClock()) == b"ok"
    assert proxy.connections == 0


def _never(conn: socket.socket) -> None:
    conn.settimeout(20)
    while conn.recv(65536):
        pass


def _opens_and_says_nothing(conn: socket.socket) -> None:
    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    _never(conn)


def _drips(conn: socket.socket) -> None:
    """An answer to `CONNECT` that goes on, one byte at a time, for twenty seconds."""
    conn.sendall(b"HTTP/1.1 200 X\r\nX: ")
    for _ in range(400):
        conn.sendall(b"x")
        time.sleep(0.05)


SILENT_PROXIES = {
    "opens a tunnel and says nothing": _opens_and_says_nothing,
    "never answers": _never,
    "answers a byte at a time": _drips,
}


@pytest.mark.parametrize("proxy", SILENT_PROXIES.values(), ids=SILENT_PROXIES)
@pytest.mark.parametrize("limit", ["the connect limit", "a deadline"])
def test_a_proxy_that_goes_silent_ends_the_request(hosts, monkeypatch, proxy, limit: str) -> None:
    monkeypatch.setenv("https_proxy", hosts(proxy).origin)
    start = time.monotonic()
    limits: dict = (
        {"connect_timeout_s": 0.4}
        if limit == "the connect limit"
        else {"deadline": start + 0.4, "connect_timeout_s": 30.0}
    )
    with pytest.raises(UnreachableHttpError) as caught:
        get("https://registry.test/chtypes", FakeClock(), attempts=1, idle_timeout_s=30.0, **limits)
    assert 0.3 < time.monotonic() - start < 5
    if limit == "a deadline":
        assert ": no answer came before the deadline)" in str(caught.value)
    else:
        assert caught.value.kind == "proxy"


# --- the anonymous token -------------------------------------------------------


def _challenged(hosts, *token_answers: Answer, **fields: str) -> tuple[Host, Host]:
    realm = hosts(*token_answers)
    challenge = f'Bearer realm="{realm.origin}/token",service="s"'
    registry = hosts(
        reply(401, WWW_Authenticate=fields.get("challenge", challenge)), reply(200, b"ok")
    )
    return registry, realm


def test_a_token_answer_over_its_limit_is_no_token(hosts) -> None:
    body = json.dumps({"token": "a", "pad": "x" * C.BUNDLE_MAX_BYTES}).encode()
    registry, realm = _challenged(hosts, reply(200, body))
    policy = FetchPolicy(clock=FakeClock())
    with pytest.raises(UnauthorizedHttpError) as caught:
        fetch_from_bases((registry.base,), "/x", mode="tag", policy=policy, retry=RetryPolicy())
    assert (len(registry.heads), len(realm.heads)) == (1, 1)
    assert str(caught.value).endswith("; the token server's answer could not be read")
    assert policy.call.warnings == [
        f"chtypes: the token server at {realm.origin} sent an answer that could not be read; "
        "the request goes on without a token"
    ]


def test_a_second_challenge_is_not_answered(hosts) -> None:
    realm = hosts(reply(200, json.dumps({"token": SECRET}).encode()))
    registry = hosts(reply(401, WWW_Authenticate=f'Bearer realm="{realm.origin}/t"'))
    with pytest.raises(UnauthorizedHttpError) as caught:
        get(registry.base, FakeClock())
    assert (len(registry.heads), len(realm.heads)) == (2, 1)
    assert f"Authorization: Bearer {SECRET}" in registry.heads[1]
    assert SECRET not in told(caught.value)


def test_a_challenge_that_cannot_be_read_asks_for_no_token(hosts) -> None:
    registry, realm = _challenged(hosts, reply(200, b'{"token":"a"}'), challenge='Bearer realm="x')
    with pytest.raises(UnauthorizedHttpError, match="; the login challenge could not be read$"):
        get(registry.base, FakeClock())
    assert (len(registry.heads), len(realm.heads)) == (1, 0)


# --- a 410 of another origin -----------------------------------------------------


def test_a_410_of_another_origin_is_not_read(hosts) -> None:
    """Its body never comes, and nothing waits for it."""

    def answer(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 410 Gone\r\nContent-Length: 100\r\n\r\n")
        time.sleep(3)

    first = hosts(reply(302, Location=f"{hosts(answer).origin}/x"))
    start = time.monotonic()
    with pytest.raises(UnreachableHttpError, match="unexpected status 410"):
        get(first.base, FakeClock())
    assert time.monotonic() - start < 2


# --- a host that does not resolve ------------------------------------------------


def _resolver(monkeypatch, clock: FakeClock, failures: int, cost: float = 0.0) -> list[str]:
    asked: list[str] = []
    real = _transport._getaddrinfo

    def resolve(host: str, port: int, *rest: object) -> list:
        if not host.endswith(".test"):
            return real(host, port, *rest)
        asked.append(host)
        clock.time += cost
        if len(asked) <= failures:
            raise socket.gaierror(-2, f"{SECRET}: unknown")
        return real("127.0.0.1", port, *rest)

    monkeypatch.setattr(_transport, "_getaddrinfo", resolve)
    return asked


def test_a_host_that_resolves_on_the_third_try(hosts, monkeypatch) -> None:
    clock = FakeClock()
    asked = _resolver(monkeypatch, clock, 2)
    host = hosts(reply(200, b"ok"))
    assert get(f"http://registry.test:{host.port}/chtypes", clock) == b"ok"
    assert clock.sleeps == [1.0, 1.0] and len(asked) == 3


def test_a_host_that_never_resolves(monkeypatch) -> None:
    clock = FakeClock()
    asked = _resolver(monkeypatch, clock, 99)
    with pytest.raises(UnreachableHttpError) as caught:
        get("http://registry.test:1/chtypes", clock)
    assert caught.value.kind == "dns" and "registry.test" in str(caught.value)
    assert SECRET not in told(caught.value)
    assert clock.sleeps == [1.0] * 5 and len(asked) == 6


def test_the_time_for_a_host_that_does_not_resolve_is_the_whole_calls(monkeypatch) -> None:
    clock = FakeClock()
    asked = _resolver(monkeypatch, clock, 99)
    policy = FetchPolicy(clock=clock)
    for _ in range(3):
        with pytest.raises(UnreachableHttpError):
            fetch_from_bases(
                ("http://registry.test:1/chtypes",),
                "/x",
                mode="tag",
                policy=policy,
                retry=RetryPolicy(),
            )
    assert clock.sleeps == [1.0] * 5 and len(asked) == 6 + 1 + 1


def test_a_slow_lookup_counts_in_the_time(monkeypatch) -> None:
    clock = FakeClock()
    asked = _resolver(monkeypatch, clock, 99, cost=2.0)
    with pytest.raises(UnreachableHttpError):
        get("http://registry.test:1/chtypes", clock)
    # Failed at 0; waits to 1 and asks to 3; waits to 4 and asks to 6: over 5.
    assert clock.sleeps == [1.0, 1.0] and len(asked) == 3


def test_another_base_is_asked_before_the_host_is_asked_for_again(hosts, monkeypatch) -> None:
    clock = FakeClock()
    asked = _resolver(monkeypatch, clock, 99)
    host = hosts(reply(200, b"ok"))
    assert get(("http://registry.test:1/chtypes", host.base), clock) == b"ok"
    assert clock.sleeps == [] and len(asked) == 1


def test_a_base_that_answered_ends_the_search(hosts, monkeypatch) -> None:
    clock = FakeClock()
    asked = _resolver(monkeypatch, clock, 99)
    with pytest.raises((NotFoundHttpError, UnreachableHttpError)):
        get((hosts(reply(404)).base, "http://registry.test:1/chtypes"), clock)
    assert clock.sleeps == [] and len(asked) == 1


# --- slow answers, files ---------------------------------------------------------


def test_the_body_of_a_server_error_is_not_read(hosts) -> None:
    def answer(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 503 X\r\nContent-Length: 1000000\r\n\r\nx")
        time.sleep(3)

    start = time.monotonic()
    with pytest.raises(UnreachableHttpError, match="returned 503 after 2 attempts"):
        get(hosts(answer).base, FakeClock(), attempts=2)
    assert time.monotonic() - start < 2


def test_a_deadline_that_passes_during_a_token_exchange_is_the_deadline(hosts) -> None:
    """And not the 401, which a token could still have answered."""
    registry, realm = _challenged(hosts, lambda _conn: time.sleep(3))
    start = time.monotonic()
    with pytest.raises(UnreachableHttpError) as caught:
        get(registry.base, FakeClock(), deadline=start + 0.4)
    assert time.monotonic() - start < 2 and len(realm.heads) == 1
    assert "(no answer came before the deadline)" in str(caught.value)


class _Switch:
    """Answers `101 Switching Protocols` and leaves the connection open. `closed` has
    an item for each one that the client closed."""

    def __init__(self) -> None:
        self.closed: list[bool] = []

    def __call__(self, conn: socket.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: x\r\n\r\nxx"
        )
        conn.settimeout(3)
        try:
            closed = conn.recv(1) == b""
        except ConnectionError:  # closed with the two bytes unread
            closed = True
        self.closed.append(closed)

    def is_left(self, times: int = 1) -> bool:
        """Whether the client left that many connections, while its process lives."""
        end = time.monotonic() + 1
        while len(self.closed) < times and time.monotonic() < end:
            time.sleep(0.01)
        return self.closed == [True] * times


def test_a_switch_of_protocols_is_an_unexpected_status(hosts) -> None:
    switch = _Switch()
    first, second = hosts(switch), hosts(reply(200, b"ok"))
    with pytest.raises(UnreachableHttpError) as caught:
        get(first.base, FakeClock())
    url = f"{first.origin}/v2/chtypes/manifests/26.9"
    assert f"({url} returned unexpected status 101)" in str(caught.value)
    assert get((first.base, second.base), FakeClock()) == b"ok"
    assert switch.is_left(2) and len(first.heads) == 2


def test_a_switch_of_protocols_after_a_redirect(hosts) -> None:
    switch = _Switch()
    target = hosts(switch)
    with pytest.raises(UnreachableHttpError, match="returned unexpected status 101"):
        get(hosts(reply(302, Location=f"{target.origin}/x")).base, FakeClock())
    assert switch.is_left() and len(target.heads) == 1


def test_a_switch_of_protocols_from_a_realm_is_no_token(hosts) -> None:
    switch = _Switch()
    registry, realm = _challenged(hosts, switch)
    with pytest.raises(UnauthorizedHttpError, match="returned 401$"):
        get(registry.base, FakeClock())
    assert switch.is_left() and (len(registry.heads), len(realm.heads)) == (1, 1)


@pytest.mark.parametrize("call", ["ensure", "resolve", "fetch_signed"])
def test_a_call_ends_at_a_switch_of_protocols(hosts, tmp_path: Path, call: str) -> None:
    switch = _Switch()
    opts = Options(bases=(hosts(switch).base,), cache_dir=tmp_path, platform="linux-arm64")
    start = time.monotonic()
    with pytest.raises(SourceUnreachableError, match="returned unexpected status 101"):
        if call == "ensure":
            ensure(Request("26.9"), opts)
        elif call == "resolve":
            resolve(Request("26.9"), opts)
        else:
            fetch_signed("", "sha256:" + "0" * 64, C.PREDICATE_TYPE_ARTIFACT, opts)
    assert switch.is_left() and time.monotonic() - start < 2


def test_a_slow_answer_that_keeps_moving_is_read_to_its_end(hosts) -> None:
    def drip(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n")
        for _ in range(12):
            time.sleep(0.05)
            conn.sendall(b"x")

    start = time.monotonic()
    body = get(hosts(drip).base, FakeClock(), idle_timeout_s=0.3, connect_timeout_s=0.3)
    assert body == b"x" * 12 and time.monotonic() - start > 0.5


def test_what_a_file_base_answers(tmp_path: Path) -> None:
    clock = FakeClock()
    (tmp_path / "manifests").mkdir()
    with pytest.raises(NotFoundHttpError):
        get(f"file://{tmp_path}", clock)
    path = tmp_path / "manifests" / "26.9"
    path.write_bytes(b"x")
    path.chmod(0)
    try:
        with pytest.raises(ForbiddenHttpError):
            get(f"file://{tmp_path}", clock)
    finally:
        path.chmod(0o600)
    assert get(f"file://{tmp_path}", clock) == b"x" and clock.sleeps == []


def test_a_credential_in_a_base_or_a_header_is_in_no_error(tmp_path: Path) -> None:
    for kwargs in (
        {"bases": (f"http://{SECRET}:{SECRET}@127.0.0.1:1/x",)},
        {"bases": ("http://127.0.0.1:1/x",), "token": f"{SECRET}\r\nX: y"},
        {"bases": ("http://registry.test/x",), "token": SECRET},
    ):
        opts = Options(cache_dir=tmp_path, system_dirs=(), platform="linux-arm64", **kwargs)
        with pytest.raises(Exception) as caught:  # noqa: PT011
            ensure(Request("26.8"), opts)
        assert getattr(caught.value, "code", "") == "CHTYPES_SOURCE_INCOMPATIBLE"
        assert SECRET not in told(caught.value)
        assert not any(tmp_path.iterdir())


@pytest.mark.parametrize("call", ["ensure", "resolve", "fetch_signed", "tags"])
def test_an_error_leads_to_no_error_of_the_transport(tmp_path: Path, call: str) -> None:
    opts = Options(
        bases=("http://127.0.0.1:1/x",),
        cache_dir=tmp_path,
        system_dirs=(),
        platform="linux-arm64",
        retry=RetryPolicy(attempts=1),
    )
    calls = {
        "ensure": lambda: ensure(Request("26.8"), opts),
        "resolve": lambda: resolve(Request("26.8"), opts),
        "fetch_signed": lambda: fetch_signed(
            "", "sha256:" + "0" * 64, C.PREDICATE_TYPE_FIXTURES, opts
        ),
        "tags": lambda: _published_tags(opts),
    }
    with pytest.raises(SourceUnreachableError) as caught:
        calls[call]()
    assert caught.value.__cause__ is None and caught.value.__context__ is None
