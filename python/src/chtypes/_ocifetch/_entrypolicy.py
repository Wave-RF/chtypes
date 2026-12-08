"""An installed entry and the trust policy of the call that wants it
(docs/guides/fetch-v1.md section 1, "The cache").

An entry is served to a call only if that call's own trust list holds the
signer its record names, or the call allows unsigned artifacts, which carries
the unsigned warning every time. A record that names no signer and a record
that names a signer the call does not trust are one case.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._errors import ArtifactUntrustedError

# How a call's trust policy stands toward one installed entry.
TRUSTED = "trusted"  # the record names a signer in the call's trust list
UNVERIFIED = "unverified"  # it does not, and the call allows unsigned artifacts
REFUSED = "refused"  # it does not, and the call does not allow them


@dataclass(frozen=True)
class EntryPolicy:
    """One call's trust policy over installed entries."""

    trusted_keyids: frozenset[str]
    allow_unsigned: bool

    def standing(self, signed_by: str | None) -> str:
        """Judges an entry whose record names `signed_by` (None or "" for no signer)."""
        if signed_by and signed_by in self.trusted_keyids:
            return TRUSTED
        return UNVERIFIED if self.allow_unsigned else REFUSED

    def serves(self, signed_by: str | None) -> bool:
        return self.standing(signed_by) != REFUSED


def with_unsigned_warning(warnings: Sequence[str]) -> tuple[str, ...]:
    """`warnings` with the unsigned warning in it exactly once."""
    if C.WARNING_UNSIGNED in warnings:
        return tuple(warnings)
    return (*warnings, C.WARNING_UNSIGNED)


@dataclass
class PassedOver:
    """Which kinds of installed entry a call's policy refused while the call
    looked for its answer."""

    unsigned: bool = False  # an entry whose record names no signer
    untrusted: bool = False  # an entry whose record names a signer the call does not trust

    def note(self, signed_by: str | None) -> None:
        if signed_by:
            self.untrusted = True
        else:
            self.unsigned = True

    def __bool__(self) -> bool:
        return self.unsigned or self.untrusted

    def detail(self) -> str:
        """Says which kind of entry was not used."""
        if self.unsigned and self.untrusted:
            return (
                "an entry installed without a signature and an entry whose signer "
                "this call does not trust were not used"
            )
        if self.unsigned:
            return "an entry installed without a signature was not used"
        return "an entry whose signer this call does not trust was not used"

    def error(self, request: str, platform: str) -> ArtifactUntrustedError:
        """The CHTYPES_ARTIFACT_UNTRUSTED a call answers with when the only
        installed entries that satisfy it are ones its policy refused."""
        return _not_used(
            f"chtypes: {self.detail()}, and no other installed artifact satisfies "
            f"{request} for {platform}"
        )


def _not_used(message: str) -> ArtifactUntrustedError:
    err = ArtifactUntrustedError(message)
    err.entry_not_used = True  # type: ignore[attr-defined]
    return err


def refused_entry_error(signed_by: str | None, where: object) -> ArtifactUntrustedError:
    """check_installed's refusal of the one entry at `where`."""
    over = PassedOver()
    over.note(signed_by)
    return _not_used(f"chtypes: {over.detail()}: {where}")


def entry_not_used(err: BaseException) -> bool:
    """Whether `err` is the CHTYPES_ARTIFACT_UNTRUSTED of a cache-only lookup
    that passed over an installed entry: one installed without a signature, or
    one whose signer the call does not trust. A fetch may still answer such a
    request."""
    return isinstance(err, ArtifactUntrustedError) and getattr(err, "entry_not_used", False)
