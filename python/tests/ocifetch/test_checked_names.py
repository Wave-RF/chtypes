# ruff: noqa: ANN001, F811 - fixtures of another test, by their names
"""Whatever becomes part of a request or of a path is checked first
(docs/guides/fetch-v1.md §3, "Checked names")."""

from __future__ import annotations

import http.client
import itertools
import json
import time
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

import chtypes
from chtypes import __main__ as cli
from chtypes._ocifetch import _checked, _urls
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import Options, Request, ensure, fetch_signed, resolve_installed
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactPinnedError,
    FetchError,
    SourceIncompatibleError,
    SpellingError,
)
from chtypes._ocifetch._http import (
    FetchPolicy,
    NotFoundHttpError,
    RetryPolicy,
    SourceRefusedError,
    UnreachableHttpError,
    fetch_from_bases,
)
from chtypes._ocifetch._lock import load_lock, save_lock
from chtypes._ocifetch._oci import manifest_layer_descriptor, resolve_platform_manifest

from .test_transport import hosts, no_proxy_settings, reply  # noqa: F401

DIGEST = "sha256:" + "0" * 64
TABLE = json.loads(
    (Path(__file__).parents[3] / "tests/fixtures/checked-names/cases.json").read_text("utf-8")
)


def _judge_address(row: dict) -> tuple[bool, bool]:
    """Whether the address is let through, and whether its port can be used."""
    try:
        read = _checked.address(row["text"])
    except SourceIncompatibleError:
        return False, True
    return True, read.port_usable


JUDGES = {
    "tags": lambda row: (_checked.is_tag(row["text"]), True),
    "digests": lambda row: (_checked.is_digest(row["text"]), True),
    "platforms": lambda row: (_checked.is_platform(row["text"]), True),
    "repositories": lambda row: (_checked.is_repository(row["text"]), True),
    "addresses": _judge_address,
}


def test_checked_names_table(capsys: pytest.CaptureFixture[str]) -> None:
    lists = {name: rows for name, rows in TABLE.items() if isinstance(rows, list)}
    assert set(lists) == set(JUDGES), "a list of the table that no check here reads, or none"
    read, wrong = 0, []
    for name, rows in lists.items():
        assert rows, f"{name} has no rows"
        for row in rows:
            read += 1
            want = (row["allowed"], not row.get("unreachable", False))
            if JUDGES[name](row) != want:
                wrong.append(f"{name}/{row['id']}")
    with capsys.disabled():
        print(f"checked-names: {read} rows read")
    assert not wrong


# --- an address -------------------------------------------------------------------


def _hosts_of_the_table() -> list[str]:
    return [
        row["text"]
        for row in TABLE["addresses"]
        if row["allowed"] and not row.get("unreachable") and "file:" not in row["text"].lower()
    ]


def test_the_library_asks_the_host_and_port_that_were_checked() -> None:
    """`urllib` and `http.client` take each address apart once more, by rules of their
    own. For every one that the check lets through they come to the same."""
    texts = _hosts_of_the_table()
    assert len(texts) > 20
    for text in texts:
        url = _urls.repository_url(_checked.address(text), "/manifests/26.8")
        request = urllib.request.Request(url.text)
        kind = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        connection = kind(request.host)
        assert (request.type, connection.host, connection.port) == (
            url.scheme,
            url.host,
            url.port,
        ), text
        assert request.selector == url.target, text


def test_no_foreign_error_for_any_host() -> None:
    """Every short text of the characters that addresses are taken apart by, as a host
    and as a port, is let through or refused, and by the same rule in all three places."""
    origin = _urls.parse_url("https://a.test/r")
    seen = 0
    for size in range(1, 5):
        for parts in itertools.product("a0.:[]%@", repeat=size):
            text = f"https://{''.join(parts)}/r"
            answers = []
            for read in (
                lambda t: _checked.address(t).port_usable,
                lambda t: bool(_urls.next_hop(origin, [t])),
                lambda t: bool(_urls.realm_url(origin, t)),
            ):
                try:
                    answers.append(read(text))
                except (SourceIncompatibleError, _urls.RefusedURL):
                    answers.append(False)
            assert len(set(answers)) == 1, (text, answers)
            seen += answers[0]
    assert seen == 39


@pytest.mark.parametrize(
    ("bases", "said"),
    [
        (("https://a.test:1/B", "ftp://b.test/r"), "scheme"),
        (("https://a.test:1/B", "https://u:p@b.test/r"), "user information"),
        (("https://u:p@a.test/r", "b.test/r"), "user information"),
        (("b.test/r", "https://u:p@a.test/r"), "not a URL"),
        (("https://a.test/B", "http://b.test/r"), "is malformed"),
        (("http://b.test/r", "https://a.test/B"), "is malformed"),
        (("http://b.test/r", "https://a.test/r"), "CHTYPES_DOWNLOAD_TOKEN"),
    ],
)
def test_which_fault_of_a_list_is_said(bases: tuple[str, ...], said: str) -> None:
    """One with a name first, wherever it stands, and of those the first in the list;
    then an address malformed in another way; then where the token may go."""
    with pytest.raises(SourceIncompatibleError) as caught:
        _urls.check_bases(bases, token_setting="CHTYPES_DOWNLOAD_TOKEN")
    assert said.lower() in str(caught.value).lower()


def test_a_port_that_cannot_be_used_costs_no_time(hosts) -> None:
    """The next base is asked at once, with the real clock."""
    good = hosts(reply(200, b"ok"))
    start = time.monotonic()
    for port in ("", "0", "65536", "000443", "x"):
        got = fetch_from_bases(
            (f"https://a.test:{port}/r", good.base),
            "/manifests/26.8",
            mode="tag",
            policy=FetchPolicy(),
            retry=RetryPolicy(),
        )
        assert got.body == b"ok"
    assert time.monotonic() - start < 1.0
    with pytest.raises(UnreachableHttpError, match=r"https://\(unreadable host\)"):
        fetch_from_bases(
            ("https://a.test:0/r",), "/x", mode="tag", policy=FetchPolicy(), retry=RetryPolicy()
        )
    assert time.monotonic() - start < 1.0


# --- a file registry stays in its folder ------------------------------------------


def _read(folder: Path, path: str = "/manifests/26.8") -> bytes:
    policy, retry = FetchPolicy(), RetryPolicy(attempts=1)
    return fetch_from_bases(
        (f"file://{folder}",), path, mode="tag", policy=policy, retry=retry
    ).body


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    root = tmp_path / "registry"
    (root / "manifests").mkdir(parents=True)
    (tmp_path / "outside").write_bytes(b"outside")
    return root


def test_a_link_out_of_the_folder_is_not_read(folder: Path, tmp_path: Path) -> None:
    beside = tmp_path / "registry-2"
    beside.mkdir()
    (beside / "file").write_bytes(b"outside")
    for target in (tmp_path / "outside", Path("../../outside"), beside / "file"):
        link = folder / "manifests" / "26.8"
        link.unlink(missing_ok=True)
        link.symlink_to(target)
        with pytest.raises(SourceRefusedError, match="out of the registry's folder"):
            _read(folder)
    (folder / "manifests" / "26.8").unlink()
    (folder / "manifests").rmdir()
    (folder / "manifests").symlink_to(beside)
    (beside / "26.8").write_bytes(b"outside")
    with pytest.raises(SourceRefusedError):
        _read(folder)


def test_a_link_out_of_the_folder_ends_the_call(folder: Path, tmp_path: Path) -> None:
    (folder / "manifests" / "26.8").symlink_to(tmp_path / "outside")
    good = tmp_path / "good"
    (good / "manifests").mkdir(parents=True)
    (good / "manifests" / "26.8").write_bytes(b"{}")
    opts = Options(bases=(f"file://{folder}", f"file://{good}"), cache_dir=tmp_path / "c")
    with pytest.raises(SourceIncompatibleError, match="out of the registry's folder"):
        ensure(Request("26.8"), opts)


def test_a_link_within_the_folder_is_followed(folder: Path, tmp_path: Path) -> None:
    (folder / "manifests" / "real").write_bytes(b"inside")
    (folder / "manifests" / "26.8").symlink_to("real")
    linked = tmp_path / "linked"
    linked.symlink_to(folder)
    assert _read(folder) == _read(linked) == b"inside"


def test_a_link_that_leads_to_nothing_is_a_file_that_is_not_there(folder: Path) -> None:
    (folder / "manifests" / "26.8").symlink_to("/nowhere/at/all")
    with pytest.raises(NotFoundHttpError):
        _read(folder)


# --- what a caller asks for -------------------------------------------------------


@pytest.mark.parametrize(
    "ask",
    [
        lambda o: Request("26.8\n"),
        lambda o: Request(""),
        lambda o: ensure(Request("26.8"), replace(o, platform="linux-riscv64")),
        lambda o: ensure(Request("26.8"), replace(o, platform="")),
        lambda o: resolve_installed(Request("26.8"), "../x", o),
        lambda o: fetch_signed("", "26.8", C.PREDICATE_TYPE_FIXTURES, o),
        lambda o: fetch_signed("", DIGEST + "\n", C.PREDICATE_TYPE_GOLDENS, o),
    ],
)
def test_what_was_asked_for_is_checked_first(tmp_path: Path, ask) -> None:
    """Before the addresses, the lock and the cache, each of which is refused too."""
    lock = tmp_path / "chtypes.lock"
    lock.write_text("no lock")
    opts = Options(bases=("no address",), cache_dir=tmp_path / "cache", lock_path=lock, frozen=True)
    with pytest.raises(SpellingError):
        ask(opts)
    assert issubclass(SpellingError, ValueError) and not issubclass(SpellingError, FetchError)
    assert not (tmp_path / "cache").exists()


def test_an_open_says_it_as_a_usage_error(tmp_path: Path) -> None:
    registry = chtypes.Registry(fetch=chtypes.FetchOptions(cache_dir=tmp_path))
    for ask in (registry.fetch, registry.for_version):
        with pytest.raises(chtypes.UsageError) as caught:
            ask("26%2e8")
        assert type(caught.value.__cause__) is chtypes.SpellingError is SpellingError


@pytest.mark.parametrize("repository", ["fixtures", "/", "/a/", "/A", "/../a", "/a%2fb", "/a?b"])
def test_the_repository_of_a_signed_fetch(tmp_path: Path, repository: str) -> None:
    opts = Options(bases=("https://a.test/r",), cache_dir=tmp_path)
    with pytest.raises(SourceIncompatibleError) as caught:
        fetch_signed(repository, DIGEST, C.PREDICATE_TYPE_FIXTURES, opts)
    assert str(caught.value) == "chtypes: the repository (not shown) is malformed"


def test_an_address_comes_before_the_lock_and_the_lock_before_the_cache(tmp_path: Path) -> None:
    lock = tmp_path / "chtypes.lock"
    lock.write_text("no lock")
    cache = tmp_path / "cache"
    opts = Options(bases=("no address",), cache_dir=cache, lock_path=lock, frozen=True)
    with pytest.raises(SourceIncompatibleError):
        ensure(Request("26.8"), opts)
    with pytest.raises(ArtifactPinnedError):
        ensure(Request("26.8"), replace(opts, bases=("https://a.test/r",)))
    assert not cache.exists()


@pytest.mark.parametrize("command", ["fetch 26.8", "fetch --all", "resolve 26.8", "list"])
@pytest.mark.parametrize("token", ["zz-a\nzz-b", "zz-a\r\nX: zz-b", "zz-a\n"])
def test_a_token_with_a_line_break_is_refused_by_every_command(
    tmp_path: Path,
    monkeypatch,
    capsys,
    hosts,
    command: str,
    token: str,
) -> None:
    host = hosts(reply(404))
    monkeypatch.setenv(C.ENV_CACHE_NAME, str(tmp_path / "cache"))
    monkeypatch.setenv(C.ENV_BASES_NAME, host.base)
    monkeypatch.setenv(C.ENV_TOKEN_NAME, token)
    assert cli.main(command.split()) == C.ERROR_EXIT_CODES["CHTYPES_SOURCE_INCOMPATIBLE"]
    out, err = capsys.readouterr()
    assert "CHTYPES_DOWNLOAD_TOKEN holds a line break" in err and "zz-" not in out + err
    assert host.connections == 0


# --- what a server, a lock and a cache name ---------------------------------------


def _entry(**edit: object) -> dict:
    return {
        "mediaType": C.MEDIA_TYPE_MANIFEST,
        "digest": DIGEST,
        "size": 1,
        "platform": {"os": "linux", "architecture": "arm64"},
    } | edit


@pytest.mark.parametrize(
    "beside",
    [
        _entry(digest="sha256:" + "0" * 63, platform={"os": "plan9", "architecture": "mips"}),
        _entry(platform={"os": "Linux", "architecture": "amd64"}),
        _entry(platform={"os": "linux"}),
        _entry(platform=None),
    ],
)
def test_a_malformed_entry_anywhere_in_an_index_is_corrupt(beside: dict) -> None:
    index = {"mediaType": C.MEDIA_TYPE_INDEX, "manifests": [_entry(), beside]}
    with pytest.raises(ArtifactCorruptError):
        resolve_platform_manifest(index, "linux-arm64")


def test_an_unknown_platform_of_an_index_is_passed_over() -> None:
    other = _entry(platform={"os": "plan9", "architecture": "mips"})
    index = {"mediaType": C.MEDIA_TYPE_INDEX, "manifests": [other, _entry()]}
    assert resolve_platform_manifest(index, "linux-arm64").digest == DIGEST


@pytest.mark.parametrize("named", ["layer", "config"])
def test_a_malformed_digest_of_a_manifest_is_corrupt(named: str) -> None:
    """Where the manifest is read, whatever is asked for next."""
    descriptors = {
        "layer": {"mediaType": C.MEDIA_TYPE_LAYER, "digest": DIGEST, "size": 1},
        "config": {"mediaType": "application/json", "digest": DIGEST, "size": 1},
    }
    layer, config = descriptors["layer"], descriptors["config"]
    manifest = {"mediaType": C.MEDIA_TYPE_MANIFEST, "layers": [layer], "config": config}
    assert manifest_layer_descriptor(manifest).digest == DIGEST
    descriptors[named]["digest"] = DIGEST + "/.."
    with pytest.raises(ArtifactCorruptError, match="malformed digest"):
        manifest_layer_descriptor(manifest)


PIN = {
    "version": "26.8.15.10",
    "build": "20261001.183455",
    "manifest": DIGEST,
    "layer": DIGEST,
    "bundle": DIGEST,
}


def _lock(tmp_path: Path, **edit: object) -> Path:
    doc = {
        "schema": 3,
        "abi": C.ABI_GENERATION,
        "platforms": ["linux-arm64"],
        "requests": {"26.8": {"linux-arm64": PIN}},
    } | edit
    path = tmp_path / "chtypes.lock"
    path.write_text(json.dumps(doc))
    return path


@pytest.mark.parametrize(
    ("edit", "named"),
    [
        ({"platforms": []}, "platforms"),
        ({"platforms": None}, "platforms"),
        ({"platforms": ["linux-arm64", "Linux-arm64"]}, "'Linux-arm64'"),
        ({"requests": {"26.8": {"linux-arm64": PIN}, "a/b": {}}}, "'a/b'"),
        ({"requests": {"26.9": {"linux-arm64": {**PIN, "index": ""}}}}, "'26.9'"),
        ({"requests": {"26.9": {"linux-arm64": {**PIN, "layer": "0" * 64}}}}, "'linux-arm64'"),
        ({"requests": {"26.8\x1b[1m": {}}}, "(8 bytes, sha256 "),
        (
            {
                "platforms": ["linux-arm64", "plan9-mips"],
                "requests": {"26.8": {"plan9-mips": {**PIN, "bundle": "sha256:x"}}},
            },
            "'plan9-mips'",
        ),
    ],
)
def test_a_malformed_lock_is_refused_and_its_entry_named(
    tmp_path: Path, edit: dict, named: str
) -> None:
    with pytest.raises(ArtifactPinnedError) as caught:
        load_lock(_lock(tmp_path, **edit))
    assert named in str(caught.value) and "\x1b" not in str(caught.value)


def test_a_platform_of_a_lock_this_sdk_does_not_know_is_kept(tmp_path: Path) -> None:
    pins = {"linux-arm64": PIN, "plan9-mips": PIN}
    path = _lock(tmp_path, platforms=["linux-arm64", "plan9-mips"], requests={"26.8": pins})
    lock = load_lock(path)
    save_lock(path, lock)
    assert load_lock(path) == lock and lock.pin_for("26.8", "plan9-mips") is not None
    assert "plan9-mips" in json.loads(path.read_text())["platforms"]
