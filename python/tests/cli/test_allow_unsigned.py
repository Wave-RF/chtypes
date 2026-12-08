"""`--allow-unsigned` on `fetch` and `resolve`, and CHTYPES_ALLOW_UNSIGNED by
channel (docs/guides/fetch-v1.md, "Generation 2 after the lock").

Without the flag an artifact no trusted signature covers is
CHTYPES_ARTIFACT_UNTRUSTED, whose message names the flag and never the
variable; with it the artifact is used, with the unsigned warning. Under the
production generation-2 channel the variable is named once and does not get
past the check. Driven in-process through `main(argv)` against the shared fetch
fixtures' `file://` trees; without them every test here skips, loudly.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from chtypes import __main__ as cli
from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C

REPO = Path(__file__).resolve().parents[3]
SPELLING = "t-no-bundle-allow-unsigned"
UNTRUSTED_STATUS = C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_UNTRUSTED"]
NOT_READ = C.WARNING_VARIABLE_NOT_READ.replace(C.WARNING_NAME_SLOT, C.ENV_ALLOW_UNSIGNED_NAME)

RUNS = {"v1": ("fetch-v1", None), "v2": ("fetch-v2", "use_prod_v2_for_tests")}


@pytest.fixture(params=list(RUNS))
def channel(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    corpus, selector = RUNS[request.param]
    fixtures = REPO / "tests" / "fixtures" / corpus
    tree = fixtures / "trees" / "trust" / "v2" / "chtypes" / "v1"
    if not tree.is_dir():
        pytest.skip(f"SKIPPED: the shared fetch fixtures ({fixtures}) are not beside this package")
    monkeypatch.setenv("CHTYPES_ARTIFACTS_URL", tree.as_uri())
    monkeypatch.setenv("CHTYPES_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv(
        "CHTYPES_TRUSTED_KEYS", (fixtures / "test-key" / "public.hex").read_text().strip()
    )
    monkeypatch.delenv(C.ENV_ALLOW_UNSIGNED_NAME, raising=False)
    monkeypatch.setattr(cli, "detect_host_platform", lambda: "linux-arm64")
    old = _channel._forget_warnings_for_tests()
    restore = getattr(_channel, selector)() if selector else None
    try:
        assert _channel.active().name == request.param
        yield request.param
    finally:
        if restore:
            restore()
        _channel._restore_warnings_for_tests(old)


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.parametrize("command", ["fetch", "resolve"])
def test_the_flag_reaches_the_option(channel, command, capsys) -> None:
    code, _, err = run(capsys, command, SPELLING)
    assert code == UNTRUSTED_STATUS and "CHTYPES_ARTIFACT_UNTRUSTED" in err, err
    assert C.HINT_ALLOW_UNSIGNED in err and f"{C.ENV_ALLOW_UNSIGNED_NAME}=" not in err, err
    code, out, err = run(capsys, command, SPELLING, "--allow-unsigned")
    assert code == 0 and out.strip(), err
    assert C.WARNING_UNSIGNED in err, err


@pytest.mark.parametrize("command", ["fetch", "resolve"])
def test_the_variable_by_channel(channel, command, capsys, monkeypatch) -> None:
    """The v1 contract reads the variable, exactly `1`; the production
    generation-2 channel names it once and ignores it."""
    monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, "1")
    code, _, err = run(capsys, command, SPELLING)
    if channel == "v1":
        assert code == 0 and C.WARNING_UNSIGNED in err and NOT_READ not in err, err
        monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, "true")
        code, _, err = run(capsys, command, SPELLING)
        assert code == UNTRUSTED_STATUS, err
        return
    assert code == UNTRUSTED_STATUS, err
    assert err.count(NOT_READ) == 1, err
    code, _, err = run(capsys, command, SPELLING)
    assert code == UNTRUSTED_STATUS and NOT_READ not in err, f"named again: {err}"
