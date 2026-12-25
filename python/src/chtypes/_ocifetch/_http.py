"""The v1 transport's rules: `file://`/`http(s)://` GETs, retries, redirects, auth.

docs/guides/fetch-v1.md "Sources": an ordered base list with fallback, one
retry table (the generated constants are its normative copy), redirects and
credentials (each request and the redirects that follow it are one chain, and a
credential belongs to the origin it started at), the anonymous Bearer-token flow
for mirrors, a static `CHTYPES_DOWNLOAD_TOKEN` bearer, and size caps. `_urls`
decides where a request may go and `_transport` makes it. A base is an
`_checked.Address`, and no request is built from anything else.

Nothing here decides fetch-layer policy (tag vs. digest 404 semantics,
UNPUBLISHED vs. SOURCE_UNREACHABLE): this module raises a small, untyped-by-
meaning set of internal exceptions and leaves translating them to the
higher-level `_oci`/`_referrers`/`_ensure` modules, because the same
HTTP outcome (a 404) means a different thing depending on whether the path
was a tag or a digest (layout-v2 spec §7.5/§10 A5).

An exception raised here chains nothing: an error object holds no more of what a
server sent than its text may (docs/guides/fetch-v1.md §8).
"""

from __future__ import annotations

import http.client
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from chtypes._advisory import Revocation
from chtypes._ocifetch import _checked, _strict_json, _transport, _urls
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._checked import Address
from chtypes._ocifetch._errors import SourceIncompatibleError, UnreadableDocumentError
from chtypes._ocifetch._printed import options_repr
from chtypes._ocifetch._retired import retired_text, revoked_410, revoked_410_text

__all__ = [
    "USER_AGENT",
    "CallEndedError",
    "CallState",
    "Clock",
    "ForbiddenHttpError",
    "FetchPolicy",
    "GoneHttpError",
    "HttpResponse",
    "NotFoundHttpError",
    "OversizeHttpError",
    "RefusedHttpError",
    "RetiredHttpError",
    "RetryPolicy",
    "RevokedHttpError",
    "SourceRefusedError",
    "TransportError",
    "UnauthorizedHttpError",
    "UnreachableHttpError",
    "fetch_from_base",
    "fetch_from_bases",
    "get_json",
    "json_object",
    "over_bases",
    "unresolved_among",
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


class TransportError(Exception):
    """Base of every exception this module raises. `not_found` is true on the
    failure of a lookup some base answered 404: that base said it has no such
    document, whatever became of the others. `kind` is the class of a request that
    got no whole answer (docs/guides/fetch-v1.md §7), and None when some server
    answered."""

    not_found: bool = False
    kind: str | None = None


class NotFoundHttpError(TransportError):
    """A 404 (or, for a `file://` base, a missing path)."""


class AliasNotFoundError(TransportError):
    """`mode="alias"`: every configured base answered the alias tag 404 (or,
    for a `file://` base, has no such path). The one alias outcome the caller
    answers with the tag itself (docs/guides/fetch-v1.md §3)."""


class RefusedHttpError(TransportError):
    """A 401 or a 403. `url` is what was asked for, as a message may show it."""

    status = 0

    def __init__(self, message: str, *, url: str = "") -> None:
        super().__init__(message)
        self.url = url


class UnauthorizedHttpError(RefusedHttpError):
    """A 401 that is not (or is no longer) resolvable by the anonymous token flow."""

    status = 401


class ForbiddenHttpError(RefusedHttpError):
    """A 403."""

    status = 403


class UnreachableHttpError(TransportError):
    """A connection-level failure, or an HTTP-level failure after exhausting
    the retry table (including a digest 404 retried on the last base, a
    host fault per layout-v2 spec §7.5)."""

    def __init__(self, message: str, *, retryable: bool = True, kind: str | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.kind = kind


class OversizeHttpError(TransportError):
    """A response body exceeded the caller's declared size cap."""


class CallEndedError(TransportError):
    """A failure that ends the call wherever it is met: it is never retried, and never a
    reason to try the next base, the next candidate, the referrers fallback tag or the
    plain tag after an alias. Every loop over any of those lets it through at once."""


class SourceRefusedError(CallEndedError, SourceIncompatibleError):
    """What this package does not read from or ask through: a file that lies outside its
    registry's folder (docs/guides/fetch-v1.md §3, "Checked names"), and a proxy whose
    own address is `https://` (§2). Nothing was read and nothing was connected to."""


class GoneHttpError(CallEndedError):
    """A 410 (`RETIRED_STATUSES`; docs/guides/fetch-v1.md §2): permanent."""


class RetiredHttpError(GoneHttpError):
    """A retired repository (`RETIRED_STATUSES`, a 410; docs/guides/fetch-v1.md
    §2). Its text names the URL the request started at and carries the registry's
    message, made safe to print (`_retired.retired_message`)."""


class RevokedHttpError(GoneHttpError):
    """A 410 whose body says the tag is revoked (generation 2; docs/guides/
    fetch-v1.md, "Build-level revocation"). Its text names the URL the request
    started at and the advisories, made safe to print; `revocation` carries them
    (unsigned: the body is not signed)."""

    def __init__(self, message: str, *, revocation: Revocation) -> None:
        super().__init__(message)
        self.revocation = revocation


class DeadlineExceededError(UnreachableHttpError):
    """The installed-build revocation check passed its one deadline
    (`FetchPolicy.deadline`)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False, kind="read-timeout")


def gone_error(url: str, status: int, body: bytes, *, revocation: bool) -> GoneHttpError:
    """The error for a 410: `RevokedHttpError` when revocation is on and the
    body's `errors[0].detail.revoked` is an object, else a retired repository's."""
    if revocation:
        revoked = revoked_410(body)
        if revoked is not None:
            advisories, more = revoked
            return RevokedHttpError(
                f"{url} answered {status} Gone: {revoked_410_text(advisories, more)}",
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


class CallState:
    """What the requests of one call share: the one limit for asking again for a
    host that does not resolve (docs/guides/fetch-v1.md §7), and what the call's
    result has to say of what its requests were answered."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self._dns_failed: float | None = None
        self._dns_waits = 0

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def token_server_unread(self, realm: _urls.Url) -> None:
        start = "chtypes: the token server at "
        if not any(w.startswith(start) for w in self.warnings):
            self.warn(
                f"{start}{_urls.origin_text(realm)} sent an answer that could not be read; "
                f"the request goes on without a token"
            )

    def dns_failed(self, clock: Clock) -> None:
        if self._dns_failed is None:
            self._dns_failed = clock.now()

    def wait_for_dns(self, clock: Clock) -> bool:
        """Wait before a host that did not resolve is asked for again, or False
        when the call has spent its time on that."""
        assert self._dns_failed is not None
        if (
            self._dns_waits >= int(C.DNS_TOTAL_S / C.DNS_WAIT_S)
            or clock.now() - self._dns_failed >= C.DNS_TOTAL_S
        ):
            return False
        self._dns_waits += 1
        clock.sleep(C.DNS_WAIT_S)
        return True


@dataclass(frozen=True)
class FetchPolicy:
    """Per-request configuration: auth, timeouts, redirect and proxy limits.

    `revocation` reads a 410 whose body says the tag is revoked as
    `RevokedHttpError` (generation 2; off, every 410 is a retired repository's).
    `deadline`, a `time.monotonic()` time, bounds every request made under this
    policy: the installed-build revocation check's one deadline. `past_refusal`
    sends a lookup on to the next base after a 401 or a 403, as after a 404 or a
    5xx: the documents of a signature lookup (docs/guides/fetch-v1.md §4). `call` is
    shared by every policy of one call, and `dataclasses.replace` keeps it."""

    token: str | None = field(default=None, repr=False)
    max_redirects: int = C.MAX_REDIRECTS
    connect_timeout_s: float = C.CONNECT_TIMEOUT_S
    idle_timeout_s: float = C.IDLE_READ_TIMEOUT_S
    clock: Clock = field(default_factory=Clock)
    revocation: bool = field(default_factory=_channel_revocation)
    deadline: float | None = None
    past_refusal: bool = False
    call: CallState = field(default_factory=CallState, compare=False, repr=False)

    __repr__ = options_repr


@dataclass(frozen=True)
class HttpResponse:
    """One answer. `headers` has every field sent, a repeated one more than once
    (`_transport.header_values`). Printed, it is its status alone: the rest may hold a
    token, or a query."""

    status: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    url: str = field(repr=False)


def _single_request(
    url: str,
    *,
    headers: Mapping[str, str],
    policy: FetchPolicy,
    max_bytes: int | None,
    read_gone: bool = True,
) -> HttpResponse:
    """One request: nothing is followed and nothing is retried. The body of a 200 is
    read, at most `max_bytes` of it, and, unless `read_gone` is false, a 410's; no
    other status's is. A failure is an `UnreachableHttpError` whose text is its
    class and names no URL, or the `SourceRefusedError` of a proxy that is not used.

    The one place a request is built: manifests, blobs, referrers, tag lists, token
    exchanges and every redirect hop all arrive here, so the agent is set here and
    nowhere else. It overrides any caller-supplied one."""
    sent = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
    sent["User-Agent"] = USER_AGENT

    def read(resp) -> HttpResponse:  # noqa: ANN001
        body = b""
        if resp.status == 200:
            body = _read_capped(resp, max_bytes)
        elif resp.status in C.RETIRED_STATUSES and read_gone:
            # Only the registry's message is wanted from a retired repository's
            # answer: at most RETIRED_BODY_MAX_BYTES of it, and a body that fails
            # part way is no body.
            try:
                body = resp.read(C.RETIRED_BODY_MAX_BYTES)
            except (OSError, ValueError, http.client.HTTPException, _transport.DeadlinePassed):
                body = b""
        return HttpResponse(status=resp.status, headers=resp.headers, body=body, url=url)

    limits = _transport.Limits(policy.connect_timeout_s, policy.idle_timeout_s, policy.deadline)
    direct = _urls.goes_direct(url, credential=any(k.lower() == "authorization" for k in sent))
    failure: TransportError
    try:
        return _transport.exchange(url, sent, limits, read, direct=direct)
    except _transport.DeadlinePassed:
        failure = DeadlineExceededError("no answer came before the deadline")
    except _transport.ProxyOverTLSError as e:
        failure = SourceRefusedError(str(e))
    except _transport.TransportFailure as e:
        failure = UnreachableHttpError(str(e), retryable=_transport.is_retried(e.kind), kind=e.kind)
    raise failure


def _read_capped(fp, max_bytes: int | None) -> bytes:  # noqa: ANN001
    """Read a body, and one byte more than `max_bytes` at most: with that the body is
    `OversizeHttpError`, and its end is not waited for. One that ends before its
    declared Content-Length (CPython hands back the short bytes without raising when
    the peer closes cleanly) is `IncompleteRead`, a transport failure
    (docs/guides/fetch-v1.md §7)."""
    chunk = fp.read() if max_bytes is None else fp.read(max_bytes + 1)
    if max_bytes is not None and len(chunk) > max_bytes:
        raise OversizeHttpError(f"the body is over its limit of {max_bytes} bytes")
    if getattr(fp, "length", None):  # what is left of an HTTPResponse's Content-Length
        raise http.client.IncompleteRead(b"")
    return chunk


_HTTP_DATE = re.compile(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,? ")


def _http_date(value: str) -> datetime | None:
    if not _HTTP_DATE.match(value):
        return None
    try:
        date = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError, IndexError):
        return None
    return date.replace(tzinfo=UTC) if date.tzinfo is None else date


def _parse_retry_after(headers: Mapping[str, str], clock: Clock) -> float | None:
    """`Retry-After` in seconds: digits alone, or an HTTP date read against the
    answer's own `Date`, else the clock. Anything else is None, and ignored. A number
    too large for a float is infinite, which is past any budget."""
    raw = next(iter(_transport.header_values(headers, "retry-after")), "")
    if re.fullmatch(r"[0-9]+", raw):
        return float(raw)
    target = _http_date(raw)
    if target is None:
        return None
    base = _http_date(next(iter(_transport.header_values(headers, "date")), ""))
    if base is None:
        base = datetime.fromtimestamp(clock.now(), tz=UTC)
    return max(0.0, (target - base).total_seconds())


def _seconds(value: float) -> str:
    return f"{value:.0f}s" if value < 1e12 else "over 1000000000000s"


@dataclass(frozen=True)
class _Answer:
    """What a chain ended on: the answer, the URL that sent it, and whether that is
    of another origin than the chain started at. `left` stays true of a chain that
    came back."""

    resp: HttpResponse
    at: _urls.Url
    elsewhere: bool
    left: bool


def _chain(
    first: _urls.Url,
    credential: str | None,
    *,
    accept: Sequence[str] | None,
    max_bytes: int | None,
    policy: FetchPolicy,
) -> _Answer:
    """One attempt at `first`: the request and the redirects that follow it, at most
    `policy.max_redirects` of them. A credential goes only to the origin the chain
    started at, and never again once a redirect has left it. The text of an
    `UnreachableHttpError` names no URL but the host that did not resolve and the
    origin a redirect led to."""
    current, left, followed = first, False, 0
    while True:
        elsewhere = not _urls.same_origin(first, current)
        headers = {"Accept": ", ".join(accept)} if accept else {}
        if credential is not None:
            headers["Authorization"] = f"Bearer {credential}"
        failed: UnreachableHttpError | None = None
        try:
            resp = _single_request(
                current.text,
                headers=headers,
                policy=policy,
                max_bytes=max_bytes,
                read_gone=not elsewhere,
            )
        except DeadlineExceededError:
            raise
        except UnreachableHttpError as e:
            text = str(e)
            if e.kind == "dns":
                text = f"the host {_urls.printable_host(current)} could not be resolved"
            elif elsewhere:
                text += f" (after a redirect to {_urls.origin_text(current)})"
            failed = UnreachableHttpError(text, retryable=e.retryable, kind=e.kind)
        if failed is not None:
            raise failed
        if resp.status not in _REDIRECT_CODES:
            return _Answer(resp, current, elsewhere, left)
        if followed == policy.max_redirects:
            raise UnreachableHttpError(
                f"more than {policy.max_redirects} redirects", retryable=False
            )
        try:
            current = _urls.next_hop(current, _transport.header_values(resp.headers, "location"))
        except _urls.RefusedURL as e:
            failed = UnreachableHttpError(f"a redirect was not followed: {e}", retryable=False)
        if failed is not None:
            raise failed
        followed += 1
        if not _urls.same_origin(first, current):
            left, credential = True, None


_CHALLENGE_UNREAD = "the login challenge could not be read"
_TOKEN_UNREAD = "the token server's answer could not be read"


def _anonymous_token(answer: _Answer, policy: FetchPolicy) -> tuple[str | None, str]:
    """The anonymous token a 401's Bearer challenge offers, or None, and then what
    could not be read, "" for nothing: the challenge, or a whole answer of 200 with
    no token that can be sent, which is one warning in a call too. One request, with
    no credential; nothing it answers is followed, retried or answered."""
    fields = _transport.header_values(answer.resp.headers, "www-authenticate")
    params, readable = _urls.bearer_challenge(fields)
    if not readable:
        return None, _CHALLENGE_UNREAD
    if params is None or "realm" not in params:
        return None, ""
    try:
        realm = _urls.realm_url(answer.at, params["realm"])
    except _urls.RefusedURL:
        return None, ""
    doc: object = None
    try:
        resp = _single_request(
            _urls.token_url(realm, params),
            headers={},
            policy=policy,
            max_bytes=C.BUNDLE_MAX_BYTES,
            read_gone=False,
        )
        if resp.status != 200:
            return None, ""
        doc = _strict_json.loads(resp.body)
    except (OversizeHttpError, _strict_json.NotJsonError):
        pass
    except (CallEndedError, DeadlineExceededError):
        raise
    except TransportError:
        return None, ""
    if isinstance(doc, dict):
        # Each key exactly, and `access_token` only in an answer with no `token`.
        token = doc["token"] if "token" in doc else doc.get("access_token")
        if _urls.is_bearer_token(token):
            return str(token), ""
    policy.call.token_server_unread(realm)
    return None, _TOKEN_UNREAD


def _http_get_once(
    first: _urls.Url,
    *,
    accept: Sequence[str] | None,
    max_bytes: int | None,
    policy: FetchPolicy,
    treat_404_as_retryable: bool,
    retry: RetryPolicy,
) -> HttpResponse:
    """One logical request against one base: `first`, its redirects, its retries, its
    `Retry-After` and its credentials. A retry starts a new chain at `first`, with a
    new count and the credentials of a first request. Its answer, a 200, and every
    error name `first` as a message may show it."""
    shown = _urls.printable_url(first)
    anonymous: str | None = None
    exchanged = False
    attempt = 0
    while True:
        is_last = attempt >= retry.attempts - 1
        failed: TransportError | None = None
        try:
            answer = _chain(
                first,
                anonymous or policy.token or None,
                accept=accept,
                max_bytes=max_bytes,
                policy=policy,
            )
        except DeadlineExceededError as e:
            failed = DeadlineExceededError(f"{shown}: {e}")
        except UnreachableHttpError as e:
            failed = UnreachableHttpError(f"{shown}: {e}", retryable=e.retryable, kind=e.kind)
        except OversizeHttpError as e:
            failed = OversizeHttpError(f"{shown}: {e}")
        if failed is not None:
            if is_last or not getattr(failed, "retryable", False):
                raise failed
            policy.clock.sleep(retry.wait_before_attempt(attempt))
            attempt += 1
            continue

        resp = answer.resp
        if resp.status == 200:
            return replace(resp, url=shown)

        if resp.status in C.RETIRED_STATUSES and not answer.elsewhere:
            # A retired repository: permanent, never retried, and the
            # exception ends fetch_from_bases's loop over bases. Only the origin
            # that was asked can say it.
            raise gone_error(shown, resp.status, resp.body, revocation=policy.revocation)

        if resp.status == 401:
            unread = ""
            # One exchange at most, and only for a chain that never left its first
            # origin. With a download token configured the 401 stands.
            if (
                not exchanged
                and not policy.token
                and not answer.left
                and _urls.may_exchange(answer.at)
            ):
                exchanged = True
                anonymous, unread = _anonymous_token(answer, policy)
                if anonymous is not None:
                    continue
            raise UnauthorizedHttpError(
                f"{shown} returned 401{'; ' if unread else ''}{unread}", url=shown
            )

        if resp.status == 403:
            raise ForbiddenHttpError(f"{shown} returned 403", url=shown)

        if resp.status == 404:
            if not treat_404_as_retryable:
                raise NotFoundHttpError(f"{shown} returned 404")
            if is_last:
                failure = UnreachableHttpError(
                    f"{shown} returned 404 after {attempt + 1} attempts (a listed digest that "
                    f"404s is a host fault)",
                    retryable=True,
                )
                failure.not_found = True
                raise failure
            policy.clock.sleep(retry.wait_before_attempt(attempt))
            attempt += 1
            continue

        if resp.status in retry.retry_statuses:
            if is_last:
                raise UnreachableHttpError(
                    f"{shown} returned {resp.status} after {attempt + 1} attempts",
                    retryable=True,
                )
            wait = retry.wait_before_attempt(attempt)
            if resp.status in retry.retry_after_statuses:
                requested = _parse_retry_after(resp.headers, policy.clock)
                if requested is not None:
                    budget = retry.remaining_budget_s(attempt)
                    if requested > budget:
                        raise UnreachableHttpError(
                            f"{shown}: Retry-After {_seconds(requested)} exceeds the "
                            f"{budget:g}s remaining retry budget; refusing rather than "
                            f"shortening it",
                            retryable=False,
                        )
                    wait = requested
            policy.clock.sleep(wait)
            attempt += 1
            continue

        raise UnreachableHttpError(
            f"{shown} returned unexpected status {resp.status}", retryable=False
        )


def _is_not_there(path: str) -> bool:
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        pass
    return False


def _fetch_file(base: Address, path: str, *, max_bytes: int | None) -> HttpResponse:
    """One object of a file base: a path that is not there is a 404 and one that may
    not be read a 403, as a registry answers. Only a configured base leads here,
    never a `Location` or a `realm`. A file whose real path, with every link followed,
    is not in the real path of the base's folder is not read, and ends the call; a link
    that leads to nothing is a path that is not there."""
    shown = _urls.printable_url(f"{base.text}{path}")
    failure: TransportError
    try:
        folder = os.path.realpath(base.folder)
        real = os.path.realpath(base.folder + path)
        if os.path.commonpath((folder, real)) == folder and real != folder:
            with open(real, "rb") as f:
                body = _read_capped(f, max_bytes)
            return HttpResponse(status=200, headers={}, body=body, url=shown)
        if _is_not_there(real):
            failure = NotFoundHttpError(f"{shown} is not there")
        else:
            failure = SourceRefusedError(f"{shown} is behind a link out of the registry's folder")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        failure = NotFoundHttpError(f"{shown} is not there")
    except PermissionError:
        failure = ForbiddenHttpError(f"{shown} may not be read", url=shown)
    except (OSError, ValueError):
        failure = UnreachableHttpError(f"{shown} could not be read", kind="other")
    except OversizeHttpError as e:
        failure = OversizeHttpError(f"{shown}: {e}")
    raise failure


def fetch_from_base(
    base: Address | str,
    path: str,
    *,
    accept: Sequence[str] | None = None,
    max_bytes: int | None = None,
    policy: FetchPolicy,
    retry: RetryPolicy,
    query: str | None = None,
    retry_404: bool = False,
) -> HttpResponse:
    """GET `path` off one base (`fetch_from_bases` has what it is asked with). A base
    given as text is checked here. One whose port cannot be used counts as a connection
    that was refused, and is not asked again."""
    if isinstance(base, str):
        base = _checked.address(base)
    if not base.port_usable:
        raise UnreachableHttpError(
            f"{base.shown} has a port that cannot be used", retryable=False, kind="refused"
        )
    if base.scheme == "file":
        return _fetch_file(base, path, max_bytes=max_bytes)
    return _http_get_once(
        _urls.repository_url(base, path, query),
        accept=accept,
        max_bytes=max_bytes,
        policy=policy,
        treat_404_as_retryable=retry_404,
        retry=retry,
    )


def over_bases(
    bases: Sequence[Address | str],
    ask: Callable[[int, Address | str], TransportError | None],
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> None:
    """Call `ask` with each base in order until it gives None, which ends the
    search; what it gives otherwise is why that base did not. A base whose host did
    not resolve is asked again after every other base, by its own rule and not the
    retry table's (docs/guides/fetch-v1.md §7): only when no base answered, and never
    under a policy of one attempt."""
    order = list(enumerate(bases))
    while True:
        answered = False
        again = []
        for i, base in order:
            failure = ask(i, base)
            if failure is None:
                return
            if failure.kind == "dns":
                policy.call.dns_failed(policy.clock)
                again.append((i, base))
            elif failure.kind is None:
                answered = True
        if answered or not again or retry.attempts <= 1:
            return
        if not policy.call.wait_for_dns(policy.clock):
            return
        order = again


def unresolved_among(failures: Sequence[TransportError | None]) -> TransportError | None:
    """The last host that did not resolve, when no base answered: that is what the
    error names, whatever became of the bases after it."""
    if any(f is None or f.kind is None for f in failures):
        return None
    return next((f for f in reversed(failures) if f is not None and f.kind == "dns"), None)


def fetch_from_bases(
    bases: Sequence[Address | str],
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
    failures: list[TransportError | None] = [None] * len(bases)
    served: HttpResponse | None = None
    final: TransportError | None = None  # ends the loop

    def ask(i: int, base: Address | str) -> TransportError | None:
        nonlocal served, final
        try:
            served = fetch_from_base(
                base,
                path,
                accept=accept,
                max_bytes=max_bytes,
                policy=policy,
                retry=retry,
                query=query,
                retry_404=mode == "digest" and i == len(bases) - 1,
            )
            return None
        except (NotFoundHttpError, UnreachableHttpError) as e:
            failures[i] = e
        except RefusedHttpError as e:
            if policy.past_refusal:
                failures[i] = e
            else:
                final = e
        except TransportError as e:
            final = e
        return None if final is not None else failures[i]

    over_bases(bases, ask, policy=policy, retry=retry)
    if served is not None:
        return served
    not_found = any(isinstance(f, NotFoundHttpError) or (f and f.not_found) for f in failures)
    if final is not None:
        final.not_found = not_found
        raise final
    refused = next((f for f in failures if isinstance(f, RefusedHttpError)), None)
    if refused is not None:
        refused.not_found = not_found
        raise refused
    last_error = unresolved_among(failures) or failures[-1]
    if mode == "alias":
        others = [f for f in failures if not isinstance(f, NotFoundHttpError)]
        if not others:
            raise AliasNotFoundError(f"{path}: not found on any configured base")
        last_error = unresolved_among(failures) or others[-1]
    if mode == "tag" and isinstance(last_error, NotFoundHttpError):
        raise last_error
    assert last_error is not None
    failure = UnreachableHttpError(
        f"{path}: unreachable on every configured base ({last_error})", kind=last_error.kind
    )
    failure.not_found = not_found
    raise failure


def get_json(
    bases: Sequence[Address | str],
    path: str,
    *,
    mode: str,
    accept: Sequence[str] | None,
    max_bytes: int,
    policy: FetchPolicy,
    retry: RetryPolicy,
    query: str | None = None,
) -> tuple[dict, HttpResponse]:
    """`fetch_from_bases` plus strict JSON decoding, for manifests and indexes.
    Raises `OversizeHttpError` via the body cap, and `UnreadableDocumentError` for a
    body that is not one JSON object with no key repeated."""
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
    return json_object(resp.body, resp.url), resp


def json_object(body: bytes, what: str) -> dict:
    """`body` as a JSON object with no key repeated, or `UnreadableDocumentError`,
    which names it `what`."""
    problem = "not a JSON object"
    try:
        doc = _strict_json.loads(body)
        if isinstance(doc, dict):
            return doc
    except _strict_json.NotJsonError as e:
        problem = str(e)
    raise UnreadableDocumentError(f"{what}: {problem}")
