#!/usr/bin/env python3
r"""scripts/fetch-v1/server.py — the scripted HTTP server every binding's
conformance runner starts once per test run (plan §3.3, docs/guides/
fetch-v1.md §10). Python stdlib only.

    scripts/fetch-v1/server.py --fixtures <dir> --port 0
        starts the server; prints exactly one line to stdout:
            LISTENING <port> <port2>
        <port> is the primary origin every case's `{base}` expands against
        (`http://127.0.0.1:<port>/v2/s-<case-id>/chtypes/v1`); <port2> is a
        second origin, used only by cross-origin-redirect cases
        (second_origin_routes in an http-script). A third origin speaks
        https (secure_origin_routes), under a certificate this run made for
        itself with the `openssl` command: `GET /_secure` on the primary
        origin answers {"origin": "https://127.0.0.1:<port>", "ca": "<PEM>"},
        or a 503 saying why there is none. No key outlives the start of the
        server, and none is in the repository. The server then runs
        until killed (SIGTERM/SIGINT), or until stdin closes — the
        conformance runner's own process lifetime owns it.

    scripts/fetch-v1/server.py --selftest
        starts a real server on loopback, drives it with urllib.request
        (never a mocked transport), and proves: a tree is served verbatim
        over HTTP; a scripted 503-then-success sequence is consumed in
        order and the request log shows both attempts; `close` resets the
        connection with no response; `truncate` declares a body's full
        Content-Length, sends only its first N bytes and closes (the client
        sees fewer bytes than declared, or a read error); `truncate` with
        `chunked` sends Transfer-Encoding: chunked, no Content-Length, one
        complete chunk and no terminating zero-length chunk (the client's
        read fails with IncompleteRead); `slow` sends a whole, correct
        answer one byte at a time, from its head or from its body;
        `not_http` sends a line that is no HTTP response; a cross-origin redirect is followed
        to the second origin; and the request log at `/_log/s-<id>` is
        per-case (two different case ids never see each other's requests);
        and a request whose User-Agent is not `chtypes-<binding>/<version>`
        (urllib's default, or none) is answered 400 while a conforming one
        is served, and the log records the agent either way; and a scripted
        status with a `body` (a retired repository's 410 and its error
        document) is sent with exactly those bytes, and one without a body
        with none; and a closed gate (GATES below) logs and parks a case's
        request, serves every other case meanwhile, reports it parked, and
        releases it when opened, after which requests pass straight through
        and a parked count that is never reached answers 504; and for each of
        the two cases about sending the download token, the first origin
        answers 401 to any of its requests, a manifest or not, that carries
        no token, another token or the bare value, and serves one that
        carries exactly the token, while the second origin asks for none; and
        the https origin serves a client that trusts the test CA and no other,
        from its own routes, under its own label in the log, with
        `{secure-origin}` substituted; and a `raw_head` is sent as it is; and
        a case's stand-in proxy (PROXIES below) carries a request over TLS and
        in the clear, counts each connection with its first bytes, refuses
        the wrong credentials, and does not count its own look at the port.
        Exits nonzero and prints which assertion failed, same discipline
        as every other --selftest in this repository.

ROUTING. A request path is always `/v2/s-<case-id>/<repository-relative
path>`, e.g. `/v2/s-line-ok/chtypes/v1/manifests/26.8` — `s-<case-id>`
functions as the "repository segment" for routing purposes, immediately
after the OCI distribution API's own fixed `/v2/` prefix (the same
position a real repository name occupies; this is why a `{base}` for the
http transport is `http://host:port/s-<case-id>/chtypes/v1`: a conformant
OCI client always splices its own `/v2/` in right after the scheme and
authority, never inside a configured base string — `default_bases` in
spec/fetch-v1/constants.json has no `/v2/` in it either, for the same
reason). The server:

  1. requires the path to start with `/v2/s-`, else 404;
  2. reads the case id up to the next `/`;
  3. looks up that case in cases.json for its `tree`;
  4. if an http/<case-id>.json script exists, matches (method, exact path)
     against its `routes` (primary origin), `second_origin_routes`
     (second origin) or `secure_origin_routes` (https); a route with an
     `authorization` answers only a request with exactly that header.
     It consumes one scripted response per request in order
     (a HEAD reads the GET route's next response without consuming
     it, so only a GET moves the script along) — the script's own `path` field is the FULL `/v2/...` path
     (without the `s-<case-id>` segment), e.g. `/v2/chtypes/v1/manifests/
     26.12`, which is what `path[len("/v2/s-"+case_id):]` reconstructs to
     with `/v2` added back;
  5. otherwise (or once a script's responses list is exhausted, which
     re-serves its last entry per the schema) serves the path directly
     from `tests/fixtures/fetch-v1/trees/<tree>/v2/<repository-relative
     path>` as a static file, 404 if absent.

REFERRERS FILTER. `GET .../referrers/<digest>?artifactType=<t>` is answered
as the real host does (form-decoded query, so an unencoded `+` in a media
type matches nothing; `OCI-Filters-Applied: artifactType` when filtered).

USER-AGENT. A request under `/v2/s-<case-id>/` whose `User-Agent` does not
match `^chtypes-(go|python|ts|rust)/[0-9A-Za-z.+-]+$` is logged and then
answered 400, before any routing, scripting or tree lookup.

Every request (method, path, user_agent, headers, origin) is appended to that
case id's own log, readable at `GET /_log/s-<case-id>` as a JSON array —
never reset except by restarting the server, so a whole conformance run's
request counts are inspectable after the fact.

SPECIAL-CASED SCRIPTS. The http-script schema (spec/fetch-v1/schema/
http-script.schema.json, frozen by lane 0A) can make a route
conditional on one exact Authorization header, and on nothing else of a
REQUEST, so these cases need bespoke server logic rather than a purely
declarative response sequence:

  - "anon-token-flow": the manifest route's first response is always the
    scripted 401 + WWW-Authenticate; its SECOND response is served only
    once this server has seen a `GET .../token` request AND the manifest
    retry carries `Authorization: Bearer <the exact token this server
    issued>` — a wrong or missing header gets another 401, not the
    scripted from_tree, so the retry loop never terminates and the case
    genuinely fails if the token dance is wrong. `GET .../token` returns
    `{"token": "<opaque>"}`.
  - "download-token-sent" and "redirect-cross-origin-drops-auth": every
    request to the first origin (a tag list, a manifest, a referrers list, a
    blob) gets a 401 unless it carries `Authorization: Bearer <the
    CHTYPES_DOWNLOAD_TOKEN value of the case's own env map in cases.json>`:
    the token goes to the configured base host on every request
    (docs/guides/fetch-v1.md §2), and neither case has a request that goes
    without it. The second origin asks for none: whether a request carried
    one there is in the log.
  - "retry-after-date": a `Retry-After` header value of the literal string
    "@date+N" is replaced with an HTTP-date N seconds after this
    response's own `Date` header — computed fresh per response, which a
    static fixture cannot express.

Every other header value containing `{origin}` or `{second-origin}` is
substituted with that origin's actual `http://127.0.0.1:<port>` — the
ports are not known until the server binds them.

GATES. A test can hold one case's requests while it proves what a client does
with a request in flight (public issue #491: a registry must not make an open
of one line wait for another line's fetch). Gates are test-only and keyed by
case id; no case in cases.json uses one, and a case whose gate was never
closed is served exactly as before.

    GET /_gate/close/s-<case-id>
        closes the gate: from now on every request under `/v2/s-<case-id>/` is
        logged, then parked before any routing, until the gate opens (or
        GATE_HOLD_S passes, after which it is served as usual). Answers
        `{"closed": true}`.
    GET /_gate/parked/s-<case-id>?n=<N>[&wait=<seconds>]
        answers `{"parked": <count>}` as soon as at least N requests are
        parked at that gate, or 504 with the current count when `wait`
        seconds (default GATE_WAIT_S) pass first. A test waits on this,
        never on a clock, to know its request reached the server.
    GET /_gate/open/s-<case-id>
        opens the gate, releasing every parked request to be served as
        usual, and answers `{"released": <count>}`.

PROXIES. A case whose `env` holds `{proxy}` has a stand-in proxy of its own, on
a loopback port of its own, so that whatever arrives there is that case's.

    GET /_proxy/open/s-<case-id>
        opens it, or finds it open, and answers `{"at": "127.0.0.1:<port>"}`,
        which stands for `{proxy}`.
    GET /_proxy/s-<case-id>
        answers `{"listening": <bool>, "connections": [...]}`, or 404 when it
        was never opened. `listening` is the server's own connection to the
        port, which is not counted. A connection is counted when it is
        accepted, and says whether it began with a TLS handshake (`tls`) and
        what it held before one (`first`, its first bytes as Latin-1; for one in
        the clear, the whole head of its first request), and how many bytes
        it sent inside TLS (`sent`).

It speaks TLS under the test CA to a client that begins with a handshake, and
plain HTTP to any other. A script's `proxy_certificate` gives it a certificate
that does not verify: another CA's (`unknown-ca`), one for another host
(`wrong-name`), or one whose time is over (`expired`). It answers 407 to a request without the credentials
that the `https://` or the `http://` value of the case's `env` holds, or with
some where there are none. A CONNECT to port 443 reaches the https origin, and
everything else the primary one, whatever host it names: `registry.invalid`
exists for the proxy alone.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import select
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

FIXTURES: Path = Path(".")  # set by main() / run_server()

# docs/guides/fetch-v1.md §2: every request a binding's fetch layer makes
# carries `User-Agent: chtypes-<binding>/<version>`, because delivery hosts
# may refuse a generic library agent (Python-urllib, Go-http-client, ...).
# The server answers 400 to anything else, so a binding that forgets the
# header turns every http-transport case red instead of passing here and
# failing against production.
USER_AGENT_PATTERN = re.compile(r"^chtypes-(go|python|ts|rust)/[0-9A-Za-z.+-]+$")

# GATES (module docstring): how long a parked request is held at most, and how
# long `/_gate/parked` waits by default. Both only bound a broken test; a
# working one opens the gate, or sees the count, at once.
GATE_HOLD_S = 300.0
GATE_WAIT_S = 60.0

# Between two bytes of a `slow` answer: shorter than any idle timeout.
SLOW_BYTE_S = 0.1


class Gates:
    """The per-case request gates (module docstring, GATES), shared by both
    origins' handler threads."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._closed: set[str] = set()
        self._parked: dict[str, int] = defaultdict(int)

    def close(self, case_id: str) -> None:
        with self._cond:
            self._closed.add(case_id)

    def open(self, case_id: str) -> int:
        with self._cond:
            self._closed.discard(case_id)
            self._cond.notify_all()
            return self._parked[case_id]

    def parked(self, case_id: str) -> int:
        with self._cond:
            return self._parked[case_id]

    def pass_through(self, case_id: str) -> None:
        """Return at once while the case's gate is open; while it is closed,
        count this request as parked and hold it until the gate opens."""
        with self._cond:
            if case_id not in self._closed:
                return
            self._parked[case_id] += 1
            self._cond.notify_all()
            try:
                self._cond.wait_for(lambda: case_id not in self._closed, timeout=GATE_HOLD_S)
            finally:
                self._parked[case_id] -= 1

    def wait_parked(self, case_id: str, n: int, wait: float) -> int | None:
        """The parked count once it reaches n, or None when `wait` seconds
        pass first."""
        with self._cond:
            if not self._cond.wait_for(lambda: self._parked[case_id] >= n, timeout=wait):
                return None
            return self._parked[case_id]


class ScriptState:
    """Per-(case id, origin, method, path) response-sequence cursor, shared
    by both origins' handler threads for one case id.

    `origin` is part of the key deliberately (measured, lane 0B,
    2026-10-02): a mirror-failover case's `second_origin_routes` entry can
    share the exact same (method, path) as its primary `routes` entry — the
    whole point of the second origin being a mirror of the same repository
    path — and without `origin` in the key, a request to the second origin
    would advance (and read from) the FIRST origin's cursor. That is the
    cursor sharing mirror-failover-5xx and mirror-failover-digest-404 both
    shipped with."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cursor: dict[tuple[str, str, str, str], int] = defaultdict(int)
        self.request_log: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.issued_tokens: dict[str, str] = {}
        self.gates = Gates()
        self.secure_server: ThreadingHTTPServer | None = None
        self.secure_ca = ""  # the CA that signs for the https origin, as PEM
        self.secure_down = ""  # or why there is no https origin
        self.tls: dict[str, ssl.SSLContext] = {}
        self.proxies: dict[str, StandInProxy] = {}

    def open_proxy(self, case: dict, primary: int, secure: int, certificate: str = "") -> StandInProxy:
        with self._lock:
            if case["id"] not in self.proxies:
                self.proxies[case["id"]] = StandInProxy(case, self.tls.get(certificate), primary, secure)
            return self.proxies[case["id"]]

    def next_response(self, case_id: str, origin: str, method: str, path: str, responses: list[dict]) -> dict:
        key = (case_id, origin, method, path)
        with self._lock:
            i = self._cursor[key]
            self._cursor[key] = min(i + 1, len(responses) - 1)
        return responses[min(i, len(responses) - 1)]

    def peek_response(self, case_id: str, origin: str, method: str, path: str, responses: list[dict]) -> dict:
        """The response next_response would return, without moving the cursor."""
        key = (case_id, origin, method, path)
        with self._lock:
            i = self._cursor[key]
        return responses[min(i, len(responses) - 1)]

    def log(self, case_id: str, entry: dict[str, Any]) -> None:
        with self._lock:
            self.request_log[case_id].append(entry)


# How long a stand-in proxy waits for a client's next bytes. It only bounds a
# broken client.
PROXY_IDLE_S = 30.0


class StandInProxy:
    """One case's proxy (module docstring, PROXIES)."""

    def __init__(self, case: dict, tls: ssl.SSLContext | None, primary: int, secure: int) -> None:
        self.tls, self.primary, self.secure = tls, primary, secure
        self.connections: list[dict[str, Any]] = []
        self._own: set[Any] = set()
        self._lock = threading.Lock()
        # The credentials a request must carry, by how the variables' values say
        # the proxy is spoken to; none is a request that must carry none.
        self.credentials: dict[str, str] = {}
        for value in case["env"].values():
            if "{proxy}" in value:
                at = urlsplit(value.replace("{proxy}", "proxy"))
                if at.username is not None:
                    pair = f"{unquote(at.username)}:{unquote(at.password or '')}"
                    self.credentials[at.scheme] = "Basic " + base64.b64encode(pair.encode()).decode()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.at = "127.0.0.1:%d" % self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            conn, peer = self._listener.accept()
            with self._lock:
                if peer in self._own:
                    self._own.discard(peer)
                    conn.close()
                    continue
                entry: dict[str, Any] = {"tls": False, "first": "", "sent": 0}
                self.connections.append(entry)
            threading.Thread(target=self._serve, args=(conn, entry), daemon=True).start()

    def seen(self) -> dict[str, Any]:
        """What came, and whether the port is open: a connection that is made
        here, told apart by its own address and not counted, and that the accept
        loop has closed. Every connection made before it is counted by then."""
        listening = False
        with contextlib.suppress(OSError), socket.socket() as own:
            own.bind(("127.0.0.1", 0))
            own.settimeout(5)
            with self._lock:
                self._own.add(own.getsockname())
            host, port = self.at.split(":")
            own.connect((host, int(port)))
            listening = own.recv(1) == b""
        with self._lock:
            return {"listening": listening, "connections": [dict(c) for c in self.connections]}

    def _serve(self, conn: socket.socket, entry: dict[str, Any]) -> None:
        try:
            conn.settimeout(PROXY_IDLE_S)
            first = conn.recv(65536, socket.MSG_PEEK)
            entry["first"] = first.decode("iso-8859-1")
            entry["tls"] = first[:1] == b"\x16"  # a handshake record
            if entry["tls"]:
                if self.tls is None:
                    return
                conn = self.tls.wrap_socket(conn, server_side=True)
            head = b""
            while b"\r\n\r\n" not in head:
                more = conn.recv(65536)
                if not more:
                    return
                head += more
                if entry["tls"]:
                    entry["sent"] = len(head)
                else:
                    entry["first"] = head.decode("iso-8859-1")
            self._forward(conn, head, "https" if entry["tls"] else "http")
        except OSError:
            pass  # the client's own end, a refused certificate included
        finally:
            conn.close()

    def _forward(self, conn: socket.socket, head: bytes, spoken: str) -> None:
        request, *fields = head.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1").split("\r\n")
        given = [v.strip() for k, _, v in (f.partition(":") for f in fields) if k.lower() == "proxy-authorization"]
        want = self.credentials.get(spoken)
        if given != ([] if want is None else [want]):
            conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        method, target, _ = request.split(" ", 2)
        tunnel = method == "CONNECT"
        port = self.secure if tunnel and target.endswith(":443") else self.primary
        with socket.create_connection(("127.0.0.1", port), timeout=PROXY_IDLE_S) as origin:
            if tunnel:
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                origin.sendall(head)
            other = {conn: origin, origin: conn}
            while True:
                held = isinstance(conn, ssl.SSLSocket) and conn.pending() > 0
                ready = [conn] if held else select.select(list(other), [], [], PROXY_IDLE_S)[0]
                if not ready:
                    return
                for side in ready:
                    data = side.recv(65536)
                    if not data:
                        return
                    other[side].sendall(data)


# What can be wrong with a stand-in proxy's certificate (`proxy_certificate`).
BAD_CERTIFICATES = ("unknown-ca", "wrong-name", "expired")

# The cases about sending the download token, and the variable of a case's env
# map that holds it. The handler refuses every first-origin request of theirs
# without it.
TOKEN_SENT_CASES = ("download-token-sent", "redirect-cross-origin-drops-auth")
TOKEN_ENV = "CHTYPES_DOWNLOAD_TOKEN"

# A script's routes for each origin; secure_origin_routes is absent where the
# script has none there.
ROUTES_OF = {"primary": "routes", "second": "second_origin_routes", "secure": "secure_origin_routes"}


def openssl_version() -> str:
    return subprocess.run(["openssl", "version"], capture_output=True, text=True, check=False).stdout.strip()


def needs_openssl_3(version: str) -> str:
    """Why an `openssl` whose version line is `version` cannot make the https
    origin's certificates, or "". LibreSSL, macOS's own, is one that cannot."""
    if not version.startswith("LibreSSL"):
        return ""
    return f"the https origin needs OpenSSL 3, and the openssl on PATH is {version}: put OpenSSL 3 first on PATH"


def server_tls(keep: Path | None = None) -> tuple[dict[str, ssl.SSLContext], str]:
    """A TLS context for loopback under a CA made here, and that CA as PEM. The
    context is under "", and beside it is one for each `proxy_certificate`.

    Both keys live in a temporary directory that is gone when this returns: the
    CA's signs once, and the server's is held by the context alone. With `keep`
    (`--tls-dir`) they are made in that directory, or read from it when a server
    before this one made them, for a client that can be told of a CA once; the
    caller removes it."""

    def load(at: Path) -> tuple[dict[str, ssl.SSLContext], str]:
        contexts = {}
        for name in ("", *BAD_CERTIFICATES):
            contexts[name] = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            contexts[name].load_cert_chain(at / f"{name or 'leaf'}.pem", at / "leaf.key")
        return contexts, (at / "ca.pem").read_text(encoding="ascii")

    if keep is not None and (keep / "leaf.pem").exists():
        return load(keep)
    if why := needs_openssl_3(openssl_version()):
        raise RuntimeError(why)
    with contextlib.nullcontext(str(keep)) if keep is not None else tempfile.TemporaryDirectory(prefix="fetch-v1-tls-") as tmp:

        def openssl(*args: str, names: str = "DNS:localhost") -> None:
            env = {**os.environ, "NAMES": names}  # the hosts of a certificate, for the configuration
            ran = subprocess.run(["openssl", *args], cwd=tmp, env=env, capture_output=True, text=True, check=False)
            if ran.returncode != 0:
                raise RuntimeError(f"openssl {args[0]} exited {ran.returncode}: {ran.stderr.strip()[-300:]}")

        ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
        (Path(tmp) / "conf").write_text(
            "[req]\ndistinguished_name=dn\n[dn]\n"
            "[ca]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\nsubjectKeyIdentifier=hash\n"
            "[leaf]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth\nsubjectAltName=${ENV::NAMES}\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
            "[sign]\ndatabase=signed\nnew_certs_dir=.\ndefault_md=sha256\npolicy=any\nrand_serial=yes\nunique_subject=no\n"
            "[any]\ncommonName=supplied\n"
        )
        (Path(tmp) / "signed").touch()
        openssl("req", "-x509", *ec, "-config", "conf", "-extensions", "ca", "-days", "2",
                "-subj", "/CN=fetch-v1 fixture server test CA", "-keyout", "ca.key", "-out", "ca.pem")
        openssl("req", "-x509", *ec, "-config", "conf", "-extensions", "ca", "-days", "2",
                "-subj", "/CN=another CA", "-keyout", "another.key", "-out", "another.pem")
        openssl("req", *ec, "-config", "conf", "-subj", "/CN=127.0.0.1", "-keyout", "leaf.key", "-out", "leaf.csr")
        here = "IP:127.0.0.1,DNS:localhost,DNS:registry.invalid"
        for name, ca, names, days in (
            ("leaf", "ca", here, ["-days", "2"]),
            ("unknown-ca", "another", here, ["-days", "2"]),
            ("wrong-name", "ca", "IP:127.0.0.2,DNS:another.invalid", ["-days", "2"]),
            ("expired", "ca", here, ["-startdate", "20260101000000Z", "-enddate", "20260201000000Z"]),
        ):
            openssl("ca", "-batch", "-notext", "-config", "conf", "-name", "sign", "-extensions", "leaf", "-cert", f"{ca}.pem",
                    "-keyfile", f"{ca}.key", *days, "-in", "leaf.csr", "-out", f"{name}.pem", names=names)
        return load(Path(tmp))


def load_cases(fixtures: Path) -> dict[str, dict]:
    cases_path = fixtures / "cases.json"
    data = json.loads(cases_path.read_text(encoding="utf-8"))
    return {c["id"]: c for c in data["cases"]}


def load_script(fixtures: Path, case_id: str) -> dict | None:
    p = fixtures / "http" / f"{case_id}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def substitute_headers(headers: dict[str, str], origin: str, second_origin: str, secure_origin: str) -> dict[str, str]:
    out = {}
    for k, v in headers.items():
        v = v.replace("{origin}", origin).replace("{second-origin}", second_origin).replace("{secure-origin}", secure_origin)
        if v.startswith("@date+"):
            # retry-after-date: N seconds after THIS response's own Date header.
            n = int(v[len("@date+") :])
            v = formatdate(time.time() + n, usegmt=True)
        out[k] = v
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ocifetch-v1-fixture-server/1"

    # set per-instance by the server factory below
    origin_label: str = "primary"
    state: ScriptState
    cases: dict[str, dict]
    origin_url: str
    second_origin_url: str
    secure_origin_url: str

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass  # the request log (/_log/s-<id>) is the record; stderr noise is not

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("HEAD")

    def _handle(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path

        if path.startswith("/_log/s-"):
            case_id = path[len("/_log/s-") :]
            body = json.dumps(self.state.request_log.get(case_id, [])).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if method == "GET":
                self.wfile.write(body)
            return

        if path == "/_secure":
            # Where the https origin is, and the CA a client must trust to reach it.
            if self.state.secure_down:
                self._send_json(503, {"error": self.state.secure_down})
            else:
                self._send_json(200, {"origin": self.secure_origin_url, "ca": self.state.secure_ca})
            return

        if path.startswith("/_proxy/"):
            self._handle_proxy(path[len("/_proxy/") :])
            return

        if path.startswith("/_gate/"):
            self._handle_gate(path[len("/_gate/") :], parsed.query)
            return

        if not path.startswith("/v2/s-"):
            self._send_status(404)
            return

        rest = path[len("/v2/s-") :]
        if "/" not in rest:
            self._send_status(404)
            return
        case_id, repo_relative = rest.split("/", 1)
        case = self.cases.get(case_id)
        if case is None:
            self._send_status(404)
            return

        self.state.log(
            case_id,
            {
                "method": method,
                "path": path,
                "origin": self.origin_label,
                "user_agent": self.headers.get("User-Agent"),
                "headers": dict(self.headers.items()),
            },
        )

        agent = self.headers.get("User-Agent")
        if agent is None or USER_AGENT_PATTERN.fullmatch(agent) is None:
            # Logged above (so a test can see what was sent), then refused.
            self._send_status(400)
            return

        # A closed gate (GATES) holds the request here, logged and unrouted.
        self.state.gates.pass_through(case_id)

        script_path = f"/v2/{repo_relative}"

        if case_id == "anon-token-flow":
            if self._handle_anon_token_flow(case_id, method, script_path):
                return

        if case_id == "manifest-accept-header" and "/manifests/" in repo_relative:
            if not self._has_required_manifest_accept():
                # A wrong or missing Accept header never succeeds here, so
                # the case genuinely fails for a client that does not send
                # it — the declarative schema has no "assert this header
                # was present" field, so this is enforced the same way
                # anon-token-flow and the two token cases below enforce
                # their own header, by making the WRONG behavior visibly
                # fail rather than merely logging it.
                self._send_status(400)
                return

        if case_id in TOKEN_SENT_CASES and self.origin_label == "primary":
            # The case is about sending the download token: the first origin
            # serves a request (a tag list, a manifest, a referrers list, a
            # blob) only when it carries exactly the token the case's own env
            # map names (and none, if it names no token).
            token = (case.get("env") or {}).get(TOKEN_ENV)
            if not token or self.headers.get("Authorization") != f"Bearer {token}":
                self._send_status(401)
                return

        script = load_script(FIXTURES, case_id)
        if script is not None:
            routes = script.get(ROUTES_OF[self.origin_label], [])
            # A HEAD asks for what the GET of the same path would answer, so it
            # reads the GET route's next scripted response, and leaves it for
            # the GET: a truncate answered to a HEAD would otherwise be used up
            # without a short body ever being sent.
            route_method = "GET" if method == "HEAD" else method
            for route in routes:
                if route.get("authorization") not in (None, self.headers.get("Authorization")):
                    continue
                if route["method"] == route_method and route["path"] == script_path:
                    take = self.state.peek_response if method == "HEAD" else self.state.next_response
                    resp = take(case_id, self.origin_label, route_method, script_path, route["responses"])
                    self._serve_scripted(case, resp)
                    return

        self._serve_from_tree(case, repo_relative)

    def _has_required_manifest_accept(self) -> bool:
        """The distribution spec's SHOULD (coordinator, 2026-10-01): every
        manifest GET, by tag or by digest, names both the index and the
        manifest media types in Accept — a mirror may refuse to negotiate
        content without it. These are the OCI image-spec's own standard
        media type strings, not anything spec/fetch-v1/constants.json
        defines differently, so they are literals here rather than another
        read of that file."""
        accept = self.headers.get("Accept", "")
        values = {v.strip() for v in accept.split(",")}
        required = {
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.oci.image.manifest.v1+json",
        }
        return required.issubset(values)

    def _handle_anon_token_flow(self, case_id: str, method: str, script_path: str) -> bool:
        """The one stateful exception the declarative schema cannot express
        (see module docstring): gate the manifest route's second response
        on a real bearer token this server itself issued."""
        if script_path == "/v2/chtypes/v1/token":
            token = "anon-flow-token-" + case_id
            self.state.issued_tokens[case_id] = token
            body = json.dumps({"token": token}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if method == "GET":
                self.wfile.write(body)
            return True

        if script_path == "/v2/chtypes/v1/manifests/26.12":
            auth = self.headers.get("Authorization", "")
            expected = "Bearer " + self.state.issued_tokens.get(case_id, "\x00never-issued")
            if auth == expected:
                case = self.cases[case_id]
                self._serve_from_tree(case, "chtypes/v1/manifests/26.12")
                return True
            self.send_response(401)
            realm = f"http://{self.headers.get('host', '')}/v2/s-{case_id}/chtypes/v1/token"
            self.send_header("WWW-Authenticate", f'Bearer realm="{realm}"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        return False

    def _serve_scripted(self, case: dict, resp: dict) -> None:
        if resp.get("stall"):
            # Hold the connection open past the test-only idle timeout —
            # never resolves. The client's own read-timeout ends this, not
            # the server; sleeping here just keeps the socket open and
            # silent.
            time.sleep(3600)
            return
        if resp.get("close"):
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.close_connection = True
            return
        if "raw_head" in resp:
            # An answer that is not HTTP: these bytes and nothing else.
            self.wfile.write(resp["raw_head"].encode("utf-8"))
            self.wfile.flush()
            self.close_connection = True
            return
        if resp.get("not_http"):
            self.wfile.write(b"220 this is not an HTTP server\r\n\r\n")
            self.close_connection = True
            return
        if "slow" in resp:
            self._serve_slowly(resp["slow"])
            return
        if "truncate" in resp:
            self._serve_truncated(resp["truncate"], chunked=bool(resp.get("chunked")))
            return
        if "overrun" in resp:
            self._serve_overrun(resp["overrun"])
            return
        if resp.get("from_tree"):
            self._serve_from_tree(case, self.path.split("/", 4)[-1] if False else None, raw_path=self.path)
            return

        status = resp["status"]
        headers = substitute_headers(resp.get("headers", {}), self.origin_url, self.second_origin_url, self.secure_origin_url)
        body = b""
        filtered = False
        if resp.get("body_from_tree"):
            body, filtered = self._referrers_filter(self._tree_bytes_for_request())
        elif "body" in resp:
            # A registry's own error document, sent as given (a retired
            # repository's 410: docs/guides/fetch-v1.md §2).
            body = resp["body"].encode("utf-8")
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        if filtered:
            self.send_header("OCI-Filters-Applied", "artifactType")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _serve_slowly(self, part: str) -> None:
        """The route tree's bytes for this path as a whole, correct 200, one byte
        every tenth of a second: from its first byte (`head`), or from its body's,
        after the head at once (`body`)."""
        body = self._tree_bytes_for_request()
        head = b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: %d\r\n\r\n" % len(body)
        at_once, slowly = (head, body) if part == "body" else (b"", head + body)
        try:
            self.wfile.write(at_once)
            for i in range(len(slowly)):
                self.wfile.write(slowly[i : i + 1])
                self.wfile.flush()
                time.sleep(SLOW_BYTE_S)
        except OSError:  # the client had enough
            self.close_connection = True

    def _serve_truncated(self, sent: int, chunked: bool = False) -> None:
        """A body cut off part way: the route tree's bytes for this path, a
        200 declaring their FULL Content-Length, then only the first `sent`
        bytes and a closed socket (docs/guides/fetch-v1.md §7). With
        `chunked`, the head is `Transfer-Encoding: chunked` with NO
        Content-Length, the first `sent` bytes go out as one complete chunk,
        and the socket closes without the terminating `0\\r\\n\\r\\n`."""
        body = self._tree_bytes_for_request()
        if sent >= len(body):
            # A truncate that cuts nothing would be a whole body, and the case
            # that scripts it would pass for the wrong reason.
            self._send_status(500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            if chunked:
                # At least one complete chunk (size line, data, CRLF), and
                # never the zero-length chunk that ends the body.
                if sent > 0:
                    self.wfile.write(b"%x\r\n" % sent + body[:sent] + b"\r\n")
            else:
                self.wfile.write(body[:sent])
            self.wfile.flush()
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.close_connection = True

    def _serve_overrun(self, extra: int) -> None:
        """A body that goes on past its size: the route tree's bytes for this
        path, then `extra` zero bytes, chunked with no Content-Length, and a
        closed socket without the terminating zero-length chunk. The tree's
        bytes and the first extra byte are one chunk. A client that stops at
        its limit closes the connection first, and that ends the sending."""
        body = self._tree_bytes_for_request()
        if not body:
            self._send_status(500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.close_connection = True
        if self.command == "HEAD":
            return
        first = body + b"\0"
        try:
            self.wfile.write(b"%x\r\n" % len(first) + first + b"\r\n")
            left = extra - 1
            while left > 0:
                n = min(left, 1 << 16)
                self.wfile.write(b"%x\r\n" % n + bytes(n) + b"\r\n")
                left -= n
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _referrers_filter(self, body: bytes) -> tuple[bytes, bool]:
        """Answer the referrers API's `artifactType` filter the way the real
        host does: the query is decoded as an HTML form (so a raw `+` is a
        space and matches nothing; `%2B` is a plus), `manifests[]` is filtered
        by exact `artifactType`, and `OCI-Filters-Applied: artifactType` is
        sent when it filtered. A request with no filter is served unchanged,
        so a binding that filters client-side still works."""
        parsed = urlsplit(self.path)
        if "/referrers/" not in parsed.path:
            return body, False
        wanted = parse_qs(parsed.query).get("artifactType")
        if not wanted:
            return body, False
        try:
            doc = json.loads(body)
        except ValueError:
            return body, False
        if not isinstance(doc, dict) or not isinstance(doc.get("manifests"), list):
            return body, False
        doc["manifests"] = [m for m in doc["manifests"] if m.get("artifactType") == wanted[0]]
        return json.dumps(doc, indent=2).encode("utf-8"), True

    def _tree_bytes_for_request(self) -> bytes:
        path = urlsplit(self.path).path
        rest = path[len("/v2/s-") :]
        _, repo_relative = rest.split("/", 1)
        case_id = rest.split("/", 1)[0]
        case = self.cases[case_id]
        tree = case["tree"]
        f = FIXTURES / "trees" / tree / "v2" / repo_relative
        return f.read_bytes() if f.exists() else b""

    def _serve_from_tree(self, case: dict, repo_relative: str | None, raw_path: str | None = None) -> None:
        if repo_relative is None:
            path = urlsplit(raw_path or self.path).path
            rest = path[len("/v2/s-") :]
            _, repo_relative = rest.split("/", 1)
        tree = case["tree"]
        f = FIXTURES / "trees" / tree / "v2" / repo_relative
        if not f.is_file():
            self._send_status(404)
            return
        body, filtered = self._referrers_filter(f.read_bytes())
        content_type = "application/json" if _looks_like_json_route(repo_relative) else "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if filtered:
            self.send_header("OCI-Filters-Applied", "artifactType")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle_proxy(self, rest: str) -> None:
        """PROXIES (module docstring): open, and what came."""
        opening = rest.startswith("open/")
        case_id = rest.removeprefix("open/").removeprefix("s-")
        if opening and case_id in self.cases:
            ports = [urlsplit(url).port or 0 for url in (self.origin_url, self.secure_origin_url)]
            script = load_script(FIXTURES, case_id) or {}
            proxy = self.state.open_proxy(self.cases[case_id], *ports, script.get("proxy_certificate", ""))
            self._send_json(200, {"at": proxy.at})
        elif not opening and case_id in self.state.proxies:
            self._send_json(200, self.state.proxies[case_id].seen())
        else:
            self._send_status(404)

    def _handle_gate(self, rest: str, query: str) -> None:
        """GATES (module docstring): close, report parked, open."""
        action, _, target = rest.partition("/")
        if action not in ("close", "parked", "open") or not target.startswith("s-") or "/" in target:
            self._send_status(404)
            return
        case_id = target[len("s-") :]
        gates = self.state.gates
        if action == "close":
            gates.close(case_id)
            self._send_json(200, {"closed": True})
        elif action == "open":
            self._send_json(200, {"released": gates.open(case_id)})
        else:
            q = parse_qs(query)
            try:
                n = int(q.get("n", ["1"])[0])
                wait = float(q.get("wait", [str(GATE_WAIT_S)])[0])
            except ValueError:
                self._send_status(400)
                return
            parked = gates.wait_parked(case_id, n, max(0.0, min(wait, GATE_HOLD_S)))
            if parked is None:
                self._send_json(504, {"parked": gates.parked(case_id)})
            else:
                self._send_json(200, {"parked": parked})

    def _send_json(self, status: int, doc: dict[str, Any]) -> None:
        body = json.dumps(doc).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_status(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _looks_like_json_route(repo_relative: str) -> bool:
    return "/manifests/" in repo_relative or repo_relative.endswith("/tags/list") or "/referrers/" in repo_relative


def make_handler_class(state: ScriptState, cases: dict[str, dict], origin_label: str, origin_url: str, second_origin_url: str):
    class _H(Handler):
        pass

    _H.state = state
    _H.cases = cases
    _H.origin_label = origin_label
    _H.origin_url = origin_url
    _H.second_origin_url = second_origin_url
    _H.secure_origin_url = ""
    return _H


class LoopbackServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without HTTPServer.server_bind's reverse lookup of
    its own address (`socket.getfqdn`), whose only use is `server_name`, which
    nothing here reads. On the darwin-arm64 runner a test that started this
    server waited about 35 s for its LISTENING line (measured through the
    Rust and Python test durations on 2026-10-09; the lookup as the cause is
    inferred), against well under a second on Linux. The socket bind itself is unchanged."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that refuses the test certificate ends the handshake, which
        # is its own answer and not this server's error.
        if not isinstance(sys.exc_info()[1], ssl.SSLError):
            super().handle_error(request, client_address)


def run_server(fixtures: Path, port: int = 0, tls_dir: Path | None = None) -> tuple[ThreadingHTTPServer, ThreadingHTTPServer, ScriptState]:
    global FIXTURES
    FIXTURES = fixtures
    cases = load_cases(fixtures)
    state = ScriptState()

    srv1 = LoopbackServer(("127.0.0.1", port), make_handler_class(state, cases, "primary", "", ""))
    srv2 = LoopbackServer(("127.0.0.1", 0), make_handler_class(state, cases, "second", "", ""))

    servers = [srv1, srv2]
    secure_origin = ""
    try:
        state.tls, state.secure_ca = server_tls(tls_dir)
        tls = state.tls[""]
    except (OSError, RuntimeError) as e:
        # Every other case runs without it; an https one fails by this reason.
        state.secure_down = f"no https origin: {e}"
    else:
        srv3 = LoopbackServer(("127.0.0.1", 0), make_handler_class(state, cases, "secure", "", ""))
        # The handshake runs in the connection's own thread, on its first read: a
        # client that never finishes one must not hold up the next connection.
        srv3.socket = tls.wrap_socket(srv3.socket, server_side=True, do_handshake_on_connect=False)
        state.secure_server = srv3
        servers.append(srv3)
        secure_origin = f"https://127.0.0.1:{srv3.server_address[1]}"

    origin1 = f"http://127.0.0.1:{srv1.server_address[1]}"
    origin2 = f"http://127.0.0.1:{srv2.server_address[1]}"
    for srv in servers:
        srv.RequestHandlerClass.origin_url = origin1
        srv.RequestHandlerClass.second_origin_url = origin2
        srv.RequestHandlerClass.secure_origin_url = secure_origin
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv1, srv2, state


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", type=Path)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--tls-dir", type=Path, help="make the https origin's CA and certificate here, or use the ones here")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        import tempfile

        assert needs_openssl_3("OpenSSL 3.5.4 30 Sep 2025") == "" and "OpenSSL 3" in needs_openssl_3("LibreSSL 3.3.6")
        if why := needs_openssl_3(openssl_version()):
            print(f"server.py --selftest: {why}", file=sys.stderr)
            return 1
        with tempfile.TemporaryDirectory() as tmp:
            _run_selftest(Path(tmp))
        print("server.py --selftest: OK")
        return 0

    if not args.fixtures:
        print("server.py: --fixtures is required (unless --selftest)", file=sys.stderr)
        return 2

    srv1, srv2, _state = run_server(args.fixtures, args.port, args.tls_dir)
    print(f"LISTENING {srv1.server_address[1]} {srv2.server_address[1]}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    return 0


def _run_selftest(tmp: Path) -> None:
    import urllib.error
    import urllib.request

    ua = {"User-Agent": "chtypes-python/0.0.0-dev"}
    # The cases about sending the download token, named here rather than read
    # from TOKEN_SENT_CASES, so a case left out of the handler's rule fails.
    token_cases = ("download-token-sent", "redirect-cross-origin-drops-auth")

    def get(u: str):  # noqa: ANN202 - selftest helper
        return urllib.request.urlopen(urllib.request.Request(u, headers=ua), timeout=5)

    # A minimal two-case fixture tree, built the same way genfixtures
    # shapes one, without depending on genfixtures itself (server.py has
    # no dependency on the Go generator; it only reads what is on disk).
    ref_dir = tmp / "trees" / "basic" / "v2" / "chtypes" / "v1" / "referrers"
    ref_dir.mkdir(parents=True)
    (ref_dir / "sha256:abc").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [
                    {"digest": "sha256:1", "artifactType": "application/vnd.dev.sigstore.bundle.v0.3+json"},
                    {"digest": "sha256:2", "artifactType": "application/vnd.other"},
                ],
            }
        )
    )
    tree_dir = tmp / "trees" / "basic" / "v2" / "chtypes" / "v1" / "manifests"
    tree_dir.mkdir(parents=True)
    (tree_dir / "26.8").write_text('{"ok":true}')
    import hashlib

    blob_bytes = b"blob-bytes\n"
    blob_name = "sha256:" + hashlib.sha256(blob_bytes).hexdigest()
    blob_dir = tmp / "trees" / "basic" / "v2" / "chtypes" / "v1" / "blobs"
    blob_dir.mkdir()
    (blob_dir / blob_name).write_bytes(blob_bytes)
    tags_doc = {"name": "chtypes/v1", "tags": ["26.8"]}
    tags_dir = tmp / "trees" / "basic" / "v2" / "chtypes" / "v1" / "tags"
    tags_dir.mkdir()
    (tags_dir / "list").write_text(json.dumps(tags_doc))

    http_dir = tmp / "http"
    http_dir.mkdir()
    (http_dir / "retry-then-ok.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "retry-then-ok",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [{"status": 503}, {"from_tree": True}],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )
    (http_dir / "redirect-case.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "redirect-case",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [
                            {
                                "status": 302,
                                "headers": {"Location": "{second-origin}/v2/s-redirect-case/chtypes/v1/manifests/26.8"},
                            }
                        ],
                    }
                ],
                "second_origin_routes": [
                    {"method": "GET", "path": "/v2/chtypes/v1/manifests/26.8", "responses": [{"from_tree": True}]}
                ],
            }
        )
    )
    (http_dir / "odd-answers.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "odd-answers",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [
                            {"slow": "head", "from_tree": True},
                            {"slow": "body", "from_tree": True},
                            {"not_http": True},
                        ],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )
    (http_dir / "by-token.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "by-token",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "authorization": "Bearer guest",
                        "responses": [{"status": 404}],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )
    gone_body = '{"errors":[{"code":"DENIED","message":"retired \\u001b[31m\u00e9"}]}'
    (http_dir / "gone.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "gone",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [
                            {"status": 410, "headers": {"Content-Type": "application/json"}, "body": gone_body},
                            {"status": 410},
                        ],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )
    for script in (
        {
            "id": "secure-case",
            "routes": [
                {
                    "method": "GET",
                    "path": "/v2/chtypes/v1/manifests/26.8",
                    "responses": [
                        {
                            "status": 302,
                            "headers": {"Location": "{secure-origin}/v2/s-secure-case/chtypes/v1/manifests/26.8"},
                        }
                    ],
                }
            ],
            "secure_origin_routes": [
                {
                    "method": "GET",
                    "path": "/v2/chtypes/v1/manifests/26.8",
                    "responses": [{"status": 200, "body": "from the https origin"}],
                }
            ],
        },
        {
            "id": "raw-head",
            "routes": [
                {
                    "method": "GET",
                    "path": "/v2/chtypes/v1/manifests/26.8",
                    "responses": [{"raw_head": "not http\r\n\r\n"}],
                }
            ],
        },
    ):
        (http_dir / f"{script['id']}.json").write_text(
            json.dumps({"schema": 1, "tree": "basic", "second_origin_routes": [], **script})
        )
    (http_dir / "closer.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "closer",
                "tree": "basic",
                "routes": [{"method": "GET", "path": "/v2/chtypes/v1/manifests/26.8", "responses": [{"close": True}]}],
                "second_origin_routes": [],
            }
        )
    )

    (http_dir / "truncated.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "truncated",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [{"truncate": 5, "from_tree": True}, {"from_tree": True}],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )

    (http_dir / "overrun.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "overrun",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [{"overrun": 1, "from_tree": True}, {"overrun": 200000, "from_tree": True}],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )
    (http_dir / "truncated-head.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "truncated-head",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [{"truncate": 5, "from_tree": True}, {"from_tree": True}],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )

    (http_dir / "truncated-chunked.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "truncated-chunked",
                "tree": "basic",
                "routes": [
                    {
                        "method": "GET",
                        "path": "/v2/chtypes/v1/manifests/26.8",
                        "responses": [
                            {"truncate": 5, "chunked": True, "from_tree": True},
                            {"truncate": 99, "chunked": True, "from_tree": True},
                            {"from_tree": True},
                        ],
                    }
                ],
                "second_origin_routes": [],
            }
        )
    )

    (tmp / "cases.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "source": {"generator_commit": "0" * 40, "go_sum_sha256": "0" * 64},
                "cases": [
                    {
                        "id": cid,
                        "tree": "basic",
                        "transports": ["http"],
                        "http_script": cid if cid != "no-script" else None,
                        "setup": {"cache": "empty", "system_dirs": [], "lock": None, "before_index_rename_hook": None},
                        "request": {
                            "spelling": "26.8",
                            "platform": "linux-arm64",
                            "offline": False,
                            "frozen": False,
                            "lock_write": False,
                            "update": False,
                            "allow_unsigned": False,
                            "trust": "test",
                            "bases": ["{base}"],
                        },
                        "env": {TOKEN_ENV: "a-token"} if cid in token_cases else {},
                        "expect": {
                            "ok": True,
                            "version": None,
                            "build": None,
                            "manifest": None,
                            "library_sha256": None,
                            "code": None,
                            "sleeps": [],
                            "warnings": [],
                            "requests": {
                                "max": None,
                                "none_matching": [],
                                "auth_on_second_origin": False,
                                "redirects_followed": [],
                            },
                            "lock_after": None,
                        },
                    }
                    for cid in (
                        "retry-then-ok",
                        "redirect-case",
                        "closer",
                        "secure-case",
                        "raw-head",
                        "no-script",
                        "gone",
                        "gated",
                        "truncated",
                        "truncated-head",
                        "overrun",
                        "truncated-chunked",
                        "by-token",
                        "odd-answers",
                        *token_cases,
                    )
                ],
            }
        )
    )

    srv1, srv2, state = run_server(tmp, port=0)
    try:
        port1 = srv1.server_address[1]

        # 1. no-script: serves the tree verbatim.
        url = f"http://127.0.0.1:{port1}/v2/s-no-script/chtypes/v1/manifests/26.8"
        with get(url) as r:
            assert r.status == 200, f"expected 200, got {r.status}"
            assert json.loads(r.read()) == {"ok": True}

        # 2. retry-then-ok: first request 503s, second succeeds; the log
        # shows exactly two requests for this case id.
        url = f"http://127.0.0.1:{port1}/v2/s-retry-then-ok/chtypes/v1/manifests/26.8"
        try:
            get(url)
            raise AssertionError("expected the first request to 503")
        except urllib.error.HTTPError as e:
            assert e.code == 503, f"expected 503, got {e.code}"
        with get(url) as r:
            assert r.status == 200
        log = json.loads(
            get(f"http://127.0.0.1:{port1}/_log/s-retry-then-ok").read()
        )
        assert len(log) == 2, f"expected 2 logged requests, got {len(log)}: {log}"

        # 3. redirect-case: the client follows the 302 to the second
        # origin and gets the real content there.
        url = f"http://127.0.0.1:{port1}/v2/s-redirect-case/chtypes/v1/manifests/26.8"
        with get(url) as r:
            assert r.status == 200
            assert json.loads(r.read()) == {"ok": True}

        # 4. closer: the connection resets with no HTTP response at all.
        url = f"http://127.0.0.1:{port1}/v2/s-closer/chtypes/v1/manifests/26.8"
        try:
            get(url)
            raise AssertionError("expected the connection to reset, got a response")
        except (urllib.error.URLError, ConnectionError, OSError):
            pass

        # 4b. truncated: the first answer declares the whole body's length
        # and sends only part of it, so the client sees fewer bytes than
        # declared (or a read error); the second is whole.
        import http.client

        def read_declared(path: str) -> tuple[int, bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", port1, timeout=5)
            conn.request("GET", path, headers={"User-Agent": "chtypes-go/1.0.0"})
            resp = conn.getresponse()
            declared = int(resp.getheader("Content-Length"))
            try:
                data = resp.read()
            except http.client.IncompleteRead as e:
                data = e.partial
            conn.close()
            return declared, data

        trunc_path = "/v2/s-truncated/chtypes/v1/manifests/26.8"
        declared, data = read_declared(trunc_path)
        assert declared == len(b'{"ok":true}'), f"truncate declared {declared} bytes, not the whole body's"
        assert len(data) < declared, f"truncate sent {len(data)} of {declared} declared bytes: the body was not cut off"
        assert data == b'{"ok"', f"truncate sent {data!r}, not the first 5 bytes"
        declared, data = read_declared(trunc_path)
        assert len(data) == declared == len(b'{"ok":true}'), "the second answer of a truncate script was not whole"

        # 4c. truncated, chunked: the head is chunked with no Content-Length,
        # one complete chunk arrives, and the terminating zero-length chunk
        # never does, so the client's read fails (IncompleteRead) rather than
        # ending cleanly. A chunk size that cuts nothing answers 500; the
        # third answer is whole.
        def read_chunked(path: str) -> tuple[http.client.HTTPResponse, bytes | None, bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", port1, timeout=5)
            conn.request("GET", path, headers={"User-Agent": "chtypes-go/1.0.0"})
            resp = conn.getresponse()
            partial: bytes | None = None
            try:
                data = resp.read()
            except http.client.IncompleteRead as e:
                partial = data = e.partial
            conn.close()
            return resp, partial, data

        tc_path = "/v2/s-truncated-chunked/chtypes/v1/manifests/26.8"
        resp, partial, data = read_chunked(tc_path)
        assert resp.status == 200, f"chunked truncate answered {resp.status}, not 200"
        assert resp.getheader("Transfer-Encoding") == "chunked", "chunked truncate did not send Transfer-Encoding: chunked"
        assert resp.getheader("Content-Length") is None, "chunked truncate sent a Content-Length"
        assert partial is not None, "chunked truncate ended cleanly: the terminating chunk was sent, so nothing was cut off"
        assert data == b'{"ok"', f"chunked truncate sent {data!r}, not one complete 5-byte chunk"
        resp, _, _ = read_chunked(tc_path)
        assert resp.status == 500, f"a chunked truncate that cuts nothing answered {resp.status}, not 500"
        resp, partial, data = read_chunked(tc_path)
        assert partial is None and data == b'{"ok":true}', "the third answer of a chunked truncate script was not whole"

        # 4d. overrun: the whole body and then more, chunked, never ended.
        for extra in (1, 200000):
            resp, partial, data = read_chunked("/v2/s-overrun/chtypes/v1/manifests/26.8")
            assert resp.status == 200, f"overrun answered {resp.status}, not 200"
            assert resp.getheader("Content-Length") is None, "overrun sent a Content-Length"
            assert partial is not None, "overrun ended cleanly: the terminating chunk was sent"
            assert data == b'{"ok":true}' + bytes(extra), f"overrun sent {len(data)} bytes, not the body and {extra} more"

        # 5. per-case logs never cross-contaminate.
        log_closer = json.loads(get(f"http://127.0.0.1:{port1}/_log/s-closer").read())
        assert len(log_closer) == 1, f"expected 1 logged request for 'closer', got {len(log_closer)}"

        # 6. User-Agent enforcement: urllib's own default and a missing
        # header are both refused with 400 and logged; a conforming agent
        # is served; the log records the agent either way.
        url = f"http://127.0.0.1:{port1}/v2/s-no-script/chtypes/v1/manifests/26.8"
        for bad in ("Python-urllib/3.13", "Go-http-client/1.1", "curl/8.0.0", "chtypes-go", "chtypes-go/", "chtypes-go/1.0 x"):
            req = urllib.request.Request(url, headers={"User-Agent": bad})
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError(f"expected 400 for User-Agent {bad!r}")
            except urllib.error.HTTPError as e:
                assert e.code == 400, f"expected 400 for User-Agent {bad!r}, got {e.code}"
        for good in ("chtypes-go/1.0.0", "chtypes-python/1.0.0", "chtypes-ts/1.0.0-rc.1", "chtypes-rust/0.0.0-dev"):
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": good}), timeout=5) as r:
                assert r.status == 200, f"expected 200 for User-Agent {good!r}, got {r.status}"
        # 7. Referrers filter: raw `+` is a space (0 manifests), `%2B` is a
        # plus (the bundle), no filter serves everything.
        rbase = f"http://127.0.0.1:{port1}/v2/s-no-script/chtypes/v1/referrers/sha256:abc"
        for query, want, applied in (
            ("artifactType=application/vnd.dev.sigstore.bundle.v0.3+json", 0, True),
            ("artifactType=application%2Fvnd.dev.sigstore.bundle.v0.3%2Bjson", 1, True),
            ("", 2, False),
        ):
            with get(rbase + ("?" + query if query else "")) as r:
                got = json.loads(r.read())["manifests"]
                assert len(got) == want, f"referrers {query!r}: expected {want}, got {len(got)}"
                has = r.headers.get("OCI-Filters-Applied") == "artifactType"
                assert has == applied, f"referrers {query!r}: OCI-Filters-Applied={has}, want {applied}"

        # 8. A scripted body is sent as exactly its UTF-8 bytes, with the
        # scripted status; a status with no body sends none.
        url = f"http://127.0.0.1:{port1}/v2/s-gone/chtypes/v1/manifests/26.8"
        for want_body in (gone_body.encode("utf-8"), b""):
            try:
                get(url)
                raise AssertionError("expected a 410")
            except urllib.error.HTTPError as e:
                assert e.code == 410, f"expected 410, got {e.code}"
                got_body = e.read()
                assert got_body == want_body, f"expected body {want_body!r}, got {got_body!r}"

        log_ua = json.loads(get(f"http://127.0.0.1:{port1}/_log/s-no-script").read())
        agents = [e["user_agent"] for e in log_ua]
        assert "Python-urllib/3.13" in agents and "chtypes-go/1.0.0" in agents, f"agents not recorded: {agents}"

        # 9. A gate (GATES): a closed case's request is logged and parked,
        # unanswered, until the gate opens; another case is served meanwhile;
        # `parked` answers once the request is parked; once open, requests
        # pass straight through, and a count never reached answers 504.
        origin = f"http://127.0.0.1:{port1}"
        gated = f"{origin}/v2/s-gated/chtypes/v1/manifests/26.8"
        with get(f"{origin}/_gate/close/s-gated") as r:
            assert json.loads(r.read()) == {"closed": True}
        held: dict[str, Any] = {}
        answered = threading.Event()

        def fetch_at_the_gate() -> None:
            try:
                with get(gated) as r:
                    held["status"], held["body"] = r.status, r.read()
            except Exception as exc:  # noqa: BLE001 - reported by the assertion below
                held["error"] = exc
            finally:
                answered.set()

        threading.Thread(target=fetch_at_the_gate, daemon=True).start()
        with get(f"{origin}/_gate/parked/s-gated?n=1") as r:
            assert json.loads(r.read()) == {"parked": 1}
        assert not answered.is_set(), f"a request at a closed gate was answered: {held}"
        with get(f"{origin}/v2/s-no-script/chtypes/v1/manifests/26.8") as r:
            assert r.status == 200, "a closed gate held another case's request"
        log_gated = json.loads(get(f"{origin}/_log/s-gated").read())
        assert [e["path"] for e in log_gated] == ["/v2/s-gated/chtypes/v1/manifests/26.8"], log_gated
        assert not answered.is_set(), f"a request at a closed gate was answered: {held}"
        with get(f"{origin}/_gate/open/s-gated") as r:
            assert json.loads(r.read()) == {"released": 1}
        assert answered.wait(5), "the opened gate did not release its request"
        assert held.get("status") == 200 and json.loads(held["body"]) == {"ok": True}, held
        with get(gated) as r:
            assert r.status == 200 and json.loads(r.read()) == {"ok": True}
        try:
            get(f"{origin}/_gate/parked/s-gated?n=1&wait=0")
            raise AssertionError("expected 504 for a parked count never reached")
        except urllib.error.HTTPError as e:
            assert e.code == 504, f"expected 504, got {e.code}"
            assert json.loads(e.read()) == {"parked": 0}
        for bad in ("/_gate/shut/s-gated", "/_gate/close/gated", "/_gate/close/s-a/b"):
            try:
                get(origin + bad)
                raise AssertionError(f"expected 404 for {bad}")
            except urllib.error.HTTPError as e:
                assert e.code == 404, f"expected 404 for {bad}, got {e.code}"

        # 10. The cases about sending the download token, each of them: the
        # first origin serves a request of theirs, a manifest or not, that
        # carries exactly the token of the case's env map, and refuses one with
        # no token, another token or the bare value with 401; the second origin
        # asks for none.
        second_origin = f"http://127.0.0.1:{srv2.server_address[1]}"
        for cid in token_cases:
            for tail in ("manifests/26.8", "referrers/sha256:abc"):
                token_path = f"/v2/s-{cid}/chtypes/v1/{tail}"
                sent = urllib.request.Request(origin + token_path, headers={**ua, "Authorization": "Bearer a-token"})
                with urllib.request.urlopen(sent, timeout=5) as r:
                    assert r.status == 200, f"{token_path}: expected 200 with the token, got {r.status}"
                for wrong in (None, "Bearer another-token", "a-token"):
                    headers = ua if wrong is None else {**ua, "Authorization": wrong}
                    try:
                        urllib.request.urlopen(urllib.request.Request(origin + token_path, headers=headers), timeout=5)
                        raise AssertionError(f"{token_path}: expected 401 for Authorization {wrong!r}")
                    except urllib.error.HTTPError as e:
                        assert e.code == 401, f"{token_path}: expected 401 for Authorization {wrong!r}, got {e.code}"
                try:
                    with get(second_origin + token_path) as r:
                        assert r.status == 200, f"{token_path}: the second origin answered {r.status}"
                except urllib.error.HTTPError as e:
                    raise AssertionError(f"{token_path}: the second origin asked for the token ({e.code})") from e

        # A route with an `authorization` answers a request with that header, and
        # the tree answers every other.
        by_token = f"{origin}/v2/s-by-token/chtypes/v1/manifests/26.8"
        for sent, want in (("Bearer guest", 404), ("Bearer member", 200), ("guest", 200), (None, 200)):
            headers = ua if sent is None else {**ua, "Authorization": sent}
            try:
                with urllib.request.urlopen(urllib.request.Request(by_token, headers=headers), timeout=5) as r:
                    status = r.status
            except urllib.error.HTTPError as e:
                status = e.code
            assert status == want, f"by-token: Authorization {sent!r} answered {status}, want {want}"

        # 11. A blob is served byte for byte, with its own length declared.
        blob_path = f"/v2/s-no-script/chtypes/v1/blobs/{blob_name}"
        with get(origin + blob_path) as r:
            data = r.read()
            assert r.status == 200, f"blob GET: expected 200, got {r.status}"
            assert data == blob_bytes, f"blob GET: expected the tree's {len(blob_bytes)} bytes, got {data!r}"
            assert int(r.headers["Content-Length"]) == len(blob_bytes), (
                f"blob GET: Content-Length {r.headers['Content-Length']}, want {len(blob_bytes)}"
            )

        # 12. The tag listing is the tree's own document.
        with get(f"{origin}/v2/s-no-script/chtypes/v1/tags/list") as r:
            got = json.loads(r.read())
            assert got == tags_doc, f"tags/list: expected {tags_doc}, got {got}"

        # 13. HEAD answers the status and headers of the GET and no body, and
        # the log records it as a HEAD: a manifest and a blob from the tree
        # (the declared length is the GET's), and a scripted 410.
        def head(path: str) -> tuple[int, dict[str, str], int]:
            """One HEAD over a raw socket, read to the end of the connection:
            the status, the headers, and how many bytes follow them."""
            with socket.create_connection(("127.0.0.1", port1), timeout=5) as sock:
                sock.sendall(
                    f"HEAD {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nUser-Agent: chtypes-go/1.0.0\r\nConnection: close\r\n\r\n".encode()
                )
                raw = b""
                while chunk := sock.recv(65536):
                    raw += chunk
            head_text, _, rest = raw.partition(b"\r\n\r\n")
            lines = head_text.decode("iso-8859-1").split("\r\n")
            fields = dict(line.split(": ", 1) for line in lines[1:])
            return int(lines[0].split()[1]), {k.lower(): v for k, v in fields.items()}, len(rest)

        manifest_path = "/v2/s-no-script/chtypes/v1/manifests/26.8"
        for path, want_status, want_length in (
            (manifest_path, 200, len(b'{"ok":true}')),
            (blob_path, 200, len(blob_bytes)),
            ("/v2/s-gone/chtypes/v1/manifests/26.8", 410, None),
        ):
            status, headers, extra = head(path)
            assert status == want_status, f"HEAD {path}: status {status}, want {want_status}"
            assert extra == 0, f"HEAD {path}: sent {extra} body bytes, want none"
            if want_length is not None:
                length = headers.get("content-length")
                assert length == str(want_length), f"HEAD {path}: Content-Length {length}, want {want_length}"
        for path in (manifest_path, blob_path):
            methods = [e["method"] for e in json.loads(get(f"{origin}/_log/s-no-script").read()) if e["path"] == path]
            assert methods[-1] == "HEAD", f"HEAD {path}: logged as {methods[-1]}, want HEAD"

        # 14. A HEAD reads a GET route's next scripted response without using
        # it up: with [truncate, whole], HEAD (twice) then GET still gets the
        # short body, and the next GET the whole one.
        th_path = "/v2/s-truncated-head/chtypes/v1/manifests/26.8"
        for _ in range(2):
            status, _headers, extra = head(th_path)
            assert status == 200 and extra == 0, f"HEAD {th_path}: status {status}, {extra} body bytes"
        declared, data = read_declared(th_path)
        assert len(data) < declared, "a HEAD used up the scripted truncate: the GET was sent a whole body"
        assert data == b'{"ok"', f"truncate after HEADs sent {data!r}, not the first 5 bytes"
        declared, data = read_declared(th_path)
        assert len(data) == declared == len(b'{"ok":true}'), "the second GET after HEADs was not whole"

        # 15. The https origin: its own routes and its own label, reached by a
        # client that trusts the test CA and refused by one that does not. The
        # primary origin's Location names it.
        with get(f"{origin}/_secure") as r:
            secure = json.loads(r.read())
        target = f"{secure['origin']}/v2/s-secure-case/chtypes/v1/manifests/26.8"

        def over_tls(ctx: ssl.SSLContext) -> bytes:
            with urllib.request.urlopen(urllib.request.Request(target, headers=ua), timeout=5, context=ctx) as r:
                return r.read()

        try:
            over_tls(ssl.create_default_context())
            raise AssertionError("a client without the test CA reached the https origin")
        except urllib.error.URLError as e:
            assert isinstance(e.reason, ssl.SSLCertVerificationError), f"refused for another reason: {e.reason}"
        assert over_tls(ssl.create_default_context(cadata=secure["ca"])) == b"from the https origin"
        entries = json.loads(get(f"{origin}/_log/s-secure-case").read())
        assert [e["origin"] for e in entries] == ["secure"], f"the https request was logged as {entries}"
        with socket.create_connection(("127.0.0.1", port1), timeout=5) as sock:
            sock.sendall(b"GET /v2/s-secure-case/chtypes/v1/manifests/26.8 HTTP/1.1\r\nHost: x\r\nUser-Agent: chtypes-go/1.0.0\r\n\r\n")
            answer = sock.recv(65536).decode("iso-8859-1")
        assert f"Location: {target}\r\n" in answer, f"the https Location was not substituted: {answer!r}"

        # 16. raw_head: those bytes, and then the end of the connection.
        with socket.create_connection(("127.0.0.1", port1), timeout=5) as sock:
            sock.sendall(b"GET /v2/s-raw-head/chtypes/v1/manifests/26.8 HTTP/1.1\r\nHost: x\r\nUser-Agent: chtypes-go/1.0.0\r\n\r\n")
            raw = b""
            while chunk := sock.recv(65536):
                raw += chunk
        assert raw == b"not http\r\n\r\n", f"raw_head sent {raw!r}"

        # 17. The bytes of a slow answer, and of one that is not HTTP, as they
        # arrive: `slow` from its head, `slow` from its body, then `not_http`.
        def arriving(until: bytes) -> tuple[bytes, bytes]:
            """What has arrived after a moment, and what has once `until` ends it."""
            host, port = origin.removeprefix("http://").split(":")
            with socket.create_connection((host, int(port)), timeout=5) as conn:
                path = "/v2/s-odd-answers/chtypes/v1/manifests/26.8"
                conn.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {ua['User-Agent']}\r\n\r\n".encode())
                time.sleep(4 * SLOW_BYTE_S)
                early = got = conn.recv(65536)
                while not got.endswith(until):
                    more = conn.recv(65536)
                    assert more, f"the answer ended at {got!r}, before {until!r}"
                    got += more
            return early, got

        early, _ = arriving(b"HTTP/1.1 200 OK\r\n")
        assert 0 < len(early) < 10, f"slow head: {early!r} arrived at once"
        early, got = arriving(b'{"ok":true}')
        assert early.partition(b"\r\n\r\n")[1], f"slow body: its head did not arrive at once: {early!r}"
        assert b'{"ok":true}' not in early, "slow body: the whole body arrived at once"
        early, got = arriving(b"\r\n\r\n")
        assert got.startswith(b"220 "), f"not_http sent {got!r}"

        # 18. A stand-in proxy: closed until it is opened, then counted, over TLS
        # and in the clear, each with its own credentials and no other's.
        try:
            get(f"{origin}/_proxy/s-secure-case")
            raise AssertionError("a proxy that was never opened answered")
        except urllib.error.HTTPError as e:
            assert e.code == 404, f"a proxy that was never opened answered {e.code}"
        state.open_proxy({"id": "planted-proxy", "env": {"A": "https://user:p%40ss@{proxy}", "B": "http://{proxy}"}}, port1, int(secure["origin"].rsplit(":", 1)[1]))

        def seen() -> dict[str, Any]:
            return json.loads(get(f"{origin}/_proxy/s-planted-proxy").read())

        assert seen() == {"listening": True, "connections": []}, f"before any client: {seen()}"
        host, port = state.proxies["planted-proxy"].at.split(":")
        basic = "Basic " + base64.b64encode(b"user:p@ss").decode()

        def ask(over_tls: bool, head: str) -> bytes:
            with socket.create_connection((host, int(port)), timeout=5) as raw:
                conn = ssl.create_default_context(cadata=secure["ca"]).wrap_socket(raw, server_hostname=host) if over_tls else raw
                conn.sendall(head.encode())
                answer = conn.recv(65536)
                if b" 200 " in answer and head.startswith("CONNECT"):
                    inner = ssl.create_default_context(cadata=secure["ca"])
                    if over_tls:
                        return answer  # TLS inside TLS is what the bindings' own cases hold
                    with inner.wrap_socket(conn, server_hostname="registry.invalid") as through:
                        through.sendall(f"GET /v2/s-secure-case/chtypes/v1/manifests/26.8 HTTP/1.1\r\nHost: x\r\nUser-Agent: {ua['User-Agent']}\r\n\r\n".encode())
                        answer = through.recv(65536)
                        while b"from the https origin" not in answer and (more := through.recv(65536)):
                            answer += more
                return answer

        connect = "CONNECT registry.invalid:443 HTTP/1.1\r\n"
        assert b" 200 " in ask(True, f"{connect}Proxy-Authorization: {basic}\r\n\r\n"), "the right credentials over TLS were refused"
        assert b" 407 " in ask(True, f"{connect}\r\n"), "no credentials over TLS were taken"
        assert b" 407 " in ask(False, f"{connect}Proxy-Authorization: {basic}\r\n\r\n"), "the other value's credentials were taken in the clear"
        assert ask(False, f"{connect}\r\n").endswith(b"from the https origin"), "the tunnel did not reach the https origin"
        plain = ask(False, f"GET http://registry.invalid/v2/s-raw-head/x HTTP/1.1\r\nHost: registry.invalid\r\nUser-Agent: {ua['User-Agent']}\r\n\r\n")
        assert b" 404 " in plain, f"a request in the clear did not reach the primary origin: {plain!r}"
        came = seen()
        assert came["listening"] and [c["tls"] for c in came["connections"]] == [True, True, False, False, False], f"the connections were counted as {came}"
        assert not any(basic in c["first"] for c in came["connections"][:2]), "what was sent over TLS is among the first bytes"
        assert basic in came["connections"][2]["first"], "credentials in the clear are not among the first bytes"
        assert [c["sent"] > 0 for c in came["connections"]] == [True, True, False, False, False], f"sent inside TLS: {came}"
        # A certificate that does not verify, and what a client that takes it sends.
        for wrong, reason in zip(BAD_CERTIFICATES, ("issuer certificate", "IP address mismatch", "expired"), strict=True):
            case_id = f"planted-{wrong}"
            host, port = state.open_proxy({"id": case_id, "env": {"A": "https://{proxy}"}}, port1, port1, wrong).at.split(":")
            try:
                ask(True, f"{connect}\r\n")
                raise AssertionError(f"a proxy with a certificate of kind {wrong} was accepted")
            except ssl.SSLCertVerificationError as e:
                assert reason in str(e), f"{wrong}: {e}"
            careless = ssl._create_unverified_context()  # noqa: S323
            with socket.create_connection((host, int(port)), timeout=5) as raw, careless.wrap_socket(raw) as conn:
                conn.sendall(connect.encode() + b"\r\n")
                conn.recv(1)
            sent = [c["sent"] for c in json.loads(get(f"{origin}/_proxy/s-{case_id}").read())["connections"]]
            assert sent == [0, len(connect) + 2], f"{wrong}: sent inside TLS {sent}"
    finally:
        srv1.shutdown()
        srv2.shutdown()
        if state.secure_server is not None:
            state.secure_server.shutdown()


if __name__ == "__main__":
    sys.exit(main())
