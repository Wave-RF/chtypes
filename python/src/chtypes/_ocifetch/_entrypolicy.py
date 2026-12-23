"""When an installed build may be used (docs/guides/fetch-v1.md §9).

An installed entry is judged by the trust policy of the call that wants it, never
by the one that installed it. For one call and one record the entry is TRUSTED
when the record's `signed_by` names a key in that call's own trust list, and
UNTRUSTED otherwise: no signer and an unknown signer are the same case.

* A trusted entry is served.
* An untrusted one is served only to a call that allows unsigned builds, and then
  it reports no signer and no bundle, with one warning.
* For any other call it is passed over. When nothing else answers, the refusal
  (`PassedOver.error`) says what was not used.

Trust also decides what may stay in place of what: the newer-build rule, `prune`
and the install step all ask `EntryPolicy.at_least_as_trusted`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from chtypes._ocifetch._dsse import TrustedKey
from chtypes._ocifetch._errors import ArtifactUntrustedError

__all__ = ["EntryNotUsedError", "EntryPolicy", "PassedOver"]


class EntryNotUsedError(ArtifactUntrustedError):
    """Only entries this call may not use would have answered the request. A caller
    that may fetch treats it as a miss, and one that answers for several requests
    or platforms as an absent one."""


@dataclass(frozen=True)
class EntryPolicy:
    """One call's answer to "may this entry be used?": the key ids of its trust
    list, and whether it allows unsigned builds."""

    keyids: frozenset[str]
    allow_unsigned: bool = False

    @classmethod
    def of(cls, trusted_keys: Iterable[TrustedKey], allow_unsigned: bool) -> EntryPolicy:
        return cls(frozenset(key.keyid for key in trusted_keys), allow_unsigned)

    def trusts(self, signed_by: str | None) -> bool:
        """Whether a record naming `signed_by` is trusted under this call."""
        return bool(signed_by) and signed_by in self.keyids

    def serves(self, signed_by: str | None) -> bool:
        """Whether this call may use an entry whose record names `signed_by`."""
        return self.allow_unsigned or self.trusts(signed_by)

    def at_least_as_trusted(self, signed_by: str | None, other: str | None) -> bool:
        """Whether a build whose record names `signed_by` is at least as trusted
        under this call as one whose record names `other`: the first is trusted,
        or the second is not."""
        return self.trusts(signed_by) or not self.trusts(other)


@dataclass
class PassedOver:
    """The installed entries that would have answered a request and were not used,
    by why: no signer, or a signer the call does not trust."""

    unsigned: bool = False
    unknown_signer: bool = False

    def add(self, signed_by: str | None) -> None:
        if signed_by:
            self.unknown_signer = True
        else:
            self.unsigned = True

    def __bool__(self) -> bool:
        return self.unsigned or self.unknown_signer

    def detail(self) -> str:
        if self.unsigned and self.unknown_signer:
            return (
                "an entry installed without a signature and an entry whose signer this call "
                "does not trust were not used"
            )
        if self.unknown_signer:
            return "an entry whose signer this call does not trust was not used"
        return "an entry installed without a signature was not used"

    def error(self, request: str, platform: str) -> EntryNotUsedError:
        """The refusal of a request only these entries would have answered."""
        return EntryNotUsedError(
            f"chtypes: {self.detail()}, and no other installed artifact satisfies "
            f"{request} for {platform}"
        )
