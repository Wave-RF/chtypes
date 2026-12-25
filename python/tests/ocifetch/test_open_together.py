"""Opens at the same time of an installed build (docs/guides/fetch-v1.md, "What a
process keeps of a check"). The opens are steps of a corpus case, and the fixture
server's gate holds the first one's request while the others begin. What each open
must answer is what the case says of its step."""

from __future__ import annotations

import json
import signal
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from _fetch_seams import reset_revocation_memo_for_tests, use_prod_v2_for_tests
from chtypes._ocifetch import Options
from chtypes._ocifetch import _http as _http_module
from chtypes._ocifetch import _revocation as _revocation_module

from . import test_conformance as conformance

BOUND = 30.0
"""Turns a hang into a failure, in seconds."""


def _cases(prefix: str) -> list[dict]:
    path = conformance._repo_corpus("fetch-v2") / "cases.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    cases = [c for c in doc["cases"] if c["id"].startswith(prefix) and "steps" in c["request"]]
    assert cases, f"no case with steps starts {prefix}"
    return cases


def _over(prefix: str):
    return pytest.mark.parametrize("case", [pytest.param(c, id=c["id"]) for c in _cases(prefix)])


@pytest.fixture(scope="module")
def server() -> Iterator[conformance._FixtureServer]:
    with conformance._fixture_server(conformance._repo_corpus("fetch-v2")) as s:
        assert not s.down, s.down
        yield s


class _Open(threading.Thread):
    """One open on a thread of its own."""

    def __init__(self, spelling: str, platform: str, options: Options) -> None:
        super().__init__(daemon=True)
        self._call = (spelling, platform, options)
        self.opened: conformance._Opened | None = None
        self.raised: BaseException | None = None

    def run(self) -> None:
        try:
            self.opened = conformance._open_once(*self._call)
        except BaseException as e:  # noqa: BLE001 - what ended the open is the test's to judge
            self.raised = e


class _Pair:
    """A case's first two steps, over http."""

    def __init__(self, case: dict, server: conformance._FixtureServer, tmp_path: Path) -> None:
        self.case, self.server, self.tmp_path = case, server, tmp_path
        self.steps = case["request"]["steps"][:2]
        self._caches = 0

    def gate(self, endpoint: str, query: str = "") -> dict:
        """The gate's count comes with a 504 when the wait for it passed."""
        origin = f"http://127.0.0.1:{self.server.port}"
        url = f"{origin}/_gate/{endpoint}/s-{self.case['id']}{query}"
        try:
            with urllib.request.urlopen(url, timeout=2 * BOUND) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read())

    def held(self, n: int, wait: float) -> int:
        """Waits until `n` of the case's requests are held at the registry, for at
        most `wait` seconds, and returns how many are."""
        return self.gate("parked", f"?n={n}&wait={wait}")["parked"]

    def open(self, step: int) -> _Open:
        opening = self.opening(self.steps[step])
        opening.start()
        return opening

    def opening(self, step: dict) -> _Open:
        root = conformance._repo_corpus("fetch-v2")
        self._caches += 1
        options = conformance._step_options(
            step,
            Options(system_dirs=()),
            fixtures_root=root,
            cache_dir=self.tmp_path / f"cache-{self._caches}",
            subroot=conformance.CORPORA["prod-v2"].subroot,
            expand=lambda template: conformance._expand_base(
                template,
                transport="http",
                fixtures_root=root,
                tree=self.case["tree"],
                case_id=self.case["id"],
                http_port=self.server.port,
                http_port2=self.server.port2,
            ),
        )
        return _Open(step["spelling"], self.case["request"]["platform"], options)

    def judge(self, step: int, opening: _Open) -> list[str]:
        return self.judge_as(f"open {step + 1} of two at once", self.steps[step], opening)

    @staticmethod
    def judge_as(name: str, step: dict, opening: _Open) -> list[str]:
        """An open against its step, whose requests are counted apart."""
        opening.join(BOUND)
        if opening.is_alive():
            return [f"{name} has no answer after {BOUND:g}s"]
        if opening.opened is None:
            return [f"{name} raised {opening.raised!r}"]
        want = {**step["expect"], "seconds_max": None}
        opening.opened.requests = want["requests"]
        wrong = conformance._judge_step(want, opening.opened)
        wrong += conformance._says_its_token(step, opening.opened)
        return [f"{name}: {w}" for w in wrong]

    def both(self, *, shares: bool) -> list[str]:
        """Opens the two steps at once and judges both. `shares` is whether the
        second waits for the first one's check, or makes its own."""
        self.gate("close")
        first = self.open(0)
        assert self.held(1, BOUND) == 1, "the first open's request is not at the registry"
        second = self.open(1)
        held = self.held(2, 0.5 if shares else BOUND / 6)
        self.gate("open")
        wrong = self.judge(0, first) + self.judge(1, second)
        if held != (1 if shares else 2):
            whose = "the first open's alone" if shares else "one of each open"
            wrong.append(f"{held} requests were at the registry, want {whose}")
        return wrong

    def requests(self) -> int:
        return len(conformance._registry_log(self.server.port, self.case["id"]))


@pytest.fixture
def pair(case: dict, server: conformance._FixtureServer, tmp_path: Path) -> Iterator[_Pair]:
    """The case's two opens, with nothing kept from an earlier test. The check's own
    deadline is far off: what ends a check here is the registry's answer, or the
    check's own caller."""
    restore = use_prod_v2_for_tests()
    reset_revocation_memo_for_tests()
    before = len(conformance._registry_log(server.port, case["id"]))
    made = _Pair(case, server, tmp_path)
    try:
        with conformance._check_deadline(2 * BOUND):
            yield made
    finally:
        made.gate("open")
        reset_revocation_memo_for_tests()
        restore()
        assert made.requests() >= before


@_over("open-kept-same-call")
def test_two_opens_share_one_check(pair: _Pair) -> None:
    """Two opens with one key at once make one check, and each has its answer."""
    before = pair.requests()
    assert pair.both(shares=True) == []
    assert pair.requests() - before == pair.steps[0]["expect"]["requests"]


@_over("open-kept-by-")
def test_two_opens_of_other_keys_share_no_check(pair: _Pair) -> None:
    """Two opens at once whose keys differ in one part each make their own check."""
    before = pair.requests()
    assert pair.both(shares=False) == []
    assert pair.requests() - before == sum(s["expect"]["requests"] for s in pair.steps)


@_over("open-unread-server-error-check-required")
def test_two_opens_share_a_check_that_could_not_be_made(pair: _Pair) -> None:
    """Two opens at once share a check that could not be completed. Each warns, a
    strict one is refused whichever began the check, and the next open checks
    again."""
    lax, strict = pair.steps
    for steps in ([lax, strict], [strict, lax]):
        before = pair.requests()
        pair.steps = steps
        assert pair.both(shares=True) == []
        assert pair.requests() - before == lax["expect"]["requests"]


SHARED = "open-kept-same-call-revoked"
"""The case of a revoked build that every open asks for alike."""

LAST_REQUEST = 3
"""The request of a check after which it has its answer, over a build whose listing
names one revocation: the listing, the revocation's manifest, its bundle."""


class _HeldCheck:
    """The next check of the case, held at one of its requests: before that request
    leaves, or at the registry. `then`, if any, is what the check does there once
    let go."""

    def __init__(
        self,
        pair: _Pair,
        monkeypatch: pytest.MonkeyPatch,
        request: int,
        *,
        at_registry: bool,
        then: BaseException | None = None,
    ) -> None:
        self.pair, self.at_registry = pair, at_registry
        self.reached, self.release = threading.Event(), threading.Event()
        made, lock = [0], threading.Lock()
        real = _http_module._single_request

        def held(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            with lock:
                made[0] += 1
                here = made[0] == request
            if here:
                if at_registry:
                    pair.gate("close")
                self.reached.set()
                if not at_registry:
                    assert self.release.wait(BOUND)
                if then is not None:
                    raise then
            return real(*args, **kwargs)

        monkeypatch.setattr(_http_module, "_single_request", held)

    def wait(self) -> None:
        assert self.reached.wait(BOUND), "the check has not come to the request"
        if self.at_registry:
            assert self.pair.held(1, BOUND) == 1, "the check's request is not at the registry"

    def let_go(self) -> None:
        self.release.set()
        if self.at_registry:
            self.pair.gate("open")


@pytest.mark.parametrize("case", [pytest.param(c, id=c["id"]) for c in _cases(SHARED)[:1]])
@pytest.mark.parametrize(
    ("request_number", "at_registry"),
    [
        pytest.param(1, False, id="before the request"),
        pytest.param(1, True, id="while it runs"),
        pytest.param(LAST_REQUEST, True, id="just before the answer"),
    ],
)
@pytest.mark.parametrize(
    "interrupted", ["the open that began it", "an open that waits", "the only open"]
)
def test_an_open_that_ends_leaves_the_check_to_the_others(
    pair: _Pair,
    interrupted: str,
    request_number: int,
    at_registry: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Several opens share a check, and the one in the main thread is interrupted
    (Ctrl-C), which is how an open ends before its check here: before the check's
    request leaves, while the registry has it, or while it has the check's last one.
    That open ends at once. The others have the one check's answer, which is kept;
    and when no other waits, the next open is not told that the check could not be
    made."""
    steps = pair.case["request"]["steps"]
    before = pair.requests()
    check = _HeldCheck(pair, monkeypatch, request_number, at_registry=at_registry)
    opens = [pair.opening(step) for step in steps]
    mine = 1 if interrupted == "an open that waits" else 0
    others = [] if interrupted == "the only open" else [i for i in range(len(steps)) if i != mine]
    ending, ended = threading.Event(), threading.Event()
    late: list[str] = []

    def interrupt(signum, frame) -> None:  # noqa: ANN001
        if ending.is_set() and not ended.is_set():
            raise KeyboardInterrupt

    def conduct() -> None:
        check.wait()
        for i in others:
            if i != 0:
                opens[i].start()
        time.sleep(0.3)  # every open waits for the check by now
        ending.set()
        signal.pthread_kill(main, signal.SIGINT)
        if not ended.wait(BOUND / 6):
            late.append("the interrupted open still waits for the check")
        check.let_go()

    main = threading.main_thread().ident
    assert main == threading.get_ident(), "only the main thread can be interrupted"
    was = signal.signal(signal.SIGINT, interrupt)
    conductor = threading.Thread(target=conduct, daemon=True)
    try:
        conductor.start()
        if mine != 0:
            opens[0].start()
            check.wait()
        opens[mine].run()  # in this thread
        ended.set()
        conductor.join(BOUND)
    finally:
        ended.set()
        signal.signal(signal.SIGINT, was)
    assert late == []
    assert isinstance(opens[mine].raised, KeyboardInterrupt), opens[mine].opened
    wrong = [
        w for i in others for w in pair.judge_as(f"open {i + 1}, which goes on", steps[i], opens[i])
    ]
    assert wrong == []
    one = steps[0]["expect"]["requests"]
    if others:
        assert pair.requests() - before == one, "one check's, whichever open ends"
    following = pair.opening(steps[0])
    following.start()
    assert pair.judge_as("the next open", steps[0], following) == []
    if others:
        assert pair.requests() - before == one, "the check that went on is kept"


@pytest.mark.parametrize("case", [pytest.param(c, id=c["id"]) for c in _cases(SHARED)[:1]])
@pytest.mark.parametrize("request_number", range(1, LAST_REQUEST + 1))
@pytest.mark.parametrize("first", ["lax", "strict"])
def test_a_check_that_crashes_could_not_be_made(
    pair: _Pair, first: str, request_number: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check that raises something of its own, at whichever of its requests, could
    not be made for every open that waits for it, the one that began it among them.
    Each warns, or is refused where the check is required, none asks again, and none
    waits without end. Nothing is kept: the next open checks."""
    unread = _cases("open-unread-server-error-check-required")[0]["request"]["steps"]
    lax, strict = unread[0], unread[1]
    steps = [strict if first == "strict" else lax, lax, strict, lax]
    before = pair.requests()
    crash = RuntimeError("planted: the check crashes")
    check = _HeldCheck(pair, monkeypatch, request_number, at_registry=False, then=crash)
    opens = [pair.opening(step) for step in steps]
    opens[0].start()
    check.wait()
    for opening in opens[1:]:
        opening.start()
    time.sleep(0.3)  # they wait for the check by now
    check.let_go()
    judged = enumerate(zip(steps, opens, strict=True), start=1)
    assert [w for n, (s, o) in judged for w in pair.judge_as(f"open {n}", s, o)] == []
    assert pair.requests() - before == request_number - 1, "the ones before the crash"
    following = pair.case["request"]["steps"][0]
    opening = pair.opening(following)
    opening.start()
    assert pair.judge_as("the next open", following, opening) == []
    own = following["expect"]["requests"]
    assert pair.requests() - before == request_number - 1 + own


TIMED_OUT = "open-unread-timeout"
"""The case of a check that runs into its deadline."""


@pytest.mark.parametrize("case", [pytest.param(c, id=c["id"]) for c in _cases(TIMED_OUT)[:1]])
def test_a_check_that_runs_into_its_deadline_is_shared_and_remembered(
    pair: _Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opens that wait for one check when it runs into its deadline each warn, or are
    refused where the check is required, and it is remembered once: the next open asks
    nothing and warns. A strict one asks, and an open that starts meanwhile has its answer
    too."""
    monkeypatch.setattr(_revocation_module, "_check_deadline_s", 3.0)  # time for the others
    assert pair.case["id"] == TIMED_OUT
    lax, reading = pair.case["request"]["steps"][0], pair.case["request"]["steps"][2:4]
    strict = _cases(TIMED_OUT + "-check-required")[0]["request"]["steps"][0]
    steps = [lax, strict, lax]
    before = pair.requests()
    opens = [pair.opening(step) for step in steps]
    opens[0].start()
    limit = time.monotonic() + BOUND
    while pair.requests() == before and time.monotonic() < limit:
        time.sleep(0.02)
    for opening in opens[1:]:
        opening.start()
    judged = enumerate(zip(steps, opens, strict=True), start=1)
    assert [w for n, (s, o) in judged for w in pair.judge_as(f"open {n}", s, o)] == []
    assert pair.requests() - before == 1, "one check's"
    following = pair.opening(lax)
    following.start()
    assert pair.judge_as("the next open", lax, following) == []
    assert pair.requests() - before == 1, "the next open asks nothing"
    pair.steps = reading
    assert pair.both(shares=True) == []
    assert pair.requests() - before == 1 + reading[0]["expect"]["requests"], "a strict one asks"
