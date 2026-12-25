"""CHTYPES_ALLOW_UNSIGNED allows nothing, on any channel (docs/guides/fetch-v1.md
§4). Where the overrides are honored, any value names it once per process and the
call goes on; the dev channel says what it always said. The option is the only way
to allow an unsigned build."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from _fetch_seams import (
    forget_warnings_for_tests,
    restore_warnings_for_tests,
    use_dev_channel_for_tests,
    use_fetch_v1_for_tests,
    use_prod_v2_for_tests,
)
from chtypes import FetchOptions
from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import (
    Options,
    Request,
    ensure,
    fetch_signed,
    list_installed,
    resolve_installed,
    verify_installed,
)
from chtypes._ocifetch._errors import ArtifactMissingError
from chtypes._ocifetch._prune import prune
from chtypes._ocifetch._resolve import resolve, resolve_each

from ._entry_support import PLATFORM, options
from ._registry_support import build_tree

NOT_READ = C.TEXT_WARNING_VARIABLE_NOT_READ.format(name=C.ENV_ALLOW_UNSIGNED_NAME) + "\n"
HONORING = pytest.mark.parametrize(
    "select", [use_fetch_v1_for_tests, use_prod_v2_for_tests], ids=["v1", "v2"]
)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No setting from outside, and nothing named yet in this process."""
    for name in (C.ENV_BASES_NAME, C.ENV_TRUSTED_KEYS_NAME, C.ENV_ALLOW_UNSIGNED_NAME):
        monkeypatch.delenv(name, raising=False)
    old = forget_warnings_for_tests()
    try:
        yield
    finally:
        restore_warnings_for_tests(old)


@HONORING
@pytest.mark.parametrize("value", ["1", "true", "0", " "])
def test_the_variable_is_named_once_and_allows_nothing(
    select: Callable, value: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Two calls, one line; and no trimming, so one space is a value."""
    restore = select()
    try:
        monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, value)
        opts = FetchOptions(cache_dir=tmp_path, system_dirs=())._to_options()
        assert opts.allow_unsigned is False and opts.resolved_allow_unsigned() is False
        assert list_installed(opts) == list_installed(opts) == []
        assert capsys.readouterr().err == NOT_READ
        # The option works beside it, and says nothing.
        opted = FetchOptions(allow_unsigned=True)._to_options()
        assert opted.resolved_allow_unsigned() is True
        _channel.enforce(opted)
        assert capsys.readouterr().err == ""
    finally:
        restore()


@HONORING
def test_an_empty_variable_is_not_set(select: Callable, monkeypatch, capsys) -> None:
    restore = select()
    try:
        monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, "")
        _channel.enforce(Options())
        assert capsys.readouterr().err == ""
    finally:
        restore()


def _offline(opts: Options) -> None:
    opts.offline = True
    with pytest.raises(ArtifactMissingError):
        ensure(Request("26.8"), opts)


ENTRY_POINTS = {
    "ensure": lambda o: ensure(Request("26.8"), o),
    "ensure-offline": _offline,
    "resolve": lambda o: resolve(Request("26.8"), o),
    "resolve-each": lambda o: resolve_each(Request("26.8"), o),
    "resolve-installed": lambda o: resolve_installed(Request("26.8"), PLATFORM, o),
    "list": list_installed,
    "verify": verify_installed,
    "prune": prune,
}


@pytest.mark.parametrize("name", [*ENTRY_POINTS, "fetch-signed"])
def test_every_entry_point_names_the_variable(
    name: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """On standard error, and never among the result's own warnings."""
    tree = build_tree(tmp_path / "registry")
    opts = options(tree, tmp_path / "cache")
    monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, "1")
    if name == "fetch-signed":
        ref, kind = tree.manifest_digest, C.PREDICATE_TYPE_ARTIFACT
        result = fetch_signed("", ref, kind, opts)
        assert result["warnings"] == []
    else:
        result = ENTRY_POINTS[name](opts)
    if name == "ensure":
        assert result.warnings == ()
    if name == "resolve":
        assert result[1] == []
    assert capsys.readouterr().err == NOT_READ


def test_the_dev_channel_says_what_it_said(tmp_path: Path, monkeypatch, capsys) -> None:
    """The variable, one space included, and the option, each with the one line it
    always had, and never the new text."""
    restore = use_dev_channel_for_tests()
    try:
        monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, " ")
        opts = FetchOptions(cache_dir=tmp_path, system_dirs=(), allow_unsigned=True)._to_options()
        assert opts.resolved_allow_unsigned() is False
        assert list_installed(opts) == list_installed(opts) == []
        lines = capsys.readouterr().err.splitlines()
        assert [line.split(" is set and IGNORED: ")[0] for line in lines] == [
            "chtypes: WARNING: the allow_unsigned option",
            f"chtypes: WARNING: {C.ENV_ALLOW_UNSIGNED_NAME}",
        ]
        assert not any("does not read it" in line for line in lines)
    finally:
        restore()
