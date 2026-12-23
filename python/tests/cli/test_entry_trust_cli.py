"""The CLI over entries of any signer: `fetch --all --offline`, `resolve --offline`
and `prune`, in-process through `main(argv)`, under the v1 fetch contract
(conftest.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from chtypes import __main__ as cli
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import WARN_UNSIGNED_REFERRER
from ocifetch._entry_support import (
    NO_SIGNER_TEXT,
    PLATFORM,
    UNKNOWN_KEYID,
    UNKNOWN_SIGNER_TEXT,
    Host,
    plant,
    refusal,
)
from ocifetch._registry_support import build_tree

UNTRUSTED = C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_UNTRUSTED"]
MISSING = C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_MISSING"]


class _Env:
    def __init__(self, tmp_path: Path, host: Host) -> None:
        self.tmp_path = tmp_path
        self.cache = tmp_path / "cache"
        self.host = host
        self.tree = build_tree(tmp_path / "registry")

    @property
    def keyid(self) -> str:
        # The id a key named by its bytes alone gets, as CHTYPES_TRUSTED_KEYS has it.
        return cli.fetch_layer.Options().resolved_trusted_keys()[0].keyid

    def install(self, version: str, signed_by: str | None, build: str = "1.1", **edit) -> Path:  # noqa: ANN003
        tree = build_tree(
            self.tmp_path / f"other-{version}-{build}",
            version=version,
            build=build,
            library_bytes=f"{version} {build}".encode(),
        )
        return plant(self.cache, tree, signed_by, **edit)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    host = Host()  # 404 to everything, and a log of what was asked
    made = _Env(tmp_path, host)
    monkeypatch.setenv("CHTYPES_ARTIFACTS_URL", host.base)
    monkeypatch.setenv("CHTYPES_CACHE", str(made.cache))
    monkeypatch.setenv("CHTYPES_TRUSTED_KEYS", made.tree.public_key.hex())
    for name in ("CHTYPES_ALLOW_UNSIGNED", "CHTYPES_OFFLINE", "CHTYPES_CACHE_STRICT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.chdir(tmp_path)
    try:
        yield made
    finally:
        host.stop()


def run(capsys, *argv: str) -> tuple[int, list[str], list[str]]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out.splitlines(), out.err.splitlines()


def test_fetch_all_offline_answers_every_installed_line(env, capsys) -> None:
    """In numeric order, with no request."""
    older = env.install("26.3.1.1", env.keyid)
    newer = env.install("26.10.1.1", env.keyid)
    env.install("26.11.1.1", env.keyid, platform="darwin-arm64")
    code, out, err = run(capsys, "fetch", "--all", "--offline")
    assert (code, out) == (0, [str(older), str(newer)]), err
    assert env.host.requests == []


def test_fetch_all_offline_tries_the_lines_after_one_it_may_not_use(env, capsys) -> None:
    """Each failure is printed whole, and the exit status is theirs."""
    env.install("26.9.1.1", None)
    first = env.install("26.3.1.1", env.keyid)
    last = env.install("26.10.1.1", env.keyid)
    env.install("26.4.1.1", UNKNOWN_KEYID)
    code, out, err = run(capsys, "fetch", "--all", "--offline")
    assert code == UNTRUSTED
    assert out == [str(first), str(last)]
    refusals = [line for line in err if "was not used" in line]
    assert refusals == [
        refusal(UNKNOWN_SIGNER_TEXT, "26.4"),
        refusal(NO_SIGNER_TEXT, "26.9"),
    ]
    assert err[-1] == "chtypes: CHTYPES_ARTIFACT_UNTRUSTED"
    assert env.host.requests == []


def test_fetch_all_offline_under_the_opt_in(env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("CHTYPES_ALLOW_UNSIGNED", "1")
    entry = env.install("26.9.1.1", None)
    code, out, err = run(capsys, "fetch", "--all", "--offline")
    assert (code, out) == (0, [str(entry)])
    assert sum(WARN_UNSIGNED_REFERRER in line for line in err) == 1, err


def test_fetch_all_offline_with_nothing_installed(env, capsys) -> None:
    """Missing, not unreachable; and what the cache could not read follows."""
    env.install("26.9.1.1", env.keyid, platform="darwin-arm64")
    code, out, err = run(capsys, "fetch", "--all", "--offline")
    assert (code, out) == (MISSING, [])
    assert f"chtypes: no build is installed for {PLATFORM}; offline" in err
    assert env.host.requests == []

    entry = env.install("26.8.1.1", env.keyid)
    (entry / C.CACHE_VERIFIED_RECORD).chmod(0o000)
    try:
        (entry / C.CACHE_VERIFIED_RECORD).read_bytes()
    except OSError:
        code, out, err = run(capsys, "fetch", "--all", "--offline")
        assert (code, out) == (MISSING, [])
        text = "\n".join(err)
        assert f"chtypes: no build is installed for {PLATFORM}; offline" in text
        assert str(entry) in text, "an entry that cannot be read was not mentioned"


def test_fetch_one_line_offline_stops_at_the_refusal(env, capsys) -> None:
    env.install("26.9.1.1", None)
    code, out, err = run(capsys, "fetch", "--offline", "26.9")
    assert (code, out) == (UNTRUSTED, [])
    assert any(refusal(NO_SIGNER_TEXT, "26.9") in line for line in err), err


def test_resolve_offline_answers_the_platforms_it_may(env, capsys) -> None:
    env.install("26.9.1.1", None, platform="linux-amd64")
    env.install("26.9.1.1", env.keyid, build="2.2")
    code, out, err = run(capsys, "resolve", "26.9", "--offline")
    assert code == 0, err
    assert [line.split(" ")[2] for line in out] == [PLATFORM]


def test_prune_keeps_a_trusted_build_beside_a_newer_untrusted_one(env, capsys) -> None:
    trusted = env.install("26.9.1.1", env.keyid)
    newer = env.install("26.9.2.1", None)
    code, out, err = run(capsys, "prune")
    assert (code, out) == (0, []), err
    assert trusted.is_dir() and newer.is_dir()
