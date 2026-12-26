"""`--allow-unsigned`, through the real parser on the production generation-2
channel, against the shared fixtures' unsigned build (`file://`, the test key), and
the same flag on the dev channel. Without the shared fixtures the first tests skip,
loudly."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from _fetch_seams import (
    forget_warnings_for_tests,
    restore_warnings_for_tests,
    use_dev_channel_for_tests,
    use_prod_v2_for_tests,
)
from chtypes import __main__ as cli
from chtypes._ocifetch import _constants as C
from ocifetch._sign_support import trusted_key

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "fetch-v2"
TREE = FIXTURES / "trees" / "trust" / "v2" / "chtypes" / "v1"
SPELLING = "t-no-bundle-allow-unsigned"
UNTRUSTED = C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_UNTRUSTED"]
# A result's warning, as the command line prints it.
UNSIGNED_TEXT = C.TEXT_WARNING_UNSIGNED.removeprefix("chtypes: WARNING: ")
UNSIGNED = f"chtypes: warning: {UNSIGNED_TEXT}"
NOT_READ = C.TEXT_WARNING_VARIABLE_NOT_READ.format(name=C.ENV_ALLOW_UNSIGNED_NAME)
BOTH = pytest.mark.parametrize("command", ["fetch", "resolve"])


@pytest.fixture(autouse=True)
def _fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (C.ENV_BASES_NAME, C.ENV_TRUSTED_KEYS_NAME, C.ENV_ALLOW_UNSIGNED_NAME):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(C.ENV_CACHE_NAME, str(tmp_path / "cache"))
    monkeypatch.setattr("chtypes._ocifetch._ensure.detect_host_platform", lambda: "linux-arm64")
    old = forget_warnings_for_tests()
    try:
        yield
    finally:
        restore_warnings_for_tests(old)


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not TREE.is_dir():
        pytest.skip(f"SKIPPED: the shared fetch fixtures ({FIXTURES}) are not beside this package")
    monkeypatch.setenv(C.ENV_BASES_NAME, TREE.as_uri())
    raw = bytes.fromhex((FIXTURES / "test-key" / "public.hex").read_text().strip())
    key = trusted_key(hashlib.sha256(raw).hexdigest()[:16], raw)
    restore = use_prod_v2_for_tests(trusting=(key,))
    try:
        yield
    finally:
        restore()


def run(capsys, *argv: str) -> tuple[int, str, list[str]]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err.splitlines()


@BOTH
def test_without_the_flag_it_is_refused(production, capsys, command: str) -> None:
    code, out, err = run(capsys, command, SPELLING)
    assert (code, out) == (UNTRUSTED, "") and err[-1] == "chtypes: CHTYPES_ARTIFACT_UNTRUSTED"
    assert sum(f" ({C.TEXT_HINT_ALLOW_UNSIGNED})" in line for line in err) == 1, err
    assert not any(C.ENV_ALLOW_UNSIGNED_NAME in line for line in err), err


@BOTH
def test_with_the_flag_it_is_used_with_one_warning(production, capsys, command: str) -> None:
    code, out, err = run(capsys, command, SPELLING, "--allow-unsigned")
    assert code == 0 and len(out.splitlines()) == 1, err
    assert err.count(UNSIGNED) == 1, err
    assert sum(UNSIGNED_TEXT in line for line in err) == 1, err


@BOTH
@pytest.mark.parametrize("value", ["1", " "])
def test_the_variable_alone_is_named_and_allows_nothing(
    production, capsys, monkeypatch, command: str, value: str
) -> None:
    monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, value)
    code, out, err = run(capsys, command, SPELLING)
    assert (code, out) == (UNTRUSTED, "")
    assert err.count(NOT_READ) == 1, err
    assert not any(UNSIGNED_TEXT in line for line in err), err
    code, out, err = run(capsys, command, SPELLING)  # once per process, not per call
    assert (code, out) == (UNTRUSTED, "") and NOT_READ not in err, err


@pytest.mark.parametrize("command", ["list", "verify", "where", "prune"])
def test_every_other_command_refuses_the_flag(production, capsys, command: str) -> None:
    code, out, err = run(capsys, command, "--allow-unsigned")
    assert (code, out) == (2, "")
    assert err[-1] == "chtypes: unrecognized arguments: --allow-unsigned", err


@pytest.mark.parametrize("argv", [("fetch", "26.8", "--offline"), ("resolve", "26.8", "--offline")])
def test_the_dev_channel_ignores_the_flag_as_it_does_the_option(capsys, argv) -> None:  # noqa: ANN001
    restore = use_dev_channel_for_tests()
    try:
        code, out, err = run(capsys, *argv, "--allow-unsigned")
    finally:
        restore()
    assert (code, out) == (C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_MISSING"], "")
    named = [line for line in err if "is set and IGNORED: " in line]
    assert len(named) == 1 and named[0].startswith(
        "chtypes: WARNING: the allow_unsigned option is set and IGNORED: "
    ), err
    assert not any(C.TEXT_HINT_ALLOW_UNSIGNED in line for line in err), err


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("chtypes: WARNING: a b", "chtypes: warning: a b"),
        ("chtypes: a b", "chtypes: warning: a b"),
        ("a chtypes: WARNING: b", "chtypes: warning: a chtypes: WARNING: b"),
        ("chtypes: chtypes: a", "chtypes: warning: chtypes: a"),
    ],
)
def test_a_warning_has_one_prefix(capsys, text: str, line: str) -> None:
    cli._say_warning(text)
    assert capsys.readouterr().err == line + "\n"
