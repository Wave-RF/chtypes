"""CHTYPES_ALLOW_UNSIGNED and the untrusted message's hint, by channel
(docs/guides/fetch-v1.md, "Generation 2 after the lock"). The v1 contract
reads the variable, exactly `1`; the production generation-2 channel does not,
and names it once with the shared warning; the dev channel ignores it with its
own warning. A message about an artifact no trusted signature covers names the
CLI flag and the option where they get past the check, never the variable, and
on the dev channel suggests nothing."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import Options
from chtypes.registry import FetchOptions

NOT_READ = C.WARNING_VARIABLE_NOT_READ.replace(C.WARNING_NAME_SLOT, C.ENV_ALLOW_UNSIGNED_NAME)


@pytest.fixture
def fresh_warnings() -> Iterator[None]:
    old = _channel._forget_warnings_for_tests()
    try:
        yield
    finally:
        _channel._restore_warnings_for_tests(old)


@pytest.mark.parametrize(
    ("selector", "reads"),
    [("use_fetch_v1_for_tests", True), ("use_prod_v2_for_tests", False)],
)
def test_the_variable_by_channel(selector, reads, monkeypatch, capsys, fresh_warnings) -> None:
    restore = getattr(_channel, selector)()
    try:
        for value, want in (("1", reads), ("true", False), ("yes", False)):
            monkeypatch.setenv(C.ENV_ALLOW_UNSIGNED_NAME, value)
            options = FetchOptions()._to_options()
            assert options.allow_unsigned is want, (selector, value)
            _channel.enforce(options)
            _channel.enforce(options)
        err = capsys.readouterr().err
        assert err.count(NOT_READ) == (0 if reads else 1), err
        # The option allows unsigned artifacts on both.
        assert FetchOptions(allow_unsigned=True)._to_options().resolved_allow_unsigned()
    finally:
        restore()


def test_the_untrusted_hint_by_channel() -> None:
    assert _channel.untrusted_hint() == f" ({C.HINT_ALLOW_UNSIGNED})"  # the v1 contract
    restore = _channel.use_prod_v2_for_tests()
    try:
        assert _channel.untrusted_hint() == f" ({C.HINT_ALLOW_UNSIGNED})"
    finally:
        restore()
    restore = _channel.use_dev_channel_for_tests()
    try:
        assert _channel.untrusted_hint() == ""
    finally:
        restore()
    assert "--allow-unsigned" in C.HINT_ALLOW_UNSIGNED
    assert C.ENV_ALLOW_UNSIGNED_NAME not in C.HINT_ALLOW_UNSIGNED
    assert Options().resolved_allow_unsigned() is False
