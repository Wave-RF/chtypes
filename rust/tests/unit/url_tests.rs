//! `src/ocifetch/url.rs` and `challenge.rs` against the shared table, every row
//! of it, and what the client does with each: a refused URL reaches no
//! transport.

use std::collections::BTreeSet;

use serde_json::Value;

use super::super::challenge;
use super::super::ensure::entry_trust_support::Loopback;
use super::super::http::{AuthConfig, Client, Clock};
use super::*;

/// The rows of one section, which has at least one.
fn rows(section: &str) -> Vec<Value> {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/redirect-rules/cases.json");
    let table: Value = serde_json::from_slice(&std::fs::read(path).expect("the shared table"))
        .expect("the shared table is JSON");
    let rows = table[section].as_array().expect("a section").clone();
    assert!(!rows.is_empty(), "{section} has no row");
    rows
}

/// What a call with `base` answers, with a download token or without.
fn check_base(base: &str, with_token: bool) -> Result<()> {
    AuthConfig::configured(with_token.then_some("t"), &[base.to_string()]).map(|_| ())
}

fn text<'a>(row: &'a Value, key: &str) -> &'a str {
    row[key].as_str().unwrap_or_else(|| panic!("{key}: {row}"))
}

/// The sections this file reads are all there are.
#[test]
fn every_section_of_the_table_has_its_test() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/redirect-rules/cases.json");
    let table: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let sections: BTreeSet<&str> = table
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .filter(|k| !k.starts_with('_'))
        .collect();
    let read = [
        "locations",
        "origins",
        "token_bases",
        "realms",
        "bases",
        "tokens",
        "challenges",
        "download_tokens",
        "printed_origins",
        "printed_objects", // read in printed_objects.rs, over every public object
        "printing_ways",   // read there too
        "malformed_bases", // read in ensure_entry_trust.rs, by every call
        "base_settings",   // read in tests/unsigned_env.rs, from the variable
    ];
    assert_eq!(sections, BTreeSet::from(read));
}

#[test]
fn a_location_leads_where_the_table_says() {
    for row in rows("locations") {
        let from = Url::parse(text(&row, "from")).expect("from");
        let got = from.next_hop(text(&row, "location"));
        match row["to"].as_str() {
            Some(to) => assert_eq!(got.map(|u| u.to_string()), Ok(to.to_string()), "{row}"),
            None => assert!(got.is_err(), "{row}: {got:?}"),
        }
    }
}

/// A relative `Location` is resolved against the path of the URL that sent it,
/// whose query is no part of it, whatever that holds.
#[test]
fn the_query_of_a_url_is_no_directory() {
    let from = Url::parse("https://a.test/v2/r?sig=/Zq7/x").unwrap();
    for (location, to) in [
        ("blob", "https://a.test/v2/blob"),
        ("./blob?a=/b", "https://a.test/v2/blob?a=/b"),
        ("../blob", "https://a.test/blob"),
        ("?a=b", "https://a.test/v2/r?a=b"),
        ("/blob", "https://a.test/blob"),
    ] {
        let got = from.next_hop(location).map(|url| url.to_string());
        assert_eq!(got.as_deref(), Ok(to), "{location}");
    }
}

#[test]
fn an_origin_is_a_scheme_a_host_and_a_port() {
    let mut read = 0;
    for row in rows("origins") {
        let same = row["same"].as_bool().expect("same");
        // A text with a host that is none has no origin.
        let (Ok(a), Ok(b)) = (Url::parse(text(&row, "a")), Url::parse(text(&row, "b"))) else {
            assert!(!same, "{row}");
            continue;
        };
        read += 1;
        assert_eq!(
            (a.same_origin(&b), b.same_origin(&a)),
            (same, same),
            "{row}"
        );
    }
    assert!(read > 10, "only {read} rows are two URLs");
}

#[test]
fn a_realm_is_asked_when_the_table_says() {
    for row in rows("realms") {
        let from = Url::parse(text(&row, "from")).expect("from");
        let got = from.realm(text(&row, "realm"));
        assert_eq!(
            Some(got.is_ok()),
            row["allowed"].as_bool(),
            "{row}: {got:?}"
        );
    }
}

#[test]
fn a_base_is_judged_with_and_without_a_token() {
    for (section, with_token) in [("bases", false), ("token_bases", true)] {
        for row in rows(section) {
            let got = check_base(text(&row, "base"), with_token);
            assert_eq!(
                Some(got.is_ok()),
                row["allowed"].as_bool(),
                "{section} {row}"
            );
            if let Err(e) = got {
                assert_eq!(e.code(), Some("CHTYPES_SOURCE_INCOMPATIBLE"), "{row}");
                assert!(!e.to_string().contains("word"), "{e}");
                let text = e.to_string();
                let why = [
                    constants::ENV_TOKEN_NAME,
                    "the base (not shown) is malformed",
                ];
                assert!(why.iter().any(|why| text.contains(why)), "{e}");
            }
        }
    }
}

/// `token`, `repeat` times when the row says so.
fn token_of(row: &Value) -> String {
    let times = row["repeat"].as_u64().unwrap_or(1);
    text(row, "token").repeat(times as usize)
}

#[test]
fn an_anonymous_token_has_the_form_of_the_table() {
    for row in rows("tokens") {
        let got = is_anonymous_token(&token_of(&row));
        assert_eq!(Some(got), row["allowed"].as_bool(), "{row}");
    }
}

/// The whole text of the refusal, from the option and from the environment: the
/// setting, and neither the token nor its length.
#[test]
fn a_download_token_has_the_form_of_the_table() {
    for row in rows("download_tokens") {
        let token = token_of(&row);
        for setting in [constants::ENV_TOKEN_NAME, "the token option"] {
            let got = check_token(&token, setting).map_err(|e| e.to_string());
            let want = if row["allowed"] == true {
                Ok(())
            } else {
                Err(format!(
                    "CHTYPES_SOURCE_INCOMPATIBLE: {setting} holds a line break or another character that is not allowed"
                ))
            };
            assert_eq!(got, want, "{row}");
        }
    }
}

#[test]
fn a_configured_token_is_refused_before_any_base() {
    let bases = ["http://a.test/r".to_string()];
    let refused = |option: Option<&str>| {
        AuthConfig::configured(option, &bases)
            .err()
            .map(|e| e.to_string())
    };
    assert_eq!(
        refused(Some("Zq7\nMarker")).as_deref(),
        Some(
            "CHTYPES_SOURCE_INCOMPATIBLE: the token option holds a line break or another character that is not allowed"
        )
    );
    assert_eq!(
        refused(Some("Zq7Marker")).as_deref(),
        Some(
            "CHTYPES_SOURCE_INCOMPATIBLE: CHTYPES_DOWNLOAD_TOKEN is set, and it is sent only over https or over http to loopback, not to the base http://a.test/r"
        )
    );
}

#[test]
fn a_challenge_reads_as_the_table_says() {
    for row in rows("challenges") {
        let headers: Vec<String> = row["headers"]
            .as_array()
            .expect("headers")
            .iter()
            .map(|h| h.as_str().expect("a header").to_string())
            .collect();
        let got = challenge::bearer(&headers);
        assert_eq!(
            Some(got.is_ok()),
            row["readable"].as_bool(),
            "{row}: {got:?}"
        );
        let realm = got.ok().flatten().and_then(|p| p.get("realm").cloned());
        assert_eq!(realm.as_deref(), row["realm"].as_str(), "{row}");
    }
}

#[test]
fn a_url_is_shown_as_its_scheme_host_and_path() {
    for (url, want) in [
        ("https://r.test/chtypes/v2", "https://r.test/chtypes/v2"),
        ("https://r.test:8443/x", "https://r.test:8443/x"),
        ("https://u:Zq7@r.test/x", "https://r.test/x"),
        ("https://r.test/x?t=Zq7#Zq7", "https://r.test/x"),
        ("https://r.test?t=Zq7", "https://r.test"),
        ("https://u:Zq7@/x", "https://(unreadable host)"),
        ("https://u:Z@q7@r.test/x", "https://r.test/x"),
        ("https://Z q7/x", "https://(unreadable host)"),
        ("https://r.test:Zq7/x", "https://(unreadable host)"),
        (
            "https://r.test/\u{1b}[31mZq7",
            "https://r.test/(unreadable path)",
        ),
        (
            "https://r.test/\u{202e}Zq7",
            "https://r.test/(unreadable path)",
        ),
        ("file:///srv/a b?c#d", "file:///srv/a b?c#d"),
        ("file://u:Zq7@host/srv", "file://host/srv"),
        ("Zq7", "(not shown)"),
        ("Z q7://r.test", "(not shown)"),
        ("Zq7://r.test/x", "(not shown)"),
        ("httpsx://r.test/x", "(not shown)"),
        ("HTTPS://r.test/x", "https://r.test/x"),
        ("https://R.test/x", "https://R.test/x"),
        ("https://r.test:99999/x", "https://(unreadable host)"),
        ("http://[::1]:80/x", "http://[::1]:80/x"),
    ] {
        assert_eq!(shown(url), want, "{url:?}");
    }
}

/// A host that a server named, in a `Location` or a `realm`, is printed only in
/// the form of the table, and a configured base's by the same rule. A host that is
/// none is not followed or asked, and not printed of a base either.
#[test]
fn a_host_is_printed_as_the_table_says() {
    let from = Url::parse("https://first.test/x").unwrap();
    for row in rows("printed_origins") {
        let (url, printed) = (text(&row, "url"), text(&row, "printed"));
        let unreadable = printed.contains("(unreadable host)");
        match (from.next_hop(url), from.realm(url)) {
            (Ok(led), Ok(asked)) => {
                assert_eq!(led.origin(), printed, "a redirect: {row}");
                assert_eq!(asked.origin(), printed, "a realm: {row}");
                assert_eq!(led.shown_host() == printed, unreadable, "{row}");
            }
            (led, asked) => {
                let refused = Some(Refused::Unparsable);
                assert_eq!((led.err(), asked.err()), (refused, refused), "{row}");
                assert!(unreadable, "{row}");
            }
        }
        let path = if unreadable { "" } else { "/x" };
        assert_eq!(
            super::shown(url),
            format!("{printed}{path}"),
            "a base: {row}"
        );
    }
}

/// A clock no test waits for.
struct NoWait;

impl Clock for NoWait {
    fn now(&self) -> std::time::SystemTime {
        std::time::SystemTime::now()
    }

    fn sleep(&self, _: f64) {}
}

/// Answers each connection with `head`, whose `{port}` is the server's own, and
/// counts them.
fn serve(head: impl Fn(u16) -> Vec<u8> + Send + 'static) -> Loopback {
    use std::io::{Read, Write};
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    Loopback::on(listener, move |mut sock| {
        let mut buf = [0u8; 4096];
        let _ = sock.read(&mut buf);
        let _ = sock.write_all(&head(port));
    })
}

/// Every refused `Location` of the table, as a server sends it: one request, no
/// retry, and nothing of the target in the error.
#[test]
fn a_refused_location_reaches_no_transport() {
    let mut refused = 0;
    for row in rows("locations") {
        // A row whose origin is https has its https case; its text is judged by
        // the same function.
        if row["to"].is_string() || !text(&row, "from").starts_with("http://") {
            continue;
        }
        let location = text(&row, "location").to_string();
        if location.trim() != location || location.contains(['\r', '\n']) {
            continue; // no header value has a blank at its ends, or a line break
        }
        refused += 1;
        let server = serve(move |_| {
            let mut head = b"HTTP/1.1 302 Found\r\nLocation: ".to_vec();
            head.extend_from_slice(location.as_bytes());
            head.extend_from_slice(b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
            head
        });
        let url = format!("http://{}/start", server.address);
        let client = Client::with_clock(Box::new(NoWait));
        let err = client.get(&url, &[], &AuthConfig::default(), 64);
        let requests = client.sent.lock().unwrap().clone();
        let err = err.expect_err("a refused redirect").to_string();
        assert_eq!(requests.len(), 1, "{row}: {requests:?} {err}");
        assert!(err.contains(&url), "{row}: {err}");
    }
    assert!(refused > 10, "only {refused} refused rows were sent");
}

/// Every realm the table refuses for an http origin on loopback, as a server
/// names it: the 401 stands, and no second request is made.
#[test]
fn a_refused_realm_reaches_no_transport() {
    let mut refused = 0;
    for row in rows("realms") {
        if row["allowed"] == true {
            continue;
        }
        let realm = text(&row, "realm")
            .replace('\\', "\\\\")
            .replace('"', "\\\"");
        let from = Url::parse(text(&row, "from")).unwrap();
        // From another origin the realm may be fine here.
        let here = Url::parse("http://127.0.0.1:1/start").unwrap();
        if here.realm(text(&row, "realm")).is_ok() || !from.may_exchange() {
            continue;
        }
        refused += 1;
        let server = serve(move |_| {
            format!("HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Bearer realm=\"{realm}\"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").into_bytes()
        });
        let client = Client::with_clock(Box::new(NoWait));
        let url = format!("http://{}/start", server.address);
        let answer = client.get(&url, &[], &AuthConfig::default(), 64);
        assert_eq!(client.sent.lock().unwrap().len(), 1, "{row}");
        assert_eq!(answer.expect("the 401").status, 401, "{row}");
    }
    assert!(refused > 5, "only {refused} refused rows were sent");
}

/// Only the listed spellings are loopback: a name that merely ends or begins
/// like one is another host.
#[test]
fn a_name_like_a_loopback_one_is_another_host() {
    for (host, loopback) in [
        ("localhost", true),
        ("LocalHost", true),
        ("127.0.0.1", true),
        ("127.9.9.9", true),
        ("[::1]", true),
        ("notlocalhost", false),
        ("a.localhost", false),
        ("localhost.a.test", false),
        ("127.0.0.1.a.test", false),
        ("128.0.0.1", false),
        ("[::2]", false),
    ] {
        let url = Url::parse(&format!("http://{host}/x")).unwrap();
        assert_eq!(url.is_loopback(), loopback, "{host}");
        assert_eq!(url.may_exchange(), loopback, "{host}");
        let base = format!("http://{host}/r");
        assert_eq!(check_base(&base, true).is_ok(), loopback, "{host}");
    }
}

/// Every configured base is judged, whichever place it has in the list.
#[test]
fn every_base_of_a_call_is_judged() {
    let good = "https://a.test/r".to_string();
    for bad in ["https://Zq7Marker@a.test/r", "http://a.test/r"] {
        let bases = [good.clone(), good.clone(), bad.to_string()];
        let refused = AuthConfig::configured(Some("t"), &bases).err();
        let text = refused.expect(bad).to_string();
        assert!(text.starts_with("CHTYPES_SOURCE_INCOMPATIBLE: "), "{text}");
        assert!(!text.contains("Zq7Marker"), "{text}");
    }
    assert!(AuthConfig::configured(Some("t"), &[good]).is_ok());
}

/// What is wrong with a call's token and its bases is named in one order: the
/// token, then what a base is, over all of them, then a token over plain http. A
/// password with a comma in it leaves two bases, and neither is shown.
#[test]
fn a_token_and_bases_are_refused_in_one_order() {
    let split = ["http://bob:111", "222@reg.test/r"].map(String::from);
    let refused = |token: Option<&str>, bases: &[String]| {
        let refused = AuthConfig::configured(token, bases).err();
        refused.map(|e| e.to_string()).unwrap_or_default()
    };
    for bases in [&split[..], &["Zq7 no base".to_string()]] {
        assert_eq!(
            refused(Some("a\nb"), bases),
            "CHTYPES_SOURCE_INCOMPATIBLE: the token option holds a line break or another character that is not allowed"
        );
    }
    for token in [None, Some("t")] {
        assert_eq!(
            refused(token, &split),
            "CHTYPES_SOURCE_INCOMPATIBLE: the base (not shown) was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead"
        );
        let second = ["http://bob:111", "222"].map(String::from);
        assert_eq!(
            refused(token, &second),
            "CHTYPES_SOURCE_INCOMPATIBLE: the base (not shown) is not a URL"
        );
    }
}

/// A `Location` without a host is followed only when the HTTP client reads the
/// joined URL as this SDK does.
#[test]
fn a_relative_location_is_one_the_client_reads_alike() {
    let from = Url::parse("https://a.test/v2/r/x").unwrap();
    for location in ["/x<y", "x>y", "?q=<", "./`"] {
        let got = from.next_hop(location);
        assert_eq!(got.err(), Some(Refused::Unparsable), "{location}");
    }
}

/// The scheme of a base beside a token is read without case.
#[test]
fn a_scheme_in_capitals_is_the_same_beside_a_token() {
    for (base, allowed) in [
        ("HTTP://a.test/r", false),
        ("Http://a.test/r", false),
        ("HTTP://127.0.0.1:5000/r", true),
        ("HTTPS://a.test/r", true),
    ] {
        assert_eq!(check_base(base, true).is_ok(), allowed, "{base}");
        assert!(check_base(base, false).is_ok(), "{base}");
    }
}

/// A base with http or https and no host is refused, however it goes on.
#[test]
fn a_base_without_a_host_is_refused() {
    for rest in ["", "/", "/r", "?x", "#x", ":443/r", ":", ":0?x"] {
        for scheme in ["http", "https", "HTTPS"] {
            let base = format!("{scheme}://{rest}");
            let text = check_base(&base, false).expect_err(&base).to_string();
            assert_eq!(
                text.to_ascii_lowercase(),
                format!(
                    "chtypes_source_incompatible: the base {}://(unreadable host) names no host",
                    scheme.to_ascii_lowercase()
                ),
                "{base}"
            );
        }
    }
}
