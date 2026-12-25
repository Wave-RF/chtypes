"""No printed object shows a credential (docs/guides/fetch-v1.md §8, "What a printed
object shows"): `printed_objects` in every one of Python's `printing_ways`, both of
tests/fixtures/redirect-rules/cases.json."""

from __future__ import annotations

import inspect
import io
import json
import logging
import pprint
import re
import socket
import threading
import traceback
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import chtypes
import chtypes.registry as registry_module
from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes import FetchOptions, Registry, errors
from chtypes._ocifetch import (
    __all__ as ENTRY_POINTS,
)
from chtypes._ocifetch import (
    _constants as C,
)
from chtypes._ocifetch import (
    _ensure,
    _http,
    _referrers,
    _revocation,
    _transport,
    fetch_signed,
    prune,
    resolve,
    resolve_each,
)
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    ensure,
    list_installed,
    resolve_installed,
    verify_installed,
)
from chtypes._ocifetch._errors import FetchError

from ._entry_support import _ROUTE, PLATFORM, trust
from ._registry_support import BuiltTree, build_tree
from ._sign_support import generate_keypair, trusted_key

TABLES = json.loads(
    (Path(__file__).parents[3] / "tests/fixtures/redirect-rules/cases.json").read_text("utf-8")
)
ROWS = {row["name"]: row for row in TABLES["printed_objects"]}
REQUEST = Request("26.8")


# --- how an object is printed ------------------------------------------------------


@dataclass
class _Holder:
    member: object


OF: dict[str, Callable[[object], object]] = {
    "value": lambda x: x,
    "attribute of a dataclass": _Holder,
    "dict value": lambda x: {"key": x},
    "list element": lambda x: [x],
}


def _logged(form: str) -> Callable[[object], str]:
    def printed(x: object) -> str:
        stream = io.StringIO()
        logger = logging.Logger("a caller's")
        logger.addHandler(logging.StreamHandler(stream))
        # A tuple: a dict that is the only argument is the names of the format's.
        logger.warning(form + "%s", x, "")
        return stream.getvalue()

    return printed


def _uncaught(x: object) -> str:
    try:
        raise x if isinstance(x, BaseException) else RuntimeError(x)
    except BaseException as exc:  # noqa: BLE001 - as the interpreter prints it
        return "".join(traceback.format_exception(exc))


WAYS: dict[str, Callable[[object], str]] = {
    "repr(x)": repr,
    "str(x)": str,
    "format(x)": format,
    "'%r' % (x,)": lambda x: "%r" % (x,),  # noqa: UP031 - this way of printing
    "'%s' % (x,)": lambda x: "%s" % (x,),  # noqa: UP031 - this way of printing
    "logging, %r": _logged("%r"),
    "logging, %s": _logged("%s"),
    "pprint.pformat(x)": pprint.pformat,
    "the traceback of an uncaught exception": _uncaught,
}


def _printed(x: object) -> Iterator[tuple[str, str]]:
    """`x` in every way of the table, each with its name. One this test does not know
    fails it."""
    rows = [row for row in TABLES["printing_ways"] if row["language"] == "python"]
    assert {row["way"] for row in rows} == set(WAYS)
    for row in rows:
        for form in row["of"]:
            yield f"{row['name']} of a {form}", WAYS[row["way"]](OF[form](x))


# --- what is printed ---------------------------------------------------------------


class _Login:
    """A registry on loopback that wants a token. The download token is one it takes, and
    `/token` gives `anonymous`; `forbids` makes it refuse whoever has one."""

    def __init__(self, root: Path, token: str | None, anonymous: str | None) -> None:
        self.forbids = False
        self.taken: list[str] = []
        good = {f"Bearer {t}" for t in (token, anonymous) if t}
        login = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # noqa: D102
                pass

            def do_GET(self) -> None:  # noqa: N802
                sent = self.headers.get("Authorization", "")
                match = _ROUTE.search(self.path)
                status, body, fields = 404, b"", {}
                if self.path.startswith("/token"):
                    status, body = 200, json.dumps({"token": anonymous}).encode()
                elif good and sent not in good:
                    status = 401
                    if anonymous:
                        fields["WWW-Authenticate"] = f'Bearer realm="{login.origin}/token"'
                elif login.forbids:
                    status = 403
                elif match and (root / match.group(1)).is_file():
                    login.taken.append(sent)
                    status, body = 200, (root / match.group(1)).read_bytes()
                self.send_response(status)
                for name, value in fields.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True).start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No name resolves but loopback's, and no wait between attempts is waited."""
    real = _transport._getaddrinfo

    def loopback(host: str, *rest: object) -> list:
        if host != "127.0.0.1":
            raise socket.gaierror(-2, "unknown")
        return real(host, *rest)

    monkeypatch.setattr(_transport, "_getaddrinfo", loopback)
    monkeypatch.setattr(_http.Clock, "sleep", lambda _self, _seconds: None)
    monkeypatch.setattr(registry_module, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setattr(_ensure, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setattr(registry_module, "open_image", lambda *_a: object())
    monkeypatch.setattr(registry_module, "_check_within_request", lambda *_a: None)
    for name in (C.ENV_BASES_NAME, C.ENV_TOKEN_NAME):
        monkeypatch.delenv(name, raising=False)
    key = trusted_key("production", generate_keypair(C.PROD_V2_SIGNATURE_ALGORITHM)[1])
    restore = use_prod_v2_for_tests(trusting=(key,))
    reset_revocation_memo_for_tests()
    yield
    reset_revocation_memo_for_tests()
    restore()


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BuiltTree:
    built = build_tree(tmp_path / "registry", abi=2)
    monkeypatch.setattr(FetchOptions, "_trusted_keys", lambda _self: trust(built))
    return built


def _options_of(fetch: FetchOptions) -> list[object]:
    """The options, and every object a call makes from them that holds any."""
    opts = fetch._to_options()
    made: list[object] = [fetch, replace(fetch), Registry(fetch=fetch, autofetch=False), opts]
    for make in (opts.begin_call, opts.fetch_policy, opts.revocation_context):
        with suppress(errors.ArtifactError, FetchError):  # `_made` has the refusal of a base
            made.append(make())
    return made


def _collected(value: object, into: list[object]) -> None:
    """`value`, or its items, and of an exception all that it holds and that it chains."""
    if isinstance(value, (list, tuple)):
        for item in value:
            _collected(item, into)
        return
    into.append(value)
    if isinstance(value, BaseException):
        for held in (value.__cause__, value.__context__, getattr(value, "warnings", None)):
            if held is not None:
                _collected(held, into)


def _made(fetch: FetchOptions) -> list[object]:
    """Every object the calls with these options give: results, errors and warnings."""
    opts = fetch._to_options()
    registry = Registry(fetch=fetch, autofetch=True)
    calls: list[Callable[[], object]] = [
        lambda: resolve_each(REQUEST, opts),
        lambda: ensure(REQUEST, opts),
        lambda: resolve(REQUEST, opts),
        lambda: fetch_signed("", REQUEST.spelling, C.PREDICATE_TYPE_FIXTURES, opts),
        lambda: resolve_installed(REQUEST, PLATFORM, opts),
        lambda: list_installed(opts),
        lambda: verify_installed(opts),
        lambda: prune(opts, keep=1, dry_run=True),
        lambda: registry.fetch(REQUEST.spelling),
        lambda: registry.installed(),
        lambda: registry.for_version(REQUEST.spelling) and None,
        lambda: _http.fetch_from_bases(
            opts.resolved_bases(),
            "/manifests/26.8",
            mode="tag",
            policy=opts.fetch_policy(),
            retry=opts.retry,
        ),
        lambda: _referrers.read_listing(
            opts.resolved_bases(),
            "sha256:" + "0" * 64,
            policy=opts.fetch_policy(),
            retry=opts.retry,
        ),
    ]
    made: list[object] = [REQUEST, registry]
    for call in calls:
        try:
            _collected(call(), made)
        except Exception as exc:  # noqa: BLE001 - an error is one of the objects
            _collected(exc, made)
    made += [w for x in made for w in getattr(x, "warnings", ())]
    made += list(_revocation._memo)
    return made


def _fetch_with(
    row: dict, by: str, server: _Login, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> FetchOptions:
    given: dict = {}
    base = row["base"] if "base" in row else f"{server.origin}/chtypes/v1"
    if by == "the variable":
        monkeypatch.setenv(C.ENV_BASES_NAME, base)
        if "token" in row:
            monkeypatch.setenv(C.ENV_TOKEN_NAME, row["token"])
    else:
        given = {"bases": (base,)} | ({"token": row["token"]} if "token" in row else {})
    return FetchOptions(cache_dir=tmp_path / "cache", system_dirs=(), **given)


@pytest.fixture
def login() -> Iterator[Callable[..., _Login]]:
    made: list[_Login] = []

    def start(*args: object) -> _Login:
        made.append(_Login(*args))  # type: ignore[arg-type]
        return made[-1]

    yield start
    for server in made:
        server.stop()


def _objects(
    row: dict, by: str, tree: BuiltTree, login, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[object]:
    server = login(tree.root, row.get("token"), row.get("anonymous_token"))
    fetch = _fetch_with(row, by, server, tmp_path, monkeypatch)
    objects: list[object] = [*_options_of(fetch), *_made(fetch)]
    if "base" not in row:
        assert any(isinstance(x, _ensure.Resolved) for x in objects), "no call was answered"
        sent = row.get("token") or row["anonymous_token"]
        assert set(server.taken) == {f"Bearer {sent}"}
    server.forbids = True  # and the errors of a server that takes no one
    reset_revocation_memo_for_tests()
    objects += _made(replace(fetch, cache_dir=tmp_path / "other-cache"))
    assert any(isinstance(x, errors.ArtifactError) for x in objects)
    return objects


@pytest.mark.parametrize("name", ROWS)
@pytest.mark.parametrize("by", ["the option", "the variable"])
def test_no_printed_object_shows_a_credential(
    tree: BuiltTree, login, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by: str, name: str
) -> None:
    row = ROWS[name]
    shown = False
    for x in _objects(row, by, tree, login, tmp_path, monkeypatch):
        for way, text in _printed(x):
            found = [hidden for hidden in row["hidden"] if hidden in text]
            assert not found, f"{type(x).__name__}, {way}: {text}"
            shown = shown or row.get("printed", "") in text
    if by == "the variable" and name in ("base-query", "base-fragment"):
        return  # no address, so its refusal does not show it, and no option holds it
    assert shown, "the base is printed nowhere"


@pytest.mark.parametrize("name", [n for n, row in ROWS.items() if "same_as" in row])
@pytest.mark.parametrize("by", ["the option", "the variable"])
def test_a_token_prints_the_same_whatever_its_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by: str, name: str
) -> None:
    texts = []
    for row in (ROWS[name], ROWS[ROWS[name]["same_as"]]):
        base = "http://127.0.0.1:1/r"
        fetch = _fetch_with({**row, "base": base}, by, None, tmp_path, monkeypatch)  # type: ignore[arg-type]
        printed = [text for x in _options_of(fetch) for _way, text in _printed(x)]
        texts.append([re.sub(r"0x[0-9a-f]+", "", text) for text in printed])
    assert texts[0] == texts[1] and "token=(set)" in "".join(texts[0])


def _public_types() -> set[type]:
    """The public types of the fetch: what is made for the engine has no options."""
    names = [(chtypes, n) for n in chtypes.__all__] + [(chtypes._ocifetch, n) for n in ENTRY_POINTS]
    types = {getattr(module, name) for module, name in names}
    return {
        t
        for t in types
        if inspect.isclass(t) and t.__module__.startswith(("chtypes.registry", "chtypes._ocifetch"))
    }


def test_every_public_type_of_a_fetch_is_printed(
    tree: BuiltTree, login, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each is made above, or holds nothing but what a build says of itself. An error is
    printed as its message, by every class alike."""
    objects = _objects(ROWS["download-token"], "the option", tree, login, tmp_path, monkeypatch)
    of_a_build = {chtypes._ocifetch.Superseded}
    assert _public_types() - {type(x) for x in objects} == of_a_build
    for cls in vars(errors).values():
        if inspect.isclass(cls) and issubclass(cls, errors.ArtifactError):
            assert not {"__repr__", "__str__", "__format__"} & set(vars(cls)), cls


def test_every_type_with_a_credential_leaves_it_out() -> None:
    """Every dataclass of the package with a field for a token or for bases."""
    found = set()
    for module in (_ensure, _http, _revocation, _referrers, registry_module):
        for cls in vars(module).values():
            if not (inspect.isclass(cls) and is_dataclass(cls)):
                continue
            for f in fields(cls):
                if f.name in ("token", "bases") and cls.__name__ != "Channel":
                    assert not f.repr, (cls, f.name)
                    found.add(cls)
    assert found == {Options, FetchOptions, _http.FetchPolicy, _revocation.Context}


@dataclass(frozen=True)
class _OfACaller(FetchOptions):
    """A caller's own options, whose `repr` is a new one."""

    name: str = "mine"


def test_options_of_a_callers_own_class_show_neither() -> None:
    row = ROWS["base-user-information"]
    mine = _OfACaller(bases=(row["base"],), token="zz-token")
    assert "name='mine'" in repr(mine)
    for _way, text in _printed(mine):
        assert not [w for w in (*row["hidden"], "zz-token") if w in text], text


@pytest.mark.parametrize(
    ("bases", "shown"),
    [
        ((), "()"),
        (["https://a.test/r?q=zz"], "['https://a.test/r']"),
        (("https://a.test/r", 7, None), "('https://a.test/r', '(not shown)', '(not shown)')"),
        ("https://zz:zz@a.test/r", "(not shown)"),
        (None, "(not shown)"),
        ({"https://zz@a.test"}, "(not shown)"),
    ],
)
def test_what_is_given_for_bases_is_printed_whatever_it_is(bases: object, shown: str) -> None:
    assert f"FetchOptions(bases={shown}, " in repr(FetchOptions(bases=bases))  # type: ignore[arg-type]


def test_an_iterator_of_bases_is_not_read_to_print_it() -> None:
    bases = iter(["https://a.test/r"])
    assert "bases=(not shown)" in repr(FetchOptions(bases=bases))  # type: ignore[arg-type]
    assert list(bases) == ["https://a.test/r"]


@pytest.mark.parametrize(("token", "shown"), [(None, "None"), ("", repr("")), ("zz", "(set)")])
def test_a_token_shows_that_it_is_set(token: str | None, shown: str) -> None:
    assert f"token={shown}, " in repr(FetchOptions(token=token))


def test_what_a_caller_asks_for_is_what_it_gave() -> None:
    fetch = FetchOptions(bases=("https://a.test/r?q=1",), token="zz")
    for held in (asdict(fetch), vars(fetch)):
        assert (held["bases"], held["token"]) == (("https://a.test/r?q=1",), "zz")
    with suppress(TypeError):
        assert hash(fetch) == hash(replace(fetch))
