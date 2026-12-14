"""Shared test setup. The v1 suites that need a native library run against the
stub libraries scripts/abi-v1/build-stubs.sh builds (`$CHTYPES_ABI2_STUBS`) and
skip, loudly and by name, without them: a green run that never loaded a library
would be worse than no run. Pure-Python suites (decoders, errors, settings,
setup) need none and always run.

The fetch layer's channel switches live in this directory (`_fetch_seams.py`),
not in the package, and work by replacing `_channel.active`. Before any test is
collected, the session checks that they take (`_seams_sentinel.py`); if they do
not, the run stops there with pytest's usage error, naming each problem.
"""

from __future__ import annotations

import pytest

import _seams_sentinel


def pytest_sessionstart(session: pytest.Session) -> None:  # noqa: ARG001
    problems = _seams_sentinel.problems()
    if problems:
        raise pytest.UsageError(
            "the fetch seams do not take (tests/_seams_sentinel.py); no test ran:\n  - "
            + "\n  - ".join(problems)
        )
