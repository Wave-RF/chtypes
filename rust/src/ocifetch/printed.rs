//! What a message may hold of what a server sent (docs/guides/fetch-v1.md §8,
//! "What an error may print"). A value that no signature covers is named by its
//! length and hash, unless it has one of the few forms that can be printed; a
//! signed one is printed when it has its field's form, and named by its kind
//! otherwise. The config blob's values have the rule of §4 ([`shown_text`]), and
//! a 410's the one of §2 (`retired.rs`).
//!
//! And how a line for people is printed: the command line's output, and the
//! lines an open writes on standard error itself.

use std::os::unix::ffi::OsStrExt as _;
use std::path::Path;

use serde_json::Value;

use super::checked::is_digest;
use super::constants;

use super::oci::sha256_hex;

/// `text` with a control character as `\u{…}`, so that a name or a message from
/// outside cannot drive a terminal. A line feed, a tab and a backslash stay as
/// they are.
pub fn printed(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        if c.is_control() && c != '\n' && c != '\t' {
            out.extend(c.escape_unicode());
        } else {
            out.push(c);
        }
    }
    out
}

/// A path in a line for people: a byte that is not UTF-8 as `\xNN`. The line is
/// then printed as [`printed`] gives it.
pub fn shown_path(path: &Path) -> String {
    let mut out = String::new();
    for chunk in path.as_os_str().as_bytes().utf8_chunks() {
        out.push_str(chunk.valid());
        for byte in chunk.invalid() {
            out.push_str(&format!("\\x{byte:02x}"));
        }
    }
    out
}

/// A directory at the end of a row, always on one line: every control character,
/// the line feed and the tab too, U+2028 and U+2029 as `\u{…}`, a byte that is
/// not UTF-8 as `\xNN`. Everything else stays as it is.
pub fn one_line(path: &Path) -> String {
    let mut out = String::new();
    for c in shown_path(path).chars() {
        push_on_one_line(c, &mut out);
    }
    out
}

/// A directory alone on its line, for a script that uses it: as [`one_line`],
/// with a byte that is not UTF-8 as itself, so that the line names the directory.
pub fn one_line_bytes(path: &Path) -> Vec<u8> {
    let mut out = Vec::new();
    for chunk in path.as_os_str().as_bytes().utf8_chunks() {
        let mut text = String::new();
        for c in chunk.valid().chars() {
            push_on_one_line(c, &mut text);
        }
        out.extend_from_slice(text.as_bytes());
        out.extend_from_slice(chunk.invalid());
    }
    out
}

fn push_on_one_line(c: char, out: &mut String) {
    if c.is_control() || matches!(c, '\u{2028}' | '\u{2029}') {
        out.extend(c.escape_unicode());
    } else {
        out.push(c);
    }
}

/// A value's text as a refusal prints it (§4): itself when it is at most 64
/// characters, all from `[A-Za-z0-9._+-]`; otherwise [`length_and_hash`].
pub fn shown_text(text: &str) -> String {
    let bare = text.len() <= 64
        && text
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'+' | b'-'));
    if bare {
        text.to_string()
    } else {
        length_and_hash(text)
    }
}

/// A value named without any of its text: `(<N> bytes, sha256 <16 hex>)`, with
/// N its length in UTF-8 and the first 16 lowercase hex digits of the sha256 of
/// those bytes.
pub fn length_and_hash(text: &str) -> String {
    let hex = sha256_hex(text.as_bytes());
    format!("({} bytes, sha256 {})", text.len(), &hex[..16])
}

/// A descriptor's digest: whole when it is one.
pub fn shown_digest(digest: &str) -> String {
    if is_digest(digest) {
        digest.to_string()
    } else {
        length_and_hash(digest)
    }
}

/// The value of a signed statement's `field`: itself when it has the field's
/// form, else its JSON kind.
pub fn signed(field: &str, value: Option<&Value>) -> String {
    match value {
        None | Some(Value::Null) => "absent or null".to_string(),
        Some(Value::String(text)) if has_signed_form(field, text) => text.clone(),
        Some(Value::String(_)) => "a string of another form".to_string(),
        Some(Value::Bool(_)) => "a boolean".to_string(),
        Some(Value::Number(n)) if field == "abi" && (n.is_u64() || n.is_i64()) => n.to_string(),
        Some(Value::Number(_)) => "a number of another form".to_string(),
        Some(Value::Array(_)) => "an array".to_string(),
        Some(Value::Object(_)) => "an object".to_string(),
    }
}

/// [`signed`] for a field that is always a string.
pub fn signed_text(field: &str, text: &str) -> String {
    if has_signed_form(field, text) {
        text.to_string()
    } else {
        "a string of another form".to_string()
    }
}

/// The text of `field` in a build's document: the config blob's rule for a build
/// that is not `signed`, else the signed one's.
pub fn of_build(signed_build: bool, field: &str, text: &str) -> String {
    if signed_build {
        signed_text(field, text)
    } else {
        shown_text(text)
    }
}

/// A document's members, each as the bytes it was received in.
pub type Members = std::collections::HashMap<String, Box<serde_json::value::RawValue>>;

/// The value of a config blob's member (§4), as the server sent it: a string's
/// decoded text, the received bytes of anything else, and `null` for an absent
/// one, by [`shown_text`].
pub fn shown_member(members: &Members, name: &str) -> String {
    let Some(raw) = members.get(name) else {
        return "null".to_string();
    };
    match serde_json::from_str::<String>(raw.get()) {
        Ok(text) => shown_text(&text),
        Err(_) => shown_text(raw.get()),
    }
}

/// Whether `text` has the form a signed statement's `field` requires. A field
/// with no form here is never printed.
fn has_signed_form(field: &str, text: &str) -> bool {
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    let hex64 = |s: &str| {
        s.len() == 64
            && s.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    };
    match field {
        "_type" | "predicateType" => [
            constants::STATEMENT_TYPE,
            constants::PREDICATE_TYPE_ARTIFACT,
            constants::PREDICATE_TYPE_GOLDENS,
            constants::PREDICATE_TYPE_FIXTURES,
            constants::PREDICATE_TYPE_REVOCATION,
        ]
        .contains(&text),
        "manifest" => is_digest(text),
        "library_sha256" => hex64(text),
        "abi_fingerprint" => hex64(text.strip_prefix("sha256:").unwrap_or(text)),
        "clickhouse_version" => {
            text.len() <= 64 && text.split('.').count() == 4 && text.split('.').all(digits)
        }
        "build" => text.split_once('.').is_some_and(|(day, time)| {
            (day.len(), time.len()) == (8, 6) && digits(day) && digits(time)
        }),
        "os" => constants::PLATFORMS.iter().any(|p| p.os == text),
        "arch" => constants::PLATFORMS.iter().any(|p| p.architecture == text),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// A signed value is printed only in its own field's form, and otherwise
    /// named by its kind.
    #[test]
    fn a_signed_value_prints_in_its_fields_form_alone() {
        let digest = format!("sha256:{}", "a1".repeat(32));
        for (field, value) in [
            ("clickhouse_version", "26.8.15.10"),
            ("build", "20261001.183455"),
            ("os", "linux"),
            ("arch", "arm64"),
            ("manifest", &digest),
            ("abi_fingerprint", &digest),
            ("predicateType", constants::PREDICATE_TYPE_GOLDENS),
        ] {
            assert_eq!(signed(field, Some(&json!(value))), value);
            for other in ["\u{1b}[31m", "", "Zq7Marker", "https://x.test/"] {
                let got = signed(field, Some(&json!(other)));
                assert_eq!(got, "a string of another form", "{field} {other:?}");
            }
        }
        assert_eq!(
            signed("library", Some(&json!("libchtypes.so"))),
            "a string of another form"
        );
        assert_eq!(signed("abi", Some(&json!(3))), "3");
        assert_eq!(signed("abi", Some(&json!(3.5))), "a number of another form");
        assert_eq!(signed("build", Some(&json!(3))), "a number of another form");
        assert_eq!(signed("os", Some(&json!(true))), "a boolean");
        assert_eq!(signed("os", Some(&json!(["linux"]))), "an array");
        assert_eq!(signed("os", Some(&json!({"linux": 1}))), "an object");
        assert_eq!(signed("os", Some(&json!(null))), "absent or null");
        assert_eq!(signed("os", None), "absent or null");
    }

    #[test]
    fn a_digest_prints_whole_only_when_it_is_one() {
        let digest = format!("sha256:{}", "a1".repeat(32));
        assert_eq!(shown_digest(&digest), digest);
        for other in ["sha256:Zq7", "Zq7", ""] {
            assert!(shown_digest(other).starts_with('('), "{other:?}");
        }
        assert!(shown_digest(&digest.to_uppercase()).starts_with('('));
    }
}
