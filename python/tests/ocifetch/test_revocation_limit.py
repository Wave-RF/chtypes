"""The installed-build revocation check has one time limit for the whole of it
(docs/guides/fetch-v1.md, "Build-level revocation"): every address of a host, every
base, every redirect and every read together. `scripts/fetch-v1/stall.py` is the
registry that never finishes an answer, the same one in every binding."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _revocation
from chtypes._ocifetch._ensure import Options, check_installed

from ._sign_support import generate_keypair, trusted_key
from .test_revocation import _installed_build
from .test_transport import Host

STALL = Path(__file__).resolve().parents[3] / "scripts" / "fetch-v1" / "stall.py"
LIMIT_S = 1.0
# Under two limits, so that a limit taken anew for the second of anything shows.
AT_MOST_S = 1.75


@pytest.fixture(scope="module")
def stalled() -> Iterator[dict[str, list[str]]]:
    with subprocess.Popen(
        [sys.executable, str(STALL)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as server:
        try:
            yield json.loads(server.stdout.readline().removeprefix("LISTENING "))
        finally:
            server.kill()


@pytest.fixture
def prod_v2() -> Iterator[None]:
    key = trusted_key(
        C.RELEASE_KEYS[0]["keyid"], generate_keypair(C.PROD_V2_SIGNATURE_ALGORITHM)[1]
    )
    restore = use_prod_v2_for_tests(trusting=(key,))
    reset_revocation_memo_for_tests()
    try:
        yield
    finally:
        reset_revocation_memo_for_tests()
        restore()


@pytest.mark.parametrize(
    "way", ["two-bases", "two-addresses", "redirects", "slow-head", "slow-body"]
)
def test_the_whole_check_stays_within_its_one_limit(
    prod_v2: None, stalled, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    if way not in stalled:
        pytest.skip(f"SKIPPED: {STALL.name} cannot make {way} on this host")
    monkeypatch.setattr(_revocation, "_check_deadline_s", LIMIT_S)
    build = _installed_build(tmp_path, way)
    opts = Options(bases=tuple(stalled[way]), cache_dir=tmp_path, system_dirs=())
    start = time.monotonic()
    warnings = check_installed(build, opts)
    elapsed = time.monotonic() - start
    assert elapsed < AT_MOST_S, f"the check took {elapsed:.2f}s, past its one {LIMIT_S:g}s limit"
    assert len(warnings) == 1 and "passed its" in warnings[0], warnings


@pytest.mark.parametrize("then", ["alone", "a-base-that-never-answers"])
def test_a_switch_of_protocols_does_not_hold_the_check(
    prod_v2: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """The connection stays open on the server's side. The next base is asked, under
    the one limit."""
    monkeypatch.setattr(_revocation, "_check_deadline_s", LIMIT_S)
    switch = b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: x\r\n\r\n"
    first, second = Host(lambda c: (c.sendall(switch), c.recv(1))), Host(lambda c: c.recv(1))
    bases = (first.base,) if then == "alone" else (first.base, second.base)
    opts = Options(bases=bases, cache_dir=tmp_path, system_dirs=())
    start = time.monotonic()
    warnings = check_installed(_installed_build(tmp_path, then), opts)
    elapsed = time.monotonic() - start
    first.close()
    second.close()
    said, limit = "unexpected status 101", 0.5
    if then != "alone":
        said, limit = "passed its", AT_MOST_S
        assert second.heads
    assert elapsed < limit and len(warnings) == 1 and said in warnings[0], (elapsed, warnings)
