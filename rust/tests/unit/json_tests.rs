//! The unit tests of `src/ocifetch/json.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::json::tests`). They live outside the published crate.

use super::*;

fn class(text: &str) -> Option<Class> {
    strict::<serde_json::Value>(text.as_bytes())
        .err()
        .map(|e| e.class)
}

#[test]
fn a_repeated_key_is_refused_at_any_depth_and_in_any_spelling() {
    for text in [
        r#"{"a":1,"b":2,"a":3}"#,
        r#"{"a":{"x":1,"x":2}}"#,
        r#"{"l":[{"x":1},{"y":1,"y":1}]}"#,
        r#"{"key":1,"k\u0065y":2}"#,
    ] {
        assert_eq!(class(text), Some(Class::RepeatedKey), "{text}");
    }
    assert_eq!(class(r#"{"a":1,"b":{"a":2},"c":[1,2,{"a":3}]}"#), None);
}

#[test]
fn the_other_classes() {
    let deep = format!("{{\"a\":{}{}}}", "[".repeat(200), "]".repeat(200));
    for text in ["", "{", "not json", "{} x", r#"{"a":"\ud800"}"#, &deep] {
        assert_eq!(class(text), Some(Class::Syntax), "{text}");
    }
    for text in ["[]", "null", "\"s\"", "1", " [{}]"] {
        assert_eq!(class(text), Some(Class::NotAnObject), "{text}");
    }
    let shape = strict::<std::collections::HashMap<String, u8>>(br#"{"a":"b"}"#).unwrap_err();
    assert_eq!(shape.class, Class::Shape);
    assert!(!shape.unreadable());
}

/// The whole text of an error: a class and an offset, and nothing the
/// document holds.
#[test]
fn an_error_holds_no_text_of_the_document() {
    let e = strict::<serde_json::Value>(b"{\n\"Zq7Marker\":1,\"Zq7Marker\":2}").unwrap_err();
    assert_eq!(e.to_string(), "duplicate key at byte 27");
    let e = strict::<std::collections::HashMap<String, u8>>(br#"{"k":"Zq7Marker"}"#);
    let e = e.unwrap_err();
    assert!(!format!("{e} {e:?}").contains("Zq7Marker"), "{e}");
}
