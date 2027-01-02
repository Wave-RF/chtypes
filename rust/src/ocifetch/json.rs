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

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/json_tests.rs"]
    mod tests;
}
