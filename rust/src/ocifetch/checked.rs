//! What becomes part of a request or of a path (docs/guides/fetch-v1.md §3,
//! "Checked names"): one function for each kind, which judges a name whole and as
//! it stands. Whatever builds an address or a path takes only what these let
//! through. `tests/fixtures/checked-names/cases.json` is the table every binding
//! answers alike.

use std::net::{Ipv4Addr, Ipv6Addr};
use std::path::PathBuf;

use super::constants;
use super::error::{Error, Result};
use super::printed::length_and_hash;
use super::url::{self, Url};

/// A version or a tag: `[A-Za-z0-9_][A-Za-z0-9._-]{0,127}`.
pub fn is_tag(text: &str) -> bool {
    let word = |b: u8| b.is_ascii_alphanumeric() || b == b'_';
    text.len() <= 128
        && text.bytes().next().is_some_and(word)
        && text.bytes().all(|b| word(b) || matches!(b, b'.' | b'-'))
}

/// 64 lowercase hex digits: a blob's or an entry's name.
pub fn is_hex64(text: &str) -> bool {
    text.len() == 64 && text.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// `sha256:` and 64 lowercase hex digits.
pub fn is_digest(text: &str) -> bool {
    text.strip_prefix("sha256:").is_some_and(is_hex64)
}

/// A platform, known to this SDK or not: two to four parts of `[a-z0-9_]+`, joined
/// by `-`, at most 64 characters in all.
pub fn is_platform(text: &str) -> bool {
    let part = |part: &str| {
        let of = |b: u8| matches!(b, b'a'..=b'z' | b'0'..=b'9' | b'_');
        !part.is_empty() && part.bytes().all(of)
    };
    text.len() <= 64 && (2..=4).contains(&text.split('-').count()) && text.split('-').all(part)
}

/// An OCI repository name: parts of `[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*`, joined by
/// `/`.
pub fn is_repository(text: &str) -> bool {
    let word = |c: char| matches!(c, 'a'..='z' | '0'..='9');
    text.split('/').all(|part| {
        part.starts_with(word)
            && part.ends_with(word)
            && part.split(word).all(|between| {
                matches!(between, "" | "." | "_" | "__") || between.bytes().all(|b| b == b'-')
            })
    })
}

/// A host, of a configured address, of where a redirect leads and of a `realm`: a
/// name, an IPv4 address or an IPv6 address in its brackets.
///
/// Some parsers read a name whose last label is a number as an address and others
/// do not, so such a host has to be the one spelling all of them read alike: four
/// decimal numbers. The dotted form of an IPv6 address and a zone are refused for
/// the same reason.
pub fn is_host(host: &str) -> bool {
    if let Some(inner) = host.strip_prefix('[') {
        return inner
            .strip_suffix(']')
            .is_some_and(|a| !a.contains('.') && a.parse::<Ipv6Addr>().is_ok());
    }
    let last = host.rsplit('.').next().unwrap_or_default();
    let hex = last.strip_prefix("0x").or(last.strip_prefix("0X"));
    let number = match hex {
        Some(digits) => digits.bytes().all(|b| b.is_ascii_hexdigit()),
        None => !last.is_empty() && last.bytes().all(|b| b.is_ascii_digit()),
    };
    if number {
        return host.parse::<Ipv4Addr>().is_ok();
    }
    host.split('.').all(|label| {
        (1..=63).contains(&label.len())
            && !label.starts_with('-')
            && !label.ends_with('-')
            && label
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
    })
}

/// The number of a port that can be used: one to five digits, from 1 to 65535.
pub fn port(text: &str) -> Option<u16> {
    let digits = (1..=5).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_digit());
    text.parse().ok().filter(|port| digits && *port > 0)
}

/// `<host>` or `<host>:<port>`, divided, the port as it is written, whether it can
/// be used or not. `None` for a host that is none and for a second `:` behind it.
pub fn host_and_port(authority: &str) -> Option<(&str, Option<&str>)> {
    let end = if authority.starts_with('[') {
        authority.find(']')? + 1
    } else {
        authority.find(':').unwrap_or(authority.len())
    };
    let (host, rest) = authority.split_at(end);
    let port = match rest.strip_prefix(':') {
        Some(port) if !port.contains(':') => Some(port),
        None if rest.is_empty() => None,
        _ => return None,
    };
    is_host(host).then_some((host, port))
}

/// The address of a registry, as every request uses it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Address {
    /// Its scheme in lower case, and no `/` at its end.
    pub text: String,
    /// Whether its port can be used. One that cannot is an address that cannot be
    /// reached, not a malformed one, and its path was not judged.
    pub port_usable: bool,
    /// The folder a `file://` address names, decoded.
    pub folder: Option<PathBuf>,
}

/// Every address of a call, judged before the first request, or the refusal of
/// one. A base that is no address at all ([`Refusal::NoAddress`]) is named before
/// one that is malformed in another way, wherever they stand in the list: a
/// password with a comma in it leaves both.
pub fn addresses(bases: &[String]) -> Result<Vec<Address>> {
    let judged: Vec<_> = bases.iter().map(|base| judge(base)).collect();
    let no_address = |judged: &&std::result::Result<Address, Refusal>| {
        matches!(judged, Err(Refusal::NoAddress(_)))
    };
    if let Some(Err(refusal)) = judged.iter().find(no_address) {
        return Err(refusal.clone().into());
    }
    judged.into_iter().map(|one| Ok(one?)).collect()
}

/// A configured registry address, or why no call can use it (§2, rule 9).
pub fn address(base: &str) -> Result<Address> {
    Ok(judge(base)?)
}

/// Why a base is not used.
#[derive(Clone)]
enum Refusal {
    /// It is no URL, has another scheme, user information or no host.
    NoAddress(String),
    Malformed,
}

impl From<Refusal> for Error {
    fn from(refusal: Refusal) -> Error {
        Error::SourceIncompatible(match refusal {
            Refusal::NoAddress(why) => why,
            Refusal::Malformed => "the base (not shown) is malformed".to_string(),
        })
    }
}

/// What is wrong with a base is looked for in one order: the scheme, user
/// information, a host that is missing, a character no address has, the host, the
/// port, the path.
fn judge(base: &str) -> std::result::Result<Address, Refusal> {
    let refused = |why: String| Err(Refusal::NoAddress(why));
    let malformed = || Err(Refusal::Malformed);
    let divided = url::divide_scheme(base);
    if divided.is_some_and(|(scheme, _)| !url::is_used_scheme(scheme)) {
        return refused(
            "the base (not shown) has a scheme that is not https, http or file".to_string(),
        );
    }
    let rest = divided.map_or(base, |(_, rest)| rest);
    let (authority, path) = rest.split_at(rest.find(['/', '?', '#']).unwrap_or(rest.len()));
    if authority.contains('@') {
        return refused(format!(
            "the base {} was given with user information, which is not accepted; set {} instead",
            url::shown(base),
            constants::ENV_TOKEN_NAME
        ));
    }
    let Some((scheme, _)) = divided else {
        return refused("the base (not shown) is not a URL".to_string());
    };
    let scheme = scheme.to_ascii_lowercase();
    let file = scheme == "file";
    let port_alone = |port: &str| !port.contains(':');
    if !file && (authority.is_empty() || authority.strip_prefix(':').is_some_and(port_alone)) {
        return refused(format!(
            "the base {scheme}://(unreadable host) names no host"
        ));
    }
    let text = format!("{scheme}://{}", rest.trim_end_matches('/'));
    if file {
        return match folder(path).filter(|_| authority.is_empty()) {
            Some(folder) => Ok(Address {
                text,
                port_usable: true,
                folder: Some(folder),
            }),
            None => malformed(),
        };
    }
    let graphic = |b: u8| b.is_ascii_graphic() && !matches!(b, b'%' | b'\\' | b'?' | b'#');
    if !rest.bytes().all(graphic) {
        return malformed();
    }
    let Some((_, named)) = host_and_port(authority) else {
        return malformed();
    };
    let port_usable = named.is_none_or(|named| port(named).is_some());
    if port_usable {
        let path = path.strip_prefix('/').unwrap_or_default();
        // The HTTP client's own parser has to read the address as well.
        if !is_repository(path.trim_end_matches('/')) || Url::parse(&text).is_err() {
            return malformed();
        }
    }
    Ok(Address {
        text,
        port_usable,
        folder: None,
    })
}

/// The folder the path of a `file://` address names: decoded once, absolute, and
/// with no part that is `.` or `..`.
fn folder(path: &str) -> Option<PathBuf> {
    let control = |c: char| c < ' ' || c == '\x7f';
    let refused = |c: char| control(c) || c == '\\';
    if !path.starts_with('/') || path.contains(refused) || path.contains(['?', '#']) {
        return None;
    }
    let decoded = decoded(path.trim_end_matches('/'))?;
    let parts = || decoded.split('/');
    let named = parts().any(|part| !part.is_empty());
    let there = !decoded.contains(refused) && !parts().any(|part| matches!(part, "." | ".."));
    (named && there).then(|| PathBuf::from(&decoded))
}

/// `path` with each `%` and its two hex digits as the octet they stand for. `None`
/// for a `%` without them, for an encoded `/` and for what is no UTF-8.
fn decoded(path: &str) -> Option<String> {
    let hex = |b: u8| char::from(b).to_digit(16);
    let mut out = Vec::with_capacity(path.len());
    let mut bytes = path.bytes();
    while let Some(b) = bytes.next() {
        out.push(match b {
            b'%' => {
                let octet = hex(bytes.next()?)? * 16 + hex(bytes.next()?)?;
                u8::try_from(octet).ok().filter(|octet| *octet != b'/')?
            }
            _ => b,
        });
    }
    String::from_utf8(out).ok()
}

/// Refuses a platform the caller asked for that is none this SDK knows.
pub fn asked_platform(platform: &str) -> Result<()> {
    let known = || constants::PLATFORMS.iter().map(|p| p.key);
    if is_platform(platform) && known().any(|key| key == platform) {
        return Ok(());
    }
    Err(Error::InvalidInput(format!(
        "platform {platform:?} is not one of {:?}",
        known().collect::<Vec<_>>()
    )))
}

/// Refuses a digest the caller asked for that is none.
pub fn asked_digest(digest: &str) -> Result<()> {
    if is_digest(digest) {
        return Ok(());
    }
    Err(Error::InvalidInput(format!(
        "{digest:?} is not a digest (sha256: and 64 lowercase hex digits)"
    )))
}

/// Refuses a digest in a registry's document that is none.
pub fn registry_digest(digest: &str) -> Result<()> {
    if is_digest(digest) {
        return Ok(());
    }
    Err(Error::ArtifactCorrupt(format!(
        "a document is named by {}, which is not a digest",
        length_and_hash(digest)
    )))
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/checked_names.rs"]
    mod tests;
}
