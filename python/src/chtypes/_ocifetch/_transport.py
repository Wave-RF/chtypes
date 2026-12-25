"""One request on the wire, and what its failure means (docs/guides/fetch-v1.md
§7, and §8, "What an error may print").

`urllib.request` makes the request, through `HTTPS_PROXY`/`NO_PROXY` and the
system's certificates, with nothing registered but http and https: it follows no
redirect, reads no `Location` and opens no other scheme. Its connection is this
module's own, so that each limit is kept where it applies and a failure has one
class. The HTTP stack's own error is read here for its class and dropped: it can
hold a URL with its query, a proxy's address or a line the server sent.
"""

from __future__ import annotations

import http.client
import io
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TypeVar

from chtypes._ocifetch import _constants as C

__all__ = [
    "DeadlinePassed",
    "Limits",
    "ProxyOverTLSError",
    "TransportFailure",
    "exchange",
    "failure_text",
    "header_values",
    "is_retried",
]

# What a message says of each class.
_TEXTS = {
    "dns": "the host could not be resolved",
    "refused": "the connection was refused",
    "connect-timeout": "no connection was made in time",
    "tls": "the TLS handshake failed",
    "certificate": "the server's certificate does not verify",
    "read-timeout": "the answer did not arrive in time",
    "reset": "the connection was closed before the answer was complete",
    "protocol": "the answer is not HTTP",
    "proxy": "the proxy refused the request or could not be reached",
    "other": "the request failed",
}

# A class without a text here, or a text without a class, stops the import.
assert set(_TEXTS) == {*C.RETRIED_TRANSPORT_CLASSES, *C.NOT_RETRIED_TRANSPORT_CLASSES}


def failure_text(kind: str) -> str:
    return _TEXTS[kind]


def is_retried(kind: str) -> bool:
    """Whether a failure of this class is asked for again on the same base by the
    retry table. A host that does not resolve has a rule of its own
    (`_http._over_bases`)."""
    return kind != "dns" and kind in C.RETRIED_TRANSPORT_CLASSES


class TransportFailure(Exception):
    """A request that got no whole answer. `kind` is its class, one of §7's."""

    def __init__(self, kind: str) -> None:
        super().__init__(_TEXTS[kind])
        self.kind = kind


class DeadlinePassed(Exception):
    """The deadline the request was made under has passed."""


class ProxyOverTLSError(Exception):
    """The proxy that applies to the request has an `https://` address. Its text names
    the variable and nothing of its value."""

    def __init__(self, variable: str) -> None:
        super().__init__(
            f"{variable} names an https:// proxy, which Python cannot use yet: "
            f"write http:// if the proxy speaks plain HTTP"
        )
        self.variable = variable


@dataclass(frozen=True)
class Limits:
    """The two limits of one request, in seconds, each for one step: making a
    connection to one address, having a proxy's whole answer to the request for a
    tunnel, or finishing the TLS handshake; and waiting for the next bytes. `deadline`,
    a `time.monotonic()` time, bounds the whole of it when there is one."""

    connect_s: float
    idle_s: float
    deadline: float | None = None

    def left(self, limit: float) -> float:
        """`limit`, or what is left until the deadline when that is less."""
        if self.deadline is None:
            return limit
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise DeadlinePassed
        return min(limit, remaining)


# Tests replace this to answer for a name.
_getaddrinfo = socket.getaddrinfo


def _lookup(host: str, port: int, limits: Limits) -> list:
    """The host's addresses. The system's resolver takes no limit, so under a
    deadline it runs in a thread that is left behind when the deadline passes."""

    def ask() -> list:
        return _getaddrinfo(host, port, 0, socket.SOCK_STREAM)

    if limits.deadline is None:
        return ask()
    answer: list = []
    done = threading.Event()

    def run() -> None:
        try:
            answer.append(ask())
        except (OSError, UnicodeError):
            pass
        finally:
            done.set()

    threading.Thread(target=run, name="chtypes lookup", daemon=True).start()
    if not done.wait(limits.left(limits.connect_s)):
        limits.left(limits.connect_s)
        raise TransportFailure("dns")
    return answer[0] if answer else []


def _dial(host: str, port: int, limits: Limits) -> socket.socket:
    """A connection to the first address of `host` that answers."""
    try:
        addresses = _lookup(host, port, limits)
    except (OSError, UnicodeError):  # a label too long to look up is a UnicodeError
        addresses = []
    except RuntimeError:  # no thread for the lookup
        raise TransportFailure("other") from None
    if not addresses:
        raise TransportFailure("dns")
    kinds = []
    for family, type_, proto, _name, address in addresses:
        sock = None
        try:
            sock = socket.socket(family, type_, proto)
            sock.settimeout(limits.left(limits.connect_s))
            sock.connect(address)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        except TimeoutError:
            kinds.append("connect-timeout")
        except ConnectionRefusedError:
            kinds.append("refused")
        except OSError:
            kinds.append("other")
        except BaseException:
            if sock is not None:
                sock.close()
            raise
        if sock is not None:
            sock.close()
    limits.left(limits.connect_s)
    # Refused is what every address did, or it is not what is said of the host.
    raise TransportFailure(next((k for k in reversed(kinds) if k != "refused"), "refused"))


class _Reader(io.RawIOBase):
    """A socket's bytes, each read under the limits. It keeps an answer's head, so
    that a carriage return alone, which the standard library takes for the end of a
    line, is seen."""

    def __init__(self, sock: socket.socket, limits: Limits) -> None:
        super().__init__()
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)
        self._limits = limits

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int | None:  # noqa: ANN001
        self._sock.settimeout(self._limits.left(self._limits.idle_s))
        return self._raw.readinto(buffer)

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _Head(io.BufferedReader):
    """The buffered answer: `readline` is what the standard library reads a status
    line and header fields with."""

    def readline(self, limit: int | None = -1) -> bytes:
        line = super().readline(-1 if limit is None else limit)
        if b"\r" in line.removesuffix(b"\r\n").removesuffix(b"\n"):
            raise http.client.HTTPException
        return line


class _Source:
    """What `HTTPResponse` takes for its socket."""

    def __init__(self, sock: socket.socket, limits: Limits) -> None:
        self._sock, self._limits = sock, limits

    def makefile(self, _mode: str) -> io.BufferedReader:
        return _Head(_Reader(self._sock, self._limits))


@dataclass
class _Progress:
    """How far one request got."""

    proxied: bool = False
    connected: bool = False


class _Connection(http.client.HTTPConnection):
    def __init__(
        self,
        host: str,
        *,
        limits: Limits,
        progress: _Progress,
        context: ssl.SSLContext | None,
        timeout: object = None,
    ) -> None:
        self.default_port = 443 if context is not None else 80
        super().__init__(host)
        self._limits, self._progress, self._context = limits, progress, context
        self.response_class = self._response

    def _response(self, sock: socket.socket, **kwargs: object) -> http.client.HTTPResponse:
        return http.client.HTTPResponse(_Source(sock, self._limits), **kwargs)

    def connect(self) -> None:
        self.sock = _dial(self.host, self.port, self._limits)
        if self._tunnel_host:
            self._make_tunnel()
        if self._context is not None:
            self._handshake(self._context, self._tunnel_host or self.host)
        self._progress.connected = True
        self.sock.settimeout(self._limits.left(self._limits.idle_s))

    def _make_tunnel(self) -> None:
        """Ask the proxy for a tunnel. Its whole answer has one limit, a connection's."""
        limits = self._limits
        wait = limits.left(limits.connect_s)
        self._limits = replace(limits, idle_s=wait, deadline=time.monotonic() + wait)
        try:
            self.sock.settimeout(wait)
            self._tunnel()
            return
        except (DeadlinePassed, TimeoutError):
            pass
        finally:
            self._limits = limits
        limits.left(limits.connect_s)
        raise TransportFailure("connect-timeout")

    def _handshake(self, context: ssl.SSLContext, host: str) -> None:
        self.sock.settimeout(self._limits.left(self._limits.connect_s))
        try:
            self.sock = context.wrap_socket(self.sock, server_hostname=host)
        except ssl.SSLCertVerificationError:
            kind = "certificate"
        except TimeoutError:
            kind = "connect-timeout"
        except (ssl.SSLEOFError, ConnectionError):
            kind = "reset"
        except (ssl.SSLError, ValueError):  # a name no certificate has is a ValueError
            kind = "tls"
        except OSError:
            kind = "other"
        else:
            return
        raise TransportFailure(kind)


class _Handler(urllib.request.AbstractHTTPHandler):
    """http and https over `_Connection`."""

    def __init__(self, limits: Limits, progress: _Progress) -> None:
        super().__init__()
        self._limits, self._progress = limits, progress

    def _ask(self, req: urllib.request.Request, context: ssl.SSLContext | None):  # noqa: ANN202
        def connection(host: str, **kwargs: object) -> _Connection:
            return _Connection(
                host, limits=self._limits, progress=self._progress, context=context, **kwargs
            )

        return self.do_open(connection, req)

    def http_open(self, req: urllib.request.Request):  # noqa: ANN201
        self._progress.proxied = req.has_proxy()  # an http request, sent whole
        return self._ask(req, None)

    def https_open(self, req: urllib.request.Request):  # noqa: ANN201
        self._progress.proxied = req.has_proxy() or bool(req._tunnel_host)
        return self._ask(req, _ssl_context())

    http_request = urllib.request.AbstractHTTPHandler.do_request_
    https_request = urllib.request.AbstractHTTPHandler.do_request_


# A proxy's address with the scheme https, as a user may write it: in any case, with
# or without the slashes, and with a blank or a quotation mark before it.
_HTTPS_ADDRESS = re.compile(r"[\W_]*https:", re.IGNORECASE)


def _variable_of(kind: str) -> str:
    """The variable that names the proxy for this scheme. `urllib` lets the one in small
    letters win."""
    name = f"{kind}_proxy"
    if os.environ.get(name):
        return name
    return next((n for n, v in os.environ.items() if v and n.lower() == name), name.upper())


def _refuse_proxy_over_tls(request: urllib.request.Request) -> None:
    """Refuse the request when the proxy that applies to it has an `https://` address.
    The refusal names the variable and nothing of its value."""
    proxy = urllib.request.getproxies().get(request.type, "")
    if _HTTPS_ADDRESS.match(proxy) and not urllib.request.proxy_bypass(request.host):
        raise ProxyOverTLSError(_variable_of(request.type))


class _Proxy(urllib.request.ProxyHandler):
    """`HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY`, as `urllib` reads them."""

    def proxy_open(self, req, proxy, type):  # noqa: ANN001, ANN201, A002
        try:
            return super().proxy_open(req, proxy, type)
        except ValueError:  # its text holds the setting, a password included
            pass
        raise TransportFailure("proxy")


# Well-known Linux CA bundle locations, tried only when ssl's own default
# verify paths resolve to nothing AND neither SSL_CERT_FILE nor
# SSL_CERT_DIR is set. python-build-standalone's OpenSSL (what `uv` installs
# on Linux) may ship with no compiled-in default path at all.
_LINUX_CA_BUNDLE_FALLBACKS = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch
    "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL, Fedora, CentOS, Amazon Linux
    "/etc/ssl/cert.pem",  # Alpine, FreeBSD, some musl builds
)


def _ssl_context() -> ssl.SSLContext:
    try:
        ctx = ssl.create_default_context()
        paths = ssl.get_default_verify_paths()
        has_cafile = bool(paths.cafile) and os.path.exists(paths.cafile)
        has_capath = bool(paths.capath) and os.path.isdir(paths.capath)
        env_override = os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")
        if not has_cafile and not has_capath and not env_override:
            for candidate in _LINUX_CA_BUNDLE_FALLBACKS:
                if os.path.exists(candidate):
                    ctx.load_verify_locations(cafile=candidate)
                    break
        return ctx
    except (OSError, ValueError):  # the machine's certificates cannot be read
        pass
    raise TransportFailure("certificate")


def _opener(limits: Limits, progress: _Progress, *, direct: bool) -> urllib.request.OpenerDirector:
    """An opener with a proxy, http and https, and nothing else: no redirect is
    followed, no status is an exception, and no other scheme can be opened. `direct`
    leaves the proxy out."""
    opener = urllib.request.OpenerDirector()
    if not direct:
        opener.add_handler(_Proxy())
    opener.add_handler(_Handler(limits, progress))
    return opener


def _kind_of(exc: BaseException, progress: _Progress) -> str:
    if isinstance(exc, TransportFailure):
        kind = exc.kind
    elif isinstance(exc, TimeoutError):
        kind = "read-timeout"
    elif isinstance(exc, (http.client.IncompleteRead, ConnectionError, ssl.SSLEOFError)):
        # `RemoteDisconnected`, no answer at all, is a ConnectionResetError too.
        kind = "reset"
    elif isinstance(exc, (http.client.HTTPException, ValueError)) and not isinstance(exc, OSError):
        kind = "protocol"
    else:
        kind = "other"
    # A certificate that does not verify is not the proxy's refusal, and is not asked for
    # again.
    if progress.proxied and not progress.connected and kind != "certificate":
        return "proxy"
    return kind


_Read = TypeVar("_Read")


def exchange(
    url: str,
    headers: Mapping[str, str],
    limits: Limits,
    read: Callable[[http.client.HTTPResponse], _Read],
    *,
    direct: bool,
) -> _Read:
    """Make one request and give what `read` makes of its answer, whatever the
    status, its body still unread. A failure to ask, and one while `read` reads the
    body, is a `TransportFailure`, or `DeadlinePassed`; neither chains anything.
    Whatever else `read` raises goes through. A proxy that is not used
    (`ProxyOverTLSError`) is refused here, before anything is connected to: every
    request of this package is made by this function.

    `direct` sends it to its host itself and never through a proxy
    (`_urls.goes_direct`)."""
    progress = _Progress()
    failure: Exception
    try:
        request = urllib.request.Request(url, method="GET", headers=dict(headers))
        if not direct:
            _refuse_proxy_over_tls(request)
        resp = _opener(limits, progress, direct=direct).open(request)
        if resp is None:  # a proxy of a kind that urllib does not speak to
            raise TransportFailure("proxy")
        with resp:
            return read(resp)
    except DeadlinePassed:
        failure = DeadlinePassed()
    except ProxyOverTLSError as exc:
        failure = ProxyOverTLSError(exc.variable)
    except (TransportFailure, OSError, http.client.HTTPException, ValueError) as exc:
        cause: BaseException = exc
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
            cause = exc.reason
        if limits.deadline is not None and time.monotonic() >= limits.deadline:
            failure = DeadlinePassed()
        else:
            failure = TransportFailure(_kind_of(cause, progress))
        del cause
    raise failure


def header_values(headers: Mapping[str, str], name: str) -> list[str]:
    """Every field of that name, in order, without case; one folded over several
    lines is joined with a space."""
    return [
        re.sub(r"\r?\n[ \t]+", " ", str(value)).strip(" \t")
        for key, value in headers.items()
        if key.lower() == name
    ]
