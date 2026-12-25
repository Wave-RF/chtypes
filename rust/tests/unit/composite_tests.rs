//! The composite signature check against RFC 10073's own vector, the shared case
//! table (`tests/fixtures/signature-v2/cases.json`) and Wycheproof's ML-DSA-65
//! file. Each reader counts what it ran: a run that accepts nothing proves
//! nothing about its refusals. Compiled into `src/ocifetch/composite.rs` under
//! `cfg(test)` with `#[path]`, outside the published crate.

use std::path::Path;
use std::sync::atomic::AtomicUsize;

use base64::Engine as _;
use serde_json::Value;

use super::super::trust::TrustedKey;
use super::*;

fn read(name: &str) -> Option<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/signature-v2")
        .join(name);
    if !path.is_file() {
        assert!(
            std::env::var("CHTYPES_REQUIRE_FIXTURES").as_deref() != Ok("1"),
            "CHTYPES_REQUIRE_FIXTURES=1 and {path:?} is absent"
        );
        eprintln!("SKIPPED: the signature fixtures are not beside this checkout ({path:?})");
        return None;
    }
    Some(serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap())
}

fn b64(v: &Value) -> Vec<u8> {
    base64::engine::general_purpose::STANDARD
        .decode(v.as_str().unwrap())
        .unwrap()
}

/// Wycheproof's hex, strictly: `known_answer` drops what is not hex.
fn hex(v: &Value) -> Vec<u8> {
    let s = v.as_str().unwrap_or("");
    let bytes = known_answer(s);
    assert_eq!(bytes.len() * 2, s.len(), "not hex: {s}");
    bytes
}

#[test]
fn the_rfc_vector() {
    let Some(doc) = read("vectors/rfc10073-mldsa65-ed25519.json") else {
        return;
    };
    assert_eq!(doc["tests"].as_array().unwrap().len(), 1);
    let v = &doc["tests"][0];
    let (key, message, context) = (b64(&v["pk"]), b64(&doc["m"]), b64(&doc["ctx"]));
    let with_context = b64(&v["sWithContext"]);
    assert!(COMPOSITE.verify(&key, &message, &b64(&v["s"])).unwrap());
    assert!(!COMPOSITE.verify(&key, &message, &with_context).unwrap());
    // The control: that second signature is a real one, under its own context.
    let label = c::MLDSA65_ED25519_SHA512_LABEL.as_bytes();
    let framed = [
        c::MLDSA65_ED25519_SHA512_PREFIX.as_bytes(),
        label,
        &[context.len() as u8],
        &context,
        Sha512::digest(&message).as_slice(),
    ]
    .concat();
    assert!(verify_mldsa65(
        &key[..1952],
        &framed,
        &with_context[..3309],
        label
    ));
    assert!(verify_ed25519(&key[1952..], &framed, &with_context[3309..]));
}

#[test]
fn the_shared_cases() {
    let Some(doc) = read("cases.json") else {
        return;
    };
    assert_eq!(
        doc["algorithm"].as_str().unwrap(),
        c::SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512
    );
    let (mut accepted, mut refused, mut wrong) = (0, 0, Vec::new());
    for case in doc["cases"].as_array().unwrap() {
        let ok = COMPOSITE
            .verify(
                &b64(&case["public_key"]),
                &b64(&case["message"]),
                &b64(&case["signature"]),
            )
            .unwrap();
        if ok != case["verifies"].as_bool().unwrap() {
            wrong.push(case["name"].as_str().unwrap());
        }
        if ok { accepted += 1 } else { refused += 1 }
    }
    assert!(wrong.is_empty(), "wrong answers: {wrong:?}");
    assert_eq!((accepted, refused), (4, 43));
}

/// No trust list takes the Ed25519 half of a table key that has small order, and
/// it takes the others.
#[test]
fn trust_entries_of_small_order() {
    let Some(doc) = read("cases.json") else {
        return;
    };
    let (mut taken, mut refused) = (0, 0);
    for case in doc["cases"].as_array().unwrap() {
        let key = b64(&case["public_key"]);
        if key.len() != 1984 {
            continue;
        }
        let hex: String = key[1952..].iter().map(|b| format!("{b:02x}")).collect();
        match (TrustedKey::from_hex(&hex), case["refused_by"] == "key") {
            (Ok(_), false) => taken += 1,
            (Err(Error::InvalidInput(m)), true) if m.contains("small order") => refused += 1,
            (got, _) => panic!("{}: {:?}", case["name"], got.map(|k| k.keyid)),
        }
    }
    assert!(taken > 0);
    assert_eq!(refused, 14);
}

#[test]
fn wycheproof_mldsa65() {
    let Some(doc) = read("vectors/wycheproof-mldsa-65-verify.json") else {
        return;
    };
    let (mut accepted, mut refused, mut wrong) = (0, 0, Vec::new());
    for group in doc["testGroups"].as_array().unwrap() {
        let key = hex(&group["publicKey"]);
        for case in group["tests"].as_array().unwrap() {
            let ok = verify_mldsa65(
                &key,
                &hex(&case["msg"]),
                &hex(&case["sig"]),
                &hex(&case["ctx"]),
            );
            if ok != (case["result"] == "valid") {
                wrong.push(case["tcId"].as_u64().unwrap());
            }
            if ok { accepted += 1 } else { refused += 1 }
        }
    }
    assert!(wrong.is_empty(), "wrong answers: {wrong:?}");
    assert_eq!(
        (doc["numberOfTests"].as_u64(), accepted, refused),
        (Some(210), 79, 131)
    );
}

/// The known signature, then the two changed copies the capability check makes.
fn known_signatures() -> [Vec<u8>; 3] {
    let known = known_answer(c::MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX);
    let mut one_bit = known.clone();
    one_bit[0] ^= 1;
    let high_s = known_answer(c::MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX);
    let high_s = [&known[..3341], &high_s].concat();
    [known, one_bit, high_s]
}

static CALLS: AtomicUsize = AtomicUsize::new(0);

/// A verifier that accepts what `accepted` marks of [`known_signatures`].
fn accepting(accepted: [bool; 3], key: &[u8], signature: &[u8]) -> bool {
    CALLS.fetch_add(1, Ordering::SeqCst);
    let known = known_signatures();
    key.len() == 1984 && (0..3).any(|i| accepted[i] && known[i] == signature)
}

/// A verifier that gets the known answer or a changed copy wrong is a
/// configuration error every time, from the check and from every verification,
/// and only a pass is remembered.
#[test]
fn the_capability_check() {
    let nothing: Composite = Composite::new(|k, _, s| accepting([false, false, false], k, s));
    let one_bit = Composite::new(|k, _, s| accepting([true, true, false], k, s));
    let high_s = Composite::new(|k, _, s| accepting([true, false, true], k, s));
    let everything = Composite::new(|_, _, _| true);
    let changed = "a changed copy of its known answer verifies";
    let known = &known_signatures()[0];
    for (broken, want) in [
        (&nothing, "its known answer does not verify"),
        (&one_bit, changed),
        (&high_s, changed),
        (&everything, changed),
    ] {
        for _ in 0..2 {
            // An empty signature has a length none has, so only the check can
            // refuse it.
            for got in [
                broken.require().map(|()| true),
                broken.verify(&[0; 1984], &[], &[]),
                broken.verify(&[0; 1984], &[], known),
            ] {
                match got {
                    Err(Error::CannotVerify(m)) => assert!(m.contains(want), "{m}"),
                    other => panic!("want CannotVerify with {want:?}, got {other:?}"),
                }
            }
        }
    }
    assert_eq!(CALLS.load(Ordering::SeqCst), 6 * (1 + 2 + 3));
    let good = Composite::new(|k, _, s| accepting([true, false, false], k, s));
    good.require().unwrap();
    good.require().unwrap();
    assert_eq!(CALLS.load(Ordering::SeqCst), 36 + 3);
}
