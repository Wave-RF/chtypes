#!/usr/bin/env python3
r"""scripts/fetch-v1/interop_platform.py — does v1-cache-interop run its part with real builds on this platform?

    scripts/fetch-v1/interop_platform.py --platform <os-arch> [--fingerprint HEX]
    scripts/fetch-v1/interop_platform.py --selftest

WHY. `v1-cache-interop` runs the four real CLIs against the dev channel, once
per platform, and each of its three jobs is a required check. Most of its rows
need a published build of the platform at this SDK's own fingerprint, on two
lines. After a fingerprint change the builds can come for Linux first, so the
macOS rows would have nothing to run on, for as long as that lasts. The job
still runs then. It leaves out the rows that need a build, and nothing else,
and only on the two conditions below.

THE LIST. `PLATFORMS` in scripts/release-channel.sh, the one file that defines
the dev channel for this branch, says which platforms have builds there at this
tree's fingerprint. This script reads it through `release-channel.sh get
PLATFORMS` and holds no copy. When macOS builds come back, adding darwin-arm64
to that list is all it takes for the macOS rows to run again. Two neighbors
look like this list and aren't: `platforms` in spec/fetch-v1/constants.json is
every platform a fetch recognizes, which older builds keep needing, and
docs/support-v2.md tells users what release 2.0.0 ships and, outside
production, adds a sentence that macOS has no 2.0 development build, which
scripts/support-v2/gen.py writes without reading this list.

THE RULE. The list alone decides nothing. The registry has to agree:

    the list      the registry, at this fingerprint          the answer
    names it      the two newest lines both offer it         the rows run
    names it      anything else: one line of two, or none    red
    leaves it out no line offers it                          the rows are left out
    leaves it out any line offers it, one is enough          red
    either        an answer that can't be read               red

One line of two is neither yes nor no, so it's red either way, on Linux as on
macOS, and the message says which line lacks what. A Linux platform is never
left out: a list without one is refused before the registry is asked, in every
job. "The two newest lines" are the two newest that have a build of any
platform at this fingerprint (scripts/fetch-v1/own_fp_lines.py picks them), so
a newest line published without the platform is red too. An older pair doesn't
stand in for it.

WHAT "OFFERS" MEANS. The registry is asked what the CLIs ask it: for each line
it lists, the alias `<line>--fp-<fingerprint>` (docs/guides/fetch-v1.md §3), one
by one, because a listing never shows an alias. The platforms are those of the
index it answers with. A registry may hold a line back until every platform it
expects is there, and answer 404 until then, so "no line offers it" means that
nobody can fetch such a build, not that nobody has made one.

WHAT CAN'T BE READ IS NEVER "NONE". Each request is tried four times, as the
job's other reads are. "No build" is one answer only: a 404 whose body is the
registry's own MANIFEST_UNKNOWN. Everything else is red: a timeout, a 5xx, a
401, a 404 from something that isn't the registry, a body that isn't JSON, an
index without readable platforms, a listing that names fewer than two lines,
that is for another repository or that says there is a next page.

THE CACHE. The dev registry lets its listing and its indexes be cached for 60
seconds, production for 300; it marks a 404 `no-store` (measured on
2026-12-24). So a publish can take that long to show, here as in every CLI. A
job that starts inside that window judges the state before the publish: a first
macOS build can still be "none" for one more run and is red from the next one
on, and a platform just added to the list can still be red, so run the job
again. No build is ever missed for longer than that.

The exit status is 0 for both "run" and "left out", which the output tells
apart, and 1 for red. scripts/fetch-v1/cache-interop.py calls `decide` itself,
so no workflow step passes the answer on.

`--selftest` runs `decide` and the reader against a registry on loopback: every
row of the table, on Linux and macOS, and every answer that can't be read.
"""

from __future__ import annotations

import contextlib
import http.client
import http.server
import json
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
CHANNEL_SCRIPT = ROOT / "scripts" / "release-channel.sh"
CONSTANTS = ROOT / "spec" / "fetch-v1" / "constants.json"
LIST_NAME = "PLATFORMS in scripts/release-channel.sh"
USER_AGENT = "interop-platform/1 (chtypes CI)"
INDEX = "application/vnd.oci.image.index.v1+json"
ATTEMPTS = 4
NEED = 2  # the rows write one line and add the other to the same cache
FP_RE = re.compile(r"[0-9a-f]{64}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_sleep = time.sleep  # the selftest replaces it


class PlanError(RuntimeError):
    """The job must be red: the list and the registry disagree, or one of them can't be read."""


class Unreadable(PlanError):
    """The registry gave no answer that says what it offers."""


@dataclass(frozen=True)
class Plan:
    """What the job does. `lines` are the two newest lines at the fingerprint
    when the rows run, else the newest lines the registry lists. `reason` is the
    one plain line that says what was left out and why ("" when the rows run)."""

    run: bool
    lines: tuple[str, ...]
    reason: str
    offers: dict[str, dict[str, str] | None]


def _own_fp_lines() -> Any:
    """scripts/fetch-v1/own_fp_lines.py, loaded by path (a caller may run with -I)."""
    import importlib.util

    if "own_fp_lines" in sys.modules:
        return sys.modules["own_fp_lines"]
    spec = importlib.util.spec_from_file_location("own_fp_lines", Path(__file__).with_name("own_fp_lines.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["own_fp_lines"] = mod
    spec.loader.exec_module(mod)
    return mod


# ---- the list ----


def recognized() -> tuple[str, ...]:
    """Every platform a fetch recognizes, from spec/fetch-v1/constants.json."""
    return tuple(p["key"] for p in json.loads(CONSTANTS.read_text(encoding="utf-8"))["platforms"])


def check_list(names: list[str], known: tuple[str, ...]) -> tuple[str, ...]:
    """`names` as the platform list, or PlanError: an unknown or a repeated
    name, or a Linux platform that is missing."""
    if unknown := [n for n in names if n not in known]:
        raise PlanError(f"{LIST_NAME} names {unknown}, which no fetch recognizes (it recognizes {', '.join(known)})")
    if len(set(names)) != len(names):
        raise PlanError(f"{LIST_NAME} names a platform twice: {names}")
    if missing := [k for k in known if k.startswith("linux-") and k not in names]:
        raise PlanError(f"{LIST_NAME} doesn't name {', '.join(missing)}: a Linux platform is never left out")
    return tuple(names)


def listed_platforms(script: Path = CHANNEL_SCRIPT) -> tuple[str, ...]:
    """The committed platform list, checked."""
    out = subprocess.run(["bash", str(script), "get", "PLATFORMS"], capture_output=True, text=True, timeout=60, check=False)
    if out.returncode != 0 or not out.stdout.strip():
        raise PlanError(f"{LIST_NAME} can't be read: exit {out.returncode}: {out.stderr.strip()[-200:]!r}")
    return check_list(out.stdout.split(), recognized())


# ---- the registry ----


class Reader:
    """What a channel's registry offers, read anonymously. `fp` is the
    fingerprint whose aliases are asked for, or None on a channel that has no
    alias step, where a line's own tag is the answer."""

    def __init__(self, base: str, fp: str | None) -> None:
        scheme, _, rest = base.partition("://")
        host, _, repo = rest.partition("/")
        if scheme != "https" or not host or not repo:
            raise PlanError(f"not an https registry base with a repository path: {base!r}")
        if fp is not None and not FP_RE.fullmatch(fp):
            raise PlanError(f"not a fingerprint (64 lowercase hex): {fp!r}")
        self.api = f"{scheme}://{host}/v2/{repo}"
        self.repo = repo
        self.fp = fp

    def _once(self, url: str, accept: str) -> tuple[Any, str, bool]:
        """One request: (the answer or None, why there is none, whether to try again)."""
        req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                status, links, body = resp.status, resp.headers.get_all("Link") or [], resp.read()
        except urllib.error.HTTPError as e:
            status, links = e.code, []
            try:
                body = e.read()
            except (OSError, http.client.HTTPException) as cut:
                return None, f"HTTP {status}, then {cut!r}", True
        except (OSError, http.client.HTTPException) as e:  # URLError and TimeoutError are OSErrors
            return None, repr(e), True
        try:
            doc = json.loads(body.decode("utf-8"))
        except ValueError:
            return None, f"HTTP {status} with a body that isn't JSON: {body[:80]!r}", status in (200, 404, 429) or status >= 500
        if status in (200, 404):
            return (status, links, doc), "", False
        return None, f"HTTP {status}: {json.dumps(doc)[:160]}", status == 429 or status >= 500

    def _get(self, path: str, accept: str) -> tuple[int, list[str], Any]:
        """The status (200 or 404), the Link headers and the JSON body, or Unreadable."""
        url, why = f"{self.api}/{path}", ""
        for attempt in range(ATTEMPTS):
            if attempt:
                _sleep(2 ** (attempt - 1))
            answer, why, again = self._once(url, accept)
            if answer is not None:
                return answer
            if not again:
                break
        raise Unreadable(f"the registry can't be read, which is not the same as having no build: GET {url}: {why}")

    def lines(self) -> list[str]:
        """The two-part tags the registry lists, newest first."""
        status, links, doc = self._get("tags/list", "application/json")
        tags = doc.get("tags") if isinstance(doc, dict) else None
        what = f"the registry's listing {self.api}/tags/list"
        if status != 200 or not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise Unreadable(f"{what} can't be read: HTTP {status}: {json.dumps(doc)[:160]}")
        if doc.get("name") != self.repo:
            raise Unreadable(f"{what} is for repository {doc.get('name')!r}, not {self.repo!r}")
        if any(re.search(r"""rel\s*=\s*"?[^"]*\bnext\b""", link, re.IGNORECASE) for link in links):
            raise Unreadable(f"{what} has a next page, so it doesn't name every line")
        lines = _own_fp_lines().sort_lines(tags)
        if not lines:
            raise Unreadable(f"{what} names no line at all, which says nothing about any platform")
        if len(lines) < NEED:
            raise Unreadable(f"{what} names only {lines[0]}, and the channel has at least {NEED} lines, so it can't be the whole listing")
        return lines

    def offers(self, line: str) -> dict[str, str] | None:
        """{platform: manifest digest} of the build of `line` the CLIs are
        offered at the fingerprint, or None when the registry has none."""
        tag = line if self.fp is None else f"{line}--fp-{self.fp}"
        status, _links, doc = self._get(f"manifests/{tag}", INDEX)
        if status == 404:
            errors = doc.get("errors") if isinstance(doc, dict) else None
            codes = [e.get("code") for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []
            if codes == ["MANIFEST_UNKNOWN"]:
                return None
            raise Unreadable(f"the 404 for {tag} isn't the registry's MANIFEST_UNKNOWN: {json.dumps(doc)[:160]}")
        manifests = doc.get("manifests") if isinstance(doc, dict) else None
        if not isinstance(manifests, list) or not manifests:
            raise Unreadable(f"the index of {tag} names no manifest: {json.dumps(doc)[:160]}")
        found: dict[str, str] = {}
        for m in manifests:
            platform = m.get("platform") if isinstance(m, dict) else None
            osname, arch = (platform.get("os"), platform.get("architecture")) if isinstance(platform, dict) else (None, None)
            digest = m.get("digest") if isinstance(m, dict) else None
            if not (isinstance(osname, str) and isinstance(arch, str) and isinstance(digest, str) and DIGEST_RE.fullmatch(digest)):
                raise Unreadable(f"the index of {tag} has an entry without a platform or a digest: {json.dumps(m)[:160]}")
            if f"{osname}-{arch}" in found:
                raise Unreadable(f"the index of {tag} names two {osname}-{arch} manifests")
            found[f"{osname}-{arch}"] = digest
        return found


# ---- the rule ----


def decide(platform: str, listed: tuple[str, ...], reader: Any) -> Plan:
    """THE RULE (module docstring) for one platform. Raises PlanError for red."""
    known = recognized()
    if platform not in known:
        raise PlanError(f"{platform!r} is no platform a fetch recognizes ({', '.join(known)})")
    listed = check_list(list(listed), known)
    lines = reader.lines()
    offers = {ln: reader.offers(ln) for ln in lines}
    having = [ln for ln in lines if platform in (offers[ln] or {})]
    at = f"at fingerprint {reader.fp}" if reader.fp else "on this channel"
    table = "; ".join(f"{ln}: {', '.join(sorted(found)) if (found := offers[ln]) else 'no build'}" for ln in lines)
    if platform not in listed:
        if not having:
            return Plan(False, tuple(lines[:NEED]), (
                f"NOT RUN: the rows that need a published build. {LIST_NAME} doesn't name {platform}, "
                f"and the registry offers no {platform} build {at} on any line ({', '.join(lines)})."), offers)
        raise PlanError(
            f"{LIST_NAME} doesn't name {platform}, but the registry offers it {at} for {len(having)} line(s): {', '.join(having)}. "
            f"Add {platform} to the list once the two newest lines both offer it, or find out why it was published. Offered {at}: {table}")
    # Said only where it is a way out: no Linux platform can be taken out, and one line of two is no reason to.
    unlist = "" if having or platform.startswith("linux-") else f". If no {platform} build is planned at this fingerprint, take {platform} out of the list"
    try:
        chosen = _own_fp_lines().select_lines(lines, lambda ln: offers[ln] is not None, need=NEED, fp=reader.fp or "")[:NEED]
    except RuntimeError as e:
        raise PlanError(f"{LIST_NAME} names {platform}, but the rows need two published lines: {e}{unlist}") from e
    if lacking := [ln for ln in chosen if ln not in having]:
        raise PlanError(
            f"{LIST_NAME} names {platform}, but {' and '.join(lacking)} can't be fetched for it, and the rows need both of the two newest lines, "
            f"{' and '.join(chosen)}. Offered {at}: {table}{unlist}")
    return Plan(True, tuple(chosen), "", offers)


# ---- the selftest ----


@contextlib.contextmanager
def loopback(answers: dict[str, list[tuple[int, dict[str, str], bytes]]], fp: str | None) -> Iterator[tuple[Reader, list[str]]]:
    """A Reader on a registry on 127.0.0.1. `answers` has the replies for each
    path, in turn, the last one repeated; any other path is the registry's own
    404. Yields the reader and the list of paths asked for."""
    asked: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (the name http.server calls)
            path = self.path.removeprefix("/v2/chtypes/v2-dev/")
            asked.append(path)
            replies = answers.get(path, [unknown()])
            status, headers, body = replies[min(asked.count(path), len(replies)) - 1]
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (the base class's name)
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    reader = Reader("https://registry.example/chtypes/v2-dev", fp)
    reader.api = f"http://127.0.0.1:{server.server_port}/v2/chtypes/v2-dev"
    try:
        yield reader, asked
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def reply(doc: Any, status: int = 200, **headers: str) -> tuple[int, dict[str, str], bytes]:
    return status, headers, doc if isinstance(doc, bytes) else json.dumps(doc).encode()


def unknown(code: str = "MANIFEST_UNKNOWN") -> tuple[int, dict[str, str], bytes]:
    return reply({"errors": [{"code": code, "message": "no build"}]}, 404)


def index(*platforms: str) -> tuple[int, dict[str, str], bytes]:
    return reply({"manifests": [
        {"digest": "sha256:" + f"{i + 1:x}" * 64, "platform": dict(zip(("os", "architecture"), p.split("-"), strict=True))}
        for i, p in enumerate(platforms)
    ]})


def _selftest() -> int:
    global _sleep
    slept: list[float] = []
    _sleep = slept.append
    known = recognized()
    amd, arm, mac = "linux-amd64", "linux-arm64", "darwin-arm64"
    assert set(known) == {amd, arm, mac}, f"the platforms changed: {known}; this selftest names each one"
    every, linux = (amd, arm, mac), (amd, arm)
    fp, other = "ab" * 32, "cd" * 32
    tags = ["26.10", "26.10.2", "26.10.2.103", "26.3", "26.8", "26.8.34.13"]
    listing = {"name": "chtypes/v2-dev", "tags": tags}
    cases = 0

    def registry(**lines: Any) -> dict[str, list[Any]]:
        """The answers of a registry with `tags`: l26_10=<the reply for that
        line's alias>, or a list of replies in turn. A line that isn't named has
        no build at the fingerprint, but one at another, as its own tag shows."""
        out: dict[str, list[Any]] = {"tags/list": [reply(listing)]}
        for ln in ("26.10", "26.8", "26.3"):
            out[f"manifests/{ln}"] = [index(*every)]
            out[f"manifests/{ln}--fp-{other}"] = [index(*every)]
            if (got := lines.get("l" + ln.replace(".", "_"))) is not None:
                out[f"manifests/{ln}--fp-{fp}"] = got if isinstance(got, list) else [got]
        return out

    def answers(what: str, platform: str, listed: tuple[str, ...], state: dict[str, list[Any]], run: bool, lines: tuple[str, ...]) -> Plan:
        nonlocal cases
        with loopback(state, fp) as (reader, _asked):
            plan = decide(platform, listed, reader)
        assert (plan.run, plan.lines) == (run, lines), (what, plan)
        print(f"interop_platform: selftest: {what}: {'the rows run' if run else 'left out'}")
        cases += 1
        return plan

    def red(what: str, platform: str, listed: tuple[str, ...], state: dict[str, list[Any]], *needles: str,
            requests: int | None = None, unreadable: bool = False) -> None:
        nonlocal cases
        with loopback(state, fp) as (reader, asked):
            try:
                plan = decide(platform, listed, reader)
            except PlanError as e:
                text = str(e)
                assert isinstance(e, Unreadable) == unreadable, (what, type(e), text)
            else:
                raise AssertionError(f"{what}: must be red, got {plan}")
        assert all(n in text for n in needles), (what, needles, text)
        assert requests is None or len(asked) == requests, (what, requests, asked)
        print(f"interop_platform: selftest: {what}: RED as required: {text}")
        cases += 1

    # The list says yes and the registry agrees; the two newest lines run.
    for p in every:
        answers(f"{p}, listed, offered on every line", p, every, registry(l26_10=index(*every), l26_8=index(*every), l26_3=index(*every)), True, ("26.10", "26.8"))
        answers(f"{p}, listed, the newest line only at another fingerprint", p, every, registry(l26_8=index(*every), l26_3=index(*every)), True, ("26.8", "26.3"))
    for p in linux:
        answers(f"{p}, listed, builds for Linux only", p, linux, registry(l26_10=index(*linux), l26_8=index(*linux)), True, ("26.10", "26.8"))

    # The list says no, and the registry has none: only then are the rows left out, and the line says why.
    for what, state in (
        ("no build of any platform", registry()),
        ("builds for Linux only, on two lines", registry(l26_10=index(*linux), l26_8=index(*linux))),
        ("builds for Linux only, on every line", registry(l26_10=index(*linux), l26_8=index(*linux), l26_3=index(*linux))),
    ):
        plan = answers(f"{mac}, not listed, {what}", mac, linux, state, False, ("26.10", "26.8"))
        assert all(n in plan.reason for n in ("NOT RUN", mac, LIST_NAME, fp, "26.10, 26.8, 26.3")) and "\n" not in plan.reason, plan.reason
    print(f"interop_platform: selftest: the line: {plan.reason}")

    # PLANT 1: the list says no and the registry has one, on whichever line.
    red("PLANT: not listed, offered on every line", mac, linux, registry(l26_10=index(*every), l26_8=index(*every), l26_3=index(*every)), "doesn't name darwin-arm64, but", "3 line(s): 26.10, 26.8, 26.3")
    red("PLANT: not listed, offered on one line of two", mac, linux, registry(l26_10=index(*linux), l26_8=index(*every)), "1 line(s): 26.8", "26.10: linux-amd64, linux-arm64;")
    red("PLANT: not listed, offered on the oldest line only", mac, linux, registry(l26_3=index(mac)), "1 line(s): 26.3")
    # PLANT 2: the list says yes and the registry has none, or one of two, for every platform alike.
    for p in every:
        rest = tuple(q for q in every if q != p)
        red(f"PLANT: {p} listed, no build at all", p, every, registry(), "two published lines", "only 0 line(s)")
        red(f"PLANT: {p} listed, one published line", p, every, registry(l26_10=index(*every)), "two published lines", "only 1 line(s) ['26.10']", "'26.8', '26.3'")
        red(f"PLANT: {p} listed, two lines for the other platforms only", p, every, registry(l26_10=index(*rest), l26_8=index(*rest)), "but 26.10 and 26.8 can't be fetched for it")
        red(f"PLANT: {p} listed, offered on one line of two", p, every, registry(l26_10=index(*every), l26_8=index(*rest)), "but 26.8 can't be fetched for it", f"26.8: {', '.join(sorted(rest))}")
        red(f"PLANT: {p} listed, the newest line lacks it and two older ones have it", p, every,
            registry(l26_10=index(*rest), l26_8=index(*every), l26_3=index(*every)), "but 26.10 can't be fetched for it")
    # PLANT 3: a list without a Linux platform is red in every job, whatever the registry has, and nothing is asked.
    for gone in linux:
        short = tuple(p for p in every if p != gone)
        for p in every:
            for what, state in (("none", registry()), ("all", registry(l26_10=index(*every), l26_8=index(*every)))):
                red(f"PLANT: the list lacks {gone}, the job is {p}, the registry has {what}", p, short, state, f"doesn't name {gone}: a Linux platform is never left out", requests=0)

    # PLANT 4: what can't be read is red, for the platform that may be left out and for one that may not.
    good = registry(l26_10=index(*linux), l26_8=index(*linux))
    down = reply({"errors": [{"code": "UNAVAILABLE"}]}, 503)
    alias = f"manifests/26.3--fp-{fp}"
    ix = json.loads(index(*linux)[2])
    for p in (mac, amd):
        def bad(what: str, path: str, *replies: Any, needle: str = "", requests: int | None = None, p: str = p) -> None:
            red(f"PLANT: {p}, {what}", p, linux, {**good, path: list(replies)}, needle, requests=requests, unreadable=True)

        bad("the listing answers 503", "tags/list", down, needle="HTTP 503", requests=ATTEMPTS)
        bad("one line answers 503", alias, down, needle="not the same as having no build", requests=3 + ATTEMPTS)
        bad("one line answers 429", alias, reply({}, 429), needle="HTTP 429", requests=3 + ATTEMPTS)
        bad("one line answers 401, not tried again", alias, reply({}, 401), needle="HTTP 401", requests=4)
        bad("one line answers 410", alias, reply({}, 410), needle="HTTP 410", requests=4)
        bad("one line answers 404 with a web page", alias, reply(b"<html>not found</html>", 404), needle="isn't JSON", requests=3 + ATTEMPTS)
        bad("one line answers 404 for the repository", alias, unknown("NAME_UNKNOWN"), needle="isn't the registry's MANIFEST_UNKNOWN")
        bad("one line answers 404 with no code", alias, reply({"error": "not found"}, 404), needle="isn't the registry's MANIFEST_UNKNOWN")
        bad("one line answers 200 with a web page", alias, reply(b"<html>sign in</html>"), needle="isn't JSON", requests=3 + ATTEMPTS)
        bad("an index with no manifest", alias, reply({"manifests": []}), needle="names no manifest")
        bad("a manifest in place of an index", alias, reply({"layers": []}), needle="names no manifest")
        bad("an index entry without a platform", alias, reply({"manifests": [*ix["manifests"], {"digest": "sha256:" + "9" * 64}]}), needle="without a platform")
        bad("an index entry without a digest", alias, reply({"manifests": [{"platform": {"os": "darwin", "architecture": "arm64"}}]}), needle="without a platform or a digest")
        bad("an index that names a platform twice", alias, reply({"manifests": ix["manifests"] * 2}), needle="names two linux-amd64 manifests")
        bad("the listing answers 404", "tags/list", unknown("NAME_UNKNOWN"), needle="HTTP 404")
        bad("a listing without tags", "tags/list", reply({"name": "chtypes/v2-dev", "tags": None}), needle="can't be read")
        bad("an empty listing", "tags/list", reply({"name": "chtypes/v2-dev", "tags": []}), needle="names no line at all")
        bad("a listing with one line", "tags/list", reply({"name": "chtypes/v2-dev", "tags": ["26.10", "26.10.2"]}), needle="names only 26.10")
        bad("a listing of another repository", "tags/list", reply({**listing, "name": "chtypes/v1"}), needle="'chtypes/v1'")
        bad("a listing with a next page", "tags/list", reply(listing, Link='</v2/chtypes/v2-dev/tags/list?last=26.8>; rel="next"'), needle="next page")
        # A registry that isn't there at all: the port was free a moment ago.
        with loopback(good, fp) as (reader, _asked):
            pass
        slept.clear()
        try:
            decide(p, linux, reader)
            raise AssertionError(f"{p}: a registry that can't be reached must be red")
        except Unreadable as e:
            assert slept == [1, 2, 4], (slept, "four attempts, with a growing pause between them")
            print(f"interop_platform: selftest: PLANT: {p}, the registry can't be reached: RED as required: {e}")
            cases += 1
    # A fault that passes is not an answer either way: it is tried again.
    state = registry(l26_10=[down, index(*every)], l26_8=[reply(b"<html>"), index(*every)])
    state["tags/list"] = [down, down, down, reply(listing)]
    answers(f"{mac}, listed, faults that pass", mac, every, state, True, ("26.10", "26.8"))
    red("PLANT: not listed, offered after a fault that passes", mac, linux, registry(l26_10=index(*linux), l26_8=[down, index(*every)]), "1 line(s): 26.8")

    # A channel with no fingerprint has no alias step: a line's own tag is the answer.
    with loopback({"tags/list": [reply(listing)], "manifests/26.10": [index(*linux)], "manifests/26.8": [index(*linux)]}, None) as (reader, asked):
        assert decide(amd, linux, reader).lines == ("26.10", "26.8") and not decide(mac, linux, reader).run
        assert not any("--fp-" in path for path in asked), asked
        cases += 1

    # The list itself, and the committed one.
    for names, needle in ((["linux-amd64", "linux-arm64", "plan9-mips"], "no fetch recognizes"), (["linux-amd64", "linux-arm64", "linux-arm64"], "twice"), ([], "never left out")):
        try:
            check_list(names, known)
            raise AssertionError(f"the list {names} must be refused")
        except PlanError as e:
            assert needle in str(e), (names, str(e))
            cases += 1
    try:
        listed_platforms(ROOT / "scripts" / "no-such-channel-script.sh")
        raise AssertionError("a list that can't be read must be refused, never read as empty")
    except PlanError as e:
        assert "can't be read" in str(e), str(e)
        cases += 1
    committed = listed_platforms()
    assert set(linux) <= set(committed) <= set(every), committed
    for base, name, bad_fp in (("http://registry.example/chtypes/v2-dev", "not https", fp), ("https://registry.example", "no repository", fp), ("https://registry.example/x", "no fingerprint", "sha256:" + fp)):
        try:
            Reader(base, bad_fp)
            raise AssertionError(f"{name}: must be refused")
        except PlanError:
            cases += 1
    print(f"interop_platform: selftest ok: {cases} cases; the committed list: {' '.join(committed)}")
    return 0


def channel_constant(name: str) -> str:
    """One constant of the dev channel, from scripts/release-channel.sh."""
    out = subprocess.run(["bash", str(CHANNEL_SCRIPT), "get", name], capture_output=True, text=True, timeout=60, check=False)
    if out.returncode != 0 or not out.stdout.strip():
        raise PlanError(f"release-channel.sh get {name} exited {out.returncode}: {out.stderr.strip()[-200:]!r}")
    return out.stdout.strip()


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        return _selftest()
    import argparse

    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--platform", required=True)
    ap.add_argument("--fingerprint", default="", help="default: this tree's own (gen.py --major 2)")
    args = ap.parse_args(argv)
    try:
        fp = args.fingerprint or _own_fp_lines().own_fingerprint()
        reader = Reader(channel_constant("REGISTRY_BASE"), fp)
        plan = decide(args.platform, listed_platforms(), reader)
    except RuntimeError as e:  # PlanError, and own_fp_lines' SelectionError
        print(f"interop_platform: RED: {e}", file=sys.stderr)
        return 1
    print(f"interop_platform: the rows run on {args.platform}, with lines {' and '.join(plan.lines)}, at fingerprint {fp}" if plan.run
          else f"interop_platform: {plan.reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
