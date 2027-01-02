//! Where a request may go (docs/guides/fetch-v1.md §2, "Redirects and
//! credentials"). One place reads every URL that is not this module's own: a
//! `Location`, the `realm` of a Bearer challenge and a configured base. Each is
//! decided on its text first; the HTTP client's parser reads it only
//! afterwards, and a URL whose host or port it reads differently is refused.
//! `tests/fixtures/redirect-rules/cases.json` is the table every binding
//! answers alike.
//!
//! A URL is printed through [`shown`] (one this client started from) or
//! [`Url::origin`] (one a server sent), never as it is.

use std::net::Ipv4Addr;

use super::checked;
use super::constants;
use super::error::{Error, Result};

/// Why a URL is not used. Its text never holds any part of the URL.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refused {
    /// It names a scheme other than http and https.
    Scheme,
    /// It is not a URL this module reads.
    Unparsable,
    /// It leads from https to http.
    Downgrade,
    /// A token exchange for a request made over plain http.
    Origin,
}

impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Refused::Scheme => "it names a scheme other than http and https",
            Refused::Unparsable => "it is not a URL this SDK reads",
            Refused::Downgrade => "it leads from https to http",
            Refused::Origin => "the request was not made over https, nor over http to loopback",
        })
    }
}

/// An http or https URL, without user information or a fragment.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Url {
    /// `http` or `https`.
    pub scheme: String,
    /// The host as it was written, an IPv6 address in its brackets.
    pub host: String,
    /// The port as it was written, one that can be used.
    pub port: Option<String>,
    /// Path plus an optional `?query`, always starting with `/`.
    pub path: String,
}

/// Whether `text` has only the characters a URL sent in a header can have:
/// printable ASCII, without a space, and without a backslash, which some
/// parsers read as a slash.
fn url_text(text: &str) -> bool {
    !text.is_empty()
        && text
            .bytes()
            .all(|b| (0x21..0x7f).contains(&b) && b != b'\\')
}

/// The scheme `text` starts with, when it starts with one: what makes a
/// `Location` name a scheme rather than a path.
fn scheme_of(text: &str) -> Option<&str> {
    let (scheme, _) = text.split_once(':')?;
    let mut bytes = scheme.bytes();
    let named = bytes.next().is_some_and(|b| b.is_ascii_alphabetic())
        && bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'.' | b'-'));
    named.then_some(scheme)
}

impl Url {
    /// Reads a whole http or https URL.
    pub fn parse(text: &str) -> std::result::Result<Url, Refused> {
        if !url_text(text) {
            return Err(Refused::Unparsable);
        }
        let named = scheme_of(text).ok_or(Refused::Unparsable)?;
        let scheme = named.to_ascii_lowercase();
        let rest = text[named.len() + 1..]
            .strip_prefix("//")
            .filter(|_| scheme == "http" || scheme == "https")
            .ok_or(Refused::Scheme)?;
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        let (host, port) = checked::host_and_port(&rest[..end]).ok_or(Refused::Unparsable)?;
        if port.is_some_and(|port| checked::port(port).is_none()) {
            return Err(Refused::Unparsable);
        }
        let path = without_fragment(&rest[end..]);
        let url = Url {
            scheme,
            host: host.to_string(),
            port: port.map(str::to_string),
            path: if path.starts_with('/') {
                path.to_string()
            } else {
                format!("/{path}")
            },
        };
        url.read_alike()
    }

    /// This URL, when the HTTP client's own parser finds the same scheme, host
    /// and port in its text.
    fn read_alike(self) -> std::result::Result<Url, Refused> {
        let uri: ureq::http::Uri = self.to_string().parse().map_err(|_| Refused::Unparsable)?;
        let same = uri.scheme_str() == Some(self.scheme.as_str())
            && uri.host() == Some(self.host.as_str())
            && uri.port_u16() == self.port_number()
            && uri.authority().is_some_and(|a| !a.as_str().contains('@'));
        if same {
            Ok(self)
        } else {
            Err(Refused::Unparsable)
        }
    }

    /// Where a `Location` this URL sent leads, or why it is not followed.
    pub fn next_hop(&self, location: &str) -> std::result::Result<Url, Refused> {
        if !url_text(location) {
            return Err(Refused::Unparsable);
        }
        let next = if scheme_of(location).is_some() {
            Url::parse(location)?
        } else if location.starts_with("//") {
            Url::parse(&format!("{}:{location}", self.scheme))?
        } else {
            Url {
                path: self.resolve_path(without_fragment(location)),
                ..self.clone()
            }
            .read_alike()?
        };
        if self.scheme == "https" && next.scheme != "https" {
            return Err(Refused::Downgrade);
        }
        Ok(next)
    }

    /// A relative reference against this URL's path (RFC 3986 §5.2). This URL's
    /// query is no part of its directory.
    fn resolve_path(&self, reference: &str) -> String {
        let (own_path, _) = divide_query(&self.path);
        let (path, query) = divide_query(reference);
        if path.is_empty() {
            return if query.is_empty() {
                self.path.clone()
            } else {
                format!("{own_path}{query}")
            };
        }
        let whole = if path.starts_with('/') {
            path.to_string()
        } else {
            let directory = own_path.rfind('/').map_or("/", |i| &own_path[..=i]);
            format!("{directory}{path}")
        };
        format!("{}{query}", without_dot_segments(&whole))
    }

    /// The token endpoint a Bearer challenge this URL sent names, or why it is
    /// not asked: a token is exchanged only for a request made over https or
    /// over http to loopback, and only at an https realm, which for loopback
    /// http may also be a loopback http one.
    pub fn realm(&self, realm: &str) -> std::result::Result<Url, Refused> {
        if !self.may_exchange() {
            return Err(Refused::Origin);
        }
        let url = Url::parse(realm)?;
        if url.scheme != "https" && (self.scheme == "https" || !url.is_loopback()) {
            return Err(Refused::Downgrade);
        }
        Ok(url)
    }

    /// Whether a 401 from this URL may be answered with a token at all.
    pub fn may_exchange(&self) -> bool {
        self.scheme == "https" || self.is_loopback()
    }

    /// The same scheme, host and port: the host without ASCII case and with no
    /// other folding, a missing port the scheme's own.
    pub fn same_origin(&self, other: &Url) -> bool {
        self.scheme == other.scheme
            && self.host.eq_ignore_ascii_case(&other.host)
            && self.effective_port() == other.effective_port()
    }

    fn port_number(&self) -> Option<u16> {
        self.port.as_deref().and_then(checked::port)
    }

    fn effective_port(&self) -> u16 {
        self.port_number()
            .unwrap_or(if self.scheme == "https" { 443 } else { 80 })
    }

    /// [`is_loopback_host`] of its host.
    pub fn is_loopback(&self) -> bool {
        is_loopback_host(&self.host)
    }

    /// Where a redirect led, or what a realm names, as a message shows it: a
    /// scheme and a host with its port.
    pub fn origin(&self) -> String {
        if !printable_host(&self.host) {
            return format!("{}://(unreadable host)", self.scheme);
        }
        match &self.port {
            Some(port) => format!("{}://{}:{port}", self.scheme, self.host),
            None => format!("{}://{}", self.scheme, self.host),
        }
    }

    /// The host, as a message may name it: one that is not printed is named with
    /// its scheme, as [`Url::origin`] names it.
    pub fn shown_host(&self) -> String {
        if printable_host(&self.host) {
            self.host.clone()
        } else {
            self.origin()
        }
    }
}

impl std::fmt::Display for Url {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}://{}", self.scheme, self.host)?;
        if let Some(port) = &self.port {
            write!(f, ":{port}")?;
        }
        f.write_str(&self.path)
    }
}

fn without_fragment(text: &str) -> &str {
    text.split('#').next().unwrap_or("")
}

/// `text` before its `?`, and the rest with it.
fn divide_query(text: &str) -> (&str, &str) {
    text.split_at(text.find('?').unwrap_or(text.len()))
}

/// RFC 3986 §5.2.4, over an absolute path.
fn without_dot_segments(path: &str) -> String {
    let mut out: Vec<&str> = Vec::new();
    let mut segments = path.split('/').skip(1).peekable();
    while let Some(segment) = segments.next() {
        let last = segments.peek().is_none();
        match segment {
            "." | ".." => {
                if segment == ".." {
                    out.pop();
                }
                if last {
                    out.push("");
                }
            }
            _ => out.push(segment),
        }
    }
    format!("/{}", out.join("/"))
}

/// Whether a host's text names loopback: `localhost` in any case, four decimal
/// numbers without leading zeros in 127.0.0.0/8, or `[::1]`. Every other spelling
/// of a loopback address is not loopback here.
fn is_loopback_host(host: &str) -> bool {
    let decimal = host.parse::<Ipv4Addr>();
    host.eq_ignore_ascii_case("localhost")
        || host == "[::1]"
        || decimal.is_ok_and(|address| address.octets()[0] == 127)
}

/// Whether a message may hold `host`, which [`checked::is_host`] let through: one
/// longer than 255 bytes, without its brackets, is not printed.
fn printable_host(host: &str) -> bool {
    host.trim_matches(['[', ']']).len() <= 255
}

/// Whether `scheme`, in any case, is one a base may have.
pub fn is_used_scheme(scheme: &str) -> bool {
    ["https", "http", "file"]
        .iter()
        .any(|used| scheme.eq_ignore_ascii_case(used))
}

/// `text`, divided at the `://` behind the scheme it starts with, when it starts
/// with one.
pub fn divide_scheme(text: &str) -> Option<(&str, &str)> {
    text.split_once("://")
        .filter(|(scheme, _)| scheme_of(text) == Some(*scheme))
}

/// A URL this client started from, as a message shows it: its scheme, its host
/// with the port, and its path, never user information, a query or a fragment
/// (which a `file` URL does not have: those characters are its path's). A host
/// or a path that is no text to print is not shown at all, and nothing is shown of
/// a text without a scheme or with one no base has.
pub fn shown(text: &str) -> String {
    let Some((scheme, rest)) = divide_scheme(text).filter(|(scheme, _)| is_used_scheme(scheme))
    else {
        return "(not shown)".to_string();
    };
    let scheme = scheme.to_ascii_lowercase();
    let file = scheme == "file";
    let rest = if file {
        rest
    } else {
        &rest[..rest.find(['?', '#']).unwrap_or(rest.len())]
    };
    let (authority, path) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
    let authority = &authority[authority.rfind('@').map_or(0, |at| at + 1)..];
    let readable = checked::host_and_port(authority).is_some_and(|(host, port)| {
        printable_host(host) && port.is_none_or(|port| checked::port(port).is_some())
    });
    if !readable && !(file && authority.is_empty()) {
        return format!("{scheme}://(unreadable host)");
    }
    let path = if path.chars().all(printable) {
        path
    } else {
        "/(unreadable path)"
    };
    format!("{scheme}://{authority}{path}")
}

/// Whether a character of a path is one to print: no control or formatting
/// character, no separator but the space, no private or unassigned one that
/// `char`'s own escaping would write as an escape.
fn printable(c: char) -> bool {
    c.is_ascii_graphic() || c.escape_debug().eq(std::iter::once(c))
}

/// Refuses `base`, a checked address, beside a configured download token when it is
/// plain http to a host that is not loopback, whatever its port is. The message
/// does not hold the token.
pub fn check_token_base(base: &str) -> Result<()> {
    let authority = base
        .strip_prefix("http://")
        .map(|rest| rest.split('/').next().unwrap_or_default());
    let host = authority.and_then(checked::host_and_port);
    if authority.is_none() || host.is_some_and(|(host, _)| is_loopback_host(host)) {
        return Ok(());
    }
    Err(Error::SourceIncompatible(format!(
        "{} is set, and it is sent only over https or over http to loopback, not to the base {}",
        constants::ENV_TOKEN_NAME,
        shown(base)
    )))
}

/// Refuses a configured download token that cannot be sent as it is, for every
/// call, whatever its bases are. `setting` is where it came from. The message
/// holds neither the token nor its length.
pub fn check_token(token: &str, setting: &str) -> Result<()> {
    if token.is_empty() || is_token_form(token) {
        return Ok(());
    }
    Err(token_refused(setting))
}

/// [`check_token`]'s refusal.
pub fn token_refused(setting: &str) -> Error {
    Error::SourceIncompatible(format!(
        "{setting} holds a line break or another character that is not allowed"
    ))
}

/// Whether `token` has the form of a Bearer credential (RFC 6750 §2.1):
/// `[A-Za-z0-9._~+/-]+=*`.
pub fn is_token_form(token: &str) -> bool {
    let body = token.trim_end_matches('=');
    !body.is_empty()
        && body.bytes().all(|b| {
            b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'~' | b'+' | b'/' | b'-')
        })
}

/// Whether a realm's answer is a token to send.
pub fn is_anonymous_token(token: &str) -> bool {
    token.len() <= constants::ANONYMOUS_TOKEN_MAX_BYTES && is_token_form(token)
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/url_tests.rs"]
    mod tests;
}
