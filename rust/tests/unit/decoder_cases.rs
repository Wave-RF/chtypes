//! The documents every binding's decoders answer the same way
//! (`tests/fixtures/abi-v2/decoder-cases.json`): a member the description says
//! is always there is refused when it is missing, and a result never keeps what
//! its outcome does not carry. The four bindings read the same file.
//!
//! A unit test of the crate because the decoders are crate-internal. It needs
//! no library.

use base64::Engine as _;
use serde_json::Value as Json;

use crate::options::InsertMembers;
use crate::raw::RawText;
use crate::{Error, Result, decode};

fn fixture() -> Option<Json> {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/abi-v2/decoder-cases.json");
    match std::fs::read(&path) {
        Ok(bytes) => {
            let doc: Json = serde_json::from_slice(&bytes).expect("the decoder cases are JSON");
            assert_eq!(doc["schema"], "chtypes.abi-v2.decoder-cases/1");
            assert!(doc["cases"].as_array().unwrap().len() >= 30);
            assert!(doc["raw"].as_array().unwrap().len() >= 10);
            assert!(doc["memory_limits"].as_array().unwrap().len() >= 5);
            Some(doc)
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            assert!(
                std::env::var("CHTYPES_REQUIRE_FIXTURES").as_deref() != Ok("1"),
                "CHTYPES_REQUIRE_FIXTURES=1 and the decoder cases are absent: {}",
                path.display()
            );
            eprintln!(
                "SKIP: decoder cases absent ({}): the shared fixture is not in this tree",
                path.display()
            );
            None
        }
        Err(e) => panic!("{}: {e}", path.display()),
    }
}

/// What a decoded result says of its export: the columns, and whether it
/// carries the buffer and the spans.
type Answer = (Option<Vec<RawText>>, bool, bool);

fn answer(document: &str, raw: &[u8]) -> Result<Answer> {
    let buffer = Some(b"x".to_vec());
    match document {
        "row" => decode::row(raw).map(|_| (None, false, false)),
        "batch" => decode::batch(raw, buffer)
            .map(|b| (b.export_columns, b.payload.is_some(), b.spans.is_some())),
        "insert_result" => decode::insert_result(raw, buffer)
            .map(|r| (r.export_columns, r.output.is_some(), false)),
        "error_code_table" => decode::error_code_table(raw).map(|_| (None, false, false)),
        other => panic!("this test reads no {other} document"),
    }
}

#[test]
fn every_decoder_case_has_the_shared_answer() {
    let Some(data) = fixture() else { return };
    let mut bad = Vec::new();
    for c in data["cases"].as_array().unwrap() {
        let id = c["id"].as_str().unwrap();
        let raw = serde_json::to_vec(&c["doc"]).unwrap();
        let got = answer(c["document"].as_str().unwrap(), &raw);
        if c["want"] == "internal" {
            let names = c["names"].as_str().unwrap();
            match got {
                Err(Error::Internal(e)) if e.message.to_lossy().contains(names) => {}
                other => bad.push(format!(
                    "{id}: {other:?}, want an internal error naming {names:?}"
                )),
            }
            continue;
        }
        let (columns, payload, spans) = match got {
            Ok(v) => v,
            Err(e) => {
                bad.push(format!("{id}: {e}"));
                continue;
            }
        };
        let want = c["want"].as_object().unwrap();
        if let Some(names) = want.get("export_columns") {
            let names = names.as_array().map(|list| {
                list.iter()
                    .map(|n| match n["name"].as_str() {
                        Some(s) => RawText::from(s),
                        None => RawText::from(
                            base64::engine::general_purpose::STANDARD
                                .decode(n["name_b64"].as_str().unwrap())
                                .unwrap(),
                        ),
                    })
                    .collect::<Vec<_>>()
            });
            if columns != names {
                bad.push(format!("{id}: export columns {columns:?}, want {names:?}"));
            }
        }
        for (key, have) in [("payload", payload), ("spans", spans)] {
            if want.get(key).is_some_and(|v| v != have) {
                bad.push(format!("{id}: {key} is {have}"));
            }
        }
    }
    assert!(bad.is_empty(), "{}", bad.join("\n"));
}

/// A document's strings are text: one that is not is refused, and never read as
/// U+FFFD.
#[test]
fn a_document_string_that_is_not_text_is_refused() {
    let Some(data) = fixture() else { return };
    let decode64 = |v: &Json| {
        base64::engine::general_purpose::STANDARD
            .decode(v.as_str().unwrap())
            .unwrap()
    };
    for c in data["raw"].as_array().unwrap() {
        let raw = decode64(&c["b64"]);
        let got = match c["document"].as_str().unwrap() {
            "row" => decode::row(&raw).map(|r| r.err_msg),
            _ => decode::batch(&raw, None).map(|b| b.rows[0].err_msg.clone()),
        };
        match got {
            Err(Error::Internal(_)) if c["want"] == "internal" => {}
            Ok(m) if c["want"] != "internal" => {
                assert_eq!(m.as_bytes(), decode64(&c["want"]["err_msg"]), "{c}");
            }
            other => panic!("{}: {other:?}, want {}", c["id"], c["want"]),
        }
    }
}

#[test]
fn a_memory_limit_is_written_digit_for_digit() {
    let Some(data) = fixture() else { return };
    for digits in data["memory_limits"].as_array().unwrap() {
        let doc = InsertMembers {
            insertable_columns: None,
            column_defaults: None,
            verdict_basis: None,
            defer_defaults: None,
            memory_limit_bytes: Some(digits.as_str().unwrap().parse().unwrap()),
            cancel: None,
            extra: &[],
        }
        .document()
        .unwrap();
        let doc: Json = serde_json::from_slice(&doc).unwrap();
        assert_eq!(doc, serde_json::json!({ "memory_limit_bytes": digits }));
    }
}

/// Without one of its members a `build_info` is the artifact's own fault, and
/// never a build that reads as an empty one.
#[test]
fn a_build_info_needs_every_member() {
    let Some(data) = fixture() else { return };
    let whole = data["build_info"].as_object().unwrap();
    let caps = whole["capabilities"].as_object().unwrap();
    assert_eq!((whole.len(), caps.len()), (14, 4));
    assert!(decode::build_info(whole, b"").is_ok());
    let mut bad = Vec::new();
    for key in whole.keys() {
        let mut info = whole.clone();
        info.remove(key);
        bad.push((format!("without {key}"), info));
    }
    for key in caps.keys() {
        let mut info = whole.clone();
        info["capabilities"].as_object_mut().unwrap().remove(key);
        bad.push((format!("without capabilities.{key}"), info));
    }
    let mut info = whole.clone();
    info["toolchain"] = "clang".into();
    bad.push(("a toolchain that is no object".to_string(), info));
    for (what, info) in bad {
        assert!(decode::build_info(&info, b"").is_err(), "{what}: accepted");
    }
}
