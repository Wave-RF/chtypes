"""Fixtures for the ABI v2 conformance suite (plan PLAN-sdk-v1-ffi section
5.3, F-Py's conformance script scripts/abi-v1/conformance/python.sh).

Every test here needs the stub libraries scripts/abi-v1/build-stubs.sh
builds; without `$CHTYPES_ABI2_STUBS` it skips, loudly, by name -- the same
"no registry, no run" convention python/tests/conftest.py already documents
for the fetch suite. `uv run pytest -q` with no stubs therefore shows every
case in this directory SKIPPED, individually, never a collection error and
never a silent zero-run.

With stubs present, `pytest_sessionfinish` below also writes
`$CHTYPES_ABI2_REPORT` (spec/abi-v2/schema/report.schema.json's shape) from
the pass/fail this session actually observed per case id -- the report is a
BY-PRODUCT of running the real suite, never a second, independently
maintained notion of "did it pass".
"""

from __future__ import annotations

import gc
import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from _fetch_seams import allow_overrides_for_tests
from chtypes import _setup, library
from chtypes._abi2 import _decls

REPO_ROOT = Path(__file__).resolve().parents[3]
CASES_PATH = REPO_ROOT / "tests" / "fixtures" / "abi-v2" / "cases.json"
SCRIPTS_ABI_V1 = REPO_ROOT / "scripts" / "abi-v1"

# scripts/abi-v1 is a generator-only tree (never shipped with the installed
# package), but its compute_cases_hash is the ONE place cases.json's hash is
# derived (scripts/abi-v1/parity.py); importing it here, rather than
# recomputing the formula by hand, is the "drive it from the same derivation"
# rule (this repository's working-rules memory) applied to this report too.
sys.path.insert(0, str(SCRIPTS_ABI_V1))
import parity as _parity  # noqa: E402


def _load_cases() -> dict:
    return json.loads(CASES_PATH.read_text(encoding="utf-8"))


_CASES_DOC = _load_cases()
_CASES: list[dict] = _CASES_DOC["cases"]
_CASE_IDS: list[str] = [c["id"] for c in _CASES]


def cases_of_kind(*kinds: str) -> tuple[list[dict], list[str]]:
    """(cases, ids) for exactly the given kinds -- used by each test file's
    own `@pytest.mark.parametrize`, so every case in cases.json lands in
    EXACTLY ONE test item across the whole suite (never a second file
    skipping what the first one ran): a skip during a test's "call" phase is
    an exception like any other, and `pytest_runtest_makereport` below would
    otherwise have to special-case it to avoid overwriting a real result."""
    chosen = [c for c in _CASES if c["kind"] in kinds]
    return chosen, [c["id"] for c in chosen]


@pytest.fixture(scope="session")
def stubs_dir() -> Path:
    env = os.environ.get("CHTYPES_ABI2_STUBS")
    if not env:
        pytest.skip("CHTYPES_ABI2_STUBS not set (scripts/abi-v1/build-stubs.sh --out DIR)")
    d = Path(env)
    if not d.is_dir():
        pytest.skip(f"CHTYPES_ABI2_STUBS={env!r} is not a directory")
    return d


@pytest.fixture(scope="session")
def stubs_manifest(stubs_dir: Path) -> dict:
    manifest = stubs_dir / "stubs.json"
    if not manifest.is_file():
        pytest.skip(f"{manifest} is missing (build-stubs.sh did not finish?)")
    return json.loads(manifest.read_text(encoding="utf-8"))


def stub_path(stubs_dir: Path, entry: dict) -> str:
    """The on-disk path of one stub variant: `stubs_dir` joined with the
    FILE NAME of the manifest entry's own `path` (never that `path` used
    literally). build-stubs.sh now writes `path` as a name relative to its
    own directory, but taking only its file name is correct whether `path`
    is relative or (on an older stub set) still absolute: an absolute path
    baked in on the runner that BUILT the stubs would not exist once the
    artifact is uploaded/downloaded into a differently named directory on a
    different runner (`measured`: every stub load failed "cannot open shared
    object file" on the linux legs before this lane's first fix; the agreed
    rule afterward, round 2, is the file name, not a reconstruction from
    build-stubs.sh's own naming convention)."""
    return str(stubs_dir / Path(entry["path"]).name)


def host_os_arch() -> str:
    os_name = {"Linux": "linux", "Darwin": "darwin"}.get(
        platform.system(), platform.system().lower()
    )
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine(), platform.machine().lower()
    )
    return f"{os_name}-{arch}"


# -------------------------------------------------------------- report writer

# case id -> (pass, detail). Populated by pytest_runtest_makereport's "call"
# phase for every test parametrized by `case`; a test that errored during
# setup (never reaching "call") is absent, which is itself surfaced as
# MISSING by scripts/abi-v1/parity.py rather than silently "passed".
_RESULTS: dict[str, tuple[bool, str]] = {}


def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo) -> None:
    if call.when != "call":
        return
    callspec = getattr(item, "callspec", None)
    if callspec is None or "case" not in callspec.params:
        return
    case_id = callspec.id
    if case_id not in _CASE_IDS:
        return
    if call.excinfo is None:
        _RESULTS[case_id] = (True, "")
    elif call.excinfo.errisinstance(pytest.skip.Exception):
        # PM ruling: a case whose "os" does not match this leg is OMITTED
        # from the report entirely -- never reported as a pass, because a
        # pass that never ran is exactly the pattern this repository
        # refuses. scripts/abi-v1/parity.py and cases.schema.json are being
        # updated (a small follow-up PR into v1) to expect the omission
        # rather than require every case id on every leg; until that lands,
        # an os-mismatched case's ABSENCE here is correct even though
        # current parity.py would read it as MISSING.
        return
    else:
        _RESULTS[case_id] = (False, str(call.excinfo.value)[:2000])


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:  # noqa: ARG001
    report_path = os.environ.get("CHTYPES_ABI2_REPORT")
    if not report_path or not _RESULTS:
        return
    results = [
        {"id": case_id, "pass": ok, **({"detail": detail} if detail else {})}
        for case_id, (ok, detail) in sorted(_RESULTS.items())
    ]
    doc = {
        "schema": 1,
        "binding": "python",
        "toolchain": os.environ.get("CHTYPES_ABI2_TOOLCHAIN", platform.python_version()),
        "os": host_os_arch(),
        "cases_sha256": _parity.compute_cases_hash(_CASES_DOC),
        "results": results,
    }
    Path(report_path).write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# --------------------------------------------------------------- arg builder


def build_args(api: Any, arg_specs: list[dict], refs: dict[str, Any] | None = None) -> list[Any]:
    return [build_arg(api, a, refs) for a in arg_specs]


def build_arg(api: Any, a: dict, refs: dict[str, Any] | None = None) -> Any:
    if "int" in a:
        return a["int"]
    if "bytes_hex" in a:
        return bytes.fromhex(a["bytes_hex"])
    if "null_handle" in a:
        return None
    if "ref" in a:
        name = a["ref"]
        assert refs is not None and name in refs, f"ref {name!r} is not bound by an earlier step"
        return refs[name]
    if "handle" in a:
        spec = a["handle"]
        result = _decls.invoke_by_name(api, spec["fn"], build_args(api, spec.get("args", []), refs))
        assert result.status == "CHS_OK", (
            f"{spec['fn']}: building a handle recipe must succeed, got {result.status}"
        )
        handles = list(result.out_handles.values())
        assert len(handles) == 1, (
            f"{spec['fn']}: expected exactly one minted handle, got {result.out_handles}"
        )
        return handles[0]
    raise ValueError(f"build_arg: unrecognized case argument shape {a!r}")


def strip_ids(obj: Any) -> Any:
    """The stub's echo JSON tags every handle with a per-image serial `id`
    (`emit/stub.py`'s `chs_sb_handle_field`) that no case can predict
    (`tests/fixtures/abi-v2/cases.json`'s own docstring); strip it, anywhere
    it appears, before a structural comparison."""
    if isinstance(obj, dict):
        return {k: strip_ids(v) for k, v in obj.items() if k != "id"}
    if isinstance(obj, list):
        return [strip_ids(v) for v in obj]
    return obj


# ------------------------------------------------- public-API fixtures


@pytest.fixture(autouse=True)
def _dev_channel_with_overrides():
    """The public API fetches under the ABI v2 dev channel (abi-2 predicates,
    schema-2 records, the v2-dev cache, no pinning, and no override of the base
    or the trust list). These tests reach a fixture registry signed with the
    test key, so each runs under `allow_overrides_for_tests`: the dev channel
    with exactly those overrides honored, and nothing else changed. A test of
    the dev channel's own refusals switches to it exactly
    (`use_dev_channel_for_tests`)."""
    restore = allow_overrides_for_tests()
    try:
        yield
    finally:
        restore()


@pytest.fixture
def clean_process():
    """No recorded setup, no cached image, before and after."""
    _setup._reset_for_tests()
    library._IMAGES.clear()
    yield
    gc.collect()
    _setup._reset_for_tests()
    library._IMAGES.clear()


@pytest.fixture
def stub_copy(stubs_dir: Path, stubs_manifest: dict, tmp_path: Path, clean_process):
    """A factory: a fresh copy of a stub variant ("ok" by default), as (path, predicate)."""
    count = 0

    def make(variant: str = "ok") -> tuple[str, dict]:
        nonlocal count
        count += 1
        entry = stubs_manifest["variants"][variant]
        target = tmp_path / f"{variant}-{count}.so"
        shutil.copyfile(stub_path(stubs_dir, entry), target)
        target.chmod(0o755)
        return str(target), dict(entry["predicate"])

    return make


@pytest.fixture
def lib(stub_copy, monkeypatch):
    """One opened stub Library (through the unverified path, which needs both
    opt-ins and is not what these tests are about)."""
    monkeypatch.setenv("CHTYPES_ALLOW_UNVERIFIED_LIBRARY", "1")
    path, _ = stub_copy()
    with pytest.warns(UserWarning, match="UNVERIFIED"):
        return library.open_unverified(path, allow=True)
