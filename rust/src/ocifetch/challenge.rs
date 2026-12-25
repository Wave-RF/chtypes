//! How the `WWW-Authenticate` of a 401 is read (docs/guides/fetch-v1.md §2; the
//! grammar is RFC 9110 §11). `tests/fixtures/redirect-rules/cases.json` is the
//! table every binding answers alike.

use std::collections::HashMap;

/// A challenge's parameters, by their names in lower case.
pub type Params = HashMap<String, String>;

/// The list of challenges cannot be read to its end, or the first Bearer one
/// names a parameter twice.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Unread;

/// What the first `Bearer` challenge in `fields`, the `WWW-Authenticate` fields
/// of one answer in their order, asks for: its parameters, or `None` when there
/// is no such challenge.
pub fn bearer(fields: &[String]) -> Result<Option<Params>, Unread> {
    let list = fields.join(",");
    let mut rest = list.as_str();
    // The first Bearer challenge, and whether it names a parameter twice.
    let mut found: Option<(Params, bool)> = None;
    let mut open = Open::Nothing;
    // Set between a scheme and its first parameter, which no comma divides.
    let mut in_scheme = false;
    loop {
        if !in_scheme {
            rest = rest.trim_start_matches([' ', '\t', ',']);
            if rest.is_empty() {
                break;
            }
        }
        let (name, after) = cut_token(rest);
        if name.is_empty() {
            return Err(Unread);
        }
        let name = name.to_ascii_lowercase();
        if let Some(value) = skip_blank(after).strip_prefix('=') {
            let (value, after) = cut_value(skip_blank(value)).ok_or(Unread)?;
            if open == Open::Nothing || !element_ends(after) {
                return Err(Unread);
            }
            if let (Open::Bearer, Some((params, repeated))) = (open, &mut found) {
                *repeated |= params.insert(name, value).is_some();
            }
            (rest, in_scheme) = (after, false);
            continue;
        }
        if in_scheme {
            return Err(Unread);
        }
        open = Open::Other;
        if name == "bearer" && found.is_none() {
            found = Some((Params::new(), false));
            open = Open::Bearer;
        }
        if element_ends(after) {
            if !after.starts_with(' ') {
                open = Open::Nothing; // parameters follow a scheme only after a space
            }
            rest = after;
            continue;
        }
        rest = after.trim_start_matches(' ');
        if rest.len() == after.len() {
            return Err(Unread);
        }
        let value = token68(rest);
        if value > 0 && element_ends(&rest[value..]) {
            (rest, open) = (&rest[value..], Open::Nothing);
            continue;
        }
        in_scheme = true;
    }
    match found {
        Some((_, true)) => Err(Unread),
        Some((params, false)) => Ok(Some(params)),
        None => Ok(None),
    }
}

/// The challenge the next parameter belongs to.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Open {
    /// None: a parameter here is no part of the grammar.
    Nothing,
    /// The first Bearer one.
    Bearer,
    /// Any other, whose parameters are read and dropped.
    Other,
}

fn skip_blank(s: &str) -> &str {
    s.trim_start_matches([' ', '\t'])
}

/// Whether an element of the list ends where `s` begins.
fn element_ends(s: &str) -> bool {
    let s = skip_blank(s);
    s.is_empty() || s.starts_with(',')
}

/// The length of the other form of a challenge `s` begins with: one value and
/// no parameters. 0 for none.
fn token68(s: &str) -> usize {
    let body = s
        .bytes()
        .take_while(|b| {
            b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'~' | b'+' | b'/' | b'-')
        })
        .count();
    if body == 0 {
        return 0;
    }
    body + s[body..].bytes().take_while(|b| *b == b'=').count()
}

/// `s` after the token it begins with, which is empty when it begins with none.
fn cut_token(s: &str) -> (&str, &str) {
    let end = s
        .bytes()
        .take_while(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(b))
        .count();
    s.split_at(end)
}

/// `s` after the value of a parameter it begins with: a token, or a quoted
/// string, in which a backslash stands for the character after it.
fn cut_value(s: &str) -> Option<(String, &str)> {
    let Some(quoted) = s.strip_prefix('"') else {
        let (value, rest) = cut_token(s);
        return (!value.is_empty()).then(|| (value.to_string(), rest));
    };
    let mut value = String::new();
    let mut chars = quoted.char_indices();
    while let Some((at, c)) = chars.next() {
        let c = match c {
            '"' => return Some((value, &quoted[at + 1..])),
            '\\' => chars.next()?.1,
            c => c,
        };
        if c != '\t' && c.is_ascii_control() {
            return None;
        }
        value.push(c);
    }
    None
}
