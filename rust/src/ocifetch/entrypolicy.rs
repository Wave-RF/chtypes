//! An installed entry and the trust policy of the call that wants it
//! (docs/guides/fetch-v1.md §1, "The cache").
//!
//! An entry is served to a call only if that call's own trust list holds the
//! signer its record names, or the call allows unsigned artifacts, which
//! carries the unsigned warning every time. A record that names no signer and
//! a record that names a signer the call does not trust are one case.

use super::constants;
use super::dsse::TrustedKey;
use super::ensure::Resolved;
use super::error::{Error, Result};

/// How a call's trust policy stands toward one installed entry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Standing {
    /// The record names a signer in the call's trust list.
    Trusted,
    /// It does not, and the call allows unsigned artifacts.
    Unverified,
    /// It does not, and the call does not allow them.
    Refused,
}

/// One call's trust policy over installed entries.
#[derive(Clone, Copy)]
pub struct EntryPolicy<'a> {
    pub trust: &'a [TrustedKey],
    pub allow_unsigned: bool,
}

impl EntryPolicy<'_> {
    /// Judges an entry whose record names `signed_by` (empty for no signer).
    pub fn standing(&self, signed_by: &str) -> Standing {
        if !signed_by.is_empty() && self.trust.iter().any(|k| k.keyid == signed_by) {
            Standing::Trusted
        } else if self.allow_unsigned {
            Standing::Unverified
        } else {
            Standing::Refused
        }
    }

    pub fn serves(&self, signed_by: &str) -> bool {
        self.standing(signed_by) != Standing::Refused
    }

    /// Applies the policy to `resolved`, a result made from an installed
    /// entry's record. A trusted entry's result is returned as it is. An entry
    /// served only because the call allows unsigned artifacts names no signer
    /// and carries the unsigned warning, once. A refused entry gives `None`.
    pub fn admit(&self, mut resolved: Resolved) -> Option<Resolved> {
        match self.standing(&resolved.signed_by) {
            Standing::Trusted => Some(resolved),
            Standing::Unverified => {
                resolved.signed_by.clear();
                with_unsigned_warning(&mut resolved.warnings);
                Some(resolved)
            }
            Standing::Refused => None,
        }
    }

    /// [`EntryPolicy::admit`] for an entry the caller has already found the
    /// policy serves.
    pub fn admitted(&self, resolved: Resolved) -> Result<Resolved> {
        let manifest = resolved.digests.manifest.clone();
        self.admit(resolved).ok_or_else(|| {
            Error::ArtifactUntrusted(format!(
                "the installed entry for manifest {manifest} is not one this call's trust policy serves"
            ))
        })
    }
}

/// Adds the unsigned warning to `warnings` unless it is already there.
pub fn with_unsigned_warning(warnings: &mut Vec<String>) {
    if !warnings.iter().any(|w| w == constants::WARNING_UNSIGNED) {
        warnings.push(constants::WARNING_UNSIGNED.to_string());
    }
}

const UNSIGNED_NOT_USED: &str = "an entry installed without a signature was not used";
const UNTRUSTED_NOT_USED: &str = "an entry whose signer this call does not trust was not used";
const BOTH_NOT_USED: &str = "an entry installed without a signature and an entry whose signer this call does not trust were not used";

/// Which kinds of installed entry a call's policy refused while the call
/// looked for its answer.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct PassedOver {
    /// An entry whose record names no signer.
    pub unsigned: bool,
    /// An entry whose record names a signer the call does not trust.
    pub untrusted: bool,
}

impl PassedOver {
    /// The one entry whose record names `signed_by`.
    pub fn of(signed_by: &str) -> Self {
        let mut over = Self::default();
        over.note(signed_by);
        over
    }

    pub fn note(&mut self, signed_by: &str) {
        if signed_by.is_empty() {
            self.unsigned = true;
        } else {
            self.untrusted = true;
        }
    }

    pub fn any(&self) -> bool {
        self.unsigned || self.untrusted
    }

    /// Says which kind of entry was not used.
    pub fn detail(&self) -> &'static str {
        match (self.unsigned, self.untrusted) {
            (true, true) => BOTH_NOT_USED,
            (true, false) => UNSIGNED_NOT_USED,
            _ => UNTRUSTED_NOT_USED,
        }
    }

    /// The `CHTYPES_ARTIFACT_UNTRUSTED` a call answers with when the only
    /// installed entries that satisfy it are ones its policy refused.
    pub fn error(&self, request: &str, platform: &str) -> Error {
        Error::ArtifactUntrusted(format!(
            "{}, and no other installed artifact satisfies {request} for {platform}",
            self.detail()
        ))
    }

    /// `check_installed`'s refusal of the one entry at `dir`.
    pub fn refusal(&self, dir: &std::path::Path) -> Error {
        Error::ArtifactUntrusted(format!("{}: {}", self.detail(), dir.display()))
    }
}

/// Whether `err` is the `CHTYPES_ARTIFACT_UNTRUSTED` of a cache-only lookup
/// that passed over an installed entry: one installed without a signature, or
/// one whose signer the call does not trust. A fetch may still answer such a
/// request.
pub fn entry_not_used(err: &Error) -> bool {
    match err {
        Error::ArtifactUntrusted(message) => [BOTH_NOT_USED, UNSIGNED_NOT_USED, UNTRUSTED_NOT_USED]
            .iter()
            .any(|detail| message.starts_with(detail)),
        _ => false,
    }
}
