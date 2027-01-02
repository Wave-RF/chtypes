//! A retired repository (docs/guides/fetch-v1.md §2, "A retired
//! repository"; public issue #571). The registry's operator answers every
//! route of a retired repository with 410 Gone
//! (`constants::RETIRED_STATUSES`) and a short error document. That is
//! permanent: `http.rs` never retries it and returns
//! [`super::error::Error::SourceRetired`], which every loop over bases or
//! candidates returns at once, so the caller sees the URL that answered and
//! the registry's own message, made safe to print by [`retired_message`], the
//! one function every binding has (`tests/fixtures/retired-message/cases.json`
//! is the table all four answer alike).

use super::constants;

/// Whether `status` is a retired repository's.
pub fn is_retired_status(status: u16) -> bool {
    constants::RETIRED_STATUSES.contains(&status)
}

fn removed(c: char) -> bool {
    let cp = c as u32;
    cp <= 0x1f
        || (0x7f..=0x9f).contains(&cp)
        || cp == 0x061c
        || cp == 0x200e
        || cp == 0x200f
        || (0x202a..=0x202e).contains(&cp)
        || (0x2066..=0x2069).contains(&cp)
}

/// The registry's own message in a retired repository's response body, made
/// safe to print, or `None` when it sent none. `body` is what was read of it
/// (at most `constants::RETIRED_BODY_MAX_BYTES`). When it is UTF-8 JSON whose
/// `errors[0].message` is a string, that string is the message: every code
/// point in U+0000-U+001F, U+007F-U+009F, U+061C, U+200E, U+200F,
/// U+202A-U+202E and U+2066-U+2069 is removed, and the rest is cut to
/// `constants::GONE_FIELD_MAX_BYTES` bytes of UTF-8 at a character boundary,
/// with U+2026 appended when it was cut. Nothing else is changed, and an empty
/// result is no message.
pub fn retired_message(body: &[u8]) -> Option<String> {
    let text = std::str::from_utf8(body).ok()?;
    // serde_json refuses a byte order mark, NaN and a lone surrogate escape,
    // as the other three bindings' readers do.
    let doc: serde_json::Value = serde_json::from_str(text).ok()?;
    let message = doc
        .get("errors")?
        .as_array()?
        .first()?
        .as_object()?
        .get("message")?
        .as_str()?;
    let out = sanitize(message);
    if out.is_empty() { None } else { Some(out) }
}

/// `message` made safe to print: every code point in U+0000-U+001F,
/// U+007F-U+009F, U+061C, U+200E, U+200F, U+202A-U+202E and U+2066-U+2069
/// removed, the rest cut to `constants::GONE_FIELD_MAX_BYTES` bytes of UTF-8 at a
/// character boundary, with U+2026 appended when it was cut. A revocation's
/// advisory strings are made safe the same way (docs/guides/fetch-v1.md,
/// "Build-level revocation").
pub fn sanitize(message: &str) -> String {
    let mut out = String::new();
    for c in message.chars().filter(|c| !removed(*c)) {
        if out.len() + c.len_utf8() > constants::GONE_FIELD_MAX_BYTES {
            out.push('\u{2026}');
            break;
        }
        out.push(c);
    }
    out
}

/// The error text for a retired repository's answer: the URL that was asked,
/// the status that answered, and the registry's message when it sent one.
pub fn retired_text(url: &str, status: u16, body: &[u8]) -> String {
    let text = format!("{url} answered {status} Gone: the repository is retired");
    match retired_message(body) {
        Some(message) => format!("{text}; the registry says: {message}"),
        None => text,
    }
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/retired_tests.rs"]
    mod tests;
}
