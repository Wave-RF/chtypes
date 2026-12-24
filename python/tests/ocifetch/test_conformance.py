"""TestConformanceV1 — the Python v1 conformance runner (docs/guides/fetch-v1.md
"Conformance", PLAN §3.3): `uv run --python <v> pytest -q
tests/ocifetch/test_conformance.py`.

Reads `CHTYPES_V1_CONFORMANCE=<absolute tests/fixtures/fetch-v1 path>`.
Unset, every case here is skipped LOUDLY, by name, never a silent pass. Set to
a directory with no `cases.json`, the run fails: the corpus it was asked for is
missing.

A run produces one row for every (case, transport) pair it has to execute:
`file` and `http` always, `registry` only where the corpus's registry variable
(`CHTYPES_V1_REGISTRY_BASE`, `CHTYPES_V2_REGISTRY_BASE`) names a registry.
A pair that raises anything the runner has no handling for is that pair's FAIL
row and the run goes on; rows that are not exactly the expected pairs, each once,
fail the run. The tests named `test_plant_*` at the end of this file plant each of
those and require the run's own named failure.

Writes `CHTYPES_V1_REPORT` (schema `spec/fetch-v1/schema/report.schema.json`)
when both env vars are set, one JSON file per toolchain leg, for the parity
gate to read.
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

import chtypes._ocifetch._http as _http_module
from _fetch_seams import (
    corpus_trusted_keys,
    reset_revocation_memo_for_tests,
    use_own_fingerprint_for_tests,
    use_prod_v2_for_tests,
)
from chtypes.__main__ import _published_tags
from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import (
    TrustedKey,
    release_trusted_keys,
    verify_bundle,
)
from chtypes._ocifetch._ensure import (
    Clock,
    Request,
    Resolved,
    check_installed,
    ensure,
    fetch_signed,
    resolve_installed,
)
from chtypes._ocifetch._errors import ArtifactMissingError, FetchError
from chtypes._ocifetch._hold import HELD, hold
from chtypes._ocifetch._http import TransportError
from chtypes._ocifetch._layout import VerifiedRecord, search_roots, write_verified_install
from chtypes._ocifetch._oci import manifest_layer_descriptor, manifest_single_layer, parse_digest
from chtypes._ocifetch._prune import Superseded, prune
from chtypes._ocifetch._resolve import Resolution, resolve
from chtypes._ocifetch._unpack import unpack_tar_zst
from chtypes.registry import FetchOptions

FIXTURES_ENV = "CHTYPES_V1_CONFORMANCE"
REPORT_ENV = "CHTYPES_V1_REPORT"
# The same cases regenerated for generation 2 (tests/fixtures/fetch-v2: ABI 2
# predicates, schema-2 records), run under the production generation-2 channel
# (docs/guides/fetch-v1.md, "Generation 2 after the lock").
V2_FIXTURES_ENV = "CHTYPES_V2_CONFORMANCE"
V2_REPORT_ENV = "CHTYPES_V2_REPORT"
# The registry `{base}` expands to on the `registry` transport, one variable per
# corpus. That transport is opt-in: unset, its pairs are left out of the run, by
# name.
REGISTRY_ENV = "CHTYPES_V1_REGISTRY_BASE"
V2_REGISTRY_ENV = "CHTYPES_V2_REGISTRY_BASE"


class _Corpus:
    """One conformance run: which corpus, which report, which channel."""

    def __init__(
        self,
        name: str,
        fixtures_env: str,
        report_env: str,
        registry_env: str,
        channel: str,
        subroot: str,
    ):
        self.name = name
        self.fixtures_env = fixtures_env
        self.report_env = report_env
        self.registry_env = registry_env
        self.channel = channel
        self.subroot = subroot  # where an explicit cache directory's layout lives


CORPORA = {
    "v1": _Corpus("v1", FIXTURES_ENV, REPORT_ENV, REGISTRY_ENV, "v1", ""),
    "prod-v2": _Corpus(
        "prod-v2",
        V2_FIXTURES_ENV,
        V2_REPORT_ENV,
        V2_REGISTRY_ENV,
        C.PROD_V2_NAME,
        C.PROD_V2_CACHE_DIR,
    ),
}


@pytest.fixture(scope="module", params=list(CORPORA), ids=list(CORPORA))
def corpus(request) -> _Corpus:
    return CORPORA[request.param]


BINDING = "python"


def _toolchain() -> str:
    # Bare "3.11"/"3.13"/"3.14" — scripts/fetch-v1/parity.py's TOOLCHAINS
    # dict matches this exact string against v1.yml's matrix.toolchain
    # value (also bare); report.schema.json's own description shows a
    # "python3.13"-prefixed example, but parity.py is the actual gate and
    # it does a plain membership test against the bare version, not that
    # illustrative string.
    # CHTYPES_V1_TOOLCHAIN (exported by v1.yml; "registry" in v1-network) wins.
    return (
        os.environ.get("CHTYPES_V1_TOOLCHAIN")
        or f"{sys.version_info.major}.{sys.version_info.minor}"
    )


def _fixtures_root(env: str) -> Path:
    raw = os.environ.get(env)
    if not raw:
        pytest.skip(
            f"{env} is not set. Set it to an absolute tests/fixtures/fetch-v1 (or fetch-v2) path "
            f'to run this suite (docs/guides/fetch-v1.md "Conformance").'
        )
    root = Path(raw).resolve()
    if not (root / "cases.json").is_file():
        pytest.fail(f"{env}={root} has no cases.json: the corpus this run was asked for is missing")
    return root


@pytest.fixture(scope="module")
def fixtures_root(corpus: _Corpus) -> Path:
    return _fixtures_root(corpus.fixtures_env)


@pytest.fixture(scope="module")
def cases_doc(fixtures_root: Path) -> dict:
    with open(fixtures_root / "cases.json", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def cases_sha256(fixtures_root: Path) -> str:
    return hashlib.sha256((fixtures_root / "cases.json").read_bytes()).hexdigest()


def _repo_root(fixtures_root: Path) -> Path:
    # <repo>/tests/fixtures/fetch-v1 -> <repo>.
    return fixtures_root.parents[2]


class _FixtureServer:
    """The scripted HTTP server's two ports, or why it is not running."""

    def __init__(self, port: int | None = None, port2: int | None = None, down: str = "") -> None:
        self.port = port
        self.port2 = port2  # the second origin
        self.down = down  # non-empty: there is no server, and this says why


@contextlib.contextmanager
def _fixture_server(fixtures_root: Path, repo_root: Path | None = None) -> Iterator[_FixtureServer]:
    """Starts the fixtures/server/parity lane's scripted HTTP server for the
    corpus at `fixtures_root`. A script that is not found, or does not start,
    yields a server that is down with the reason: the run then fails every
    `http` pair by name (`_run_corpus`), it never leaves one out."""
    server_script = (repo_root or _repo_root(fixtures_root)) / "scripts" / "fetch-v1" / "server.py"
    if not server_script.is_file():
        yield _FixtureServer(down=f"{server_script} is not a file")
        return
    proc = subprocess.Popen(
        [sys.executable, str(server_script), "--fixtures", str(fixtures_root), "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        line = proc.stdout.readline() if proc.stdout else ""
        parts = line.split()
        if (
            len(parts) >= 3
            and parts[0] == "LISTENING"
            and parts[1].isdigit()
            and parts[2].isdigit()
        ):
            yield _FixtureServer(int(parts[1]), int(parts[2]))
        else:
            yield _FixtureServer(down=f"{server_script.name}: unexpected startup line {line!r}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="module")
def http_server(fixtures_root: Path) -> Iterator[_FixtureServer]:
    """The scripted HTTP server, started once for the module."""
    with _fixture_server(fixtures_root) as server:
        yield server


def _expand_base(
    template: str,
    *,
    transport: str,
    fixtures_root: Path,
    tree: str,
    case_id: str,
    http_port: int | None,
    http_port2: int | None = None,
    registry_base: str | None = None,
) -> str:
    if "{base}" not in template and "{base2}" not in template:
        return template  # a second, non-templated mirror base, used verbatim.
    if transport == "file":
        base = f"file://{fixtures_root}/trees/{tree}/v2/chtypes/v1"
        base2 = base  # file transport has no second origin; unused by any file case.
    elif transport == "http":
        if http_port is None:
            raise RuntimeError("http transport with no fixture server")
        base = f"http://127.0.0.1:{http_port}/s-{case_id}/chtypes/v1"
        # docs/guides/fetch-v1.md "{base2}": server.py's SECOND origin, same
        # s-<case-id>/chtypes/v1 suffix, its own response-sequence cursor
        # (keyed on (case id, origin, method, path)) — for a case needing two
        # genuinely independent bases over one case id (mirror-failover-*).
        if "{base2}" in template:
            if http_port2 is None:
                raise RuntimeError("http transport with no second origin")
            base2 = f"http://127.0.0.1:{http_port2}/s-{case_id}/chtypes/v1"
        else:
            base2 = base
    elif transport == "registry":
        # The registry transport expands {base} to the corpus's registry base
        # variable (the staging run). Unset, the run leaves these pairs out, by name,
        # before any is run (`_not_run_from_env`).
        if not registry_base:
            raise RuntimeError("registry transport with no registry base set")
        base = registry_base
        base2 = base
    else:
        raise ValueError(f"unknown transport {transport!r}")
    # A suffix like "{base}/does-not-exist" (frozen-mirror) is a SUBSTRING
    # substitution, not an exact-match template — a deliberately unreachable
    # mirror ahead of the real one.
    return template.replace("{base2}", base2).replace("{base}", base)


# ---------------------------------------------------------------------------
# The keys this runner implements. A corpus with a key outside these lists is
# refused before any case runs: a key nobody reads is a check nobody makes.
# `env` is a free map of variable names, and `http_script` names a script the
# fixture server reads (its own loader refuses what it does not know).
# ---------------------------------------------------------------------------

_KNOWN_KEYS: dict[str, frozenset[str]] = {
    "": frozenset({"schema", "source", "cases"}),
    "source": frozenset({"generator_commit", "go_sum_sha256"}),
    "case": frozenset(
        {"id", "tree", "transports", "http_script", "setup", "request", "env", "expect"}
    ),
    "setup": frozenset({"cache", "system_dirs", "lock", "before_index_rename_hook", "held"}),
    "request": frozenset(
        {
            "spelling",
            "platform",
            "offline",
            "frozen",
            "lock_write",
            "update",
            "allow_unsigned",
            "trust",
            "bases",
            "own_fingerprint",
            "prune",
            "allow_revoked",
            "require_revocation_check",
            "opens",
        }
    ),
    "request.prune": frozenset({"line", "keep", "dry_run"}),
    "expect": frozenset(
        {
            "ok",
            "version",
            "build",
            "manifest",
            "library_sha256",
            "signed_by",
            "record_signed_by",
            "code",
            "sleeps",
            "warnings",
            "requests",
            "lock_after",
            "tags",
            "records_intact",
            "message_contains",
            "message_excludes",
            "resolutions",
            "prune",
            "warnings_max",
            "stored_revocations",
        }
    ),
    "expect.requests": frozenset(
        {"max", "none_matching", "auth_on_second_origin", "redirects_followed"}
    ),
    "expect.requests.redirects_followed": frozenset({"origin", "path"}),
    "expect.prune": frozenset({"removed", "in_use", "gone", "index_after"}),
    "expect.resolutions": frozenset({"platform", "version", "build", "manifest"}),
    "expect.stored_revocations": frozenset({"manifest", "bundle"}),
}


def _unknown_keys(node: object, kind: str, where: str) -> list[str]:
    """Every key under `node` that the runner does not implement, as a named
    problem each; `kind` selects the list and `where` names the place."""
    found: list[str] = []
    if isinstance(node, list):
        for item in node:
            found += _unknown_keys(item, kind, where)
        return found
    if not isinstance(node, dict):
        return found
    for key in node:
        if key not in _KNOWN_KEYS[kind]:
            found.append(
                f"{where}: unknown field {kind + '.' if kind not in ('', 'case') else ''}{key}"
            )
    nested = {
        "": (("source", "source"),),
        "case": (("setup", "setup"), ("request", "request"), ("expect", "expect")),
        "request": (("prune", "request.prune"),),
        "expect": (
            ("requests", "expect.requests"),
            ("prune", "expect.prune"),
            ("resolutions", "expect.resolutions"),
            ("stored_revocations", "expect.stored_revocations"),
        ),
        "expect.requests": (("redirects_followed", "expect.requests.redirects_followed"),),
    }.get(kind, ())
    for key, child in nested:
        if key in node:
            found += _unknown_keys(node[key], child, where)
    return found


def _check_known_keys(doc: dict) -> list[str]:
    """The whole cases document against the implemented keys."""
    found = _unknown_keys(doc, "", "cases.json")
    for case in doc.get("cases", []):
        found += _unknown_keys(case, "case", f"cases.json: case {case.get('id')}")
    return found


def _trusted_keys_for(trust: str, fixtures_root: Path) -> tuple[TrustedKey, ...] | None:
    """The trust list a case's call is handed: the corpus's own test key for
    `test`, and none for `release`, so that the call resolves its own from the
    case's environment or the default."""
    return corpus_trusted_keys(fixtures_root) if trust == "test" else None


# ---------------------------------------------------------------------------
# Instrumentation: a fake clock (so retry cases run instantly and `sleeps` is
# asserted exactly) and a request log (so `requests.max`/`none_matching` can
# be checked) — both transport-agnostic, wired at `_http.py`'s own two real
# network/filesystem choke points: `_single_request`, which every request
# passes through (each retry, each redirect hop, each token exchange), and
# `_fetch_file`, one read of a file URL. Both are called by bare name from
# their OWN module, so patching them here intercepts every real attempt
# regardless of which higher module imported them by reference.
# ---------------------------------------------------------------------------


class _FakeClock(Clock):
    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self._now = 1_700_000_000.0

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._now += seconds


class _RequestLog:
    def __init__(self) -> None:
        self.entries: list[str] = []

    def clear(self) -> None:
        self.entries.clear()


@pytest.fixture
def request_log(monkeypatch: pytest.MonkeyPatch) -> _RequestLog:
    log = _RequestLog()
    real_fetch_file = _http_module._fetch_file
    real_single_request = _http_module._single_request

    def logging_fetch_file(*args, **kwargs):
        base, path = args[0], args[1]
        log.entries.append(f"GET {base}{path}")
        return real_fetch_file(*args, **kwargs)

    def logging_single_request(*args, **kwargs):
        url = args[0] if args else kwargs["url"]
        log.entries.append(f"GET {url}")
        return real_single_request(*args, **kwargs)

    monkeypatch.setattr(_http_module, "_fetch_file", logging_fetch_file)
    monkeypatch.setattr(_http_module, "_single_request", logging_single_request)
    return log


# A request pattern is one of four forms, each matched literally (never as a
# regular expression), where <lit> is one or more of [A-Za-z0-9/._:-]:
#   GET .*<lit>                       some GET line contains <lit>
#   GET .*<lit>$                      some GET line ends with <lit>
#   GET .*/manifests/(?!sha256:)      some GET of a manifest named by a tag
#   <lit>                             some line contains <lit>
_LIT = r"[A-Za-z0-9/._:-]+"
_MANIFEST_BY_TAG = "GET .*/manifests/(?!sha256:)"


def _parse_pattern(pattern: str):
    """The pattern as a function of one log line, or None where it is none of
    the four forms."""
    if pattern == _MANIFEST_BY_TAG:

        def by_tag(line: str) -> bool:
            if not line.startswith("GET "):
                return False
            rest = line[4:]
            at = rest.find("/manifests/")
            while at != -1:
                if not rest[at + len("/manifests/") :].startswith("sha256:"):
                    return True
                at = rest.find("/manifests/", at + 1)
            return False

        return by_tag
    found = re.fullmatch(rf"GET \.\*({_LIT})(\$?)", pattern)
    if found:
        lit, anchored = found.group(1), found.group(2) == "$"
        if anchored:
            return lambda line: line.startswith("GET ") and line[4:].endswith(lit)
        return lambda line: line.startswith("GET ") and lit in line[4:]
    found = re.fullmatch(_LIT, pattern)
    if found:
        return lambda line: pattern in line
    return None


def _unparseable_pattern(expect_requests: dict) -> str | None:
    """The first none_matching pattern that is none of the four forms."""
    for pattern in expect_requests["none_matching"]:
        if _parse_pattern(pattern) is None:
            return f'unparseable request pattern "{pattern}"'
    return None


def _judge_lines(lines: list[str], expect_requests: dict, label: str) -> str | None:
    """requests.max and requests.none_matching against one log's lines."""
    if expect_requests["max"] is not None and len(lines) > expect_requests["max"]:
        return (
            f"{label}requests.max={expect_requests['max']} but {len(lines)} request(s) were "
            f"logged: {lines}"
        )
    for pattern in expect_requests["none_matching"]:
        matches = _parse_pattern(pattern)
        if matches is None:
            return f'unparseable request pattern "{pattern}"'
        for line in lines:
            if matches(line):
                return f"{label}requests.none_matching {pattern!r} matched {line!r}"
    return None


def _check_requests(log: _RequestLog, expect_requests: dict) -> str | None:
    return _judge_lines(log.entries, expect_requests, "")


def _snapshot_install(cache_dir: Path, manifest_digest: str) -> dict[str, str]:
    """Every file under <cache>/unpacked/sha256/<hex>/, by relative path, as its
    sha256: what `expect.records_intact` compares before and after a call."""
    root = cache_dir / "unpacked" / "sha256" / parse_digest(manifest_digest)
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _layout_files(layout_dir: Path) -> list[str]:
    """Every file under the cache's layout, as `/`-separated relative paths,
    sorted: what a `prune-` case compares before and after the call."""
    if not layout_dir.is_dir():
        return []
    return sorted(
        p.relative_to(layout_dir).as_posix() for p in layout_dir.rglob("*") if p.is_file()
    )


def _check_prune(
    expect_prune: dict, pruned: list[Superseded], layout_dir: Path, before: list[str]
) -> str | None:
    """A prune's report against `expect.prune`, then the layout it left: every
    `gone` path is gone, every other file the layout held before the call is
    still there, and index.json lists exactly `index_after`."""
    removed = [s.manifest for s in pruned if not s.in_use]
    in_use = [s.manifest for s in pruned if s.in_use]
    if removed != expect_prune["removed"]:
        return f"prune reported removed {removed}, want {expect_prune['removed']}"
    if in_use != expect_prune["in_use"]:
        return f"prune reported in use {in_use}, want {expect_prune['in_use']}"
    gone = expect_prune["gone"]
    want = [f for f in before if not any(f == g or f.startswith(g + "/") for g in gone)]
    after = _layout_files(layout_dir)
    if after != want:
        return f"the layout after the prune holds {after}, want {want}"
    for g in gone:
        if (layout_dir / g).exists():
            return f"{g} is still there after the prune"
    index_path = layout_dir / "index.json"
    index = []
    if index_path.is_file():
        index = [e.get("digest") for e in json.loads(index_path.read_text()).get("manifests", [])]
    if index != expect_prune["index_after"]:
        return f"index.json lists {index} after the prune, want {expect_prune['index_after']}"
    return None


def _check_registry_log(http_port: int, case_id: str, expect_requests: dict) -> str | None:
    """The same expectations, over http, against what the registry itself logged
    (`GET /_log/s-<case-id>`, docs/guides/fetch-v1.md §10), which every binding's
    runner reads: what was served, not what this process believes it asked for."""
    with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/_log/s-{case_id}", timeout=10) as r:
        log = json.loads(r.read())
    lines = [f"{e['method']} {e['path']}" for e in log]
    judged = _judge_lines(lines, expect_requests, "registry log: ")
    if judged:
        return judged
    for target in expect_requests["redirects_followed"]:
        seen = any(
            e["origin"] == target["origin"] and e["path"].split("?", 1)[0] == target["path"]
            for e in log
        )
        if not seen:
            return (
                f"redirect not followed: no request logged on the {target['origin']} origin"
                f" for {target['path']}"
            )
    auth_on_second = any(
        e["origin"] == "second" and any(k.lower() == "authorization" for k in e["headers"])
        for e in log
    )
    if auth_on_second != expect_requests["auth_on_second_origin"]:
        want = expect_requests["auth_on_second_origin"]
        return f"registry log: auth_on_second_origin={auth_on_second}, want {want}"
    return None


# ---------------------------------------------------------------------------
# installed.json pre-install (docs/guides/fetch-v1.md §10 "Cache fixtures and
# installed.json"): a test-setup instruction, never a runtime format any
# binding parses. Driven entirely from the layout's own local blobs, never
# the network, before the case's own clock starts.
# ---------------------------------------------------------------------------


def _preinstall_from_layout(
    *,
    layout_dir: Path,
    manifest_digest: str,
    cache_root: Path,
    trusted_keys: tuple[TrustedKey, ...],
) -> None:
    manifest_hex = parse_digest(manifest_digest)
    blobs_dir = layout_dir / "blobs" / "sha256"
    manifest_doc = json.loads((blobs_dir / manifest_hex).read_bytes())
    layer_desc = manifest_layer_descriptor(manifest_doc)

    # A layout has no referrers/ index: find the signature referrer by
    # scanning every blob for one whose own `subject` names this manifest.
    verified = None
    bundle_digest = None
    for blob_path in blobs_dir.iterdir():
        try:
            doc = json.loads(blob_path.read_bytes())
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(doc, dict) or doc.get("mediaType") != C.MEDIA_TYPE_MANIFEST:
            continue
        subject = doc.get("subject") or {}
        if subject.get("digest") != manifest_digest:
            continue
        # A signature referrer only (a revocation carries the bundle media type too).
        if doc.get("artifactType") != C.MEDIA_TYPE_BUNDLE:
            continue
        try:
            referrer_layer = manifest_single_layer(doc, expected_media_type=C.MEDIA_TYPE_BUNDLE)
        except Exception:
            continue
        bundle_bytes = (blobs_dir / parse_digest(referrer_layer.digest)).read_bytes()
        candidate = verify_bundle(json.loads(bundle_bytes), trusted_keys)
        if candidate is not None:
            verified = candidate
            bundle_digest = referrer_layer.digest
            break
    if verified is None:
        raise RuntimeError(
            f"pre-install: no trusted signature for {manifest_digest} in {layout_dir}"
        )

    predicate = verified.statement.predicate
    platform_key = next(
        p["key"]
        for p in C.PLATFORMS
        if p["os"] == predicate["os"] and p["architecture"] == predicate["arch"]
    )
    layer_path = blobs_dir / parse_digest(layer_desc.digest)
    scratch = cache_root / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(dir=str(scratch))
    try:
        unpacked_dir = os.path.join(tmp_dir, "unpacked")
        unpack_tar_zst(
            str(layer_path),
            unpacked_dir,
            library_name=predicate["library"],
            library_sha256=predicate["library_sha256"],
            library_bytes=predicate["library_bytes"],
        )
        record = VerifiedRecord(
            manifest=manifest_digest,
            layer=layer_desc.digest,
            bundle=bundle_digest,
            index=None,
            platform=platform_key,
            version=predicate["clickhouse_version"],
            build=predicate["build"],
            channel=predicate.get("channel"),
            predicate=predicate,
            signed_by=verified.signed_by,
            library=predicate["library"],
            library_sha256=predicate["library_sha256"],
            library_bytes=predicate["library_bytes"],
        )
        write_verified_install(cache_root, manifest_digest, record, unpacked_tmp_dir=unpacked_dir)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class _SetupError(Exception):
    """A fixture the runner could not set up: the pair FAILs, naming it."""


def _preinstall_listed(layout_dir: Path, label: str, trusted_keys: tuple[TrustedKey, ...]) -> None:
    """Pre-installs every build the layout's own installed.json lists, into the
    layout. No installed.json means nothing to pre-install; a file that cannot
    be read, parsed or installed from is a setup failure naming it."""
    listing = layout_dir / "installed.json"
    try:
        text = listing.read_text()
    except Exception as e:
        if isinstance(e, FileNotFoundError) and not listing.is_symlink():
            return  # nothing at that path: nothing to pre-install
        raise _SetupError(
            f"pre-installing {label} from installed.json failed: {type(e).__name__}: {e}"
        ) from e
    try:
        document = json.loads(text)
        digests = document["installed"]
        if not isinstance(digests, list):
            raise ValueError("`installed` is not a list")
        for digest in digests:
            _preinstall_from_layout(
                layout_dir=layout_dir,
                manifest_digest=digest,
                cache_root=layout_dir,
                trusted_keys=trusted_keys,
            )
    except Exception as e:
        raise _SetupError(
            f"pre-installing {label} from installed.json failed: {type(e).__name__}: {e}"
        ) from e


def _index_race_hook(cache_dir: Path):
    """ "index-race-reapply": simulates a competing writer landing between
    our temp-write and our rename (`_layout.update_index_json`'s own
    before-rename hook point), proving the real fetch still succeeds."""

    def hook() -> None:
        index_path = cache_dir / "index.json"
        index_path.parent.mkdir(parents=True, exist_ok=True)
        competing = {"schemaVersion": 2, "manifests": [{"digest": "sha256:" + "0" * 64}]}
        index_path.write_text(json.dumps(competing))

    return hook


_BEFORE_INDEX_RENAME_HOOKS = {"index-race-reapply": _index_race_hook}


def _chmod_tree(root: Path, *, dir_mode: int, file_mode: int) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            os.chmod(os.path.join(dirpath, name), file_mode)
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        os.chmod(dirpath, dir_mode)


def _install_system_dirs(
    fixtures_root: Path,
    names: list[str],
    tmp_path: Path,
    trusted_keys: tuple[TrustedKey, ...],
) -> tuple[Path, ...]:
    """cases.schema.json `setup.system_dirs` names `layouts/<name>/` fixtures
    to make available as docs/guides/fetch-v1.md §1's "read-only system
    directories, searched after [the cache], never written to" —
    `_constants.SYSTEM_CACHE_DIRS` is a pair of real absolute machine paths
    (`/usr/local/share/chtypes/v1`, `/opt/chtypes/v1`), so this harness
    never points at them directly: it copies the named layout into a scratch
    dir, chmods it read-only to actually enforce "never written to," and the
    caller names it in the call's own `system_dirs`, which replaces them.
    """
    dirs = []
    for i, name in enumerate(names):
        src = fixtures_root / "layouts" / name
        dst = tmp_path / f"system-dir-{i}"
        shutil.copytree(src, dst)
        _preinstall_listed(dst, f"system dir {name}", trusted_keys)
        dirs.append(dst)
    # Read-only only once every directory is installed: the call under test
    # must not be able to write into any of them.
    for dst in dirs:
        _chmod_tree(dst, dir_mode=0o555, file_mode=0o444)
    return tuple(dirs)


def _call_kind(case: dict) -> str:
    """The kind of call a case makes, by the case's own id and request."""
    if case["request"].get("opens") is not None:
        return "open"
    for prefix in (
        "resolve-build",
        "prune",
        "goldens",
        "fixtures",
        "list-tags",
        "resolve-installed",
    ):
        if case["id"].startswith(prefix + "-"):
            return prefix
    return "ensure"


# The kinds whose call returns no version and no build.
_NO_BUILD_KINDS = ("resolve-build", "prune", "goldens", "fixtures", "list-tags")


def _check_expect_fits_kind(case: dict) -> str | None:
    """`expect.build`, `expect.version` and the signers are judged where the call
    returns a build, and set anywhere else they are a corpus error. So is a case
    whose call returns a build and that does not say who signed it: null says
    nobody did, and a missing member says nothing."""
    kind = _call_kind(case)
    expect = case["expect"]
    if kind not in _NO_BUILD_KINDS and expect["ok"]:
        if "signed_by" not in expect:
            return "expect.signed_by is missing on a case whose call returns a build"
        return None
    for field in ("signed_by", "record_signed_by"):
        if field in expect:
            return f"expect.{field} is set on a case whose call returns no build"
    if kind in _NO_BUILD_KINDS:
        for field in ("build", "version"):
            if expect[field] is not None:
                return f"expect.{field} is set on a {kind} call, which returns no {field}"
    return None


def _signer_text(signer: str | None) -> str:
    """A signer as the corpus writes it, null for none."""
    return "null" if signer is None else signer


def _returned_signer_text(signer: str | None) -> str:
    """The signer a `Resolved` names, as the corpus writes it. No signer is the
    empty string there and nothing else, so None is named as itself."""
    return "null" if signer == "" else str(signer)


def _signer_mismatches(expect: dict, resolved: Resolved) -> list[str]:
    """The build a call returned against `expect.signed_by`, and the record of
    that build on disk, verified.json in the directory the call returned,
    against `expect.record_signed_by`, which is `signed_by` where the case does
    not say otherwise."""
    found: list[str] = []
    if resolved.signed_by != ("" if expect["signed_by"] is None else expect["signed_by"]):
        found.append(
            f"the returned build's signed_by = {_returned_signer_text(resolved.signed_by)}, "
            f"want {_signer_text(expect['signed_by'])}"
        )
    path = resolved.library_path.parent / C.CACHE_VERIFIED_RECORD
    want = expect.get("record_signed_by", expect["signed_by"])
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError) as e:
        return [*found, f"the record's signed_by: {path}: {e}"]
    if not isinstance(record, dict) or "signed_by" not in record:
        return [*found, f"the record's signed_by: {path} has no such member"]
    if record["signed_by"] != want:
        found.append(
            f"the record's signed_by = {_signer_text(record['signed_by'])}, "
            f"want {_signer_text(want)} ({path})"
        )
    return found


def _run_case(case: dict, transport: str, *, tmp_path: Path, **kwargs) -> tuple[str, str]:
    """One pair's verdict. A fixture that cannot be set up is the pair's FAIL,
    named; system directories are made writable again whatever happened, so
    the scratch folder can be removed."""
    try:
        return _run_case_inner(case, transport, tmp_path=tmp_path, **kwargs)
    except _SetupError as e:
        return "fail", str(e)
    finally:
        for d in sorted(tmp_path.glob("system-dir-*")):
            _chmod_tree(d, dir_mode=0o755, file_mode=0o644)


def _run_case_inner(
    case: dict,
    transport: str,
    *,
    fixtures_root: Path,
    tmp_path: Path,
    http_port: int | None,
    http_port2: int | None,
    request_log: _RequestLog,
    subroot: str = "",
    registry_base: str | None = None,
) -> tuple[str, str]:
    """Drives one (case, transport) pair through `ensure()`. Returns
    (verdict, detail) for the report (schema: "pass"/"fail")."""
    req = case["request"]
    setup = case["setup"]
    expect = case["expect"]
    # The corpus is judged before anything runs: a pattern that is none of the
    # four forms, and an expectation of a field the call cannot return.
    bad = _unparseable_pattern(expect["requests"]) or _check_expect_fits_kind(case)
    if bad:
        return "fail", bad
    trusted_keys = _trusted_keys_for(req["trust"], fixtures_root)
    # A pre-install is not a call, so it has no environment of its own to read.
    preinstall_keys = trusted_keys if trusted_keys is not None else release_trusted_keys()

    bases = tuple(
        _expand_base(
            b,
            transport=transport,
            fixtures_root=fixtures_root,
            tree=case["tree"],
            case_id=case["id"],
            http_port=http_port,
            http_port2=http_port2,
            registry_base=registry_base,
        )
        for b in req["bases"]
    )

    cache_dir = tmp_path / "cache"
    # An explicit cache directory is used through the contract's subroot, so
    # that is where a seeded layout lives (none for the v1 contract).
    layout_dir = cache_dir / subroot if subroot else cache_dir
    if setup.get("cache") and setup["cache"] != "empty":
        seed = fixtures_root / "layouts" / setup["cache"]
        if seed.is_dir():
            shutil.copytree(seed, layout_dir)
            _preinstall_listed(layout_dir, f"cache {setup['cache']}", preinstall_keys)

    system_dir_names = setup.get("system_dirs") or []
    system_dirs = (
        _install_system_dirs(fixtures_root, system_dir_names, tmp_path, preinstall_keys)
        if system_dir_names
        else ()
    )

    lock_path = tmp_path / "chtypes.lock"
    if setup.get("lock"):
        lock_fixture = fixtures_root / "locks" / "inputs" / f"{setup['lock']}.json"
        if lock_fixture.is_file():
            # A raw copy, NEVER a load_lock()/save_lock() round-trip: several
            # input fixtures (invalid-abi-2, invalid-schema-2) are
            # DELIBERATELY invalid, and the refusal they drive is ensure()'s
            # own job to raise at the right moment with the right code, not
            # something this harness should pre-validate and crash on
            # before the case even starts.
            shutil.copyfile(lock_fixture, lock_path)

    hook_name = setup.get("before_index_rename_hook")
    before_index_rename = None
    if hook_name:
        hook_factory = _BEFORE_INDEX_RENAME_HOOKS.get(hook_name)
        if hook_factory is None:
            return "fail", f"unknown before_index_rename_hook {hook_name!r} — not implemented"
        before_index_rename = hook_factory(layout_dir)

    # records_intact: each named install's directory, as the pre-install left
    # it, compared after the call.
    intact_before = {d: _snapshot_install(layout_dir, d) for d in expect["records_intact"]}
    for d, snap in intact_before.items():
        if not snap:
            return "fail", f"records_intact: {d} is not installed before the call"

    # held: each named build held by this process, as a process using it holds
    # it, through the very call the registry makes before a load.
    for d in setup["held"]:
        if hold(layout_dir / "unpacked" / "sha256" / parse_digest(d)) != HELD:
            return "fail", f"held: {d} could not be held"
    # A prune- case compares every file of the layout before and after.
    files_before = _layout_files(layout_dir) if req["prune"] is not None else []

    clock = _FakeClock()
    request_log.clear()
    # Every case starts as a new process would: no kept revocation outcome (the
    # cases reuse manifests across cache directories, which one process never
    # sees in use).
    reset_revocation_memo_for_tests()
    # The case's env map is in the process environment for this pair
    # (`_case_environment`), and the public options type is the layer that reads
    # it: it is given what the case's request names, and fills the rest from the
    # variables. The fixture trust, the clock and the hook are the harness's own.
    options = dataclasses.replace(
        FetchOptions(
            bases=bases,
            cache_dir=cache_dir,
            allow_unsigned=True if req["allow_unsigned"] else None,
            offline=req["offline"],
            frozen=req["frozen"],
            lock_path=lock_path if (setup.get("lock") or req.get("lock_write")) else None,
            lock_write=req["lock_write"],
            update=req["update"],
            allow_revoked=req.get("allow_revoked", False),
            require_revocation_check=req.get("require_revocation_check", False),
        )._to_options(req["platform"]),
        # Never None: that is the binding's default, its built-in directories, and
        # a case that names no system directory searches none.
        system_dirs=system_dirs,
        trusted_keys=trusted_keys,
        clock=clock,
        before_index_rename=before_index_rename,
    )
    # What the call searches is the case's directories and no other.
    searched = search_roots(options.cache_dir, options.system_dirs)
    if searched != (layout_dir, *system_dirs):
        return "fail", f"the call searches {searched}, want {(layout_dir, *system_dirs)}"
    opens = req.get("opens")
    open_warnings: list[str] = []

    mismatches: list[str] = []
    resolved = None
    generic_result = None
    listed: list[str] | None = None
    resolutions: list[Resolution] | None = None
    call_warnings: list[str] = []
    pruned: list[Superseded] | None = None
    # docs/guides/fetch-v1.md §10 "The generic-fetch convention": a case id
    # starting goldens-/fixtures- exercises fetch_signed(), not ensure() —
    # cases.schema.json has no separate shape for this, so the convention is
    # keyed on the id prefix, same as the generator itself.
    is_generic = case["id"].startswith(("goldens-", "fixtures-"))
    # The dev channel's alias step (docs/guides/fetch-v1.md §3), under the
    # case's fixture fingerprint; a null one leaves the v1 contract as it is.
    restore_alias = (
        use_own_fingerprint_for_tests(req["own_fingerprint"])
        if req["own_fingerprint"] is not None
        else None
    )
    # Whether the call raised: a case that expects a failure fails when nothing
    # did, whatever the call returned.
    raised = False
    try:
        if opens is not None:
            # The registry-open driver (docs/guides/fetch-v1.md §10): the two calls a
            # registry makes before it loads a build, resolve_installed then
            # check_installed, N times in one process; the last open is judged and
            # every open's warnings are counted. A miss is CHTYPES_ARTIFACT_MISSING.
            # An open that fails ends that open, not the loop: the last one's
            # failure is raised to be judged, and an earlier one's is not.
            failed: FetchError | TransportError | ValueError | None = None
            for _ in range(opens):
                resolved = None  # each open is judged on its own
                failed = None
                try:
                    opened = resolve_installed(Request(req["spelling"]), req["platform"], options)
                    if opened is None:
                        raise ArtifactMissingError(
                            f"no installed artifact satisfies {req['spelling']}"
                        )
                    # resolve_installed returned, so its warnings count even
                    # if the check then fails; a failed check's own are dropped.
                    open_warnings.extend(opened.warnings)
                    open_warnings.extend(check_installed(opened, options))
                    resolved = opened
                except (FetchError, TransportError, ValueError) as e:
                    failed = e
            if failed is not None:
                raise failed
        elif case["id"].startswith("resolve-build-"):
            # What a request resolves to on every platform, never a layer
            # (docs/guides/fetch-v1.md §10).
            resolutions, call_warnings = resolve(Request(req["spelling"]), options)
        elif case["id"].startswith("prune-"):
            pruned = prune(
                options,
                line=req["prune"]["line"],
                keep=req["prune"]["keep"],
                dry_run=req["prune"]["dry_run"],
            )
        elif is_generic:
            is_goldens = case["id"].startswith("goldens-")
            predicate_type = C.PREDICATE_TYPE_GOLDENS if is_goldens else C.PREDICATE_TYPE_FIXTURES
            # _ensure.fetch_signed's own docstring: `repository` is a path
            # suffix onto every base — "" for goldens (same repository as
            # the platform artifact), C.FIXTURES_REPO_SUFFIX
            # ("/sdk-fetch-fixtures") for fixtures.
            repository = "" if is_goldens else C.FIXTURES_REPO_SUFFIX
            generic_result = fetch_signed(repository, req["spelling"], predicate_type, options)
            call_warnings = list(generic_result["warnings"])
        elif case["id"].startswith("list-tags-"):
            # The listing (docs/guides/fetch-v1.md §10): what `chtypes list`
            # names as published, from the registry's tags/list.
            listed = _published_tags(options)
        elif case["id"].startswith("resolve-installed-"):
            # The cache-only seam entry (docs/guides/fetch-v1.md §10): a miss is
            # reported as CHTYPES_ARTIFACT_MISSING, the code --offline gives.
            resolved = resolve_installed(Request(req["spelling"]), req["platform"], options)
            if resolved is None:
                raise ArtifactMissingError(f"no installed artifact satisfies {req['spelling']}")
        else:
            resolved = ensure(Request(req["spelling"]), options)
    except (FetchError, TransportError) as e:
        raised = True
        # A call that raised returned no warnings, whatever the error carries.
        code = getattr(e, "code", None)
        if expect["ok"] or code != expect["code"]:
            mismatches.append(
                f"expected ok={expect['ok']} code={expect['code']!r}, got {type(e).__name__}: {e}"
            )
        # What the failed call's error text must and must not contain (a
        # retired repository's sanitized message: docs/guides/fetch-v1.md §2).
        text = str(e)
        if expect["message_contains"] is not None and expect["message_contains"] not in text:
            mismatches.append(f"the error {text!r} does not contain {expect['message_contains']!r}")
        for bad in expect["message_excludes"]:
            if bad in text:
                mismatches.append(f"the error {text!r} contains {bad!r}")
    except ValueError as e:
        raised = True
        # A client-side refusal (e.g. a bad spelling) has no `code`.
        if expect["ok"] or expect["code"] is not None:
            mismatches.append(f"unexpected ValueError: {e}")
    finally:
        if restore_alias is not None:
            restore_alias()

    if not expect["ok"] and not raised:
        if resolved is not None or generic_result is not None:
            got = "a resolved artifact"
        elif listed is not None:
            got = f"the listing {listed!r}"
        elif resolutions is not None:
            got = f"{len(resolutions)} resolution(s)"
        elif pruned is not None:
            got = f"a prune reporting {len(pruned)} build(s)"
        else:
            got = "no error"
        mismatches.append(f"{case['id']}: expected failure {expect['code']!r}, got {got}")

    if generic_result is not None and expect["ok"]:
        actual_manifest = generic_result["digests"].get("manifest")
        if expect["manifest"] is not None and actual_manifest != expect["manifest"]:
            mismatches.append(f"manifest {actual_manifest!r} != {expect['manifest']!r}")
        if expect["library_sha256"] is not None:
            actual_sha = hashlib.sha256(Path(generic_result["path"]).read_bytes()).hexdigest()
            if actual_sha != expect["library_sha256"]:
                mismatches.append(f"library_sha256 {actual_sha!r} != {expect['library_sha256']!r}")

    if resolved is not None and expect["ok"]:
        if expect["version"] is not None and resolved.version != expect["version"]:
            mismatches.append(f"version {resolved.version!r} != {expect['version']!r}")
        if expect["build"] is not None and resolved.build != expect["build"]:
            mismatches.append(f"build {resolved.build!r} != {expect['build']!r}")
        actual_manifest = resolved.digests.get("manifest")
        if expect["manifest"] is not None and actual_manifest != expect["manifest"]:
            mismatches.append(f"manifest {actual_manifest!r} != {expect['manifest']!r}")
        if expect["library_sha256"] is not None:
            # The file at the path the call returned, read now: what the
            # predicate says it holds is not what it holds.
            try:
                actual = hashlib.sha256(resolved.library_path.read_bytes()).hexdigest()
            except OSError as e:
                mismatches.append(f"library file {resolved.library_path} is unreadable: {e}")
            else:
                if actual != expect["library_sha256"]:
                    mismatches.append(f"library_sha256 {actual!r} != {expect['library_sha256']!r}")
        mismatches += _signer_mismatches(expect, resolved)

    # Warnings are judged on every outcome, against the warnings of every call
    # that returned: a call that raised returned none.
    if opens is not None:
        all_warnings = list(open_warnings)
    elif resolved is not None:
        all_warnings = list(resolved.warnings)
    else:
        all_warnings = list(call_warnings)
    for keyword in expect["warnings"]:
        if not any(keyword in w for w in all_warnings):
            mismatches.append(f"warnings: no warning contains {keyword!r}: {all_warnings}")
    warnings_max = expect.get("warnings_max")
    if warnings_max is not None and len(all_warnings) > warnings_max:
        mismatches.append(
            f"{len(all_warnings)} warnings, want at most {warnings_max}: {all_warnings}"
        )

    for stored in expect.get("stored_revocations") or []:
        path = (
            layout_dir
            / "unpacked"
            / "sha256"
            / parse_digest(stored["manifest"])
            / "revocation.json"
        )
        got = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if got != stored["bundle"]:
            mismatches.append(f"stored_revocations: {path} holds {got!r}, want {stored['bundle']}")

    for d, snap in intact_before.items():
        after = _snapshot_install(layout_dir, d)
        if after != snap:
            mismatches.append(
                f"records_intact: the install of {d} changed "
                f"({len(snap)} file(s) before, {len(after)} after)"
            )

    if expect["tags"] is not None and not mismatches and listed != expect["tags"]:
        mismatches.append(f"listed {listed!r} != {expect['tags']!r}")

    if expect["resolutions"] is not None and resolutions is not None:
        got = [
            {"platform": r.platform, "version": r.version, "build": r.build, "manifest": r.manifest}
            for r in resolutions
        ]
        if got != expect["resolutions"]:
            mismatches.append(f"resolved {got} != {expect['resolutions']}")
    if expect["prune"] is not None and pruned is not None:
        prune_mismatch = _check_prune(expect["prune"], pruned, layout_dir, files_before)
        if prune_mismatch:
            mismatches.append(prune_mismatch)

    if clock.sleeps != expect["sleeps"]:
        mismatches.append(f"sleeps {clock.sleeps} != {expect['sleeps']}")

    requests_mismatch = _check_requests(request_log, expect["requests"])
    if requests_mismatch:
        mismatches.append(requests_mismatch)
    if transport == "http":
        if http_port is None:
            raise RuntimeError("http transport with no fixture server")
        registry_mismatch = _check_registry_log(http_port, case["id"], expect["requests"])
        if registry_mismatch:
            mismatches.append(registry_mismatch)

    if expect["lock_after"] is not None:
        expected_lock_path = fixtures_root / "locks" / "expected" / f"{expect['lock_after']}.json"
        expected_doc = json.loads(expected_lock_path.read_text())
        if not lock_path.is_file():
            mismatches.append(f"lock_after: expected a lock at {lock_path}, found none")
        else:
            actual_doc = json.loads(lock_path.read_text())
            if actual_doc != expected_doc:
                mismatches.append(
                    f"lock_after: lock file does not match {expect['lock_after']}.json: "
                    f"got {actual_doc}, want {expected_doc}"
                )

    if mismatches:
        return "fail", "; ".join(mismatches)
    return "pass", ""


def test_conformance(
    corpus: _Corpus,
    fixtures_root: Path,
    cases_doc: dict,
    cases_sha256: str,
    http_server: _FixtureServer,
    tmp_path_factory,
    request_log: _RequestLog,
) -> None:
    # The v1 corpus runs under the v1 fetch contract (conftest.py): its cases
    # are that contract's specification. The ABI v2 dev channel narrows it, and
    # its own rules (r5, r6) are test_devchannel.py. The prod-v2 corpus runs
    # under the production generation-2 channel.
    restore = use_prod_v2_for_tests() if corpus.name == "prod-v2" else None
    try:
        _run_corpus(
            corpus,
            fixtures_root,
            cases_doc,
            cases_sha256,
            http_server,
            tmp_path_factory,
            request_log,
        )
    finally:
        if restore is not None:
            restore()


def _not_run_from_env(corpus: _Corpus) -> dict[str, str]:
    """The transports a run leaves out, each with its reason. `file` and `http`
    always run. `registry` is opt-in: it runs only where the corpus's own
    registry variable names a registry to run against."""
    if os.environ.get(corpus.registry_env):
        return {}
    return {"registry": f"{corpus.registry_env} is not set"}


def _expected_pairs(cases: list[dict], not_run: dict[str, str]) -> list[tuple[str, str]]:
    """Every (case id, transport) pair a run must produce one row for, in corpus
    order: each transport each case lists, less the transports left out. A
    corpus that names a pair twice is refused."""
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for case in cases:
        for transport in case["transports"]:
            pair = (case["id"], transport)
            if pair in seen:
                pytest.fail(f"cases.json names {case['id']} [{transport}] more than once")
            seen.add(pair)
            if transport not in not_run:
                pairs.append(pair)
    return pairs


def _check_rows(
    expected: list[tuple[str, str]], results: list[dict]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    """The rows a run produced against the pairs it had to produce: the pairs
    with no row, the rows for no expected pair, and the pairs with more than
    one row. All three are empty when the rows are exactly the expected pairs,
    each once."""
    counts = collections.Counter((r["id"], r["transport"]) for r in results)
    wanted = set(expected)
    missing = [pair for pair in expected if pair not in counts]
    extra = [pair for pair in counts if pair not in wanted]
    duplicated = [pair for pair, n in counts.items() if n > 1]
    return missing, extra, duplicated


def _name_pairs(pairs: list[tuple[str, str]]) -> str:
    return ", ".join(f"{case_id} [{transport}]" for case_id, transport in pairs)


def _record_row(results: list[dict], row: dict) -> None:
    """Adds one pair's row to the run's results."""
    results.append(row)


_CASE_ENV_PREFIX = "CHTYPES_"  # every variable the fetch layer and its callers read


@contextlib.contextmanager
def _case_environment(env: dict[str, str]) -> Iterator[None]:
    """One pair's process environment: what its case names, and nothing else of
    the CHTYPES_ namespace. Every such variable the process holds is unset, so
    a run does not depend on the shell it was started from, and then the case's
    `env` map is set. On the way out, whatever the pair raised, the environment
    is put back exactly as it was. The runner translates no variable into an
    option: the binding reads them.

    The process environment is one per process: pytest runs one test at a time
    in one process, so no other test runs inside a pair."""
    names = {n for n in os.environ if n.startswith(_CASE_ENV_PREFIX)} | set(env)
    before = {n: os.environ.get(n) for n in names}
    try:
        for name in names:
            os.environ.pop(name, None)
        os.environ.update(env)
        yield
    finally:
        for name in names | {n for n in os.environ if n.startswith(_CASE_ENV_PREFIX)}:
            os.environ.pop(name, None)
        os.environ.update({n: v for n, v in before.items() if v is not None})


def _run_pair(
    case: dict,
    transport: str,
    *,
    fixtures_root: Path,
    http_server: _FixtureServer,
    tmp_path_factory,
    request_log: _RequestLog,
    subroot: str,
    registry_env: str,
) -> tuple[str, str]:
    """One (case, transport) pair's verdict and detail. It never leaves a pair
    without one: anything the pair raises that the runner has no handling for
    is that pair's FAIL, named by type and message, and the run goes on to the
    next pair. pytest's own skip and fail are among them (neither is an
    `Exception`): raised from inside a pair, either would end the whole corpus
    as one skipped or failed test with no row for the pairs after it."""
    if transport == "http" and http_server.down:
        return "fail", f"the fixture server is not running: {http_server.down}"
    # The runner's own variable, read before the pair's environment replaces it.
    registry_base = os.environ.get(registry_env)
    try:
        with _case_environment(case["env"]):
            return _run_case(
                case,
                transport,
                fixtures_root=fixtures_root,
                tmp_path=tmp_path_factory.mktemp(f"{case['id']}-{transport}"),
                http_port=http_server.port,
                http_port2=http_server.port2,
                request_log=request_log,
                subroot=subroot,
                registry_base=registry_base,
            )
    except pytest.exit.Exception:
        raise
    except (Exception, SystemExit, pytest.skip.Exception, pytest.fail.Exception) as e:
        return "fail", f"the runner raised {type(e).__name__}: {e}"


def _run_corpus(
    corpus: _Corpus,
    fixtures_root: Path,
    cases_doc: dict,
    cases_sha256: str,
    http_server: _FixtureServer,
    tmp_path_factory,
    request_log: _RequestLog,
    not_run: dict[str, str] | None = None,
) -> None:
    print(f"fetch contract: {_channel.channel_name()} (corpus {corpus.name})")
    assert _channel.channel_name() == corpus.channel, (
        f"the {corpus.name} conformance cases must run under the {corpus.channel!r} contract, "
        f"not {_channel.channel_name()!r}"
    )
    # A corpus with a key this runner does not implement is refused before any
    # case runs.
    unknown = _check_known_keys(cases_doc)
    if unknown:
        pytest.fail("the corpus has keys this runner does not implement:\n" + "\n".join(unknown))
    cases = cases_doc["cases"]
    # Which pairs this run must produce a row for is settled before any runs:
    # the corpus, less the transports left out, each named here with its reason.
    if not_run is None:
        not_run = _not_run_from_env(corpus)
    expected = _expected_pairs(cases, not_run)
    per_transport = collections.Counter(transport for _, transport in expected)
    print(
        f"{corpus.name} conformance selection: {len(expected)} pair(s) to run"
        f" ({', '.join(f'{t} {n}' for t, n in sorted(per_transport.items())) or 'none'})"
    )
    for transport, reason in sorted(not_run.items()):
        left_out = [c["id"] for c in cases if transport in c["transports"]]
        print(
            f"{corpus.name} conformance selection: {transport} not run ({reason}):"
            f" {len(left_out)} pair(s): {', '.join(left_out)}"
        )

    results: list[dict] = []
    for case in cases:
        for transport in case["transports"]:
            if transport in not_run:
                continue  # named in the selection above, and not an expected pair
            verdict, detail = _run_pair(
                case,
                transport,
                fixtures_root=fixtures_root,
                http_server=http_server,
                tmp_path_factory=tmp_path_factory,
                request_log=request_log,
                subroot=corpus.subroot,
                registry_env=corpus.registry_env,
            )
            _record_row(
                results,
                {"id": case["id"], "transport": transport, "verdict": verdict, "detail": detail},
            )

    # The rows against the pairs: a run that lost a row, or grew one, fails, and
    # its report says so. A pair with no row is written as a FAIL row, so a
    # report can never be shorter than the run it stands for and read as a pass.
    missing, extra, duplicated = _check_rows(expected, results)
    report_path = os.environ.get(corpus.report_env)
    if report_path:
        no_result = [
            {
                "id": case_id,
                "transport": transport,
                "verdict": "fail",
                "detail": "no result: the run produced no row for this pair",
            }
            for case_id, transport in missing
        ]
        report = {
            "schema": 1,
            "binding": BINDING,
            "toolchain": _toolchain(),
            "cases_sha256": cases_sha256,
            "results": results + no_result,
        }
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, sort_keys=True)

    n_cases = len(cases)
    print(f"{corpus.name} conformance: {len(results)} result(s) over {n_cases} case(s)")
    failures = [r for r in results if r["verdict"] != "pass"]
    problems: list[str] = []
    if failures:
        detail = "\n".join(f"  {r['id']} ({r['transport']}): {r['detail']}" for r in failures)
        problems.append(
            f"{len(failures)}/{len(results)} {corpus.name} conformance cases failed:\n{detail}"
        )
    if missing or extra or duplicated:
        rows = [f"the rows are not the {len(expected)} expected pair(s), each once:"]
        if missing:
            rows.append(f"  missing: {_name_pairs(missing)}")
        if extra:
            rows.append(f"  extra: {_name_pairs(extra)}")
        if duplicated:
            rows.append(f"  duplicated: {_name_pairs(duplicated)}")
        problems.append("\n".join(rows))
    if not results:
        problems.append("0 cases ran — the fixtures tree is present but produced no results")
    # The run's verdict, in one line that says what the exit code says.
    counts = f"{len(expected)} expected pair(s), {len(results)} row(s)"
    if problems:
        print(
            f"{corpus.name} conformance verdict: FAIL ({counts}: {len(failures)} failed,"
            f" {len(missing)} missing, {len(extra)} extra, {len(duplicated)} duplicated)"
        )
        pytest.fail("\n".join(problems))
    print(f"{corpus.name} conformance verdict: pass ({counts})")


# ---------------------------------------------------------------------------
# The runner's own guards, planted. Each `test_plant_*` below runs the runner
# itself (`_run_corpus`, the function `test_conformance` runs) over the
# repository's own fetch-v1 corpus with one thing planted, and passes only when
# the run fails by its own named verdict. A plant that did not happen fails the
# test, and so does a run that merely aborted: neither is a caught plant. They
# need no variable set and no network: the corpus is found by path, and only a
# transport that needs no server is run.
# ---------------------------------------------------------------------------

_NOT_SELECTED = "not selected by this test"
_PLANT_MESSAGE = "planted by test_plant_unexpected_exception_is_a_fail_row"


def _repo_corpus(name: str = "fetch-v1") -> Path:
    """The repository's own corpus of that name. A copy of this package without
    the repository around it has none: the plants then skip by name, and fail
    instead where CHTYPES_REQUIRE_FIXTURES is "1" (the repository's main CI)."""
    root = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / name
    if not (root / "cases.json").is_file():
        if os.environ.get("CHTYPES_REQUIRE_FIXTURES") == "1":
            pytest.fail(f"CHTYPES_REQUIRE_FIXTURES=1 and the {name} corpus is absent: {root}")
        pytest.skip(f"the {name} corpus is absent ({root}); this plant did not run")
    return root


class _PlantedRun:
    """What one planted run did: its own failure, or how it aborted, with the
    report it wrote and the lines it printed."""

    def __init__(self) -> None:
        self.failure: str | None = None  # the run's own verdict: what pytest.fail was given
        self.aborted: BaseException | None = None  # anything else that ended the run
        self.report: dict | None = None
        self.output = ""
        self.expected: list[tuple[str, str]] = []

    def rows(self) -> list[dict]:
        assert self.report is not None, "the run wrote no report"
        return self.report["results"]

    def produced(self) -> int:
        """The row count on the run's summary line."""
        found = re.search(
            r"^v1 conformance: (\d+) result\(s\) over \d+ case\(s\)$", self.output, re.M
        )
        assert found, f"the run printed no summary line:\n{self.output}"
        return int(found.group(1))


def _planted_run(
    fixtures_root: Path,
    http_server: _FixtureServer,
    not_run: dict[str, str],
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    corpus: _Corpus = CORPORA["v1"],
) -> _PlantedRun:
    raw = (fixtures_root / "cases.json").read_bytes()
    cases_doc = json.loads(raw)
    report_path = tmp_path / "report.json"
    monkeypatch.setenv(corpus.report_env, str(report_path))
    run = _PlantedRun()
    run.expected = _expected_pairs(cases_doc["cases"], not_run)
    capsys.readouterr()
    try:
        _run_corpus(
            corpus,
            fixtures_root,
            cases_doc,
            hashlib.sha256(raw).hexdigest(),
            http_server,
            tmp_path_factory,
            request_log,
            not_run=not_run,
        )
    except pytest.fail.Exception as e:
        run.failure = str(e)
    except (Exception, SystemExit, pytest.skip.Exception) as e:
        run.aborted = e
    run.output = capsys.readouterr().out
    if report_path.is_file():
        run.report = json.loads(report_path.read_text())
    return run


def test_plant_unexpected_exception_is_a_fail_row(
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pair that raises what the runner has no handling for reads FAIL: the
    run fails, the pair's row names the exception, and the pairs after it still
    run and have their rows."""
    fixtures_root = _repo_corpus()
    real_ensure = ensure
    calls = 0
    raised: list[str] = []

    def raising_ensure(request, options):
        nonlocal calls
        calls += 1
        if calls == 2:  # not the first call: a pair before it has passed
            raised.append(_PLANT_MESSAGE)
            raise AttributeError(_PLANT_MESSAGE)
        return real_ensure(request, options)

    monkeypatch.setattr(sys.modules[__name__], "ensure", raising_ensure)
    run = _planted_run(
        fixtures_root,
        _FixtureServer(down=_NOT_SELECTED),
        {"http": _NOT_SELECTED, "registry": _NOT_SELECTED},
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )

    assert raised, f"the plant did not happen: ensure() was called {calls} time(s), never a second"
    assert run.aborted is None, (
        f"NOT CAUGHT: the run aborted on the planted exception and recorded no row: {run.aborted!r}"
    )
    assert run.failure is not None, "NOT CAUGHT: the run passed with the planted exception in it"
    rows = run.rows()
    planted = [i for i, r in enumerate(rows) if _PLANT_MESSAGE in r["detail"]]
    assert len(planted) == 1, f"{len(planted)} row(s) name the planted exception, want 1"
    row = rows[planted[0]]
    assert row["verdict"] == "fail", f"the planted pair's verdict is {row['verdict']!r}"
    assert "AttributeError" in row["detail"], f"the row does not name the type: {row['detail']!r}"
    # The run went on: every expected pair has its row, and each pair after the
    # planted one passed, as it does with nothing planted.
    assert [(r["id"], r["transport"]) for r in rows] == run.expected
    after = rows[planted[0] + 1 :]
    assert len(after) > 100, f"only {len(after)} pair(s) ran after the planted one"
    assert [r for r in after if r["verdict"] != "pass"] == []
    assert f"{row['id']} ({row['transport']}): {row['detail']}" in run.failure
    assert "v1 conformance verdict: FAIL" in run.output
    assert run.produced() == len(run.expected)


def test_plant_dropped_row_fails_the_run(
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run that loses a row fails, names the pair with no row, and cannot
    leave a shorter report that reads as a pass."""
    fixtures_root = _repo_corpus()
    dropped: list[tuple[str, str]] = []

    def dropping(results: list[dict], row: dict) -> None:
        if len(results) == 1 and not dropped:  # the second row the run produces
            dropped.append((row["id"], row["transport"]))
            return
        results.append(row)

    monkeypatch.setattr(sys.modules[__name__], "_record_row", dropping)
    run = _planted_run(
        fixtures_root,
        _FixtureServer(down=_NOT_SELECTED),
        {"http": _NOT_SELECTED, "registry": _NOT_SELECTED},
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )

    assert dropped, "the plant did not happen: no row was dropped"
    assert run.aborted is None, f"the run aborted, so the plant cannot be judged: {run.aborted!r}"
    assert run.produced() == len(run.expected) - 1, (
        f"the plant did not happen: the run produced {run.produced()} row(s) of {len(run.expected)}"
    )
    assert run.failure is not None, "NOT CAUGHT: a run that lost a row passed"
    assert f"missing: {_name_pairs(dropped)}" in run.failure, run.failure
    # The report holds the pair as a FAIL row, so it is no shorter than the run.
    of_pair = [r for r in run.rows() if (r["id"], r["transport"]) == dropped[0]]
    assert [r["verdict"] for r in of_pair] == ["fail"], of_pair
    assert of_pair[0]["detail"].startswith("no result"), of_pair[0]["detail"]
    assert sorted((r["id"], r["transport"]) for r in run.rows()) == sorted(run.expected)
    assert "v1 conformance verdict: FAIL" in run.output
    assert " 1 missing," in run.output


def test_plant_fixture_server_not_found_fails_every_http_pair(
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The corpus in a folder the fixture server cannot be found from: every
    `http` pair is a FAIL row that says so, and none is left out of the run."""
    real = _repo_corpus()
    moved = tmp_path / "elsewhere" / "fixtures" / "fetch-v1"
    moved.mkdir(parents=True)
    shutil.copyfile(real / "cases.json", moved / "cases.json")
    for entry in real.iterdir():
        if entry.name != "cases.json":
            (moved / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

    with _fixture_server(moved) as server:
        assert server.down, (
            "the plant did not happen: the fixture server started for a moved corpus"
        )
        run = _planted_run(
            moved,
            server,
            {"registry": _NOT_SELECTED},
            tmp_path,
            tmp_path_factory,
            request_log,
            monkeypatch,
            capsys,
        )

    http_pairs = [pair for pair in run.expected if pair[1] == "http"]
    assert len(http_pairs) > 100, (
        f"the plant did not happen: {len(http_pairs)} http pair(s) expected"
    )
    assert run.aborted is None, f"the run aborted, so the plant cannot be judged: {run.aborted!r}"
    assert run.failure is not None, "NOT CAUGHT: a run with no fixture server passed"
    rows = run.rows()
    assert [(r["id"], r["transport"]) for r in rows] == run.expected, "a pair was left out"
    assert run.produced() == len(run.expected)
    http_rows = [r for r in rows if r["transport"] == "http"]
    not_named = [r for r in http_rows if r["verdict"] != "fail" or server.down not in r["detail"]]
    assert not_named == [], f"{len(not_named)} http row(s) do not fail by naming the server"
    assert [r for r in rows if r["transport"] == "file" and r["verdict"] != "pass"] == []
    assert f"{len(http_rows)}/{len(rows)} v1 conformance cases failed" in run.failure
    assert "v1 conformance verdict: FAIL" in run.output


def test_plant_case_environment(
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pair runs in its case's environment and in nothing else of that
    namespace. With two stray variables in the process environment, and one
    case given a variable of its own: no pair sees a stray one, only that case's
    pair sees its variable, the strays are back when the run ends, and no
    verdict moves."""
    real = _repo_corpus()
    stray = {C.ENV_ALLOW_UNSIGNED_NAME: "1", C.ENV_TRUSTED_KEYS_NAME: "0" * 64}
    own_name, own_value = C.ENV_TOKEN_NAME, "set for one pair"
    for name, value in stray.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(own_name, raising=False)

    # The corpus's first cases as a corpus of its own, the second of them given
    # a variable; every other entry of the corpus is linked beside them.
    doc = json.loads((real / "cases.json").read_bytes())
    doc["cases"] = doc["cases"][:26]
    own_case = doc["cases"][1]["id"]
    doc["cases"][1]["env"] = {own_name: own_value}
    short = tmp_path / "short" / "fixtures" / "fetch-v1"
    short.mkdir(parents=True)
    (short / "cases.json").write_text(json.dumps(doc), encoding="utf-8")
    for entry in real.iterdir():
        if entry.name != "cases.json":
            (short / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

    saw: list[tuple[str, str, dict[str, str], str | None]] = []
    real_run_case = _run_case

    def watching(case: dict, transport: str, **kwargs) -> tuple[str, str]:
        strays = {n: os.environ[n] for n in stray if n in os.environ}
        saw.append((case["id"], transport, strays, os.environ.get(own_name)))
        return real_run_case(case, transport, **kwargs)

    monkeypatch.setattr(sys.modules[__name__], "_run_case", watching)
    run = _planted_run(
        short,
        _FixtureServer(down=_NOT_SELECTED),
        {"http": _NOT_SELECTED, "registry": _NOT_SELECTED},
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )

    # The plant happened: the strays were in the process environment around the
    # run, and the run reached pairs before and after the case with a variable.
    for name, value in stray.items():
        assert os.environ.get(name) == value, (
            f"{name} is {os.environ.get(name)!r} after the run, want {value!r}:"
            " the run did not put the environment back"
        )
    assert own_name not in os.environ, (
        f"NOT HELD: {own_name}={os.environ[own_name]!r} is still set after the run:"
        " a case's variable outlived its case"
    )
    assert run.aborted is None, f"the run aborted, so the plant cannot be judged: {run.aborted!r}"
    assert [(i, t) for i, t, _, _ in saw] == run.expected and len(saw) >= 20, (
        f"the plant did not happen: {len(saw)} pair(s) ran of {len(run.expected)} expected"
    )
    for case_id, transport, strays, own in saw:
        assert not strays, f"NOT HELD: {case_id} [{transport}] ran with {strays} in its environment"
        if case_id == own_case:
            assert own == own_value, (
                f"NOT HELD: {case_id} [{transport}] ran with {own_name}={own!r},"
                f" want the case's own {own_value!r}"
            )
        else:
            assert own is None, (
                f"NOT HELD: {case_id} [{transport}] ran with {own_name}={own!r},"
                f" which belongs to {own_case}"
            )
    assert [i for i, _, _, _ in saw].count(own_case) == 1, (
        f"the plant did not happen: no pair of {own_case} ran"
    )
    # No verdict moved: every pair has its row, and every row passes.
    assert run.failure is None, (
        f"NOT HELD: the run failed with the stray variables set: {run.failure}"
    )
    assert [(r["id"], r["transport"], r["verdict"]) for r in run.rows()] == [
        (i, t, "pass") for i, t in run.expected
    ]


def test_plant_failure_not_raised(
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A call that a case expects to fail and that returns instead reads FAIL,
    naming the case. With `resolve` planted to return no resolution where it
    would have refused, each `resolve-build-` pair that expects a failure fails
    by name, and no other verdict moves."""
    fixtures_root = _repo_corpus()
    real_resolve = resolve
    swallowed: list[str] = []

    def swallowing_resolve(request, options):
        try:
            return real_resolve(request, options)
        except (FetchError, TransportError) as e:
            swallowed.append(str(getattr(e, "code", None)))
            return [], []

    monkeypatch.setattr(sys.modules[__name__], "resolve", swallowing_resolve)
    run = _planted_run(
        fixtures_root,
        _FixtureServer(down=_NOT_SELECTED),
        {"http": _NOT_SELECTED, "registry": _NOT_SELECTED},
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )

    cases = json.loads((fixtures_root / "cases.json").read_bytes())["cases"]
    want = [
        (c["id"], "file", c["expect"]["code"])
        for c in cases
        if c["id"].startswith("resolve-build-")
        and not c["expect"]["ok"]
        and "file" in c["transports"]
    ]
    assert want, "the plant did not happen: no resolve-build- case expects a failure"
    assert swallowed == [code for _, _, code in want], (
        f"the plant did not happen: resolve refused {swallowed}, want {want}"
    )
    assert run.aborted is None, f"the run aborted, so the plant cannot be judged: {run.aborted!r}"
    assert run.failure is not None, "NOT CAUGHT: a run whose resolve did not refuse passed"
    rows = run.rows()
    assert [(r["id"], r["transport"]) for r in rows] == run.expected
    failed = [(r["id"], r["transport"]) for r in rows if r["verdict"] != "pass"]
    assert failed == [(i, t) for i, t, _ in want], (
        f"NOT CAUGHT: the rows that fail are {failed}, want {want}"
    )
    for case_id, transport, code in want:
        (row,) = [r for r in rows if (r["id"], r["transport"]) == (case_id, transport)]
        named = f"{case_id}: expected failure {code!r}, got 0 resolution(s)"
        assert named in row["detail"], f"NOT CAUGHT: {case_id} [{transport}]: {row['detail']!r}"
    assert "v1 conformance verdict: FAIL" in run.output


def test_plant_last_open_is_judged(
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A case that opens a build more than once is judged on its last open.
    Generation 2's open-warm-revoked opens a revoked build twice and expects
    the refusal. With `check_installed` planted to answer OK on the second open
    only, the case's pair fails: the first open's refusal does not stand in for
    the last open's answer."""
    case_id = "open-warm-revoked"
    real = _repo_corpus("fetch-v2")
    doc = json.loads((real / "cases.json").read_bytes())
    doc["cases"] = [c for c in doc["cases"] if c["id"] == case_id]
    assert len(doc["cases"]) == 1, f"the fetch-v2 corpus's cases named {case_id}"
    case = doc["cases"][0]
    opens = case["request"]["opens"]
    code = case["expect"]["code"]
    assert opens == 2 and not case["expect"]["ok"] and "file" in case["transports"], case
    # The one case as a corpus of its own; every other entry of the corpus is
    # linked beside it.
    short = tmp_path / "short" / "fixtures" / "fetch-v2"
    short.mkdir(parents=True)
    (short / "cases.json").write_text(json.dumps(doc), encoding="utf-8")
    for entry in real.iterdir():
        if entry.name != "cases.json":
            (short / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

    real_check = check_installed
    checks: list[str] = []  # each open's check: what it answered

    def last_check_answers_ok(opened, options):
        if len(checks) == opens - 1:
            checks.append("planted ok")
            return []
        try:
            warnings = real_check(opened, options)
        except (FetchError, TransportError) as e:
            checks.append(f"raised {getattr(e, 'code', None)}")
            raise
        checks.append("ok")
        return warnings

    monkeypatch.setattr(sys.modules[__name__], "check_installed", last_check_answers_ok)
    restore = use_prod_v2_for_tests()
    try:
        run = _planted_run(
            short,
            _FixtureServer(down=_NOT_SELECTED),
            {"http": _NOT_SELECTED, "registry": _NOT_SELECTED},
            tmp_path,
            tmp_path_factory,
            request_log,
            monkeypatch,
            capsys,
            corpus=CORPORA["prod-v2"],
        )
    finally:
        restore()

    assert checks[:1] == [f"raised {code}"], (
        f"the plant did not happen: the first open's check answered {checks}, want a {code}"
    )
    assert checks == [f"raised {code}", "planted ok"], (
        f"NOT CAUGHT: the run checked {len(checks)} of {case_id}'s {opens} opens ({checks}):"
        " a failed open ended the opens"
    )
    assert run.aborted is None, f"the run aborted, so the plant cannot be judged: {run.aborted!r}"
    assert run.failure is not None, "NOT CAUGHT: the run passed with the last open answering OK"
    rows = run.rows()
    assert [(r["id"], r["transport"]) for r in rows] == [(case_id, "file")], rows
    named = f"{case_id}: expected failure {code!r}, got a resolved artifact"
    assert rows[0]["verdict"] == "fail" and named in rows[0]["detail"], (
        f"NOT CAUGHT: the row of {case_id} [file] does not fail on its last open: {rows[0]}"
    )
    assert "prod-v2 conformance verdict: FAIL" in run.output


def test_check_rows_names_each_kind() -> None:
    """The row check on its own: a missing pair, a row for no pair and a pair
    with two rows are each named, and rows that are exactly the pairs are not."""
    expected = [("a", "file"), ("a", "http"), ("b", "file")]

    def rows(*pairs: tuple[str, str]) -> list[dict]:
        return [{"id": i, "transport": t, "verdict": "pass", "detail": ""} for i, t in pairs]

    assert _check_rows(expected, rows(*expected)) == ([], [], [])
    assert _check_rows(expected, rows(("a", "file"), ("b", "file"))) == ([("a", "http")], [], [])
    assert _check_rows(expected, rows(*expected, ("c", "file"))) == ([], [("c", "file")], [])
    assert _check_rows(expected, rows(*expected, ("b", "file"))) == ([], [], [("b", "file")])
    assert _check_rows(expected, []) == (expected, [], [])


# ---------------------------------------------------------------------------
# Plants for the request, library, key, setup and warning rules. Each builds a
# one-case corpus beside the repository's own (every entry but the edited ones
# linked), runs it once as it is and once with the plant, and passes only when
# the first run passes and the second fails with the named line.
# ---------------------------------------------------------------------------


def _one_case_corpus(
    tmp_path: Path,
    real: Path,
    case_id: str,
    *,
    name: str,
    edit_case=None,
    edit_doc=None,
    replace: dict[str, Path | str] | None = None,
) -> Path:
    """`case_id` as a corpus of its own under `tmp_path/name`. `edit_case` may
    change the case, `edit_doc` the document; `replace` maps an entry of the
    corpus folder to a path to copy over it, or to the text of a file."""
    doc = json.loads((real / "cases.json").read_bytes())
    doc["cases"] = [c for c in doc["cases"] if c["id"] == case_id]
    assert len(doc["cases"]) == 1, f"the corpus has no case {case_id}"
    if edit_case is not None:
        edit_case(doc["cases"][0])
    if edit_doc is not None:
        edit_doc(doc)
    short = tmp_path / name / "fixtures" / real.name
    short.mkdir(parents=True)
    (short / "cases.json").write_text(json.dumps(doc), encoding="utf-8")
    replace = replace or {}
    for entry in real.iterdir():
        if entry.name == "cases.json" or entry.name in replace:
            continue
        (short / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    for entry_name, content in replace.items():
        if isinstance(content, Path):
            shutil.copytree(content, short / entry_name, symlinks=True)
        else:
            (short / entry_name).write_text(content, encoding="utf-8")
    return short


def _run_one_case(
    root: Path,
    real: Path,
    case_id: str,
    transport: str,
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    corpus: _Corpus = CORPORA["v1"],
) -> tuple[_PlantedRun, str]:
    """A one-case corpus run for one transport. Returns the run and the row's
    detail ("" when the run passed)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    others = {"file", "http", "registry"} - {transport}
    not_run = {t: _NOT_SELECTED for t in others}
    restore = use_prod_v2_for_tests() if corpus.name == "prod-v2" else None
    try:
        if transport == "http":
            with _fixture_server(root, repo_root=real.parents[2]) as server:
                run = _planted_run(
                    root,
                    server,
                    not_run,
                    tmp_path,
                    tmp_path_factory,
                    request_log,
                    monkeypatch,
                    capsys,
                    corpus=corpus,
                )
        else:
            run = _planted_run(
                root,
                _FixtureServer(down=_NOT_SELECTED),
                not_run,
                tmp_path,
                tmp_path_factory,
                request_log,
                monkeypatch,
                capsys,
                corpus=corpus,
            )
    finally:
        if restore is not None:
            restore()
    assert run.aborted is None, f"the run aborted, so the plant cannot be judged: {run.aborted!r}"
    detail = "; ".join(r["detail"] for r in run.report["results"]) if run.report else ""
    return run, detail


def _planted_pair(
    case_id: str,
    transport: str,
    corpus_name: str,
    plant_case,
    want: str,
    tmp_path: Path,
    tmp_path_factory,
    request_log: _RequestLog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    replace_planted: dict[str, Path | str] | None = None,
    edit_doc_planted=None,
) -> str:
    """The case unplanted passes; with `plant_case` (and any replaced entry) it
    fails and its row contains `want`. Returns the planted row's detail."""
    corpus = CORPORA[corpus_name]
    real = _repo_corpus("fetch-v1" if corpus_name == "v1" else "fetch-v2")
    clean = _one_case_corpus(tmp_path, real, case_id, name="clean")
    run, _ = _run_one_case(
        clean,
        real,
        case_id,
        transport,
        tmp_path / "a",
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
        corpus=corpus,
    )
    assert run.failure is None, f"the unplanted {case_id} [{transport}] fails: {run.failure}"
    planted = _one_case_corpus(
        tmp_path,
        real,
        case_id,
        name="planted",
        edit_case=plant_case,
        edit_doc=edit_doc_planted,
        replace=replace_planted,
    )
    run, detail = _run_one_case(
        planted,
        real,
        case_id,
        transport,
        tmp_path / "b",
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
        corpus=corpus,
    )
    assert run.failure is not None, f"NOT CAUGHT: the planted {case_id} [{transport}] passed"
    assert want in (run.failure + detail), f"NOT CAUGHT: want {want!r} in: {run.failure}"
    return run.failure


def test_plant_redirect_not_followed(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """The case's primary route answers the manifest itself instead of the
    redirect: the call succeeds, nothing reaches the second origin, and the row
    fails naming the request that was never made."""
    case_id = "redirect-cross-origin-drops-auth"
    real = _repo_corpus()
    script = json.loads((real / "http" / f"{case_id}.json").read_text())
    script["routes"][0]["responses"] = [{"from_tree": True}]
    planted_http = tmp_path / "planted-http"
    shutil.copytree(real / "http", planted_http)
    (planted_http / f"{case_id}.json").write_text(json.dumps(script))
    _planted_pair(
        case_id,
        "http",
        "v1",
        None,
        "redirect not followed: no request logged on the second origin for "
        f"/v2/s-{case_id}/chtypes/v1/manifests/26.12",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
        replace_planted={"http": planted_http},
    )


def test_plant_library_file_tampered(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """The library file the call returned has one byte appended after the call:
    the row fails naming the digest of what the file now holds, not the
    predicate's claim."""
    seen: list[str] = []
    real_ensure = ensure

    def tampering_ensure(request, options):
        resolved = real_ensure(request, options)
        path = resolved.library_path
        path.chmod(0o644)
        with open(path, "ab") as f:
            f.write(b"x")
        seen.append(hashlib.sha256(path.read_bytes()).hexdigest())
        return resolved

    # The unplanted run is made first by _planted_pair; arm the plant for the second.
    real = _repo_corpus()
    clean = _one_case_corpus(tmp_path, real, "line-ok", name="clean")
    run, _ = _run_one_case(
        clean, real, "line-ok", "file", tmp_path / "a", tmp_path_factory, request_log,
        monkeypatch, capsys,
    )  # fmt: skip
    assert run.failure is None, f"the unplanted line-ok [file] fails: {run.failure}"
    monkeypatch.setattr(sys.modules[__name__], "ensure", tampering_ensure)
    planted = _one_case_corpus(tmp_path, real, "line-ok", name="planted")
    run, detail = _run_one_case(
        planted, real, "line-ok", "file", tmp_path / "b", tmp_path_factory, request_log,
        monkeypatch, capsys,
    )  # fmt: skip
    assert seen, "the plant did not happen: the file was not tampered with"
    assert run.failure is not None, "NOT CAUGHT: a library file that changed after the call passed"
    assert f"library_sha256 '{seen[-1]}' !=" in detail, detail


@pytest.mark.parametrize("where", ["expect", "expect.requests"])
def test_plant_unknown_key_refuses_the_corpus(
    where, tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A key the runner does not implement refuses the whole corpus before any
    case runs: the failure names it and no row is produced."""
    real = _repo_corpus()
    doc = json.loads((real / "cases.json").read_bytes())
    target = next(c for c in doc["cases"] if c["id"] == "line-ok")["expect"]
    if where == "expect.requests":
        target = target["requests"]
    target["planted_unknown"] = True
    short = tmp_path / "short" / "fixtures" / "fetch-v1"
    short.mkdir(parents=True)
    (short / "cases.json").write_text(json.dumps(doc), encoding="utf-8")
    for entry in real.iterdir():
        if entry.name != "cases.json":
            (short / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    run = _planted_run(
        short,
        _FixtureServer(down=_NOT_SELECTED),
        {"http": _NOT_SELECTED, "registry": _NOT_SELECTED},
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )
    assert run.aborted is None, f"the run aborted: {run.aborted!r}"
    assert run.failure is not None, "NOT CAUGHT: a corpus with an unknown key ran"
    assert f"cases.json: case line-ok: unknown field {where}.planted_unknown" in run.failure
    assert run.report is None, "NOT CAUGHT: rows were produced before the corpus was refused"


def test_known_keys_cover_the_corpora_and_refuse_the_rest() -> None:
    """Every key either repository corpus uses is one the runner implements,
    and a key at each level that it does not is named."""
    for name in ("fetch-v1", "fetch-v2"):
        doc = json.loads((_repo_corpus(name) / "cases.json").read_bytes())
        assert _check_known_keys(doc) == [], name
    doc = {"schema": 1, "source": {"planted": 1}, "cases": [], "extra": 1}
    assert _check_known_keys(doc) == [
        "cases.json: unknown field extra",
        "cases.json: unknown field source.planted",
    ]
    case = {
        "id": "x",
        "request": {"prune": {"planted": 1}},
        "expect": {
            "requests": {"redirects_followed": [{"planted": 1}]},
            "resolutions": [{"planted": 1}],
            "stored_revocations": [{"planted": 1}],
            "prune": {"planted": 1},
        },
        "env": {"ANY_NAME": "free"},
    }
    named = _check_known_keys({"schema": 1, "source": {}, "cases": [case]})
    assert [n.rsplit(" ", 1)[1] for n in named] == [
        "request.prune.planted",
        "expect.requests.redirects_followed.planted",
        "expect.prune.planted",
        "expect.resolutions.planted",
        "expect.stored_revocations.planted",
    ]


def test_request_patterns_are_four_forms_matched_literally() -> None:
    """The four forms match as described and nothing else parses."""
    lines = [
        "GET http://h/v2/chtypes/v1/manifests/26.8",
        "GET http://h/v2/chtypes/v1/manifests/sha256:ab",
    ]
    tag = _parse_pattern("GET .*/manifests/(?!sha256:)")
    assert tag is not None and [tag(x) for x in lines] == [True, False]
    ends = _parse_pattern("GET .*/manifests/26.8$")
    assert ends is not None and [ends(x) for x in lines] == [True, False]
    has = _parse_pattern("GET .*/manifests/26.")
    assert has is not None and [has(x) for x in lines] == [True, False]
    bare = _parse_pattern("never-contacted")
    assert bare is not None and not bare(lines[0]) and bare("GET http://never-contacted/x")
    # `.` is a literal, not a wildcard.
    dot = _parse_pattern("GET .*/manifests/26.8$")
    assert dot is not None and not dot("GET http://h/manifests/26x8")
    for bad in ("GET .*/manifests/(26", "GET .*a|b", "GET .*[a]", "", "GET x", "GET .*"):
        assert _parse_pattern(bad) is None, bad
    assert _unparseable_pattern({"none_matching": ["GET .*/manifests/(26"]}) == (
        'unparseable request pattern "GET .*/manifests/(26"'
    )


def test_plant_unparseable_request_pattern(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A none_matching pattern that is none of the four forms fails the row,
    though the call made no request at all."""

    def plant(case: dict) -> None:
        case["expect"]["requests"]["none_matching"] = ["GET .*/manifests/(26"]

    _planted_pair(
        "spelling-refused",
        "file",
        "v1",
        plant,
        'unparseable request pattern "GET .*/manifests/(26"',
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


def test_plant_unseen_file_read(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A case that expects no request, whose call reads one object through the
    file transport first, fails: file reads are counted like any request."""
    real = _repo_corpus()
    clean = _one_case_corpus(tmp_path, real, "spelling-refused", name="clean")
    run, _ = _run_one_case(
        clean, real, "spelling-refused", "file", tmp_path / "a", tmp_path_factory, request_log,
        monkeypatch, capsys,
    )  # fmt: skip
    assert run.failure is None, f"the unplanted spelling-refused [file] fails: {run.failure}"
    real_request = Request
    read: list[str] = []
    tree = json.loads((real / "cases.json").read_bytes())["cases"]
    tree_name = next(c["tree"] for c in tree if c["id"] == "spelling-refused")
    base = f"file://{real}/trees/{tree_name}/v2/chtypes/v1"

    def reading_request(spelling):
        # The spelling is refused as the request is built, before any call:
        # the read happens first.
        read.append(base)
        with contextlib.suppress(Exception):
            _http_module._fetch_file(base, "/tags/list", max_bytes=None)
        return real_request(spelling)

    monkeypatch.setattr(sys.modules[__name__], "Request", reading_request)
    planted = _one_case_corpus(tmp_path, real, "spelling-refused", name="planted")
    run, detail = _run_one_case(
        planted, real, "spelling-refused", "file", tmp_path / "b", tmp_path_factory, request_log,
        monkeypatch, capsys,
    )  # fmt: skip
    assert read, "the plant did not happen: nothing was read"
    assert run.failure is not None, "NOT CAUGHT: an unlogged file read passed"
    assert "requests.max=0 but 1 request(s) were logged" in detail, detail


def test_plant_system_dir_preinstall_error(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A system directory whose installed.json cannot be parsed fails the row,
    naming installed.json: it is no empty directory."""
    real = _repo_corpus()
    layouts = tmp_path / "planted-layouts"
    layouts.mkdir()
    for entry in (real / "layouts").iterdir():
        if entry.name != "root-order-newer":
            (layouts / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    shutil.copytree(real / "layouts" / "root-order-older", layouts / "root-order-newer")
    (layouts / "root-order-newer" / "installed.json").write_text("{")
    _planted_pair(
        "resolve-installed-root-order-system-newer",
        "file",
        "v1",
        None,
        "installed.json",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
        replace_planted={"layouts": layouts},
    )


def test_plant_installed_json_must_be_a_readable_file(tmp_path) -> None:
    """Only a missing installed.json means nothing to pre-install: a directory
    or a broken symlink in its place fails setup, naming it."""
    absent = tmp_path / "absent"
    absent.mkdir()
    _preinstall_listed(absent, "plant", ())

    as_dir = tmp_path / "as-dir"
    (as_dir / "installed.json").mkdir(parents=True)
    with pytest.raises(_SetupError, match="installed.json"):
        _preinstall_listed(as_dir, "plant", ())

    dangling = tmp_path / "dangling"
    dangling.mkdir()
    (dangling / "installed.json").symlink_to(tmp_path / "nowhere")
    with pytest.raises(_SetupError, match="installed.json"):
        _preinstall_listed(dangling, "plant", ())


def test_plant_cache_preinstall_error(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A seeded cache whose installed.json cannot be parsed fails the row."""
    real = _repo_corpus()
    layouts = tmp_path / "planted-layouts"
    layouts.mkdir()
    for entry in (real / "layouts").iterdir():
        (layouts / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    shutil.copytree(real / "layouts" / "root-order-older", layouts / "planted-bad")
    (layouts / "planted-bad" / "installed.json").write_text("{")

    def plant(case: dict) -> None:
        case["setup"]["cache"] = "planted-bad"

    detail = _planted_pair(
        "spelling-refused",
        "file",
        "v1",
        plant,
        "pre-installing cache planted-bad from installed.json failed",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
        replace_planted={"layouts": layouts},
    )
    assert "installed.json" in detail


def test_plant_retired_listing_returned(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A listing call that returns an empty list where the registry answered
    410 fails the row: a retired repository is a refusal, not an empty listing."""
    real = _repo_corpus()
    clean = _one_case_corpus(tmp_path, real, "list-tags-retired-410", name="clean")
    run, _ = _run_one_case(
        clean, real, "list-tags-retired-410", "http", tmp_path / "a", tmp_path_factory,
        request_log, monkeypatch, capsys,
    )  # fmt: skip
    assert run.failure is None, f"the unplanted list-tags-retired-410 fails: {run.failure}"
    monkeypatch.setattr(sys.modules[__name__], "_published_tags", lambda options: [])
    planted = _one_case_corpus(tmp_path, real, "list-tags-retired-410", name="planted")
    run, detail = _run_one_case(
        planted, real, "list-tags-retired-410", "http", tmp_path / "b", tmp_path_factory,
        request_log, monkeypatch, capsys,
    )  # fmt: skip
    assert run.failure is not None, "NOT CAUGHT: an empty listing passed for a retired repository"
    assert (
        "list-tags-retired-410: expected failure 'CHTYPES_SOURCE_RETIRED', got the listing []"
        in detail
    )


def test_plant_warning_expected_on_a_failure(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A warning the case expects, on a call that is expected to fail and
    returned none, is judged: the row fails."""

    def plant(case: dict) -> None:
        case["expect"]["warnings"] = ["planted-warning"]

    _planted_pair(
        "open-warm-revoked",
        "file",
        "prod-v2",
        plant,
        "warnings: no warning contains 'planted-warning'",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


@pytest.mark.parametrize("case_id", ["goldens-allow-unsigned", "fixtures-allow-unsigned"])
def test_plant_signed_fetch_warning_counted(
    case_id, tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A signed fetch's warnings are counted: a case that allows none fails on
    the warning the unsigned artifact returns."""

    def plant(case: dict) -> None:
        case["expect"]["warnings"] = []
        case["expect"]["warnings_max"] = 0

    _planted_pair(
        case_id,
        "file",
        "v1",
        plant,
        "1 warnings, want at most 0",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


def test_plant_failed_check_warnings_are_not_counted(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """The warnings a failed check carries do not count: with the check made to
    attach one to its refusal, a case that expects it still fails."""
    real_check = check_installed

    def attaching_check(opened, options):
        try:
            return real_check(opened, options)
        except (FetchError, TransportError) as e:
            e.warnings = ["planted-warning"]  # fabricated at the runner's boundary
            raise

    monkeypatch.setattr(sys.modules[__name__], "check_installed", attaching_check)

    def plant(case: dict) -> None:
        case["expect"]["warnings"] = ["planted-warning"]

    _planted_pair(
        "open-revoked-record",
        "file",
        "prod-v2",
        plant,
        "warnings: no warning contains 'planted-warning'",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


@pytest.mark.parametrize(("field", "value"), [("version", "26.8"), ("build", "20261001.183455")])
def test_plant_version_or_build_on_a_listing(
    field, value, tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A version or build expected of a call that returns neither is a corpus
    error: the row fails by saying so."""

    def plant(case: dict) -> None:
        case["expect"][field] = value

    _planted_pair(
        "list-tags-empty-repository",
        "file",
        "v1",
        plant,
        f"expect.{field} is set on a list-tags call, which returns no {field}",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


# No key's id.
_PLANTED_SIGNER = "0" * 16
# The id of the corpus's own test key, which `_signer` looks up when a test runs.
_FIXTURE_SIGNER = "the corpus's test key"


def _signer(signer: str | None, corpus_name: str) -> str | None:
    if signer != _FIXTURE_SIGNER:
        return signer
    corpus = _repo_corpus("fetch-v1" if corpus_name == "v1" else "fetch-v2")
    return corpus_trusted_keys(corpus)[0].keyid


@pytest.mark.parametrize(
    ("case_id", "corpus_name"),
    [
        ("line-ok", "v1"),
        ("no-bundle-allow-unsigned", "v1"),
        ("resolve-installed-cache-record-canonical", "v1"),
        ("open-warm-offline-zero", "prod-v2"),
    ],
)
def test_plant_signer_missing(
    case_id, corpus_name, tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A case whose call returns a build and that does not say who signed it
    fails by name, for each call that returns one: a missing member is never
    read as null."""

    def plant(case: dict) -> None:
        del case["expect"]["signed_by"]

    _planted_pair(
        case_id,
        "file",
        corpus_name,
        plant,
        "expect.signed_by is missing on a case whose call returns a build",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


@pytest.mark.parametrize(
    ("case_id", "field"),
    [("no-bundle", "signed_by"), ("list-tags-empty-repository", "record_signed_by")],
)
def test_plant_signer_where_no_build_is_returned(
    case_id, field, tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A signer on a case whose call returns no build could never be judged."""

    def plant(case: dict) -> None:
        case["expect"][field] = None

    _planted_pair(
        case_id,
        "file",
        "v1",
        plant,
        f"expect.{field} is set on a case whose call returns no build",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


@pytest.mark.parametrize(
    ("case_id", "corpus_name", "signer", "got"),
    [
        ("line-ok", "v1", _PLANTED_SIGNER, _FIXTURE_SIGNER),
        ("line-ok", "v1", None, _FIXTURE_SIGNER),
        ("resolve-installed-cache-record-canonical", "v1", None, _FIXTURE_SIGNER),
        ("open-warm-offline-zero", "prod-v2", None, _FIXTURE_SIGNER),
        ("no-bundle-allow-unsigned", "v1", _FIXTURE_SIGNER, None),
    ],
)
def test_plant_wrong_signer(
    case_id,
    corpus_name,
    signer,
    got,
    tmp_path,
    tmp_path_factory,
    request_log,
    monkeypatch,
    capsys,
) -> None:
    """The signer a call returns with a build is judged, and null and a key id
    are never taken for each other."""
    signer, got = _signer(signer, corpus_name), _signer(got, corpus_name)

    def plant(case: dict) -> None:
        case["expect"]["signed_by"] = signer

    _planted_pair(
        case_id,
        "file",
        corpus_name,
        plant,
        f"the returned build's signed_by = {_signer_text(got)}, want {_signer_text(signer)}",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


@pytest.mark.parametrize(("case_id", "corpus_name"), [("line-ok", "v1"), ("line-ok", "prod-v2")])
def test_plant_corpus_key(
    case_id, corpus_name, tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """The key a case trusts is the corpus's own: the same bundles in a corpus
    whose test key is another key are refused."""
    real = _repo_corpus("fetch-v1" if corpus_name == "v1" else "fetch-v2")
    _planted_pair(
        case_id,
        "file",
        corpus_name,
        lambda case: None,
        "ArtifactUntrustedError",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
        replace_planted={"test-key": real / "other-key"},
    )


def test_plant_returned_signer_none(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """A build no trusted signature covers names the empty string: a call that
    returns None for it fails."""
    real_ensure = ensure
    returned: list[str | None] = []

    def none_for_empty(request, options):
        resolved = real_ensure(request, options)
        returned.append(resolved.signed_by)
        return dataclasses.replace(resolved, signed_by=None)

    monkeypatch.setattr(sys.modules[__name__], "ensure", none_for_empty)
    case_id = "no-bundle-allow-unsigned"
    real = _repo_corpus("fetch-v1")
    run, detail = _run_one_case(
        _one_case_corpus(tmp_path, real, case_id, name="planted"), real, case_id, "file",
        tmp_path / "a", tmp_path_factory, request_log, monkeypatch, capsys, corpus=CORPORA["v1"],
    )  # fmt: skip
    assert returned == [""], "the plant did not happen: the call returned no unsigned build"
    assert run.failure is not None, "NOT CAUGHT: a returned signed_by of None passed"
    assert "the returned build's signed_by = None, want null" in run.failure + detail


@pytest.mark.parametrize(
    ("case_id", "signer", "got"),
    [
        ("line-ok", _PLANTED_SIGNER, _FIXTURE_SIGNER),
        ("line-ok", None, _FIXTURE_SIGNER),
        ("no-bundle-allow-unsigned", _PLANTED_SIGNER, None),
    ],
)
def test_plant_wrong_record_signer(
    case_id, signer, got, tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """The record on disk is judged beside what the call returned."""
    got = _signer(got, "v1")

    def plant(case: dict) -> None:
        case["expect"]["record_signed_by"] = signer

    _planted_pair(
        case_id,
        "file",
        "v1",
        plant,
        f"the record's signed_by = {_signer_text(got)}, want {_signer_text(signer)}",
        tmp_path,
        tmp_path_factory,
        request_log,
        monkeypatch,
        capsys,
    )


def test_plant_failed_opens_resolve_warnings_are_counted(
    tmp_path, tmp_path_factory, request_log, monkeypatch, capsys
) -> None:
    """The warnings of a resolve_installed that returned count even when the
    same open's check then refuses: a case that expects one passes."""
    real_resolve = resolve_installed
    fabricated = "fabricated-resolve-warning"

    def warning_resolve(request, platform, options):
        opened = real_resolve(request, platform, options)
        if opened is not None:
            opened = dataclasses.replace(opened, warnings=(*opened.warnings, fabricated))
        return opened

    monkeypatch.setattr(sys.modules[__name__], "resolve_installed", warning_resolve)
    case_id = "open-revoked-record"
    real = _repo_corpus("fetch-v2")
    root = _one_case_corpus(
        tmp_path,
        real,
        case_id,
        name="counted",
        edit_case=lambda c: c["expect"].__setitem__("warnings", [fabricated]),
    )
    run, detail = _run_one_case(
        root, real, case_id, "file", tmp_path / "a", tmp_path_factory, request_log,
        monkeypatch, capsys, corpus=CORPORA["prod-v2"],
    )  # fmt: skip
    assert run.failure is None, (
        f"a failed open's resolve_installed warning was not counted: {run.failure}"
    )
