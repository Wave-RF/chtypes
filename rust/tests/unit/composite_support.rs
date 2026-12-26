//! What the tests need of the composite signature: a signer, and a verifier that
//! stops working in the middle of a call. Compiled into
//! `src/ocifetch/composite.rs` under `cfg(test)` with `#[path]`, outside the
//! published crate.

use std::cell::Cell;

use ed25519_dalek::Signer as _;
use ml_dsa::MlDsa65;

use super::{Composite, c, composite_message};

/// A composite signing key made from a fixed seed: no key file is read.
pub struct CompositeSigner {
    mldsa: ml_dsa::ExpandedSigningKey<MlDsa65>,
    ed25519: ed25519_dalek::SigningKey,
    pub public_key: Vec<u8>,
}

impl CompositeSigner {
    pub fn new(seed: u8) -> CompositeSigner {
        let mldsa = ml_dsa::ExpandedSigningKey::<MlDsa65>::from_seed(&[seed; 32].into());
        // Another seed than the test keys that are Ed25519 alone.
        let ed25519 = ed25519_dalek::SigningKey::from_bytes(&[!seed; 32]);
        let mut public_key = mldsa.verifying_key().encode().to_vec();
        public_key.extend_from_slice(ed25519.verifying_key().as_bytes());
        CompositeSigner {
            mldsa,
            ed25519,
            public_key,
        }
    }

    /// The composite signature: the ML-DSA half, then the Ed25519 half.
    pub fn sign(&self, message: &[u8]) -> Vec<u8> {
        let framed = composite_message(message);
        let label = c::MLDSA65_ED25519_SHA512_LABEL.as_bytes();
        let mldsa = self.mldsa.sign_deterministic(&framed, label).unwrap();
        let mut signature = mldsa.encode().to_vec();
        signature.extend_from_slice(&self.ed25519.sign(&framed).to_bytes());
        signature
    }

    /// The key that is this one's Ed25519 half alone.
    pub fn ed25519_half(&self) -> &ed25519_dalek::SigningKey {
        &self.ed25519
    }
}

static BROKEN: Composite = Composite::new(|_, _, _| false);

thread_local! {
    /// How often this thread still gets the verifier that works.
    static WORKING: Cell<Option<usize>> = const { Cell::new(None) };
}

pub(super) fn chosen() -> Option<&'static Composite> {
    WORKING.with(|left| match left.get() {
        Some(0) => Some(&BROKEN),
        Some(n) => {
            left.set(Some(n - 1));
            None
        }
        None => None,
    })
}

/// Until the guard drops, this thread's verifier works for `uses` uses, the
/// check before a call's first request being one, and is broken from then on.
pub fn break_after(uses: usize) -> BreakGuard {
    WORKING.with(|left| left.set(Some(uses)));
    BreakGuard
}

pub struct BreakGuard;

impl Drop for BreakGuard {
    fn drop(&mut self) {
        WORKING.with(|left| left.set(None));
    }
}
