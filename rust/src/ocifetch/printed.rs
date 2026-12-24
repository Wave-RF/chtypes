//! How this crate prints text for people: the command line's output, and the
//! lines an open writes on standard error itself.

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

/// A path where a script reads it, always on one line: every control character,
/// the line feed and the tab too, U+2028 and U+2029 as `\u{…}`. Everything else
/// stays as it is.
pub fn one_line(path: &std::path::Path) -> String {
    let mut out = String::new();
    for c in path.display().to_string().chars() {
        if c.is_control() || matches!(c, '\u{2028}' | '\u{2029}') {
            out.extend(c.escape_unicode());
        } else {
            out.push(c);
        }
    }
    out
}
