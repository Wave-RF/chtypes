"""`--trusted-keys <file>`, through the real parser: the shared table of files
(tests/fixtures/fetch-v2/trusted-keys/cases.json), the commands that take it, and what a
command does with no key at all."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from _fetch_seams import (
    forget_warnings_for_tests,
    restore_warnings_for_tests,
    use_dev_channel_for_tests,
)
from chtypes import __main__ as cli
from chtypes._ocifetch import _constants as C
from ocifetch._judging import World, _installed, production, world
from ocifetch._sign_support import COMPOSITE, ED25519, write_trusted_keys

DIR = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "fetch-v2" / "trusted-keys"
CASES = json.loads((DIR / "cases.json").read_text())["cases"] if DIR.is_dir() else []
ALGORITHM = C.PROD_V2_SIGNATURE_ALGORITHM
NEEDS_A_KEY = [
    ("fetch", "26.8"),
    ("fetch", "26.8", "--offline"),
    ("fetch", "--all"),
    ("fetch", "--all", "--offline"),
    ("fetch", "26.8", "--lock", "LOCK"),
    ("resolve", "26.8"),
    ("verify",),
    ("prune",),
]


@pytest.fixture(autouse=True)
def _alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(C.ENV_ALLOW_UNSIGNED_NAME, raising=False)
    monkeypatch.delenv(C.ENV_TRUSTED_KEYS_NAME, raising=False)
    monkeypatch.setenv(C.ENV_CACHE_NAME, str(tmp_path / "cache"))
    monkeypatch.setattr("chtypes._ocifetch._ensure.detect_host_platform", lambda: "linux-arm64")
    old = forget_warnings_for_tests()
    yield
    restore_warnings_for_tests(old)


@pytest.fixture(params=[ED25519, COMPOSITE])
def served(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:  # noqa: ANN001
    with production(request.param), world(tmp_path, request.param) as w:
        w.host.answers["/v2/chtypes/v1/tags/list"] = json.dumps({"tags": ["26.8"]}).encode()
        monkeypatch.setenv(C.ENV_BASES_NAME, w.host.base)
        yield w


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, list[str]]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err.splitlines()


def test_the_table_has_cases() -> None:
    if not DIR.is_dir():
        pytest.skip(f"SKIPPED: the shared fetch fixtures ({DIR}) are not beside this package")
    assert {case["ok"] for case in CASES} == {True, False}
    assert {p.name for p in DIR.iterdir()} - {"cases.json"} == {
        case["file"] for case in CASES if case["file"]
    }


@pytest.mark.parametrize(
    "command", [("verify",), ("fetch", "--all", "--offline"), ("resolve", "26.8")]
)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_a_file_of_the_table(tmp_path: Path, monkeypatch, capsys, case: dict, command) -> None:  # noqa: ANN001
    monkeypatch.setenv(C.ENV_BASES_NAME, (tmp_path / "no-registry").as_uri())
    path = DIR / (case["file"] or "no-such-file.json")
    with production(ALGORITHM):
        code, out, err = run(capsys, *command, "--trusted-keys", str(path))
    if case["ok"]:
        assert err.count(case["text"]) == 1 and err[0] == case["text"], err
        assert code == (0 if command == ("verify",) else code) and code != 2
    else:
        assert (code, out, err) == (2, "", [case["text"]])


def test_a_directory_is_no_file(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    want = C.TEXT_TRUST_FILE_UNREADABLE.format(where=C.TEXT_TRUST_LIST_FILE)
    with production(ALGORITHM):
        for path in (str(tmp_path), "a\0b", ""):
            assert run(capsys, "verify", "--trusted-keys", path) == (2, "", [want])


@pytest.mark.parametrize("argv", NEEDS_A_KEY, ids=" ".join)
def test_a_command_with_no_key_ends_with_two(served: World, capsys, argv) -> None:  # noqa: ANN001
    """With no request, and whatever is installed is as it was."""
    entry = _installed(served, served.options("cache"))
    before = sorted(p.name for p in entry.iterdir())
    lock = served.tmp / "a.lock"
    code, out, err = run(capsys, *[str(lock) if a == "LOCK" else a for a in argv])
    assert (code, out, err) == (2, "", [C.TEXT_TRUST_NO_DEFAULT])
    assert not served.host.requests and not lock.exists()
    assert sorted(p.name for p in entry.iterdir()) == before


@pytest.mark.parametrize("argv", [("list",), ("where",), ("where", "--strict")], ids=" ".join)
def test_a_command_that_judges_nothing_needs_no_key(served: World, capsys, argv) -> None:  # noqa: ANN001
    _installed(served, served.options("cache"))
    code, out, err = run(capsys, *argv)
    assert code == 0 and out and C.TEXT_TRUST_NO_DEFAULT not in err, err


def test_a_command_names_the_list_once(served: World, capsys) -> None:  # noqa: ANN001
    """For several versions, for `--all`, and for the check of what is installed."""
    keys = str(write_trusted_keys(served.tmp / "keys.json", served.tree.public_key))
    said = "from the --trusted-keys file instead of the default trust list"
    for argv in (
        ("fetch", "26.8", "26.8.15", "26.8"),
        ("fetch", "26.8", "26.8", "--offline"),
        ("fetch", "--all"),
        ("fetch", "--all", "--offline"),
        ("resolve", "26.8"),
        ("verify",),
    ):
        served.tree.root.joinpath("manifests", "26.8.15").write_bytes(
            served.tree.root.joinpath("manifests", "26.8").read_bytes()
        )
        code, _, err = run(capsys, *argv, "--trusted-keys", keys)
        assert code == 0, (argv, err)
        assert [said in line for line in err].count(True) == 1, (argv, err)
        assert not any(served.tree.public_key.hex()[:16] in line for line in err)


def test_the_file_and_not_the_variable_is_the_list(served: World, capsys, monkeypatch) -> None:  # noqa: ANN001
    keys = str(write_trusted_keys(served.tmp / "keys.json", served.tree.public_key))
    monkeypatch.setenv(C.ENV_TRUSTED_KEYS_NAME, served.tree.public_key.hex())
    not_read = C.TEXT_WARNING_VARIABLE_NOT_READ.format(name=C.ENV_TRUSTED_KEYS_NAME)
    assert run(capsys, "fetch", "26.8") == (2, "", [not_read, C.TEXT_TRUST_NO_DEFAULT])
    assert not served.host.requests
    code, _, err = run(capsys, "fetch", "26.8", "--trusted-keys", keys)
    assert code == 0 and not_read not in err, "once per process"


@pytest.mark.parametrize("command", ["list", "where", "prune"])
def test_every_other_command_refuses_the_option(served: World, capsys, command) -> None:  # noqa: ANN001
    code, out, err = run(capsys, command, "--trusted-keys", "keys.json")
    assert (code, out) == (2, "")
    assert err[-1] == "chtypes: unrecognized arguments: --trusted-keys keys.json", err


def test_the_dev_channel_does_not_open_the_file(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    """It ignores it, as it does the option, and names it once."""
    restore = use_dev_channel_for_tests()
    try:
        missing = str(tmp_path / "no-such-file")
        code, _, err = run(capsys, "fetch", "26.8", "--offline", "--trusted-keys", missing)
        assert code == C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_MISSING"], err
        assert sum("trusted_keys option is set and IGNORED" in line for line in err) == 1, err
        assert not any("cannot be read" in line for line in err), err
    finally:
        restore()
