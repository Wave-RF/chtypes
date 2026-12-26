"""The shipped fetch layer has no seam and no gate (r6): a process that is not a
test speaks its version's own channel, and nothing it imports can make it speak
another.

Each case runs in a child interpreter, isolated (`-I`) and started outside the
suite's directory, as a user's process is, so the parent pytest process's own
switches cannot leak in. The four cases are the conditions the old gate keyed
on, `_pytest` imported and PYTEST_CURRENT_TEST set, alone, together and
neither: with the gate gone, none of them opens anything. In each, the child
reports:

- every name of the closed list (the switches, the hooks, the gates and the
  test-key table, as the package check lists them for Python) that any module
  of the package has as an attribute, plus the state and channel `_channel` used
  to keep for a switch;
- each of those names found as a whole word in `_channel.py`'s own source;
- what `_channel.active()` returns, and whether the suite's seams module or its
  test keys can be imported at all.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from _seams_sentinel import SHIPPED_ACTIVE
from chtypes._ocifetch import _channel

# The package check's closed list for Python, and what `_channel` kept for a
# switch before the switches left the package.
CLOSED_LIST = (
    "use_fetch_v1_for_tests",
    "use_prod_v2_for_tests",
    "allow_overrides_for_tests",
    "use_own_fingerprint_for_tests",
    "use_dev_channel_for_tests",
    "reset_revocation_memo_for_tests",
    "reset_memo_for_tests",
    "_forget_warnings_for_tests",
    "_restore_warnings_for_tests",
    "fixture_trusted_keys",
    "_test_only",
    "PYTEST_CURRENT_TEST",
    "_pytest",
    "TEST_KEYS",
)
CHANNEL_ONLY = ("FETCH_V1_CHANNEL", "_use", "_current", "_lock")

_PROBE = """
import importlib, importlib.util, json, pkgutil, re, sys
{imports}
import chtypes
from chtypes._ocifetch import _channel

closed, channel_only = json.loads(sys.argv[1])
modules = []
for info in pkgutil.walk_packages(chtypes.__path__, "chtypes."):
    modules.append(importlib.import_module(info.name))
attributes = sorted(
    f"{{m.__name__}}.{{n}}" for m in [chtypes, *modules] for n in closed if hasattr(m, n)
) + sorted(f"_channel.{{n}}" for n in channel_only if hasattr(_channel, n))
with open(_channel.__file__, encoding="utf-8") as f:
    source = f.read()
def word(n):
    return re.search(rf"(?<![A-Za-z0-9_]){{re.escape(n)}}(?![A-Za-z0-9_])", source)
words = sorted(n for n in [*closed, *channel_only] if word(n))
active = _channel.active()
print(json.dumps({{
    "modules": len(modules),
    "attributes": attributes,
    "words": words,
    "active_is_dev": active is _channel.DEV_CHANNEL,
    "active_name": active.name,
    "active_module": _channel.active.__module__,
    "channel_name": _channel.channel_name(),
    "seams_importable": importlib.util.find_spec("_fetch_seams") is not None,
    "fixture_keys_importable": importlib.util.find_spec("_fixture_keys") is not None,
    "pytest_imported": "_pytest" in sys.modules,
}}))
"""


def _probe(tmp_path: Path, *, import_pytest: bool, current_test: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    if current_test:
        env["PYTEST_CURRENT_TEST"] = "probe::case (call)"
    code = _PROBE.format(imports="import _pytest" if import_pytest else "")
    out = subprocess.run(
        [sys.executable, "-I", "-c", code, json.dumps([CLOSED_LIST, CHANNEL_ONLY])],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize(
    ("import_pytest", "current_test"),
    [
        (True, False),  # a production process that happens to import pytest
        (False, True),  # the variable exported by hand
        (False, False),  # an ordinary process
        (True, True),  # what a running pytest test has: the old gate's open case
    ],
)
def test_the_shipped_fetch_layer_has_no_seam(
    tmp_path: Path, import_pytest: bool, current_test: bool
) -> None:
    got = _probe(tmp_path, import_pytest=import_pytest, current_test=current_test)
    # The probe read the whole package, under the condition this case names.
    assert got["modules"] >= 30, got
    assert got["pytest_imported"] is import_pytest, got
    assert got["attributes"] == [], got
    assert got["words"] == [], got
    own = SHIPPED_ACTIVE()
    assert got["active_is_dev"] is (own is _channel.DEV_CHANNEL), got
    assert got["active_name"] == own.name, got
    assert got["active_module"] == "chtypes._ocifetch._channel", got
    assert got["channel_name"] == own.name, got
    assert not got["seams_importable"] and not got["fixture_keys_importable"], got
