"""The setup sentinel: proof, before any test runs, that the fetch seams take.

`tests/conftest.py` runs `problems()` at session start and fails the run with
pytest's usage error (exit status 4) on any problem, before one test is
collected. Without it, a switch that missed a reader would leave that reader on
the dev channel while the test believed otherwise, and the failures, if any,
would point anywhere but here.

What it proves, each part on its own:

- each switch in `_fetch_seams` makes `_channel.active()` return the contract it
  names, and its restore puts back the exact function it replaced;
- the package's readers follow the attribute: with a probe contract unlike any
  real one put in `_channel.active`, `_channel`'s own readers and two other
  modules' (`_ensure.Options.resolved_bases`, `_layout.search_roots`) answer
  from the probe;
- no module of the package holds the shipped `active` function itself, which no
  switch can reach: a `from chtypes._ocifetch._channel import active`, or a copy
  kept in a global, a class body, a default argument or a closure. Every module
  of the package is imported first, so one that no test imports is read too;
- the memo and warnings helpers reach the state they reset.

It imports nothing from pytest, so a test can run it against a planted defect
(`test_fetch_seams_sentinel.py`).
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace

import _fetch_seams as seams
import chtypes
from chtypes._ocifetch import _channel, _ensure, _layout, _revocation

# The shipped function, as found when this module is first imported, which
# conftest.py does before any switch can run.
SHIPPED_ACTIVE = _channel.active

# A contract unlike every real one in each field a reader below reports.
PROBE = _channel.Channel(
    name="sentinel-probe",
    abi=97,
    record_schema=97,
    root_leaf="sentinel-probe-root",
    subroot="sentinel-probe-subroot",
    system_dirs=("/sentinel-probe/system",),
    bases=("http://127.0.0.1:9/sentinel-probe/default",),
    keys=({"keyid": "sentinel-probe", "ed25519_hex": "00" * 32},),
    overridable=False,
    pinnable=False,
    own_fingerprint="5e" * 32,
    revocation=True,
)
_OTHER_BASE = "http://127.0.0.1:9/sentinel-probe/option"
_CACHE = "/sentinel-probe/cache"
_TAG = "26.8"
_FINGERPRINT = "a5" * 32


def problems() -> list[str]:
    """Every way the seams fail to take, or [] when they take. Leaves
    `_channel.active` as it found it."""
    if SHIPPED_ACTIVE.__module__ != _channel.__name__ or SHIPPED_ACTIVE.__name__ != "active":
        return [
            f"_channel.active was {SHIPPED_ACTIVE.__module__}.{SHIPPED_ACTIVE.__qualname__} "
            "when the sentinel loaded, not the shipped function: a switch ran first"
        ]
    if _channel.active is not SHIPPED_ACTIVE:
        return ["_channel.active is replaced at setup: a switch is still selected"]
    found: list[str] = []
    # Which of the two is right for this version: cli/test_help_notice.py and
    # ocifetch/test_defaultchannel.py.
    if SHIPPED_ACTIVE() not in (_channel.DEV_CHANNEL, _channel.PROD_V2_CHANNEL):
        found.append("the shipped _channel.active() returns neither generation-2 channel")
    try:
        found += _capture_problems()
        found += _switch_problems()
        found += _reach_problems()
        found += _helper_problems()
    finally:
        if _channel.active is not SHIPPED_ACTIVE:
            found.append("a restore left _channel.active replaced")
            _channel.active = SHIPPED_ACTIVE
    return found


def _capture_problems() -> list[str]:
    found = []
    for info in pkgutil.walk_packages(chtypes.__path__, "chtypes."):
        try:
            importlib.import_module(info.name)
        except Exception as e:  # noqa: BLE001 - a module no one can import is a finding
            found.append(f"{info.name} does not import ({type(e).__name__}: {e})")
    for name, module in sorted(sys.modules.items()):
        if module is None or not (name == "chtypes" or name.startswith("chtypes.")):
            continue
        for where, value in _held_values(name, module):
            if value is SHIPPED_ACTIVE and where != f"{_channel.__name__}.active":
                found.append(
                    f"{where} holds the shipped _channel.active, which no switch reaches; "
                    "read it as _channel.active() when it is needed"
                )
    return found


def _held_values(name: str, module: object) -> Iterator[tuple[str, object]]:
    """Each value a module keeps: its globals, its classes' attributes, and its
    functions' default arguments and closure cells."""
    for attr, value in list(vars(module).items()):
        yield f"{name}.{attr}", value
        yield from _function_values(f"{name}.{attr}", value)
        if inspect.isclass(value) and value.__module__ == name:
            for cattr, cvalue in list(vars(value).items()):
                if isinstance(cvalue, (staticmethod, classmethod)):
                    cvalue = cvalue.__func__
                yield f"{name}.{attr}.{cattr}", cvalue
                yield from _function_values(f"{name}.{attr}.{cattr}", cvalue)


def _function_values(where: str, value: object) -> Iterator[tuple[str, object]]:
    if not inspect.isfunction(value):
        return
    for default in value.__defaults__ or ():
        yield f"{where} (a default argument)", default
    for default in (value.__kwdefaults__ or {}).values():
        yield f"{where} (a default argument)", default
    for cell in value.__closure__ or ():
        try:
            yield f"{where} (a closure)", cell.cell_contents
        except ValueError:  # an empty cell
            continue


def _switch_problems() -> list[str]:
    found = []
    cases: list[tuple[str, Callable[[], Callable[[], None]], Callable[[], object]]] = [
        ("use_fetch_v1_for_tests", seams.use_fetch_v1_for_tests, lambda: seams.FETCH_V1_CHANNEL),
        ("use_prod_v2_for_tests", seams.use_prod_v2_for_tests, lambda: _channel.PROD_V2_CHANNEL),
        (
            "allow_overrides_for_tests",
            seams.allow_overrides_for_tests,
            lambda: replace(_channel.DEV_CHANNEL, overridable=True),
        ),
        (
            "use_own_fingerprint_for_tests",
            lambda: seams.use_own_fingerprint_for_tests(_FINGERPRINT),
            lambda: replace(SHIPPED_ACTIVE(), own_fingerprint=_FINGERPRINT),
        ),
    ]
    for name, switch, want in cases:
        found += _one_switch(name, switch, want(), under=SHIPPED_ACTIVE)
    # The dev switch undoes another: select it over the v1 contract.
    restore_v1 = seams.use_fetch_v1_for_tests()
    try:
        v1_active = _channel.active
        found += _one_switch(
            "use_dev_channel_for_tests (over use_fetch_v1_for_tests)",
            seams.use_dev_channel_for_tests,
            _channel.DEV_CHANNEL,
            under=v1_active,
        )
        if _channel.active() is not seams.FETCH_V1_CHANNEL:
            found.append("after the dev switch's restore, the v1 contract is not active again")
    finally:
        restore_v1()
    return found


def _one_switch(
    name: str, switch: Callable[[], Callable[[], None]], want: object, *, under: object
) -> list[str]:
    found = []
    restore = switch()
    try:
        got = _channel.active()
        if got is not want and got != want:
            found.append(
                f"{name}: _channel.active() is {getattr(got, 'name', got)!r}, "
                f"not the {getattr(want, 'name', want)!r} contract the switch selects"
            )
    finally:
        restore()
    if _channel.active is not under:
        found.append(f"{name}: its restore did not put back the function it replaced")
    return found


def _reach_problems() -> list[str]:
    def probe() -> _channel.Channel:
        return PROBE

    previous = _channel.active
    _channel.active = probe
    try:
        roots = _layout.search_roots(cache_dir=_CACHE)
        seen = {
            "_channel.channel_name()": _channel.channel_name(),
            "_channel.abi()": _channel.abi(),
            "_channel.trusted_keys()": [k.keyid for k in _channel.trusted_keys()],
            "_channel.alias_tag()": _channel.alias_tag(_TAG),
            "_ensure.Options.resolved_bases()": _ensure.Options(
                bases=(_OTHER_BASE,)
            ).resolved_bases(),
            "_layout.search_roots() cache": roots[0].name,
            "_layout.search_roots() system": [str(p) for p in roots[1:]],
        }
    finally:
        _channel.active = previous
    want = {
        "_channel.channel_name()": PROBE.name,
        "_channel.abi()": PROBE.abi,
        "_channel.trusted_keys()": [k["keyid"] for k in PROBE.keys],
        "_channel.alias_tag()": f"{_TAG}{_channel.ALIAS_SEPARATOR}{PROBE.own_fingerprint}",
        "_ensure.Options.resolved_bases()": PROBE.bases,
        "_layout.search_roots() cache": PROBE.subroot,
        "_layout.search_roots() system": list(PROBE.system_dirs),
    }
    return [
        f"{reader} answered {seen[reader]!r} while _channel.active() was the probe; "
        f"it reads the probe as {want[reader]!r}, so it does not follow _channel.active"
        for reader in want
        if seen[reader] != want[reader]
    ]


def _helper_problems() -> list[str]:
    found = []
    with _revocation._memo_lock:
        kept = dict(_revocation._memo)
        _revocation._memo["sentinel-probe", True] = _revocation._MemoEntry()
    try:
        seams.reset_revocation_memo_for_tests()
        with _revocation._memo_lock:
            if _revocation._memo:
                found.append("reset_revocation_memo_for_tests left _revocation._memo non-empty")
    finally:
        with _revocation._memo_lock:
            _revocation._memo.clear()
            _revocation._memo.update(kept)
    before = _channel.ignored_settings_warned()
    old = seams.forget_warnings_for_tests()
    try:
        if _channel.ignored_settings_warned():
            found.append("forget_warnings_for_tests left warnings that _channel still reports")
        _channel._warned.add("sentinel-probe")
        if _channel.ignored_settings_warned() != ["sentinel-probe"]:
            found.append("forget_warnings_for_tests swapped a set _channel does not read")
    finally:
        seams.restore_warnings_for_tests(old)
    if _channel.ignored_settings_warned() != before:
        found.append("restore_warnings_for_tests did not put the old warnings back")
    return found
