"""Where a request may go, and what it may carry (docs/guides/fetch-v1.md §2,
"Redirects and credentials").

One place reads every URL that is not this package's own: a `Location` and a Bearer
challenge's `realm`. Each is decided on its text, its host and its port by the one
grammar a configured base has (`_checked.read_authority`), and what it says is what
`urllib` is given. `tests/fixtures/redirect-rules/cases.json` is the table every
binding answers alike.

Nothing here makes a request, and no message here holds user information, a query
or a token.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from urllib.parse import unquote_plus, urlencode, urljoin

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._checked import (
    HOST_SHOWN_MAX,
    NOT_SHOWN,
    Address,
    Authority,
    addresses,
    port_number,
    printable_address,
    read_authority,
)
from chtypes._ocifetch._errors import SourceIncompatibleError

__all__ = [
    "NOT_SHOWN",
    "Challenge",
    "RefusedURL",
    "Url",
    "bearer_challenge",
    "check_bases",
    "check_token",
    "goes_direct",
    "is_bearer_token",
    "is_loopback",
    "may_exchange",
    "next_hop",
    "origin_text",
    "parse_url",
    "repository_url",
    "printable_host",
    "printable_url",
    "realm_url",
    "same_origin",
    "split_bases",
    "token_url",
]

REFUSED_SCHEME = "it names a scheme other than http and https"
REFUSED_UNPARSABLE = "it is not a URL this package reads"
REFUSED_DOWNGRADE = "it leads from https to http"
REFUSED_ORIGIN = "the request was not made over https, nor over http to loopback"

_DEFAULT_PORTS = {"http": 80, "https": 443}


class RefusedURL(Exception):
    """A URL that is not used. Its text is one of the reasons above and never
    holds any part of the URL."""


@dataclass(frozen=True)
class Url:
    """An http or https URL this package may request, without its fragment."""

    scheme: str  # lower case
    at: Authority
    authority: str  # as written: the host, and the port when there is one
    target: str = field(repr=False)  # the path and the query, as written

    @property
    def text(self) -> str:
        return f"{self.scheme}://{self.authority}{self.target}"

    @property
    def host(self) -> str:
        """The host as written, without an IPv6 address's brackets."""
        return self.at.host

    @property
    def port(self) -> int:
        """The port, which is the scheme's own when none is written."""
        written = port_number(self.at.port) if self.at.port is not None else None
        return written or _DEFAULT_PORTS[self.scheme]


# What makes a Location name a scheme rather than a path.
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
# Printable ASCII without a space, and without a backslash, which some parsers
# read as a slash.
_URL_TEXT = re.compile(r"[!-\[\]-~]+")


def _parse(text: str) -> Url | str:
    if _URL_TEXT.fullmatch(text) is None:
        return REFUSED_UNPARSABLE
    named = _SCHEME.match(text)
    if named is None:
        return REFUSED_UNPARSABLE
    scheme, rest = named.group()[:-1].lower(), text[named.end() :]
    if scheme not in _DEFAULT_PORTS or not rest.startswith("//"):
        return REFUSED_SCHEME
    whole = rest[2:].partition("#")[0]
    end = next((i for i, ch in enumerate(whole) if ch in "/?"), len(whole))
    authority, target = whole[:end], whole[end:]
    at = read_authority(authority)
    if at is None or not at.port_usable:
        return REFUSED_UNPARSABLE
    return Url(scheme, at, authority, target)


def parse_url(text: str) -> Url:
    """A whole http or https URL, or `RefusedURL`."""
    url = _parse(text)
    if isinstance(url, str):
        raise RefusedURL(url)
    return url


def repository_url(base: Address, path: str, query: str | None = None) -> Url:
    """The URL of `path` in the repository of `base`, an http or https address. It has
    the OCI distribution-spec prefix: `<scheme>://<authority>/v2/<repository><path>`
    (docs/guides/fetch-v1.md §10, "`{base}` per transport")."""
    assert base.host is not None
    target = f"/v2{base.path}{path}{'?' if query else ''}{query or ''}"
    return Url(base.scheme, base.host, base.authority, target)


def next_hop(origin: Url, locations: Sequence[str]) -> Url:
    """Where a redirect that `origin` answered leads, given its `Location` fields,
    or `RefusedURL`. None and several name no place to go."""
    if len(locations) != 1 or _URL_TEXT.fullmatch(locations[0]) is None:
        raise RefusedURL(REFUSED_UNPARSABLE)
    location = locations[0]
    if _SCHEME.match(location):
        url = parse_url(location)
    elif location.startswith("//"):
        url = parse_url(f"{origin.scheme}:{location}")
    else:
        if location[0] not in "/?#":
            location = "./" + location  # a colon in its first segment is no scheme
        joined = _parse(urljoin(origin.text, location))
        if isinstance(joined, str) or not same_origin(joined, origin):
            raise RefusedURL(REFUSED_UNPARSABLE)
        return joined
    if origin.scheme == "https" and url.scheme != "https":
        raise RefusedURL(REFUSED_DOWNGRADE)
    return url


def same_origin(a: Url, b: Url) -> bool:
    """Whether `a` and `b` share a scheme, a host and a port: the host without
    ASCII case and with no other folding, a missing port the scheme's own."""
    # A Url's host is ASCII, so `lower` folds nothing else.
    return (a.scheme, a.host.lower(), a.port) == (b.scheme, b.host.lower(), b.port)


def is_loopback(url: Url) -> bool:
    """Whether the URL's text names loopback: `localhost` in any case, four decimal
    numbers without leading zeros in 127.0.0.0/8, or `[::1]`, and no other
    spelling."""
    return url.at.loopback


def goes_direct(text: str, *, credential: bool) -> bool:
    """Whether a request to this URL goes to its host itself, whatever proxy is set:
    one to loopback, and over http one that carries a credential."""
    url = _parse(text)
    return isinstance(url, Url) and (is_loopback(url) or (credential and url.scheme == "http"))


def may_exchange(url: Url) -> bool:
    """Whether a 401 from `url` may be answered with an anonymous token at all."""
    return url.scheme == "https" or is_loopback(url)


def realm_url(origin: Url, realm: str) -> Url:
    """The token endpoint a challenge from `origin` names, or `RefusedURL`: a whole
    URL, https, or for a loopback http origin a loopback http one too."""
    if not may_exchange(origin):
        raise RefusedURL(REFUSED_ORIGIN)
    url = parse_url(realm)
    if url.scheme != "https" and (origin.scheme == "https" or not is_loopback(url)):
        raise RefusedURL(REFUSED_DOWNGRADE)
    return url


def token_url(realm: Url, params: dict[str, str]) -> str:
    """The URL of a token exchange: the realm with the challenge's `service` and
    `scope` as query parameters, in place of any it has under those names."""
    asked = [(name, params[name]) for name in ("service", "scope") if params.get(name)]
    if not asked:
        return realm.text
    path, _, query = realm.target.partition("?")
    named = {name for name, _value in asked}
    kept = [p for p in query.split("&") if p and unquote_plus(p.partition("=")[0]) not in named]
    return f"{realm.scheme}://{realm.authority}{path}?{'&'.join([*kept, urlencode(asked)])}"


# What a Bearer credential looks like (RFC 6750 §2.1).
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def is_bearer_token(value: object) -> bool:
    """Whether what a token server answered is a token to send."""
    return (
        isinstance(value, str)
        and len(value) <= C.ANONYMOUS_TOKEN_MAX_BYTES
        and _BEARER_TOKEN.fullmatch(value) is not None
    )


def check_token(token: str | None, setting: str) -> None:
    """Refuse a configured download token that cannot be sent as it is. `setting`
    names where it came from. The message has neither the token nor its length."""
    if token and _BEARER_TOKEN.fullmatch(token) is None:
        raise SourceIncompatibleError(
            f"chtypes: {setting} holds a line break or another character that is not allowed"
        )


def split_bases(setting: str) -> tuple[str, ...]:
    """The bases a value of `CHTYPES_ARTIFACTS_URL` gives, none when it counts as not
    set: its parts without the spaces, tabs, carriage returns and line feeds at their
    ends, and only those. Any other character belongs to the base."""
    parts = (part.strip(" \t\r\n") for part in setting.split(C.BASE_SEPARATOR))
    return tuple(part for part in parts if part)


def check_bases(bases: Sequence[str], *, token_setting: str | None) -> tuple[Address, ...]:
    """The addresses of a call, all of them checked (`_checked.addresses`), and then,
    when a download token is configured (`token_setting` names it), whether each may be
    sent it: an http one that is not loopback may not."""
    checked = addresses(bases)
    for base in checked if token_setting is not None else ():
        if base.scheme == "http" and not (base.host and base.host.loopback):
            raise SourceIncompatibleError(
                f"chtypes: {token_setting} is set, and it is sent only over https or over http "
                f"to loopback, not to the base {base.shown}"
            )
    return checked


def printable_host(url: Url) -> str:
    """The host alone of a request, or in place of a long one what `origin_text` has."""
    return url.host if len(url.host) <= HOST_SHOWN_MAX else origin_text(url)


def origin_text(url: Url) -> str:
    """Where a redirect led or what a realm names, as a message shows it: a scheme
    and a host with its port."""
    if len(url.host) > HOST_SHOWN_MAX:
        return f"{url.scheme}://(unreadable host)"
    return f"{url.scheme}://{url.authority}"


def printable_url(url: str | Url | Address) -> str:
    """A URL the client started from, as a message shows it
    (`_checked.printable_address`)."""
    return printable_address(url if isinstance(url, str) else url.text)


# --- WWW-Authenticate ------------------------------------------------------------


@dataclass
class Challenge:
    """The first Bearer challenge of an answer: its parameters by their names in
    lower case."""

    params: dict[str, str] = field(default_factory=dict)
    repeated: bool = False  # it names a parameter twice


_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
# The other form of a challenge: one value and no parameters.
_TOKEN68 = re.compile(r"[A-Za-z0-9._~+/-]+=*(?=[ \t]*(?:,|\Z))")
_QUOTED = re.compile(
    r'"((?:[^"\\\x00-\x08\x0a-\x1f\x7f]|\\[^\x00-\x08\x0a-\x1f\x7f])*)"', re.DOTALL
)
_EQUALS = re.compile(r"[ \t]*=[ \t]*")
_ELEMENT_END = re.compile(r"[ \t]*(?:,|\Z)")
_BETWEEN = re.compile(r"[ \t,]*")


def bearer_challenge(fields: Sequence[str]) -> tuple[dict[str, str] | None, bool]:
    """What the first Bearer challenge in `fields`, the `WWW-Authenticate` fields of
    one answer in their order, asks for, by RFC 9110 §11's grammar: its parameters,
    None when there is no such challenge; and whether the fields, which are one
    list, can be read to its end and that challenge names no parameter twice."""
    text = ",".join(fields)
    at = 0
    bearer: Challenge | None = None
    current: Challenge | None = None  # the one the next parameter belongs to
    in_scheme = False  # between a scheme and its first parameter, which no comma divides
    while True:
        if not in_scheme:
            at = _end(_BETWEEN, text, at)
            if at == len(text):
                break
        token = _TOKEN.match(text, at)
        if token is None:
            return None, False
        name, after = token.group().lower(), token.end()
        equals = _EQUALS.match(text, after)
        if equals is not None:
            value = _value(text, equals.end())
            if value is None or current is None or not _ELEMENT_END.match(text, value[1]):
                return None, False
            current.repeated = current.repeated or name in current.params
            current.params[name] = value[0]
            at, in_scheme = value[1], False
            continue
        if in_scheme:
            return None, False
        current = Challenge()
        if name == "bearer" and bearer is None:
            bearer = current
        at = after
        if _ELEMENT_END.match(text, at):
            if not text.startswith(" ", at):
                current = None  # parameters follow a scheme only after a space
            continue
        if not text.startswith(" ", at):
            return None, False
        while text.startswith(" ", at):
            at += 1
        value68 = _TOKEN68.match(text, at)
        if value68 is not None:
            at, current = value68.end(), None
            continue
        in_scheme = True
    if bearer is None:
        return None, True
    return (None, False) if bearer.repeated else (bearer.params, True)


def _end(pattern: re.Pattern[str], text: str, at: int) -> int:
    found = pattern.match(text, at)
    return found.end() if found else at


def _value(text: str, at: int) -> tuple[str, int] | None:
    """The value of a parameter that starts at `at`, a token or a quoted string, in
    which a backslash stands for the character after it, and where it ends."""
    quoted = _QUOTED.match(text, at)
    if quoted is not None:
        return re.sub(r"\\(.)", r"\1", quoted.group(1), flags=re.DOTALL), quoted.end()
    token = _TOKEN.match(text, at)
    return (token.group(), token.end()) if token is not None else None
