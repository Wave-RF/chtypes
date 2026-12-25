//! The one JSON reader for every document this module takes from a server, and
//! for a lock (docs/guides/fetch-v1.md §4 and §8). A repeated key, at any depth
//! and however it is spelled, makes a document invalid before any of its values
//! is used. What a document fails on is a class and a byte offset, never a key
//! or any other text of it.

use std::fmt;

use serde::de::DeserializeOwned;

/// Why a document cannot be read.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Class {
    Syntax,
    RepeatedKey,
    NotAnObject,
    /// An object with a member of another type than its own, or without one it
    /// needs.
    Shape,
}

/// A document that cannot be read, and the byte after which that is known (0
/// when it is known of the whole).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct JsonError {
    pub class: Class,
    offset: usize,
}

impl JsonError {
    /// `e`'s class, without the text it quotes. `bytes` is what was read.
    fn of(e: &serde_json::Error, bytes: &[u8], data: Class) -> JsonError {
        let class = if e.is_data() { data } else { Class::Syntax };
        let before: usize = bytes
            .split_inclusive(|b| *b == b'\n')
            .take(e.line().saturating_sub(1))
            .map(<[u8]>::len)
            .sum();
        let offset = if e.line() == 0 {
            0
        } else {
            before + e.column()
        };
        JsonError { class, offset }
    }

    /// Whether the document cannot be read at all: it is no JSON, no object, or
    /// repeats a key. An object with a member of another type can be.
    pub fn unreadable(self) -> bool {
        self.class != Class::Shape
    }
}

impl fmt::Display for JsonError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self.class {
            Class::Syntax => "syntax error",
            Class::RepeatedKey => "duplicate key",
            Class::NotAnObject => "not an object",
            Class::Shape => "a member missing or of another type than its own",
        })?;
        if self.offset > 0 {
            write!(f, " at byte {}", self.offset)?;
        }
        Ok(())
    }
}

/// `bytes` as one JSON object of type `T`, with no repeated key anywhere in it.
pub fn strict<T: DeserializeOwned>(bytes: &[u8]) -> Result<T, JsonError> {
    check_no_repeated_key(bytes)?;
    let first = bytes.iter().find(|b| !b.is_ascii_whitespace());
    if first != Some(&b'{') {
        return Err(JsonError {
            class: Class::NotAnObject,
            offset: 0,
        });
    }
    serde_json::from_slice(bytes).map_err(|e| JsonError::of(&e, bytes, Class::Shape))
}

/// Refuses bytes that are not one JSON value, and one that repeats a key in any
/// object of it. Two spellings of one key are the same key.
pub fn check_no_repeated_key(bytes: &[u8]) -> Result<(), JsonError> {
    let mut de = serde_json::Deserializer::from_slice(bytes);
    serde::de::DeserializeSeed::deserialize(Walk, &mut de)
        .and_then(|()| de.end())
        .map_err(|e| JsonError::of(&e, bytes, Class::RepeatedKey))
}

/// Walks a whole document and fails on the first repeated key: the only error
/// of its own, so the only one that is not the parser's.
struct Walk;

impl<'de> serde::de::DeserializeSeed<'de> for Walk {
    type Value = ();

    fn deserialize<D>(self, deserializer: D) -> Result<(), D::Error>
    where
        D: serde::de::Deserializer<'de>,
    {
        deserializer.deserialize_any(self)
    }
}

impl<'de> serde::de::Visitor<'de> for Walk {
    type Value = ();

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("any JSON value")
    }

    fn visit_bool<E>(self, _: bool) -> Result<(), E> {
        Ok(())
    }
    fn visit_i64<E>(self, _: i64) -> Result<(), E> {
        Ok(())
    }
    fn visit_u64<E>(self, _: u64) -> Result<(), E> {
        Ok(())
    }
    fn visit_f64<E>(self, _: f64) -> Result<(), E> {
        Ok(())
    }
    fn visit_str<E>(self, _: &str) -> Result<(), E> {
        Ok(())
    }
    fn visit_unit<E>(self) -> Result<(), E> {
        Ok(())
    }

    fn visit_seq<A>(self, mut seq: A) -> Result<(), A::Error>
    where
        A: serde::de::SeqAccess<'de>,
    {
        while seq.next_element_seed(Walk)?.is_some() {}
        Ok(())
    }

    fn visit_map<A>(self, mut map: A) -> Result<(), A::Error>
    where
        A: serde::de::MapAccess<'de>,
    {
        let mut seen = std::collections::HashSet::new();
        while let Some(key) = map.next_key::<String>()? {
            if !seen.insert(key) {
                return Err(serde::de::Error::custom("duplicate key"));
            }
            map.next_value_seed(Walk)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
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
}
