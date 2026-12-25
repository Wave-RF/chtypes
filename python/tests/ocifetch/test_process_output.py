"""What the public calls print, read from a real process. Inside pytest a
`warnings.warn`, a `logging` call and an exception in a thread go to pytest, and a
test can reset what the package remembers having said. A user's process has neither,
so these start one and compare its two streams byte for byte."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._ensure import detect_host_platform

from ._entry_support import Host
from ._registry_support import BuiltTree, build_tree

TESTS = Path(__file__).resolve().parents[1]
NOT_READ = C.TEXT_WARNING_VARIABLE_NOT_READ.format(name=C.ENV_ALLOW_UNSIGNED_NAME)
TAKEN = C.TEXT_WARNING_UNSIGNED

# What `chtypes fetch` says of a build it finds installed.
STATUS = f"chtypes: 26.8 -> 26.8.15.10 ({detect_host_platform()}) already installed\n"

PRELUDE = """
import sys
from _fetch_seams import use_prod_v2_for_tests
from chtypes import FetchOptions, Registry
from chtypes.__main__ import main
from chtypes.errors import ArtifactUntrustedError
from ocifetch._sign_support import trusted_key
use_prod_v2_for_tests(trusting=(trusted_key(sys.argv[1], bytes.fromhex(sys.argv[2])),))
"""


@pytest.fixture(params=["file", "http"])
def serve(request: pytest.FixtureRequest) -> Iterator:
    hosts: list[Host] = []

    def base(tree: BuiltTree) -> str:
        if request.param == "file":
            return tree.base_url
        hosts.append(Host(tree.root))
        return hosts[-1].base

    yield base
    for host in hosts:
        host.stop()


def _tree(tmp_path: Path, **kwargs) -> BuiltTree:  # noqa: ANN003
    os_name, arch = detect_host_platform().split("-")
    algorithm = C.PROD_V2_SIGNATURE_ALGORITHM
    kwargs = {"abi": 2, "os_name": os_name, "arch": arch, "algorithm": algorithm, **kwargs}
    return build_tree(tmp_path / "registry", **kwargs)


def _entry(tmp_path: Path, tree: BuiltTree) -> Path:
    """Where the child, which speaks the v2 contract, installs `tree`'s build."""
    digest = tree.manifest_digest.removeprefix("sha256:")
    return tmp_path / "cache" / "v2" / C.CACHE_UNPACKED_DIR / digest


def _run(tmp_path: Path, tree: BuiltTree, base: str, body: str, **env: str) -> tuple[str, str]:
    """`body` in a Python process of its own, which trusts `tree`'s
    key by default: its standard output and standard error."""
    inherited = {n: v for n, v in os.environ.items() if not n.startswith(("CHTYPES_", "PYTHON"))}
    path = [str(TESTS), *filter(None, [os.environ.get("PYTHONPATH")])]
    child_env = {
        **inherited,
        "PYTHONPATH": os.pathsep.join(path),
        C.ENV_BASES_NAME: base,
        C.ENV_CACHE_NAME: str(tmp_path / "cache"),
        **env,
    }
    argv = [sys.executable, "-c", PRELUDE + body, tree.keyid, tree.public_key.hex()]
    done = subprocess.run(argv, capture_output=True, env=child_env, timeout=120)
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout.decode(), done.stderr.decode()


def test_a_signed_build_prints_nothing(tmp_path: Path, serve) -> None:  # noqa: ANN001
    """Installed, then found installed, then followed by a lock's pin."""
    tree = _tree(tmp_path)
    body = f"""
lock = {str(tmp_path / "chtypes.lock")!r}
write, pinned = {{"lock_path": lock, "lock_write": True}}, {{"lock_path": lock, "frozen": True}}
for more in ({{}}, {{}}, write, pinned):
    assert Registry(fetch=FetchOptions(**more)).fetch("26.8").warnings == ()
"""
    assert _run(tmp_path, tree, serve(tree), body) == ("", "")


@pytest.mark.parametrize("value", ["1", " "])
def test_the_variable_is_named_once_in_a_process(tmp_path: Path, serve, value: str) -> None:  # noqa: ANN001
    """The same spelling fetched twice through the registry and twice through the
    command line, each call with options of its own."""
    tree = _tree(tmp_path)
    body = """
for _ in range(2):
    assert Registry(fetch=FetchOptions()).fetch("26.8").signed_by
for _ in range(2):
    assert main(["fetch", "26.8"]) == 0
"""
    out, err = _run(tmp_path, tree, serve(tree), body, **{C.ENV_ALLOW_UNSIGNED_NAME: value})
    assert err == NOT_READ + "\n" + STATUS * 2
    assert out == f"{_entry(tmp_path, tree)}\n" * 2


def test_an_unsigned_build_prints_what_it_must(tmp_path: Path, serve) -> None:  # noqa: ANN001
    """Refused, then allowed by the option, whose warning is the result's and is not
    printed, then by the flag, whose command prints the result's warnings."""
    tree = _tree(tmp_path, signed=False, config_blob=True)
    body = f"""
try:
    Registry(fetch=FetchOptions()).fetch("26.8")
except ArtifactUntrustedError:
    pass
else:
    raise AssertionError("not refused")
taken = Registry(fetch=FetchOptions(allow_unsigned=True)).fetch("26.8")
assert taken.warnings[0] == {TAKEN!r}, taken.warnings
assert main(["fetch", "26.8", "--allow-unsigned", "--offline"]) == 0
"""
    out, err = _run(tmp_path, tree, serve(tree), body, **{C.ENV_ALLOW_UNSIGNED_NAME: "1"})
    taken = TAKEN.removeprefix("chtypes: WARNING: ")
    assert err == f"{NOT_READ}\nchtypes: warning: {taken}\n{STATUS}"
    assert out == f"{_entry(tmp_path, tree)}\n"
