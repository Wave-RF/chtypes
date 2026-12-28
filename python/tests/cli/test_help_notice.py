"""What `chtypes --help` says of the channel is what the package's own version is: a
development version says UNSTABLE and "staging only", and a released one never does,
so a released version whose command line still says it fails.
`go/cmd/chtypes/helpnotice_test.go` is the same test. The notice itself is
`scripts/cli-parity/help-notice-dev.txt` and `help-notice-release.txt`:
`scripts/check-cli-parity.sh` holds the one of the package's own version, and
`test_help_follows_the_channel` holds both. Nothing here reaches the network.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path

import pytest

from _fetch_seams import use_dev_channel_for_tests, use_prod_v2_for_tests
from chtypes import __main__ as cli

MANIFEST = Path(__file__).resolve().parents[2] / "pyproject.toml"
NOTICES = Path(__file__).resolve().parents[3] / "scripts" / "cli-parity"


def check_help_notice(help_text: str, dev: bool) -> None:
    channel, other = "\nChannel v2-dev, ", "\nChannel v2, "
    if not dev:
        channel, other = other, channel
    assert help_text.count(channel) == 1 and other not in help_text, help_text
    for words in ("unstable", "staging only", "not for production"):
        assert (words in help_text.lower()) is dev, (words, help_text)


def test_help_says_what_the_version_is() -> None:
    """In a process of its own, which no test seam reaches, and on a narrow
    terminal, which must not change the notice's lines."""
    mine = version("chtypes")
    assert f'version = "{mine}"' in MANIFEST.read_text().splitlines(), "a stale install"
    found = re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(\.dev[0-9]+)?", mine)
    assert found, f"{mine} is neither a released nor a development version"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHTYPES_")}
    run = subprocess.run(
        [sys.executable, "-m", "chtypes", "--help"],
        env=env | {"COLUMNS": "40"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    check_help_notice(run.stdout, dev=found.group(1) is not None)


@pytest.mark.parametrize(
    ("use", "dev"),
    [(use_dev_channel_for_tests, True), (use_prod_v2_for_tests, False)],
    ids=["dev", "production"],
)
def test_help_follows_the_channel(use: Callable[[], Callable[[], None]], dev: bool, capsys) -> None:
    restore = use()
    try:
        assert cli.main(["--help"]) == 0
    finally:
        restore()
    out = capsys.readouterr()
    assert out.err == ""
    check_help_notice(out.out, dev)
    notice = NOTICES / ("help-notice-dev.txt" if dev else "help-notice-release.txt")
    assert out.out.endswith("\n\n" + notice.read_text(encoding="utf-8")), out.out
