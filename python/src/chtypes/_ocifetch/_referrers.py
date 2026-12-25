"""Referrer discovery: the referrers API, with the `sha256-<hex>` tag-schema
fallback (layout-v2 spec §7.2, §10 A4).

Both the API and the fallback are implemented, since our own host serves
the referrers API (with `artifactType` filtering) while a mirror may offer
only the fallback tag. Filtering by `artifactType` is always done here too,
never trusted to the server alone (PLAN §3.2 "Client rules this forces").

**Relayed from the delivery side (2026-10-01):** a referrers-API answer that,
after our own `artifactType` filter, has NO matching entries is not
authoritative proof that nothing is attached — a just-pushed manifest can
read back with an empty (or not-yet-matching) list for a short window before
the host's own indexing catches up. (The host serves an empty referrers list
`no-store`, so this is not a caching artifact to wait out; it is a brief
propagation gap on the write side.) `discover_referrers` therefore always
also tries the fallback tag when the API's own answer is empty, not only
when the API call itself fails. A manifest can carry several referrers of
the same `artifactType` at once (a key rotation adds a second bundle); the
caller tries each until one verifies (`_ensure.py`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import quote

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._checked import Address, is_digest
from chtypes._ocifetch._errors import ArtifactCorruptError
from chtypes._ocifetch._http import (
    CallEndedError,
    FetchPolicy,
    HttpResponse,
    NotFoundHttpError,
    RefusedHttpError,
    RetryPolicy,
    TransportError,
    UnreachableHttpError,
    fetch_from_base,
    json_object,
    over_bases,
    unresolved_among,
)
from chtypes._ocifetch._oci import Descriptor, descriptor_of, parse_digest

__all__ = ["ReferrerListing", "discover_referrers", "read_listing"]


def _entries(resp: HttpResponse) -> list[Descriptor]:
    """What a referrers listing lists. Raises `ArtifactCorruptError` for a body that
    is none, a repeated key anywhere in it included."""
    doc = json_object(resp.body, "a referrers listing")
    manifests = doc.get("manifests")
    if manifests is not None and not isinstance(manifests, list):
        raise ArtifactCorruptError("its manifests are not an array")
    if not all(isinstance(m, dict) for m in manifests or []):
        raise ArtifactCorruptError("one of its entries is not an object")
    return [descriptor_of(m) for m in manifests or []]


def _listed(
    bases, path: str, *, accept, query: str | None, policy: FetchPolicy, retry: RetryPolicy
) -> list[Descriptor]:
    """The entries of the first listing at `path`, in the bases' order. A 404 and a
    body that is no listing go on to the next base, and when that is what the last
    one gave there are none; any other failure of the last base is raised, and a
    401, a 403 or what ends the call at once."""
    entries: list[Descriptor] | None = None
    failures: list[TransportError | None] = [None] * len(bases)
    final: TransportError | None = None

    def ask(i: int, base: Address | str) -> TransportError | None:
        nonlocal entries, final
        try:
            resp = fetch_from_base(
                base,
                path,
                accept=accept,
                max_bytes=C.MANIFEST_MAX_BYTES,
                policy=policy,
                retry=retry,
                query=query,
            )
            entries = _entries(resp)
            return None
        except ArtifactCorruptError:
            failures[i] = NotFoundHttpError(f"{path} is no referrers listing")
        except (NotFoundHttpError, UnreachableHttpError) as exc:
            failures[i] = exc
        except TransportError as exc:
            final = exc
        return None if final is not None else failures[i]

    over_bases(bases, ask, policy=policy, retry=retry)
    if final is not None:
        raise final
    failure = unresolved_among(failures) or (failures[-1] if failures else None)
    if entries is None:
        if failure is None or isinstance(failure, NotFoundHttpError):
            return []
        raise UnreachableHttpError(
            f"{path}: unreachable on every configured base ({failure})", kind=failure.kind
        )
    if len(entries) > C.MAX_REFERRERS:
        raise ArtifactCorruptError(
            f"a referrers listing of {len(entries)} entries exceeds the {C.MAX_REFERRERS} this "
            f"fetcher accepts"
        )
    return entries


def _referrers_api(
    bases, subject_digest: str, artifact_type: str, *, policy: FetchPolicy, retry: RetryPolicy
) -> list[Descriptor]:
    return _listed(
        bases,
        f"/referrers/{subject_digest}",
        accept=(C.MEDIA_TYPE_INDEX,),
        # Never sent to a `file://` base (PLAN §3.2); server-side
        # filtering here is a convenience on top of our own client-side
        # filter below, never something a fixture tree must honor.
        # Percent-encoded: a raw `+` (in `...bundle.v0.3+json`) is a
        # space to the real host, which then filters everything out.
        query="artifactType=" + quote(artifact_type, safe=""),
        policy=policy,
        retry=retry,
    )


def _fallback_path(subject_digest: str) -> str:
    # layout-v2 spec §7.2 / §10 A4: the tag-schema fallback, `sha256-<hex>`,
    # for a mirror (or edge cache) that does not serve the referrers API.
    return f"/manifests/sha256-{parse_digest(subject_digest)}"


# A `GET …/manifests/<ref>` is always sent with both media types in Accept, by tag
# and by digest: our host ignores it, but a mirror may not.
_FALLBACK_ACCEPT = (C.MEDIA_TYPE_INDEX, C.MEDIA_TYPE_MANIFEST)


def _fallback_tag(
    bases, subject_digest: str, *, policy: FetchPolicy, retry: RetryPolicy
) -> list[Descriptor]:
    return _listed(
        bases,
        _fallback_path(subject_digest),
        accept=_FALLBACK_ACCEPT,
        query=None,
        policy=policy,
        retry=retry,
    )


def discover_referrers(
    bases,
    subject_digest: str,
    artifact_type: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> list[Descriptor]:
    """Every referrer of `subject_digest` whose `artifactType` equals
    `artifact_type`, from the referrers API, the fallback tag, or both.

    Always filters by `artifactType` itself (never trusts the server's own
    filter alone), and always tries the fallback when the API's own answer
    — after that filter — is empty, per the module docstring above: an
    empty or not-yet-matching referrers response is not distinguishable from
    "nothing was ever attached" during a brief post-push propagation window,
    so refusing on the API's word alone would manufacture a false UNTRUSTED.
    """
    api_descriptors = _referrers_api(
        bases, subject_digest, artifact_type, policy=policy, retry=retry
    )
    matching = [d for d in api_descriptors if d.artifact_type == artifact_type]
    if matching:
        return matching
    fallback_descriptors = _fallback_tag(bases, subject_digest, policy=policy, retry=retry)
    return [d for d in fallback_descriptors if d.artifact_type == artifact_type]


@dataclass
class ReferrerListing:
    """One platform manifest's referrers listing: the first answer that names a
    signature referrer (the referrers API on every base in order, then the fallback
    tag on every base), its signature and revocation referrers, and, when no answer
    named a signature, the failure that kept a base from answering (None when every
    base answered 404 or a listing without one): the first that asking again would
    not change, a 401 or a 403 above all, else the last.

    `skipped` has the bases that gave no listing before the one that did, `decided`, in
    the order they were asked, and `failure` is then theirs. The base that decided is
    among them when its referrers API failed and its fallback tag answered. A 404, or a
    listing that names no signature, is an answer. When no listing names a signature,
    `decided` is empty and `skipped` has every base that gave none.

    `unread` is the failure of the first of the two lookups, the referrers API and
    the fallback tag, that no base answered with a listing or a 404. A 404 for the
    tag says only that there is no tag, never what the API would have listed.

    `refused` ends the text that says that no signature verified, when a base
    answered a request for the listing 401 or 403: the first one's URL and status."""

    found: bool = False
    signatures: list[Descriptor] = field(default_factory=list)
    revocations: list[Descriptor] = field(default_factory=list)
    failure: TransportError | None = None
    unread: TransportError | None = None
    refused: str = ""
    skipped: list[Address | str] = field(default_factory=list, repr=False)
    decided: Address | str = field(default="", repr=False)


def _names_a_signature(entry: Descriptor) -> bool:
    """Whether a listing's entry can be read as a signature: the signature's
    `artifactType` and a sha256 digest. The signature behind it is not asked for."""
    return entry.artifact_type == C.MEDIA_TYPE_BUNDLE and is_digest(entry.digest)


def _temporary(failure: TransportError | None) -> bool:
    return failure is None or isinstance(failure, UnreachableHttpError)


def _listing_index(
    bases,
    path: str,
    accept,
    listing: ReferrerListing,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> list[Descriptor] | None:
    """The entries of the first listing at `path` that names a signature referrer.
    Any other answer goes on to the next base, a listing without one included: a
    mirror that has the build but not its signature says nothing about the bases
    after it. None when no base has such a listing. `listing` records the failures
    (`ReferrerListing`). What ends the call is raised."""
    found: list[Descriptor] | None = None
    ended: CallEndedError | None = None
    answered = False  # by a 404, or by a listing that names no signature
    failures: list[TransportError | None] = [None] * len(bases)
    asked = len(bases)  # how many bases come before the one that decides
    no_signature = NotFoundHttpError(f"{path} lists no signature")

    def ask(i: int, base: Address | str) -> TransportError | None:
        nonlocal found, ended, answered, asked
        failures[i] = None
        try:
            resp = fetch_from_base(
                base,
                path,
                accept=accept,
                max_bytes=C.MANIFEST_MAX_BYTES,
                policy=policy,
                retry=retry,
            )
            entries = _entries(resp)
        except CallEndedError as exc:
            ended = exc
            return None
        except NotFoundHttpError as exc:
            answered = True
            return exc
        except TransportError as exc:
            if isinstance(exc, RefusedHttpError) and not listing.refused:
                listing.refused = f"; the signature listing at {exc.url} answered {exc.status}"
            failures[i] = exc
            return exc
        except ArtifactCorruptError as exc:
            failures[i] = UnreachableHttpError(
                f"{resp.url} is not a referrers listing: {exc}", retryable=False
            )
            return failures[i]
        if any(_names_a_signature(d) for d in entries):
            found, asked = entries, i
            listing.decided = base
            return None
        answered = True
        return no_signature

    over_bases(bases, ask, policy=policy, retry=retry)
    if ended is not None:
        raise ended
    failures = failures[:asked]
    for base, failed in zip(bases, failures, strict=False):
        if failed is not None and base not in listing.skipped:
            listing.skipped.append(base)
    failure: TransportError | None = None
    for failed in failures:
        if failed is not None and _temporary(failure):
            failure = failed
    failure = unresolved_among(failures) or failure
    if failure is not None and _temporary(listing.failure):
        listing.failure = failure
    if found is not None:
        return found
    if not answered and listing.unread is None:
        listing.unread = failure
    return None


def read_listing(
    bases,
    subject_digest: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> ReferrerListing:
    """`subject_digest`'s listing exactly as the signature lookup reads it
    (docs/guides/fetch-v1.md §4): the referrers API, unfiltered (this filters by
    `artifactType` itself), on the bases in order; then, when no base's API names a
    signature referrer, the `sha256-<hex>` fallback tag on the bases in order. The
    first listing that names a signature referrer is the one read; its signature
    and revocation referrers are capped at `MAX_REFERRERS` each. A retry policy of
    one attempt makes the installed-build check's budget. Raises only what ends the
    call, `CallEndedError`: a 410, and what this package does not read from."""
    listing = ReferrerListing()
    for path, accept in (
        # The referrers API is not a manifests/<ref> GET, so it sends no Accept.
        (f"/referrers/{subject_digest}", None),
        (_fallback_path(subject_digest), _FALLBACK_ACCEPT),
    ):
        entries = _listing_index(bases, path, accept, listing, policy=policy, retry=retry)
        if entries is None:
            continue
        listing.found = True
        listing.signatures = [d for d in entries if d.artifact_type == C.MEDIA_TYPE_BUNDLE][
            : C.MAX_REFERRERS
        ]
        listing.revocations = [d for d in entries if d.artifact_type == C.REVOCATION_ARTIFACT_TYPE][
            : C.MAX_REFERRERS
        ]
        return listing
    return listing
