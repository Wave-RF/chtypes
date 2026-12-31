"""The fetch contract of a build of this version, as a user's process speaks it.
The version decides which one is right, so the same test holds in a development
version (x.y.z.devN) and in a released one (x.y.z), fails in a released version that
still speaks the dev channel, and fails on any other version.
`go/internal/ocifetch/defaultchannel_test.go` is the same test.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from importlib.metadata import version

from chtypes._ocifetch import _constants as C

# In a process of its own: here every test runs under a seam (conftest.py).
READ = """
import json
from chtypes._ocifetch import _channel
from chtypes._ocifetch._ensure import Options
c = _channel.active()
print(json.dumps({
    "name": c.name,
    "overridable": c.overridable,
    "pinnable": c.pinnable,
    "own_fingerprint": bool(c.own_fingerprint),
    "bases": list(Options().resolved_bases()),
    "trusted": [k.public_key.hex() for k in Options().resolved_trusted_keys()],
}))
"""


def test_the_default_channel_is_the_one_of_this_version() -> None:
    mine = version("chtypes")
    found = re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(\.dev[0-9]+)?", mine)
    assert found, f"{mine} is neither a released nor a development version"
    dev = found.group(1) is not None
    own, other = (C.DEV_V2_KEYS, C.PROD_V2_KEYS) if dev else (C.PROD_V2_KEYS, C.DEV_V2_KEYS)
    assert own, f"version {mine} fetches from a channel that has no key"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHTYPES_")}
    run = subprocess.run(
        [sys.executable, "-c", READ], env=env, capture_output=True, text=True, check=False
    )
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got == {
        "name": "v2-dev" if dev else "v2",
        "overridable": not dev,
        "pinnable": not dev,
        "own_fingerprint": dev,
        "bases": [
            "https://registry-staging.wavehouse.dev/chtypes/v2-dev"
            if dev
            else "https://registry.wavehouse.dev/chtypes/v2"
        ],
        "trusted": [k["public_key_hex"] for k in own],
    }, f"version {mine}"
    assert not {k["public_key_hex"] for k in other} & set(got["trusted"])
