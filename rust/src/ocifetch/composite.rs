//! Verification of the composite signature MLDSA65-Ed25519-SHA512 (RFC 10073,
//! id-MLDSA65-Ed25519-SHA512). ML-DSA-65 comes from the `ml-dsa` crate, and
//! Ed25519 and SHA-512 from the crates every other signature here uses. What
//! this module adds is only the combining: split the key and the signature,
//! frame the message, and require both parts. `trust.rs` calls it, for a channel
//! whose signature algorithm is the composite.

use std::sync::atomic::{AtomicBool, Ordering};

use ed25519_dalek::Verifier;
use ml_dsa::{EncodedVerifyingKey, MlDsa65};
use sha2::{Digest, Sha512};

use super::constants as c;
use super::error::{Error, Result};
use super::trust::small_order_key;

/// A composite verifier and whether it has passed the capability check. A
/// failure is not remembered, so every call reports it.
pub struct Composite {
    parts: fn(&[u8], &[u8], &[u8]) -> bool,
    passed: AtomicBool,
}

static COMPOSITE: Composite = Composite::new(verify_parts);

/// The verifier every channel that requires this algorithm uses.
pub fn verifier() -> &'static Composite {
    #[cfg(test)]
    {
        if let Some(chosen) = test_support::chosen() {
            return chosen;
        }
    }
    &COMPOSITE
}

// The seam that gives one test thread another verifier, and the test signer:
// compiled only under `cfg(test)`, from a file under tests/unit/ outside the
// published crate.
#[cfg(test)]
#[path = "../../tests/unit/composite_support.rs"]
pub mod test_support;

impl Composite {
    const fn new(parts: fn(&[u8], &[u8], &[u8]) -> bool) -> Composite {
        Composite {
            parts,
            passed: AtomicBool::new(false),
        }
    }

    /// The capability check: the code that verifies artifacts must accept the
    /// known answer in the constants and refuse two changed copies of it. A
    /// caller runs it before any request.
    pub fn require(&self) -> Result<()> {
        if self.passed.load(Ordering::Acquire) {
            return Ok(());
        }
        let public_key = known_answer(c::MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX);
        let message = known_answer(c::MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX);
        let signature = known_answer(c::MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX);
        if !(self.parts)(&public_key, &message, &signature) {
            return Err(broken("its known answer does not verify"));
        }
        // One bit of the ML-DSA half, then the Ed25519 half with the group's
        // order added to its S, which RFC 8032 refuses.
        let mut one_bit = signature.clone();
        one_bit[0] ^= 1;
        let mut high_s = signature;
        high_s.truncate(high_s.len() - 32);
        high_s.extend(known_answer(
            c::MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX,
        ));
        for changed in [one_bit, high_s] {
            if (self.parts)(&public_key, &message, &changed) {
                return Err(broken("a changed copy of its known answer verifies"));
            }
        }
        self.passed.store(true, Ordering::Release);
        Ok(())
    }

    /// Whether `signature` is a composite signature of `message` by
    /// `public_key`. A key or signature of the wrong length, and a key whose
    /// Ed25519 half has small order, do not verify. The one error is
    /// [`Composite::require`]'s.
    pub fn verify(&self, public_key: &[u8], message: &[u8], signature: &[u8]) -> Result<bool> {
        self.require()?;
        Ok((self.parts)(public_key, message, signature))
    }
}

fn broken(missing: &str) -> Error {
    unavailable(
        c::SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512,
        missing,
        "build chtypes with the exact ml-dsa version its Cargo.toml names, and without \
         ed25519-dalek's legacy_compatibility feature",
    )
}

/// A configuration error, never "this signature does not verify".
pub fn unavailable(algorithm: &str, missing: &str, fix: &str) -> Error {
    Error::CannotVerify(
        c::TEXT_ALGORITHM_UNAVAILABLE
            .replace("{algorithm}", algorithm)
            .replace("{missing}", missing)
            .replace("{fix}", fix),
    )
}

fn verify_parts(public_key: &[u8], message: &[u8], signature: &[u8]) -> bool {
    if public_key.len() != c::MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES
        || signature.len() != c::MLDSA65_ED25519_SHA512_SIGNATURE_BYTES
        || small_order_key(public_key)
    {
        return false;
    }
    let (mldsa_key, ed_key) = public_key.split_at(c::MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES);
    let (mldsa_signature, ed_signature) =
        signature.split_at(c::MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES);
    let framed = composite_message(message);
    let label = c::MLDSA65_ED25519_SHA512_LABEL.as_bytes();
    verify_mldsa65(mldsa_key, &framed, mldsa_signature, label)
        && verify_ed25519(ed_key, &framed, ed_signature)
}

/// RFC 10073's M', what both parts sign: Prefix || Label || len(ctx) || ctx ||
/// SHA-512(message), with the empty context every channel uses.
fn composite_message(message: &[u8]) -> Vec<u8> {
    [
        c::MLDSA65_ED25519_SHA512_PREFIX.as_bytes(),
        c::MLDSA65_ED25519_SHA512_LABEL.as_bytes(),
        &[0],
        Sha512::digest(message).as_slice(),
    ]
    .concat()
}

/// One ML-DSA-65 verification. A key of the wrong length and a signature that
/// does not decode do not verify.
fn verify_mldsa65(public_key: &[u8], message: &[u8], signature: &[u8], context: &[u8]) -> bool {
    let Ok(key) = EncodedVerifyingKey::<MlDsa65>::try_from(public_key) else {
        return false;
    };
    let Ok(signature) = ml_dsa::Signature::<MlDsa65>::try_from(signature) else {
        return false;
    };
    ml_dsa::VerifyingKey::<MlDsa65>::decode(&key).verify_with_context(message, context, &signature)
}

fn verify_ed25519(public_key: &[u8], message: &[u8], signature: &[u8]) -> bool {
    let Ok(key) = ed25519_dalek::VerifyingKey::try_from(public_key) else {
        return false;
    };
    let Ok(signature) = ed25519_dalek::Signature::from_slice(signature) else {
        return false;
    };
    key.verify(message, &signature).is_ok()
}

/// A known-answer constant's bytes. One that is not hex decodes to fewer bytes,
/// so it does not verify.
fn known_answer(hex: &str) -> Vec<u8> {
    hex.as_bytes()
        .chunks(2)
        .filter_map(|pair| u8::from_str_radix(std::str::from_utf8(pair).ok()?, 16).ok())
        .collect()
}

layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/composite_tests.rs"]
    mod tests;
}
