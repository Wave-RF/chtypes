"""tests/fixtures/redirect-rules/cases.json: the single decisions of
docs/guides/fetch-v1.md §2, "Redirects and credentials", every row of every
table."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from chtypes._ocifetch import _urls
from chtypes._ocifetch._errors import SourceIncompatibleError

_TABLES = json.loads(
    (Path(__file__).parents[3] / "tests/fixtures/redirect-rules/cases.json").read_text("utf-8")
)
_NAMES = (
    "locations",
    "origins",
    "token_bases",
    "realms",
    "bases",
    "tokens",
    "challenges",
    "download_tokens",
    "printed_origins",
    "malformed_bases",  # test_base_texts.py
    "base_settings",  # test_base_texts.py
    "printed_objects",  # test_printed_objects.py
    "printing_ways",  # test_printed_objects.py
)


def _rows(table: str) -> list:
    rows = _TABLES[table]
    return [pytest.param(row, id=row["name"]) for row in rows]


def test_every_table_is_read_and_none_is_empty() -> None:
    """A table this file does not name would go unread; an empty one would pass."""
    assert {k for k, v in _TABLES.items() if isinstance(v, list)} == set(_NAMES)
    for name in _NAMES:
        assert _TABLES[name], f"the table {name} has no row"


def _unbroken(exc: BaseException, *parts: str) -> None:
    """The refusal holds none of `parts` and chains nothing."""
    assert exc.__cause__ is None and exc.__context__ is None
    for part in parts:
        assert not part or part not in str(exc)


@pytest.mark.parametrize("row", _rows("locations"))
def test_where_a_location_leads(row: dict) -> None:
    origin = _urls.parse_url(row["from"])
    if "refused" in row:
        with pytest.raises(_urls.RefusedURL) as caught:
            _urls.next_hop(origin, [row["location"]])
        _unbroken(caught.value, row["location"])
    else:
        assert _urls.next_hop(origin, [row["location"]]).text == row["to"]


@pytest.mark.parametrize("fields", [[], ["/x", "/x"]], ids=["none", "two"])
def test_a_redirect_names_one_location(fields: list[str]) -> None:
    with pytest.raises(_urls.RefusedURL):
        _urls.next_hop(_urls.parse_url("https://a.test/r"), fields)


@pytest.mark.parametrize(
    "location",
    ["http://a%2etest/x", "http://[fe80::1%25eth0]/x", "http://b.test:/x", "http://b.test:0/x"],
)
def test_a_host_or_port_another_parser_reads_differently(location: str) -> None:
    with pytest.raises(_urls.RefusedURL):
        _urls.next_hop(_urls.parse_url("http://a.test/r"), [location])


def test_a_fragment_is_dropped() -> None:
    origin = _urls.parse_url("https://a.test/r")
    assert _urls.next_hop(origin, ["https://b.test/x?y#z"]).text == "https://b.test/x?y"
    assert _urls.next_hop(origin, ["/x#z"]).text == "https://a.test/x"


@pytest.mark.parametrize("row", _rows("origins"))
def test_same_origin(row: dict) -> None:
    a = _urls.parse_url(row["a"])
    if row["b"].startswith("https://a.test./"):  # no host in this form is asked at all
        with pytest.raises(_urls.RefusedURL):
            _urls.parse_url(row["b"])
        return
    b = _urls.parse_url(row["b"])
    assert _urls.same_origin(a, b) is row["same"]
    assert _urls.same_origin(b, a) is row["same"]


@pytest.mark.parametrize("row", _rows("token_bases"))
def test_which_base_is_sent_the_download_token(row: dict) -> None:
    if row["allowed"]:
        _urls.check_bases((row["base"],), token_setting="CHTYPES_DOWNLOAD_TOKEN")
    else:
        with pytest.raises(SourceIncompatibleError) as caught:
            _urls.check_bases((row["base"],), token_setting="CHTYPES_DOWNLOAD_TOKEN")
        if "is malformed" in str(caught.value):  # refused with or without a token
            with pytest.raises(SourceIncompatibleError):
                _urls.check_bases((row["base"],), token_setting=None)
            return
        assert "CHTYPES_DOWNLOAD_TOKEN" in str(caught.value)
        assert row["base"] in str(caught.value)
    _urls.check_bases((row["base"],), token_setting=None)


@pytest.mark.parametrize("row", _rows("bases"))
def test_which_base_may_be_used(row: dict) -> None:
    if row["allowed"]:
        _urls.check_bases((row["base"],), token_setting=None)
    else:
        with pytest.raises(SourceIncompatibleError) as caught:
            _urls.check_bases((row["base"],), token_setting=None)
        _unbroken(caught.value, "u:p", "user:word", "u@", "@")


@pytest.mark.parametrize("row", _rows("realms"))
def test_which_realm_is_asked(row: dict) -> None:
    origin = _urls.parse_url(row["from"])
    if row["allowed"]:
        assert _urls.realm_url(origin, row["realm"]).text == row["realm"]
    else:
        with pytest.raises(_urls.RefusedURL) as caught:
            _urls.realm_url(origin, row["realm"])
        _unbroken(caught.value, row["realm"])


@pytest.mark.parametrize("row", _rows("tokens"))
def test_what_is_a_token(row: dict) -> None:
    assert _urls.is_bearer_token(row["token"] * row.get("repeat", 1)) is row["allowed"]


@pytest.mark.parametrize("value", [None, 7, ["a"], {"a": "b"}, True])
def test_only_a_string_is_a_token(value: object) -> None:
    assert not _urls.is_bearer_token(value)


@pytest.mark.parametrize("row", _rows("challenges"))
def test_how_a_challenge_is_read(row: dict) -> None:
    params, readable = _urls.bearer_challenge(row["headers"])
    assert readable is row["readable"]
    assert (params or {}).get("realm") == row["realm"]


@pytest.mark.parametrize("row", _rows("download_tokens"))
def test_which_download_token_is_used(row: dict) -> None:
    token = row["token"] * row.get("repeat", 1)
    if row["allowed"]:
        _urls.check_token(token, "CHTYPES_DOWNLOAD_TOKEN")
        return
    with pytest.raises(SourceIncompatibleError) as caught:
        _urls.check_token(token, "CHTYPES_DOWNLOAD_TOKEN")
    # The whole message, so that nothing of the token and no length is in it.
    assert str(caught.value) == (
        "chtypes: CHTYPES_DOWNLOAD_TOKEN holds a line break or another character that is "
        "not allowed"
    )


def test_an_empty_download_token_is_none() -> None:
    _urls.check_token("", "CHTYPES_DOWNLOAD_TOKEN")
    _urls.check_token(None, "CHTYPES_DOWNLOAD_TOKEN")


@pytest.mark.parametrize(
    ("realm", "params", "asked"),
    [
        ("https://a.test/t", {}, "https://a.test/t"),
        (
            "https://a.test/t",
            {"service": "s", "scope": "a b"},
            "https://a.test/t?service=s&scope=a+b",
        ),
        ("https://a.test/t?x=y", {"scope": "p:q"}, "https://a.test/t?x=y&scope=p%3Aq"),
        ("https://a.test/t?service=o&x=y", {"service": "s"}, "https://a.test/t?x=y&service=s"),
    ],
)
def test_what_a_realm_is_asked_for(realm: str, params: dict, asked: str) -> None:
    url = _urls.realm_url(_urls.parse_url("https://a.test/r"), realm)
    assert _urls.token_url(url, params) == asked


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("https://u:p@a.test:81/r/x?sig=1#f", "https://a.test:81/r/x"),
        ("https://a.test", "https://a.test"),
        ("http://[::1]:5/r", "http://[::1]:5/r"),
        ("file:///srv/a?b#c", "file:///srv/a?b#c"),
        ("file://u:p@host/r", "file://host/r"),
        ("https://a\x1b.test/r", "https://(unreadable host)"),
        ("https://a.test/r\x1b[1m", "https://a.test/(unreadable path)"),
        ("u:p@a.test/r", "(not shown)"),
        ("word://u:p@a.test/r?sig=1", "(not shown)"),
        ("HTTPS://A.test/r", "https://A.test/r"),
    ],
)
def test_how_a_url_is_printed(text: str, shown: str) -> None:
    assert _urls.printable_url(text) == shown


@pytest.mark.parametrize("row", _rows("printed_origins"))
@pytest.mark.parametrize("named_by", ["a redirect", "a realm"])
def test_how_an_origin_a_server_names_is_printed(row: dict, named_by: str) -> None:
    origin = _urls.parse_url("https://a.test/r")
    try:
        if named_by == "a redirect":
            url = _urls.next_hop(origin, [row["url"]])
        else:
            url = _urls.realm_url(origin, row["url"])
    except _urls.RefusedURL as exc:  # its host is no host, so the rule alone is said
        assert row["printed"] == "https://(unreadable host)"
        _unbroken(exc, urlsplit(row["url"]).hostname)
        return
    assert _urls.origin_text(url) == row["printed"]


LABEL = "a" * 63
HOST_255 = ".".join([LABEL] * 4)
"""The longest host that is printed: 255 bytes."""


@pytest.mark.parametrize(
    ("host", "printed"),
    [
        ("b.test", True),
        ("b_c-d.test:8443", True),
        ("[2001:db8::1]:8443", True),
        (HOST_255, True),
        (HOST_255 + ":8443", True),
        (HOST_255 + ".a", False),
        (".".join([LABEL] * 30), False),
    ],
)
def test_a_host_a_server_names_is_printed_up_to_a_length(host: str, printed: bool) -> None:
    """Where a redirect led, and the token server a challenge names."""
    origin = _urls.parse_url("https://a.test/r")
    shown = f"https://{host}" if printed else "https://(unreadable host)"
    for url in (
        _urls.next_hop(origin, [f"https://{host}/p?q=1"]),
        _urls.realm_url(origin, f"https://{host}/token?q=1"),
    ):
        assert _urls.origin_text(url) == shown
    assert _urls.printable_url(f"https://{host}/r") == (f"{shown}/r" if printed else shown)


@pytest.mark.parametrize("host", [LABEL + "a.test", *(f"a{c}b.test" for c in "'()!$&*+,;=<>~\"")])
def test_what_is_no_host_is_asked_by_nobody(host: str) -> None:
    origin = _urls.parse_url("https://a.test/r")
    for refused in (
        lambda: _urls.next_hop(origin, [f"https://{host}/p"]),
        lambda: _urls.realm_url(origin, f"https://{host}/token"),
    ):
        with pytest.raises(_urls.RefusedURL) as caught:
            refused()
        _unbroken(caught.value, host)
    assert _urls.printable_url(f"https://{host}/r") == "https://(unreadable host)"


@pytest.mark.parametrize("port", ["", "0", "00000", "65536", "99999", "000443", "+80", "4a", "４"])
def test_a_port_that_is_no_port_is_refused(port: str) -> None:
    origin = _urls.parse_url("https://a.test/r")
    with pytest.raises(_urls.RefusedURL):
        _urls.next_hop(origin, [f"https://b.test:{port}/p"])
    with pytest.raises(_urls.RefusedURL):
        _urls.realm_url(origin, f"https://b.test:{port}/token")
    assert _urls.printable_url(f"https://b.test:{port}/r") == "https://(unreadable host)"


def test_a_port_is_compared_as_a_number() -> None:
    origin = _urls.parse_url("https://a.test/r")
    assert _urls.same_origin(_urls.next_hop(origin, ["https://a.test:00443/p"]), origin)
    assert not _urls.same_origin(_urls.next_hop(origin, ["https://a.test:00444/p"]), origin)
