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

use super::constants;
use super::ensure::Resolved;
use super::error::{Error, Result};
use super::layout::VerifiedRecord;
use super::trust::TrustedKey;

/// One call's trust list and its allow-unsigned setting.
#[derive(Clone, Copy)]
pub struct EntryPolicy<'a> {
    /// The call's own resolved trust list.
    pub trust: &'a [TrustedKey],
    /// The option, where the contract honors it.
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

    /// Refuses an entry signed by `signed_by` that this call may not use.
    pub fn check(self, signed_by: &str, request: &str, platform: &str) -> Result<()> {
        if self.serves(signed_by) {
            return Ok(());
        }
        let mut passed = PassedOver::default();
        passed.note(signed_by);
        Err(passed.refusal(request, platform))
    }

    /// Whether an existing entry stays when this call is about to install
    /// `manifest` in its place: only if its record is that manifest's, and it is
    /// at least as trusted as what would replace it.
    pub fn keeps(self, existing: &VerifiedRecord, manifest: &str, incoming_trusted: bool) -> bool {
        existing.manifest_digest == manifest
            && self.as_trusted(&existing.signed_by, incoming_trusted)
    }

    /// Whether an entry signed by `signed_by` is at least as trusted as another.
    pub fn as_trusted(self, signed_by: &str, other_trusted: bool) -> bool {
        !other_trusted || self.trusts(signed_by)
    }

    /// Whether this call may use `record` as the entry of `manifest`.
    pub fn answers(self, record: &VerifiedRecord, manifest: &str) -> bool {
        record.manifest_digest == manifest && self.serves(&record.signed_by)
    }

    /// `resolved`, read from an installed entry, as this call may return it. A
    /// trusted entry is returned unchanged. An untrusted one is refused, or
    /// with allow-unsigned returned as an unsigned build: no signer and no
    /// bundle, whatever its record names, and
    /// [`constants::TEXT_WARNING_UNSIGNED`] once.
    pub fn admit(self, mut resolved: Resolved) -> Result<Resolved> {
        if self.trusts(&resolved.signed_by) {
            return Ok(resolved);
        }
        self.check(&resolved.signed_by, &resolved.request, &resolved.platform)?;
        resolved.signed_by.clear();
        resolved.digests.bundle = None;
        resolved.digests.bundle_manifest = None;
        let warning = constants::TEXT_WARNING_UNSIGNED;
        if !resolved.warnings.iter().any(|w| w == warning) {
            resolved.warnings.push(warning.to_string());
        }
        Ok(resolved)
    }

    /// The warning of a build used unsigned, when the entry `resolved` names is
    /// not trusted now and `resolved` says nothing of it yet.
    pub fn unsigned_warning(self, resolved: &Resolved, trusted_now: bool) -> Vec<String> {
        let warning = constants::TEXT_WARNING_UNSIGNED;
        let said = resolved.warnings.iter().any(|w| w.starts_with(warning));
        if trusted_now || said {
            return Vec::new();
        }
        vec![warning.to_string()]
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
    /// `CHTYPES_ARTIFACT_UNTRUSTED`, with the text all four bindings share. The
    /// request goes in last, so nothing in it is read as a slot.
    pub fn refusal(self, request: &str, platform: &str) -> Error {
        let entry = match (self.unsigned, self.untrusted) {
            (true, true) => constants::TEXT_ENTRY_BOTH_SIGNERS,
            (true, false) => constants::TEXT_ENTRY_NO_SIGNER,
            _ => constants::TEXT_ENTRY_UNKNOWN_SIGNER,
        };
        Error::ArtifactUntrusted(
            constants::TEXT_ENTRY_NOT_USED
                .replace("{entry}", entry)
                .replace("{platform}", platform)
                .replace("{request}", request),
        )
    }
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/entrypolicy_tests.rs"]
    mod tests;
}
