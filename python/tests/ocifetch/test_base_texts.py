"""A configured base holds a password, or a query, that no text of any call shows
(docs/guides/fetch-v1.md §2 and §8), however the base is written."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from _fetch_seams import use_dev_channel_for_tests
from chtypes import FetchOptions, Registry
from chtypes import __main__ as cli
from chtypes._ocifetch import _channel, _transport, _urls, fetch_signed, prune, resolve
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    Resolved,
    check_installed,
    ensure,
    list_installed,
    resolve_installed,
    verify_installed,
)
from chtypes._ocifetch._errors import FetchError
from chtypes._ocifetch._http import FetchPolicy, RetryPolicy, UnreachableHttpError, fetch_from_bases
from chtypes.errors import ArtifactError

from .test_transport import SECRET, FakeClock, _resolver, hosts, reply, told

__all__ = ["hosts"]  # the fixture

PLATFORM = "linux-arm64"
PASSWORD, QUERY = "s3cret-word", "s3cret-query"
NO_URL = "chtypes: the base (not shown) is not a URL"
NO_HOST = "chtypes: the base https://(unreadable host) names no host"
USER = (
    "chtypes: the base {} was given with user information, which is not accepted; "
    "set CHTYPES_DOWNLOAD_TOKEN instead"
)
HIDDEN_USER = USER.format("(not shown)")
OTHER_SCHEME = "chtypes: the base (not shown) has a scheme that is not https, http or file"
REFUSED = {
    f"bob:{PASSWORD}@reg.test/r?next=https://x.test/{QUERY}": HIDDEN_USER,
    f"bob:{PASSWORD}@reg.test/r#https://x.test/{QUERY}": HIDDEN_USER,
    f"bob:{PASSWORD}@reg.test/://x": HIDDEN_USER,
    f"bob:{PASSWORD}@reg.test": HIDDEN_USER,
    f"{PASSWORD}@reg.test?q={QUERY}": HIDDEN_USER,
    f"https:bob:{PASSWORD}@reg.test/r": HIDDEN_USER,
    f"HTTPS:\\\\bob:{PASSWORD}@reg.test": HIDDEN_USER,
    f" https://bob:{PASSWORD}@reg.test/r?q={QUERY}": NO_URL,
    f"//bob:{PASSWORD}@reg.test/x?q={QUERY}": NO_URL,
    f"http:/bob:{PASSWORD}@reg.test?q={QUERY}": NO_URL,
    f"ht tps://bob:{PASSWORD}@reg.test/r": NO_URL,
    f"1https://bob:{PASSWORD}@reg.test/r": NO_URL,
    f"://bob:{PASSWORD}@reg.test/r": NO_URL,
    f"reg.test/r?q={QUERY}&next=https://x.test": NO_URL,
    PASSWORD: NO_URL,
    f"https:///r?q={QUERY}": NO_HOST,
    f"https://?q={QUERY}": NO_HOST,
    f"https://:443/{QUERY}": NO_HOST,
    f"https://#{QUERY}": NO_HOST,
    "https://": NO_HOST,
    "http://": NO_HOST.replace("https", "http"),
    f"https://bob:{PASSWORD}@reg.test/r?q={QUERY}": USER.format("https://reg.test/r"),
    f"FTP://bob:{PASSWORD}@reg.test/r": OTHER_SCHEME,
    f"{PASSWORD}://reg.test/r?q={QUERY}": OTHER_SCHEME,
    "ftp://reg.test/r": OTHER_SCHEME,
    f"oci://{PASSWORD}'b.test/r": OTHER_SCHEME,
}
"""Bases no call takes, each with the whole text of its refusal."""


REQUEST = Request("26.8")
DIGEST = "sha256:" + "0" * 64
RESOLVED = Resolved(
    abi_generation=2,
    platform=PLATFORM,
    request="26.8",
    version="26.8.15.10",
    channel=None,
    build="20261001.183455",
    library_path=Path("/nowhere/libchtypes.so"),
    dir=Path("/nowhere"),
    digests={},
    predicate={},
    signed_by="",
    source="cache",
    already_installed=True,
)
CALLS: dict[str, Callable[[Options, FetchOptions], object]] = {
    "ensure": lambda o, _f: ensure(REQUEST, o),
    "resolve": lambda o, _f: resolve(REQUEST, o),
    "fetch_signed": lambda o, _f: fetch_signed("", DIGEST, C.PREDICATE_TYPE_FIXTURES, o),
    "resolve_installed": lambda o, _f: resolve_installed(REQUEST, PLATFORM, o),
    "check_installed": lambda o, _f: check_installed(RESOLVED, o),
    "list_installed": lambda o, _f: list_installed(o),
    "verify_installed": lambda o, _f: verify_installed(o),
    "prune": lambda o, _f: prune(o),
    "open": lambda _o, f: Registry(fetch=f, autofetch=True).for_version("26.8"),
    "Registry.fetch": lambda _o, f: Registry(fetch=f).fetch("26.8"),
    "Registry.installed": lambda _o, f: Registry(fetch=f).installed(),
}
COMMANDS = [
    ["fetch", "26.8"],
    ["fetch", "26.8", "--offline"],
    ["fetch", "--all"],
    ["fetch", "--all", "--offline"],
    ["resolve", "26.8"],
    ["resolve", "26.8", "--offline", "--json"],
    ["list"],
]
ONLINE = ("ensure", "resolve", "fetch_signed", "open", "Registry.fetch")


@pytest.fixture(autouse=True)
def _host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(C.ENV_CACHE_NAME, str(tmp_path))
    monkeypatch.delenv(C.ENV_BASES_NAME, raising=False)
    monkeypatch.delenv(C.ENV_TOKEN_NAME, raising=False)
    monkeypatch.setattr("chtypes.registry.detect_host_platform", lambda: PLATFORM)


def _refusal(tmp_path: Path, call: str, bases: tuple[str, ...] = (), **fields: str) -> Exception:
    options = Options(
        bases=bases,
        cache_dir=tmp_path,
        system_dirs=(),
        platform=PLATFORM,
        retry=RetryPolicy(attempts=1),
        **fields,
    )
    fetch = FetchOptions(bases=bases, cache_dir=tmp_path, system_dirs=(), **fields)
    with pytest.raises((FetchError, ArtifactError)) as caught:
        CALLS[call](options, fetch)
    return caught.value


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("way", ["the option", "the second of two", "the variable"])
def test_a_malformed_base_is_refused_without_its_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str, way: str
) -> None:
    """With one text by every call that uses a base, offline too, and by every call
    whose own option it is."""
    if way == "the variable" and call not in ONLINE:
        pytest.skip("SKIPPED: a call that uses no base")
    for base, text in REFUSED.items():
        bases = (base,) if way == "the option" else ("http://127.0.0.1:1/r", base)
        if way == "the variable":
            if _urls.split_bases(base) != (base,):
                continue  # the space around a base of the variable is not its own
            monkeypatch.setenv(C.ENV_BASES_NAME, base)
            bases = ()
        refused = _refusal(tmp_path, call, bases)
        assert str(refused) == text, base
        assert refused.code == "CHTYPES_SOURCE_INCOMPATIBLE"
        assert PASSWORD not in told(refused) and QUERY not in told(refused)


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_no_command_prints_a_malformed_base(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    for base, text in REFUSED.items():
        if _urls.split_bases(base) != (base,):
            continue
        monkeypatch.setenv(C.ENV_BASES_NAME, base)
        code = cli.main(command)
        out, err = capsys.readouterr()
        assert (code, out) == (C.ERROR_EXIT_CODES["CHTYPES_SOURCE_INCOMPATIBLE"], ""), base
        assert err == f"{text}\nchtypes: CHTYPES_SOURCE_INCOMPATIBLE\n", base


@pytest.mark.parametrize("call", CALLS)
def test_a_token_that_cannot_be_sent_is_named_before_a_base(tmp_path: Path, call: str) -> None:
    refused = _refusal(tmp_path, call, (f"bob:{PASSWORD}@reg.test",), token="a b")
    assert str(refused) == (
        "chtypes: the token option holds a line break or another character that is not allowed"
    )


@pytest.mark.parametrize("call", CALLS)
def test_what_a_base_is_comes_before_where_the_token_may_go(tmp_path: Path, call: str) -> None:
    """The first part of a password with a comma reads as a port of an http base."""
    bases = tuple("http://bob:111,222@reg.test/r".split(","))
    refused = _refusal(tmp_path, call, bases, token="word")
    assert str(refused) == HIDDEN_USER and "bob" not in told(refused)


_TABLES = json.loads(
    (Path(__file__).parents[3] / "tests/fixtures/redirect-rules/cases.json").read_text("utf-8")
)
_ROWS = _TABLES["malformed_bases"]


@pytest.mark.parametrize("row", [pytest.param(r, id=r["name"]) for r in _TABLES["base_settings"]])
def test_the_bases_a_setting_gives(monkeypatch: pytest.MonkeyPatch, row: dict) -> None:
    """With none in it the setting counts as not set: the default base is used, and the
    dev channel, which ignores the variable, has nothing to say of it."""
    monkeypatch.setenv(C.ENV_BASES_NAME, row["setting"])
    bases = tuple(row["bases"])
    assert _urls.split_bases(row["setting"]) == bases
    assert Options().resolved_bases() == (bases or tuple(_channel.active().bases))
    ignored: list[str] = []
    monkeypatch.setattr(_channel, "_warn_ignored", ignored.append)
    monkeypatch.delenv(C.ENV_TRUSTED_KEYS_NAME, raising=False)
    monkeypatch.delenv(C.ENV_ALLOW_UNSIGNED_NAME, raising=False)
    restore = use_dev_channel_for_tests()
    try:
        _channel.enforce(Options())
    finally:
        restore()
    assert ignored == ([C.ENV_BASES_NAME] if bases else [])


@pytest.mark.parametrize("row", [pytest.param(row, id=row["name"]) for row in _ROWS])
@pytest.mark.parametrize("way", ["the option", "the variable"])
@pytest.mark.parametrize("call", [*ONLINE, "the command line"])
def test_the_shared_rows_of_a_malformed_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    call: str,
    way: str,
    row: dict,
) -> None:
    def no_request(*_args: object, **_fields: object) -> None:
        raise AssertionError("a request was sent")

    monkeypatch.setattr(_transport, "exchange", no_request)
    setting = row.get("setting", row.get("base"))
    if row.get("option_only") and way == "the variable":
        pytest.skip("SKIPPED: a row for the option alone")
    # A caller splits a whole value for the option as the variable is split.
    parts = _urls.split_bases(setting) if "setting" in row else (setting,)
    bases = parts if way == "the option" else ()
    if row.get("with_token"):
        monkeypatch.setenv(C.ENV_TOKEN_NAME, "word")
    if way == "the variable":
        monkeypatch.setenv(C.ENV_BASES_NAME, setting)
    if call == "the command line":
        if way == "the option":
            pytest.skip("SKIPPED: the command line has no option for a base")
        status = cli.main(["fetch", "26.8"])
        streams = capsys.readouterr()
        text, code = streams.out + streams.err, streams.err.split("chtypes: ")[-1].strip()
        assert status == C.ERROR_EXIT_CODES[code] and streams.out == ""
        message = streams.err.removesuffix(f"\nchtypes: {code}\n")
    else:
        fields = {"token": "word"} if row.get("with_token") else {}
        refused = _refusal(tmp_path, call, bases, **fields)
        message, code = str(refused), refused.code
        streams = capsys.readouterr()
        # The number of a line of the traceback is no part of a base.
        text = re.sub(r"line \d+", "line", told(refused)) + streams.out + streams.err
    if "code" in row:
        assert (message, code) == (f"chtypes: {row['text']}", row["code"])
    assert row["text"] in message
    assert not [word for word in row["hidden"] if word in text], text


# --- what the text of a failed request names -------------------------------------


def _failure(base: str, clock: FakeClock) -> str:
    policy, retry = FetchPolicy(clock=clock), RetryPolicy(attempts=1)
    with pytest.raises(UnreachableHttpError) as caught:
        fetch_from_bases((base,), "/x", mode="tag", policy=policy, retry=retry)
    assert SECRET not in told(caught.value)
    return str(caught.value)


LONG_HOST = ".".join(["a" * 63] * 4 + ["b"])


@pytest.mark.parametrize(
    ("host", "named"),
    [("reg.test", "reg.test"), (LONG_HOST, "http://(unreadable host)")],
    ids=["short", "over 255 characters"],
)
def test_a_host_that_does_not_resolve_is_named_in_its_form(monkeypatch, host, named) -> None:  # noqa: ANN001
    _resolver(monkeypatch, FakeClock(), 99)
    text = _failure(f"http://{host}:1/r", FakeClock())
    assert f"the host {named} could not be resolved" in text
    assert LONG_HOST not in text


@pytest.mark.parametrize("elsewhere", [False, True])
def test_a_redirect_is_named_only_when_it_left_the_origin(hosts, elsewhere: bool) -> None:  # noqa: ANN001
    """The request that fails is the second one, on the same origin or on another."""
    closed = _transport.socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    to = f"http://127.0.0.1:{port}/y" if elsewhere else "/y"
    host = hosts(reply(302, Location=to), b"not HTTP\r\n\r\n")
    text = _failure(host.base, FakeClock())
    assert text.count("(after a redirect to ") == (1 if elsewhere else 0), text
    if elsewhere:
        assert f"(after a redirect to http://127.0.0.1:{port})" in text


def test_the_path_of_a_file_base_is_decoded(tmp_path: Path, monkeypatch) -> None:
    """A comma in it is written `%2C`, for one in the setting ends the base."""
    root = tmp_path / "a,b c%2Cd"
    (root / "manifests").mkdir(parents=True)
    (root / "manifests" / "26.8").write_bytes(b"the answer")
    monkeypatch.setenv(C.ENV_BASES_NAME, f"file://{tmp_path}/a%2Cb%20c%252Cd")
    bases = Options().resolved_bases()
    retry = RetryPolicy(attempts=1)
    got = fetch_from_bases(bases, "/manifests/26.8", mode="tag", policy=FetchPolicy(), retry=retry)
    assert len(bases) == 1 and got.body == b"the answer"
