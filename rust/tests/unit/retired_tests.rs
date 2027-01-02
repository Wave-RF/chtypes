//! The unit tests of `src/ocifetch/retired.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::retired::tests`). They live outside the published crate.

use super::*;

fn decode_hex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).expect("hex"))
        .collect()
}

/// The table all four bindings read: one answer for every body in it.
#[test]
fn retired_message_answers_the_shared_table() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/retired-message/cases.json");
    let table: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&path).expect("read the shared table"))
            .expect("parse the shared table");
    let cases = table["cases"].as_array().expect("cases");
    let mut failures = Vec::new();
    for case in cases {
        let name = case["name"].as_str().expect("name");
        let body = match (case["body_text"].as_str(), case["body_hex"].as_str()) {
            (Some(text), _) => text.as_bytes().to_vec(),
            (None, Some(hex)) => decode_hex(hex),
            (None, None) => panic!("{name}: neither body_text nor body_hex"),
        };
        let want = case["message"].as_str().map(str::to_string);
        let got = retired_message(&body);
        if got != want {
            failures.push(format!("{name}: got {got:?}, want {want:?}"));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    for name in [
        "c0-escape-sequence",
        "bidi-override",
        "over-cap-300",
        "non-bmp-at-the-cap",
        "empty-string",
        "message-number",
    ] {
        assert!(
            cases.iter().any(|c| c["name"] == name),
            "the shared table has no {name:?} row"
        );
    }
}

#[test]
fn retired_text_with_and_without_a_message() {
    let body = br#"{"errors":[{"code":"DENIED","message":"use chtypes/v2"}]}"#;
    assert_eq!(
        retired_text("https://r/v2/x/tags/list", 410, body),
        "https://r/v2/x/tags/list answered 410 Gone: the repository is retired; the registry says: use chtypes/v2"
    );
    assert_eq!(
        retired_text("https://r/v2/x/tags/list", 410, b""),
        "https://r/v2/x/tags/list answered 410 Gone: the repository is retired"
    );
}
