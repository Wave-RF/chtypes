"""The lines an open writes on standard error itself hold no control character:
the shared cases of `tests/fixtures/cli/printed-text.json`."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

import chtypes
from chtypes import ArtifactError, registry

FIXTURE = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "cli" / "printed-text.json"


@pytest.fixture
def cases() -> list[dict[str, str]]:
    if not FIXTURE.exists() and os.environ.get("CHTYPES_REQUIRE_FIXTURES") != "1":
        pytest.skip(f"the shared cases are not in this tree ({FIXTURE})")
    found = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
    assert len(found) >= 8
    return found


def test_an_opens_warning(cases, capsys) -> None:
    for case in cases:
        registry._print_warnings([f"chtypes: {case['text']}"])
        assert capsys.readouterr().err == f"chtypes: {case['printed']}\n", case["id"]


def test_the_line_of_an_unverified_open(cases, tmp_path, monkeypatch) -> None:
    """The path is a Python literal there, which escapes in its own form."""
    monkeypatch.setenv("CHTYPES_ALLOW_UNVERIFIED_LIBRARY", "1")
    for case in cases:
        path = tmp_path / case["text"]
        path.write_bytes(b"no library")
        with pytest.warns(UserWarning, match="UNVERIFIED") as said, pytest.raises(ArtifactError):
            chtypes.open_unverified(path, allow=True)
        assert not re.search("[\x00-\x1f\x7f-\x9f]", str(said[0].message)), case["id"]
