"""The v1 transport: `file://`/`http(s)://` GETs, retries, redirects, auth.

docs/guides/fetch-v1.md "Sources": an ordered base list with fallback, one
retry table (the generated constants are its normative copy), redirects that
drop `Authorization` on every hop, the anonymous Bearer-token flow for
mirrors, a static `CHTYPES_DOWNLOAD_TOKEN` bearer, `HTTPS_PROXY`/
`NO_PROXY` and the system certificate store, and size caps.

Nothing here decides fetch-layer policy (tag vs. digest 404 semantics,
UNPUBLISHED vs. SOURCE_UNREACHABLE): this module raises a small, untyped-by-
meaning set of internal exceptions and leaves translating them to the
higher-level `_oci`/`_referrers`/`_ensure` modules, because the same
HTTP outcome (a 404) means a different thing depending on whether the path
was a tag or a digest (layout-v2 spec §7.5/§10 A5).
"""

from __future__ import annotations

import http.client
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

from chtypes._advisory import Revocation
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._retired import retired_text, revoked_410, revoked_410_text

__all__ = [
    "USER_AGENT",
    "Clock",
    "ForbiddenHttpError",
    "FetchPolicy",
    "GoneHttpError",
    "HttpResponse",
    "NotFoundHttpError",
    "OversizeHttpError",
    "RetiredHttpError",
    "RetryPolicy",
    "RevokedHttpError",
    "TransportError",
    "UnauthorizedHttpError",
    "UnreachableHttpError",
    "fetch_from_bases",
    "get_json",
]

_USER_AGENT_DEV_VERSION = "0.0.0-dev"


def _user_agent() -> str:
    """`chtypes-python/<version>`, the User-Agent on every request this module
    makes (docs/guides/fetch-v1.md section 2): delivery hosts may refuse a
    generic library agent such as `Python-urllib/3.x`. The version is the
    installed package's own; a source tree that was never installed reports
    `0.0.0-dev`, and the header is never omitted."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        v = version("chtypes")
    except PackageNotFoundError:
        v = _USER_AGENT_DEV_VERSION
    return f"chtypes-python/{v or _USER_AGENT_DEV_VERSION}"


USER_AGENT = _user_agent()

_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

# Well-known Linux CA bundle locations, tried only when ssl's own default
# verify paths resolve to nothing AND neither SSL_CERT_FILE nor
# SSL_CERT_DIR is set. python-build-standalone's OpenSSL (what `uv` installs
# on Linux) may ship with no compiled-in default path at all (PLAN "Lane
# Python" risk; `measured` only by the v1-network CI job, not locally).
_LINUX_CA_BUNDLE_FALLBACKS = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch
    "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL, Fedora, CentOS, Amazon Linux
    "/etc/ssl/cert.pem",  # Alpine, FreeBSD, some musl builds
)


class TransportError(Exception):
    """Base of every exception this module raises. `not_found` is true on the
    failure of a lookup some base answered 404: that base said it has no such
    document, whatever became of the others."""

    not_found: bool = False


class NotFoundHttpError(TransportError):
    """A 404 (or, for a `file://` base, a missing path)."""


class AliasNotFoundError(TransportError):
    """`mode="alias"`: every configured base answered the alias tag 404 (or,
    for a `file://` base, has no such path). The one alias outcome the caller
    answers with the tag itself (docs/guides/fetch-v1.md §3)."""


class UnauthorizedHttpError(TransportError):
    """A 401 that is not (or is no longer) resolvable by the anonymous token flow."""

    def __init__(self, message: str, *, www_authenticate: str | None = None) -> None:
        super().__init__(message)
        self.www_authenticate = www_authenticate


class ForbiddenHttpError(TransportError):
    """A 403."""


class UnreachableHttpError(TransportError):
    """A connection-level failure, or an HTTP-level failure after exhausting
    the retry table (including a digest 404 retried on the last base, a
    host fault per layout-v2 spec §7.5)."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class OversizeHttpError(TransportError):
    """A response body exceeded the caller's declared size cap."""


class GoneHttpError(TransportError):
    """A 410 (`RETIRED_STATUSES`; docs/guides/fetch-v1.md §2): permanent, so
    never retried and never a reason to try the next base, the referrers
    fallback tag or the plain tag after an alias. Every loop over bases or
    candidates lets it through at once."""


class RetiredHttpError(GoneHttpError):
    """A retired repository (`RETIRED_STATUSES`, a 410; docs/guides/fetch-v1.md
    §2). Its text names the URL that answered and carries the registry's
    message, made safe to print (`_retired.retired_message`)."""


class RevokedHttpError(GoneHttpError):
    """A 410 whose body says the tag is revoked (generation 2; docs/guides/
    fetch-v1.md, "Build-level revocation"). Its text names the URL that
    answered and the advisories, made safe to print; `revocation` carries them
    (unsigned: the body is not signed)."""

    def __init__(self, message: str, *, revocation: Revocation) -> None:
        super().__init__(message)
        self.revocation = revocation


class DeadlineExceededError(UnreachableHttpError):
    """The installed-build revocation check passed its one deadline
    (`FetchPolicy.deadline`)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


def gone_error(url: str, status: int, body: bytes, *, revocation: bool) -> GoneHttpError:
    """The error for a 410: `RevokedHttpError` when revocation is on and the
    body's `errors[0].detail.revoked` is an object, else a retired repository's."""
    if revocation:
        advisories = revoked_410(body)
        if advisories is not None:
            return RevokedHttpError(
                f"{url} answered {status} Gone: {revoked_410_text(advisories)}",
                revocation=Revocation(signed=False, manifest="", advisories=advisories),
            )
    return RetiredHttpError(retired_text(url, status, body))


class Clock:
    """The real wall clock. Tests inject a fake with the same interface so
    retry cases run instantly and sleeps are asserted exactly."""

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


@dataclass(frozen=True)
class RetryPolicy:
    """The one retry table every v1 fetcher shares (constants: `retry`)."""

    attempts: int = C.RETRY_ATTEMPTS
    first_wait_s: float = C.RETRY_FIRST_WAIT_S
    multiplier: float = C.RETRY_MULTIPLIER
    retry_statuses: frozenset[int] = field(default_factory=lambda: frozenset(C.RETRY_STATUSES))
    retry_after_statuses: frozenset[int] = field(
        default_factory=lambda: frozenset(C.RETRY_AFTER_STATUSES)
    )

    def wait_before_attempt(self, attempt_index: int) -> float:
        """The planned backoff before retry number `attempt_index` (0-based:
        0 is the wait before the second overall attempt)."""
        return self.first_wait_s * (self.multiplier**attempt_index)

    def remaining_budget_s(self, attempt_index: int) -> float:
        """The sum of every planned wait from `attempt_index` through the
        last retry. A `Retry-After` that exceeds this is refused outright
        (constants: `retry_after_over_budget: "refuse"`) rather than
        shortened — `decided-here`, since the spec states the rule but not
        the exact budget arithmetic: the remaining planned schedule is the
        only number already fixed by the shared retry table."""
        return sum(self.wait_before_attempt(i) for i in range(attempt_index, self.attempts - 1))


def _channel_revocation() -> bool:
    # Read when a policy is made, so the contract a test selected is the one a
    # policy built inside it speaks. Imported late: _channel imports the fetch
    # layer's other modules.
    from chtypes._ocifetch import _channel

    return _channel.active().revocation


@dataclass(frozen=True)
class FetchPolicy:
    """Per-request configuration: auth, timeouts, redirect and proxy limits.

    `revocation` reads a 410 whose body says the tag is revoked as
    `RevokedHttpError` (generation 2; off, every 410 is a retired repository's).
    `deadline`, a `time.monotonic()` time, bounds every request made under this
    policy: the installed-build revocation check's one deadline. `past_refusal`
    sends a lookup on to the next base after a 401 or a 403, as after a 404 or a
    5xx: the documents of a signature lookup (docs/guides/fetch-v1.md §4)."""

    token: str | None = None
    max_redirects: int = C.MAX_REDIRECTS
    connect_timeout_s: float = C.CONNECT_TIMEOUT_S
    idle_timeout_s: float = C.IDLE_READ_TIMEOUT_S
    clock: Clock = field(default_factory=Clock)
    revocation: bool = field(default_factory=_channel_revocation)
    deadline: float | None = None
    past_refusal: bool = False


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes
    url: str


def _default_ssl_context() -> ssl.SSLContext:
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never auto-follow: `urlopen` raises `HTTPError` on every 3xx instead,
    so the caller controls hop counting and `Authorization` dropping."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


def _opener(url: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_NoRedirect()]
    if urlsplit(url).scheme == "https":
        handlers.append(urllib.request.HTTPSHandler(context=_default_ssl_context()))
    # build_opener adds the rest of the defaults (ProxyHandler among them,
    # which reads HTTPS_PROXY/HTTP_PROXY/NO_PROXY from the environment) for
    # any handler class not already supplied above.
    return urllib.request.build_opener(*handlers)


def _single_request(
    url: str, *, headers: Mapping[str, str], policy: FetchPolicy, max_bytes: int | None
) -> HttpResponse:
    # The one place a request is built: manifests, blobs, referrers, tag
    # lists, token exchanges and every redirect hop all arrive here, so the
    # agent is set here and nowhere else. It overrides any caller-supplied one.
    sent = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
    sent["User-Agent"] = USER_AGENT
    req = urllib.request.Request(url, method="GET", headers=sent)
    timeout = policy.connect_timeout_s + policy.idle_timeout_s
    if policy.deadline is not None:
        remaining = policy.deadline - time.monotonic()
        if remaining <= 0:
            raise DeadlineExceededError(f"{url}: the deadline had passed")
        timeout = min(timeout, remaining)
    try:
        with _opener(url).open(req, timeout=timeout) as resp:
            body = _read_capped(resp, max_bytes, url)
            if policy.deadline is not None and time.monotonic() > policy.deadline:
                raise DeadlineExceededError(f"{url}: the deadline passed while reading it")
            return HttpResponse(
                status=resp.status, headers=dict(resp.headers), body=body, url=resp.geturl()
            )
    except urllib.error.HTTPError as e:
        try:
            if e.code in C.RETIRED_STATUSES:
                # Only the registry's message is wanted from a retired
                # repository's answer: at most RETIRED_BODY_MAX_BYTES of it,
                # and a body that fails part way is no body.
                try:
                    body = e.read(C.RETIRED_BODY_MAX_BYTES)
                except (OSError, ValueError, AttributeError):
                    body = b""
            else:
                body = _read_capped(e, max_bytes, url) if e.code not in _REDIRECT_CODES else b""
        finally:
            e.close()
        return HttpResponse(status=e.code, headers=dict(e.headers or {}), body=body, url=url)
    except urllib.error.URLError as e:
        # docs/guides/fetch-v1.md §2 lists "a timeout... [or] a connection
        # refusal" together as reasons bases are tried in order, but
        # `connection-refused-then-next-base` (sleeps: []) vs
        # `stall-timeout-retried` (sleeps: [4]) draw a real line within
        # that: nothing is even listening on a refused port — waiting and
        # retrying the SAME base cannot change that — so it skips this
        # base's own backoff schedule entirely and fails over immediately,
        # while a stall/timeout (the remote may just be slow) still gets
        # the standard retry table first.
        retryable = not isinstance(e.reason, ConnectionRefusedError)
        raise UnreachableHttpError(f"{url}: {e.reason}", retryable=retryable) from e
    except (TimeoutError, ConnectionError, OSError) as e:
        retryable = not isinstance(e, ConnectionRefusedError)
        raise UnreachableHttpError(f"{url}: {e}", retryable=retryable) from e


def _read_capped(fp, max_bytes: int | None, url: str = "") -> bytes:  # noqa: ANN001
    """Read a body, at most `max_bytes` of it. Only an oversize body is
    `OversizeHttpError`. A body that ends before its declared Content-Length
    (CPython hands back the short bytes without raising when the peer closes
    cleanly), or `IncompleteRead`, is a transport failure: a retryable
    `UnreachableHttpError` (docs/guides/fetch-v1.md §7)."""
    try:
        chunk = fp.read() if max_bytes is None else fp.read(max_bytes + 1)
    except http.client.IncompleteRead as e:
        raise UnreachableHttpError(
            f"{url}: response body cut off after {len(e.partial)} bytes", retryable=True
        ) from e
    if max_bytes is not None and len(chunk) > max_bytes:
        raise OversizeHttpError(f"response exceeded {max_bytes} bytes")
    headers = getattr(fp, "headers", None)
    declared = headers.get("Content-Length") if headers is not None else None
    if declared is not None and declared.strip().isdigit() and len(chunk) < int(declared):
        raise UnreachableHttpError(
            f"{url}: response body cut off after {len(chunk)} of {int(declared)} bytes",
            retryable=True,
        )
    return chunk


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return (parts.scheme, parts.hostname or "", parts.port)


def _parse_retry_after(headers: Mapping[str, str], clock: Clock) -> float | None:
    raw = None
    for k, v in headers.items():
        if k.lower() == "retry-after":
            raw = v.strip()
            break
    if not raw:
        return None
    if raw.isdigit():
        return float(raw)
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    base = None
    for k, v in headers.items():
        if k.lower() == "date":
            try:
                base = parsedate_to_datetime(v)
                if base.tzinfo is None:
                    base = base.replace(tzinfo=UTC)
            except (TypeError, ValueError):
                base = None
            break
    if base is None:
        base = datetime.fromtimestamp(clock.now(), tz=UTC)
    return max(0.0, (target - base).total_seconds())


def _parse_bearer_challenge(header: str) -> dict[str, str] | None:
    """`WWW-Authenticate: Bearer realm="...",service="...",scope="..."`."""
    header = header.strip()
    if not header.lower().startswith("bearer"):
        return None
    params: dict[str, str] = {}
    rest = header[len("bearer") :].strip()
    for part in rest.split(","):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        params[key.strip()] = value.strip().strip('"')
    return params if "realm" in params else None


def _anon_token(params: Mapping[str, str], policy: FetchPolicy) -> str | None:
    """The anonymous Bearer-token flow mirrors use: a plain GET to the
    challenge's `realm`, with `service`/`scope` as query parameters, anonymous
    (no credentials of ours), returning `{"token": "..."}` (or `access_token`)."""
    realm = params["realm"]
    query = {k: v for k, v in params.items() if k in ("service", "scope")}
    from urllib.parse import urlencode

    url = realm + ("&" if "?" in realm else "?") + urlencode(query) if query else realm
    try:
        resp = _single_request(url, headers={}, policy=policy, max_bytes=C.BUNDLE_MAX_BYTES)
    except TransportError:
        return None
    if resp.status != 200:
        return None
    try:
        payload = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    token = payload.get("token") or payload.get("access_token")
    return token if isinstance(token, str) else None


def _http_get_once(
    url: str,
    *,
    accept: Sequence[str] | None,
    max_bytes: int | None,
    policy: FetchPolicy,
    treat_404_as_retryable: bool,
    retry: RetryPolicy,
) -> HttpResponse:
    """One logical request against one base: follows redirects (dropping
    `Authorization` on every hop), runs the anonymous token flow on a first
    401, and applies the shared retry table for transient statuses."""
    headers: dict[str, str] = {}
    if accept:
        headers["Accept"] = ", ".join(accept)
    if policy.token:
        headers["Authorization"] = f"Bearer {policy.token}"
    tried_anon_flow = False
    attempt = 0
    current_url = url
    hops = 0
    while True:
        try:
            resp = _single_request(current_url, headers=headers, policy=policy, max_bytes=max_bytes)
        except UnreachableHttpError as e:
            if not e.retryable or attempt >= retry.attempts - 1:
                raise
            policy.clock.sleep(retry.wait_before_attempt(attempt))
            attempt += 1
            continue

        if resp.status in _REDIRECT_CODES:
            hops += 1
            if hops > policy.max_redirects:
                raise UnreachableHttpError(f"{url}: exceeded {policy.max_redirects} redirects")
            location = resp.headers.get("Location") or resp.headers.get("location")
            if not location:
                raise UnreachableHttpError(f"{url}: redirect with no Location header")
            current_url = urljoin(current_url, location)
            # Drop Authorization on every hop, not only cross-origin ones:
            # redirects commonly land on a storage origin where our bearer
            # (static or anonymous) would be both wrong and a leak (layout-v2
            # spec §10 A7/A8). `decided-here`: stronger than "cross-origin
            # only", chosen because A8 says the download token is "never
            # forwarded across a redirect" without that qualifier.
            headers.pop("Authorization", None)
            continue

        if resp.status in C.RETIRED_STATUSES:
            # A retired repository: permanent, never retried, and the
            # exception ends fetch_from_bases's loop over bases.
            raise gone_error(current_url, resp.status, resp.body, revocation=policy.revocation)

        if resp.status == 401:
            if not tried_anon_flow and not policy.token:
                challenge = resp.headers.get("WWW-Authenticate") or resp.headers.get(
                    "www-authenticate"
                )
                params = _parse_bearer_challenge(challenge) if challenge else None
                if params:
                    tried_anon_flow = True
                    token = _anon_token(params, policy)
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                        continue
            raise UnauthorizedHttpError(
                f"{current_url}: 401", www_authenticate=resp.headers.get("WWW-Authenticate")
            )

        if resp.status == 403:
            raise ForbiddenHttpError(f"{current_url}: 403")

        if resp.status == 404:
            if not treat_404_as_retryable:
                raise NotFoundHttpError(f"{current_url}: 404")
            if attempt >= retry.attempts - 1:
                failure = UnreachableHttpError(
                    f"{current_url}: 404 after {attempt + 1} attempts (a listed digest that "
                    f"404s is a host fault)",
                    retryable=True,
                )
                failure.not_found = True
                raise failure
            policy.clock.sleep(retry.wait_before_attempt(attempt))
            attempt += 1
            continue

        if 200 <= resp.status < 300:
            return resp

        if resp.status in retry.retry_statuses:
            if attempt >= retry.attempts - 1:
                raise UnreachableHttpError(
                    f"{current_url}: HTTP {resp.status} after {attempt + 1} attempts",
                    retryable=True,
                )
            wait = retry.wait_before_attempt(attempt)
            if resp.status in retry.retry_after_statuses:
                requested = _parse_retry_after(resp.headers, policy.clock)
                if requested is not None:
                    budget = retry.remaining_budget_s(attempt)
                    if requested > budget:
                        raise UnreachableHttpError(
                            f"{current_url}: Retry-After {requested:g}s exceeds the "
                            f"{budget:g}s remaining retry budget; refusing rather than "
                            f"shortening it",
                            retryable=False,
                        )
                    wait = requested
            policy.clock.sleep(wait)
            attempt += 1
            continue

        raise UnreachableHttpError(
            f"{current_url}: HTTP {resp.status} (not retryable)", retryable=False
        )


def _file_path_for(base: str, path: str) -> str:
    # layout-v2 / PLAN §3.2: "never append a query string to a `file://`
    # URL"; a file base names the repository path directly, so joining is
    # plain string concatenation of the URL path components, never urljoin
    # (which would reinterpret `..` or drop the base's own path).
    base_parts = urlsplit(base)
    joined = urlunsplit((base_parts.scheme, base_parts.netloc, base_parts.path + path, "", ""))
    from urllib.request import url2pathname

    return url2pathname(urlsplit(joined).path)


def _v2_url(base: str, path: str) -> str:
    """The OCI distribution-spec prefix: every http(s) request's wire path is
    `<scheme>://<authority>/v2<base-path><path>` — the client splices `/v2/`
    in itself, immediately after the authority, the same place a real
    repository name sits (docs/guides/fetch-v1.md §10 "`{base}` per
    transport"). `constants.json`'s `default_bases` carries no `/v2/` for
    the same reason: it is the fixed distribution-spec prefix every request
    carries, not part of the repository-qualified base. `file://` bases are
    not run through this — their own base string already bakes in the
    equivalent path segment."""
    parts = urlsplit(base)
    base_path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, f"/v2{base_path}{path}", "", ""))


def _fetch_file(base: str, path: str, *, max_bytes: int | None) -> HttpResponse:
    fs_path = _file_path_for(base, path)
    try:
        with open(fs_path, "rb") as f:
            body = _read_capped(f, max_bytes)
    except FileNotFoundError as e:
        raise NotFoundHttpError(f"{base}{path}: not found ({fs_path})") from e
    return HttpResponse(status=200, headers={}, body=body, url=f"file://{fs_path}")


def fetch_from_bases(
    bases: Sequence[str],
    path: str,
    *,
    mode: str,
    accept: Sequence[str] | None = None,
    max_bytes: int | None = None,
    policy: FetchPolicy,
    retry: RetryPolicy,
    query: str | None = None,
) -> HttpResponse:
    """GET `path` off the first base that serves it, in order.

    `query` (a raw, already-encoded query string, no leading `?`) is
    appended only for an `http`/`https` base — PLAN §3.2's "Client rules
    this forces": "never append a query string to a `file://` URL". A
    file-served route tree therefore sees the plain path only; server-side
    `artifactType` filtering is an HTTP-only convenience on top of this
    fetcher's own client-side filter, never something a `file://` fixture
    needs to understand.

    `mode` is `"tag"` or `"digest"` (layout-v2 spec §7.5 / §10 A5):

    - `tag`: a 404 moves to the next base; if every base 404s, the final
      exception is `NotFoundHttpError` (the caller raises
      `ArtifactUnpublishedError`). A transient failure also moves to the
      next base; if every base is unreachable, the final exception is
      `UnreachableHttpError`.
    - `digest`: a 404 moves to the next base, except on the LAST base,
      where it is retried within the shared budget before giving up — a
      listed digest that 404s is a host fault, never "unpublished", so the
      final exception for this mode is always `UnreachableHttpError`.
    - `alias`: the dev channel's alias tag (docs/guides/fetch-v1.md §3). A 404
      moves to the next base, as for a tag, but only a 404 on EVERY base is
      "not found" (`AliasNotFoundError`, which the caller answers with the tag
      itself). Any other failure on any base is raised as that failure, as the
      tag would get it, so a transient error can never route a request to the
      tag, which may name a build of another fingerprint.

    `decided-here` (the spec does not state it): when bases disagree — some
    404, some unreachable — the outcome follows the LAST base tried, since
    bases are an explicit preference order and the last one is the final
    word a caller configured.

    A 401 or a 403 ends the loop on the base that answered it, unless the policy
    says `past_refusal`: then the next base is tried, and when none serves `path`
    the first such refusal is raised.

    In every mode a 410 (`GoneHttpError`: a retired repository, or under
    generation 2 a revoked tag) ends the
    loop on the base that answered it: it is permanent, never a reason to try
    the next base, and in `alias` mode never a reason to fall back to the tag.
    """
    if not bases:
        raise UnreachableHttpError("no base URLs configured")
    last_index = len(bases) - 1
    last_error: TransportError | None = None
    not_found = False  # some base answered 404
    refused: TransportError | None = None  # the first 401 or 403 gone past
    alias_failure: TransportError | None = None  # mode="alias": a base's non-404 failure
    for i, base in enumerate(bases):
        is_last = i == last_index
        scheme = urlsplit(base).scheme
        if scheme not in C.ALLOWED_SCHEMES:
            raise UnreachableHttpError(f"{base}: scheme not in {C.ALLOWED_SCHEMES}")
        try:
            if scheme == "file":
                return _fetch_file(base, path, max_bytes=max_bytes)
            full_path = f"{path}?{query}" if query else path
            return _http_get_once(
                _v2_url(base, full_path),
                accept=accept,
                max_bytes=max_bytes,
                policy=policy,
                treat_404_as_retryable=(mode == "digest" and is_last),
                retry=retry,
            )
        except NotFoundHttpError as e:
            last_error = e
            not_found = True
            continue
        except UnreachableHttpError as e:
            last_error = e
            not_found = not_found or e.not_found
            alias_failure = e
            continue
        except TransportError as e:
            if policy.past_refusal and isinstance(e, (UnauthorizedHttpError, ForbiddenHttpError)):
                last_error = refused = refused or e
                continue
            e.not_found = not_found
            raise
    assert last_error is not None
    if refused is not None:
        refused.not_found = not_found
        raise refused
    if mode == "alias":
        if alias_failure is None:
            raise AliasNotFoundError(f"{path}: not found on any configured base")
        last_error = alias_failure
    if mode == "tag" and isinstance(last_error, NotFoundHttpError):
        raise last_error
    if isinstance(last_error, (UnauthorizedHttpError, ForbiddenHttpError)):
        raise last_error
    failure = UnreachableHttpError(f"{path}: unreachable on every configured base ({last_error})")
    failure.not_found = not_found
    raise failure from last_error


def get_json(
    bases: Sequence[str],
    path: str,
    *,
    mode: str,
    accept: Sequence[str] | None,
    max_bytes: int,
    policy: FetchPolicy,
    retry: RetryPolicy,
    query: str | None = None,
) -> tuple[dict, HttpResponse]:
    """`fetch_from_bases` plus strict JSON decoding, for manifests, indexes
    and referrer listings. Raises `OversizeHttpError` via the body cap and
    lets a `json.JSONDecodeError` propagate (the caller maps it to CORRUPT)."""
    resp = fetch_from_bases(
        bases,
        path,
        mode=mode,
        accept=accept,
        max_bytes=max_bytes,
        policy=policy,
        retry=retry,
        query=query,
    )
    return json.loads(resp.body.decode("utf-8")), resp
