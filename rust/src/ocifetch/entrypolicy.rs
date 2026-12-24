//! Which installed entries a call may use (docs/guides/fetch-v1.md).
//!
//! An installed entry's record names the key that verified it when it was
//! installed. Another call may have a different trust list, or may have
//! installed the entry with allow-unsigned, so a record is used only under the
//! trust list of the call that reads it. An entry is **trusted** when its
//! `signed_by` names a key of that call's own list, and **untrusted**
//! otherwise: no signer and a signer this call does not trust are one case.
//!
//! [`EntryPolicy`] is the one place that decides it. Every lookup, the
//! kept-newer rule, the install step and `prune` ask it, so none of them can
//! answer differently from the others.

use super::dsse::TrustedKey;
use super::ensure::{Resolved, WARN_UNSIGNED_LOCKED, WARN_UNSIGNED_REFERRER};
use super::error::{Error, Result};
use super::layout::VerifiedRecord;

/// One call's trust list and its allow-unsigned setting.
#[derive(Clone, Copy)]
pub struct EntryPolicy<'a> {
    /// The call's own resolved trust list.
    pub trust: &'a [TrustedKey],
    /// The option or its variable, where the contract honors them.
    pub allow_unsigned: bool,
}

impl EntryPolicy<'_> {
    /// Whether `signed_by` names a key this call trusts.
    pub fn trusts(self, signed_by: &str) -> bool {
        !signed_by.is_empty() && self.trust.iter().any(|k| k.keyid == signed_by)
    }

    /// Whether this call may use an entry signed by `signed_by`: a trusted one
    /// always, any other only with allow-unsigned.
    pub fn serves(self, signed_by: &str) -> bool {
        self.allow_unsigned || self.trusts(signed_by)
    }

    /// Whether an existing entry stays when this call is about to install the
    /// same manifest: only if it is at least as trusted as what would replace
    /// it.
    pub fn keeps(self, existing: &VerifiedRecord, incoming_trusted: bool) -> bool {
        !incoming_trusted || self.trusts(&existing.signed_by)
    }

    /// `resolved`, read from an installed entry, as this call may return it. A
    /// trusted entry is returned unchanged. An untrusted one is refused, or
    /// with allow-unsigned returned as an unsigned build: no signer and no
    /// bundle, whatever its record names, and [`WARN_UNSIGNED_REFERRER`] once.
    /// A call that already says the locked bundle is unsigned
    /// ([`WARN_UNSIGNED_LOCKED`]) does not say it twice.
    pub fn admit(self, mut resolved: Resolved) -> Result<Resolved> {
        if self.trusts(&resolved.signed_by) {
            return Ok(resolved);
        }
        if !self.allow_unsigned {
            let mut passed = PassedOver::default();
            passed.note(&resolved.signed_by);
            return Err(passed.refusal(&resolved.request, &resolved.platform));
        }
        resolved.signed_by.clear();
        resolved.digests.bundle = None;
        resolved.digests.bundle_manifest = None;
        if !resolved
            .warnings
            .iter()
            .any(|w| w == WARN_UNSIGNED_REFERRER || w == WARN_UNSIGNED_LOCKED)
        {
            resolved.warnings.push(WARN_UNSIGNED_REFERRER.to_string());
        }
        Ok(resolved)
    }
}

/// The installed entries a lookup would have answered with, had this call
/// trusted them: at least one with no signer, at least one whose signer this
/// call does not trust, or both.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PassedOver {
    /// An entry installed without a signature.
    pub unsigned: bool,
    /// An entry whose signer this call does not trust.
    pub untrusted: bool,
}

impl PassedOver {
    /// Note one entry that was not used.
    pub fn note(&mut self, signed_by: &str) {
        if signed_by.is_empty() {
            self.unsigned = true;
        } else {
            self.untrusted = true;
        }
    }

    /// Whether any entry was passed over.
    pub fn any(self) -> bool {
        self.unsigned || self.untrusted
    }

    /// The refusal of a request only passed-over entries could have answered:
    /// `CHTYPES_ARTIFACT_UNTRUSTED`, with the text all four bindings share.
    pub fn refusal(self, request: &str, platform: &str) -> Error {
        let what = match (self.unsigned, self.untrusted) {
            (true, true) => {
                "an entry installed without a signature and an entry whose signer this call does not trust were not used"
            }
            (true, false) => "an entry installed without a signature was not used",
            _ => "an entry whose signer this call does not trust was not used",
        };
        Error::ArtifactUntrusted(format!(
            "{what}, and no other installed artifact satisfies {request} for {platform}"
        ))
    }
}

// This module's unit tests, under tests/unit/ outside the published crate.
#[cfg(test)]
#[path = "../../tests/unit/entrypolicy_tests.rs"]
mod tests;
