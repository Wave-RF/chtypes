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
