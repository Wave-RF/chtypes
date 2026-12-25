"""Whatever becomes part of a request or of a path (docs/guides/fetch-v1.md §3,
"Checked names"): one function for each kind, asked before the first request and
before a file is touched.

A name is judged whole and as it stands. Nothing is trimmed, decoded or folded to
make it fit, and what a check lets through is what every later step uses.
`tests/fixtures/checked-names/cases.json` is the table every binding answers alike.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._errors import SourceIncompatibleError, SpellingError

__all__ = [
    "HOST_SHOWN_MAX",
    "NOT_SHOWN",
    "Address",
    "Authority",
    "address",
    "addresses",
    "asked_digest",
    "asked_platform",
    "asked_tag",
    "is_digest",
    "is_ipv4",
    "is_known_platform",
    "is_platform",
    "is_repository",
    "is_tag",
    "platform_name",
    "port_number",
    "printable_address",
    "read_authority",
]

# Each pattern is asked with `fullmatch`, and none has a class that depends on Unicode.
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_PLATFORM = re.compile(r"[a-z0-9_]+(?:-[a-z0-9_]+){1,3}")
_PLATFORM_MAX = 64
_PART = r"[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*"
_REPOSITORY = re.compile(rf"{_PART}(?:/{_PART})*")


def _fits(pattern: re.Pattern[str], text: object) -> bool:
    return isinstance(text, str) and pattern.fullmatch(text) is not None


def is_tag(text: object) -> bool:
    return _fits(_TAG, text)


def is_digest(text: object) -> bool:
    return _fits(_DIGEST, text)


def is_platform(text: object) -> bool:
    """Whether `text` is a platform's name, one this SDK knows or not."""
    return _fits(_PLATFORM, text) and len(str(text)) <= _PLATFORM_MAX


def is_known_platform(text: object) -> bool:
    return any(p["key"] == text for p in C.PLATFORMS)


def is_repository(text: object) -> bool:
    return _fits(_REPOSITORY, text)


def platform_name(os_name: object, architecture: object) -> str:
    """The name of an index's platform, "" when either half is no text."""
    if not isinstance(os_name, str) or not isinstance(architecture, str):
        return ""
    return f"{os_name}-{architecture}"


# --- what the caller asked for ---------------------------------------------------


def asked_tag(text: str) -> None:
    """Refuse a version or tag that is none, and a version with a `v` before it or a
    channel after it (constants: `refuse_hint_regex`). A tag that is no version, such
    as a mirror's own, is one to ask for."""
    if not is_tag(text):
        raise SpellingError(f"chtypes: {text!r} is not a version or a tag")
    # `search`: each side of the pattern's "|" has an anchor of its own.
    if re.search(C.SPELLING_REFUSE_HINT_REGEX, text):
        raise SpellingError(
            f"chtypes: {text!r} is not a v1 version spelling. "
            f"Use the bare ClickHouse version, e.g. '26.8', '26.8.15' or "
            f"'26.8.15.10' — no leading 'v', no '-lts'/'-stable' suffix."
        )


def asked_platform(text: str) -> None:
    if not is_platform(text):
        raise SpellingError(f"chtypes: {text!r} is not a platform")
    if not is_known_platform(text):
        known = ", ".join(p["key"] for p in C.PLATFORMS)
        raise SpellingError(f"chtypes: unknown platform {text!r}. Known platforms: {known}.")


def asked_digest(text: str) -> None:
    if not is_digest(text):
        raise SpellingError(f"chtypes: {text!r} is not a digest, sha256: and 64 of 0-9a-f")


# --- a host and a port -----------------------------------------------------------

_LABEL = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")
_NUMBER = re.compile(r"[0-9]+|0[xX][0-9A-Fa-f]*")
_IPV4_PART = re.compile(r"0|[1-9][0-9]{0,2}")
_IPV6_TEXT = re.compile(r"[0-9A-Fa-f:]+")
_PORT = re.compile(r"[0-9]{1,5}")


def is_ipv4(host: str) -> bool:
    """Whether `host` is four decimal numbers from 0 to 255 without leading zeros, the
    one spelling of an address that every parser reads alike."""
    parts = host.split(".")
    return len(parts) == 4 and all(_fits(_IPV4_PART, p) and int(p) <= 255 for p in parts)


def _is_ipv6(host: str) -> bool:
    if not _fits(_IPV6_TEXT, host):
        return False
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return True


def _is_name(host: str) -> bool:
    """A name, or an IPv4 address: a host whose last label is a number, in decimal or
    in hexadecimal, is an address to some parsers and a name to others, so it has to be
    the one spelling. A name has no limit as a whole."""
    labels = host.split(".")
    if not all(_fits(_LABEL, label) for label in labels):
        return False
    return not _fits(_NUMBER, labels[-1]) or is_ipv4(host)


def port_number(text: str) -> int | None:
    """The port that `text` writes, or None when it is not one to five digits, or not
    from 1 to 65535."""
    if not _fits(_PORT, text):
        return None
    number = int(text)
    return number if 1 <= number <= 65535 else None


@dataclass(frozen=True)
class Authority:
    """A host, and what follows the `:` behind it: None when there is no `:`."""

    host: str  # as written, without an IPv6 address's brackets
    port: str | None = field(repr=False)
    in_brackets: bool

    @property
    def port_usable(self) -> bool:
        return self.port is None or port_number(self.port) is not None

    @property
    def loopback(self) -> bool:
        """`localhost` in any case, 127.0.0.0/8 or `[::1]`, and no other spelling."""
        if self.in_brackets:
            return self.host == "::1"
        return self.host.lower() == "localhost" or (
            is_ipv4(self.host) and self.host.startswith("127.")
        )


def read_authority(text: str) -> Authority | None:
    """The host and the port that `text` writes, or None when the host is malformed: the
    one reader of a base's, a redirect's and a `realm`'s. Outside brackets the host ends
    at the first `:`, and a second one is malformed."""
    if text.startswith("["):
        host, closed, rest = text[1:].partition("]")
        if not closed or not _is_ipv6(host) or not (rest == "" or rest.startswith(":")):
            return None
        return Authority(host, rest[1:] if rest else None, True)
    host, colon, port = text.partition(":")
    if ":" in port or not _is_name(host):
        return None
    return Authority(host, port if colon else None, False)


# --- a registry's address --------------------------------------------------------

NOT_SHOWN = "(not shown)"
HOST_SHOWN_MAX = 255

# How an address that is a URL begins. A "://" further on makes no URL of it.
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")
# What no http address has: a character outside printable ASCII, a query, a fragment,
# a percent escape and a backslash.
_NOT_IN_HTTP = re.compile(r"[^!-~]|[?#%\\]")
_NOT_IN_FILE = re.compile(r"[\x00-\x1f\x7f?#\\]")
_NOT_IN_FOLDER = re.compile(r"[\x00-\x1f\x7f\\]")
# A percent sign that begins no octet, and one that begins a slash.
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})|%2[fF]")
_ESCAPE = re.compile(rb"%([0-9A-Fa-f]{2})")


@dataclass(frozen=True)
class Address:
    """A registry's address that `address` let through: what every request is built from,
    and never the text it was read from.

    `port_usable` is false for one that is well formed and cannot be reached: it is
    passed over for the next, and has no `path`."""

    scheme: str  # lower case
    port_usable: bool = True
    authority: str = field(default="", repr=False)  # as written, "" for a file
    host: Authority | None = field(default=None, repr=False)
    path: str = field(default="", repr=False)  # `/` and the repository, or a folder's as written
    folder: str = field(default="", repr=False)  # a file address's folder, decoded

    @property
    def text(self) -> str:
        return f"{self.scheme}://{self.authority}{self.path}"

    @property
    def shown(self) -> str:
        """The address as a message shows it."""
        return printable_address(self.text)

    def __str__(self) -> str:
        return self.shown

    def beside(self, repository: str) -> Address:
        """The address of the repository that `repository`, "" or a `/` and a name, adds
        to this one."""
        if repository and not (repository.startswith("/") and is_repository(repository[1:])):
            raise SourceIncompatibleError("chtypes: the repository (not shown) is malformed")
        return Address(
            scheme=self.scheme,
            port_usable=self.port_usable,
            authority=self.authority,
            host=self.host,
            path=self.path + repository,
            folder=self.folder + repository if self.folder else "",
        )


def _begins(text: str) -> tuple[str, str] | None:
    named = _SCHEME.match(text)
    return (named.group(1).lower(), text[named.end() :]) if named else None


def _before_the_path(rest: str) -> str:
    return re.split(r"[/?#]", rest, maxsplit=1)[0]


class _MalformedAddressError(SourceIncompatibleError):
    """An address with none of the faults that are named: `addresses` puts those first."""


def addresses(texts: Iterable[str]) -> tuple[Address, ...]:
    """The addresses of one list, all of them judged before one is refused. A fault with
    a name (no URL, another scheme, user information, no host) is the answer wherever it
    stands, before an address that is malformed in another way: a password with a comma
    parts one address into several, and its own fault is the one to say."""
    found: list[Address] = []
    faults: list[SourceIncompatibleError] = []
    for text in texts:
        try:
            found.append(address(text))
        except SourceIncompatibleError as exc:
            faults.append(exc.with_traceback(None))
    if faults:
        raise min(faults, key=lambda f: isinstance(f, _MalformedAddressError))
    return tuple(found)


def address(text: str) -> Address:
    """The address that `text` writes, or `SourceIncompatibleError` for the first thing
    wrong with it: its scheme, user information, a host that is missing, a character no
    address has, the host, and the path, which a port that cannot be used leaves
    unjudged. No part of `text` is shown but what stands beside user information: any
    of it may be a password."""

    def refused(why: str, shown: str = NOT_SHOWN) -> SourceIncompatibleError:
        return SourceIncompatibleError(f"chtypes: the base {shown} {why}")

    malformed = _MalformedAddressError(f"chtypes: the base {NOT_SHOWN} is malformed")

    begins = _begins(text)
    scheme, rest = begins if begins else ("", text)
    if begins and scheme not in C.ALLOWED_SCHEMES:
        raise refused("has a scheme that is not https, http or file")
    authority = _before_the_path(rest)
    if "@" in authority:
        raise refused(
            f"was given with user information, which is not accepted; set {C.ENV_TOKEN_NAME} "
            f"instead",
            printable_address(text),
        )
    if not begins:
        raise refused("is not a URL")
    if scheme == "file":
        path = rest.rstrip("/")
        folder = _folder(path)
        if folder is None:
            raise malformed
        return Address(scheme, path=path, folder=folder)
    if authority == "" or (authority.startswith(":") and ":" not in authority[1:]):
        raise refused("names no host", f"{scheme}://(unreadable host)")
    host = None if _NOT_IN_HTTP.search(rest) else read_authority(authority)
    if host is None:
        raise malformed
    if not host.port_usable:
        return Address(scheme, False, authority, host)
    path = rest[len(authority) :].rstrip("/")
    if not is_repository(path[1:]):
        raise malformed
    return Address(scheme, True, authority, host, path)


def _folder(path: str) -> str | None:
    """The folder that a file address's path names, each `%XX` decoded once, or None."""
    if not path.startswith("/") or _NOT_IN_FILE.search(path) or _BAD_ESCAPE.search(path):
        return None
    try:
        octets = _ESCAPE.sub(lambda m: bytes.fromhex(m.group(1).decode()), path.encode("utf-8"))
        decoded = octets.decode("utf-8")
    except UnicodeError:
        return None
    if _NOT_IN_FOLDER.search(decoded) or any(p in (".", "..") for p in decoded.split("/")):
        return None
    return os.fsdecode(octets)


def printable_address(text: str) -> str:
    """A URL the client started from, as a message or a printed object shows it: its
    scheme, its host with the port, and its path, never user information, a query or a
    fragment (which a file URL does not have: those characters are its path's). A host
    or a path that is no text to print is not shown at all, and neither is any part of
    a text that is no URL or has a scheme that is not used."""
    begins = _begins(text)
    if begins is None or begins[0] not in C.ALLOWED_SCHEMES:
        return NOT_SHOWN
    scheme, rest = begins
    if scheme != "file":
        rest = re.split(r"[?#]", rest, maxsplit=1)[0]
    authority, slash, path = rest.partition("/")
    authority = authority.rpartition("@")[2]
    if authority or scheme != "file":
        host = read_authority(authority)
        if host is None or not host.port_usable or len(host.host) > HOST_SHOWN_MAX:
            return f"{scheme}://(unreadable host)"
    path = slash + path
    if not path.isprintable():
        path = "/(unreadable path)"
    return f"{scheme}://{authority}{path}"
