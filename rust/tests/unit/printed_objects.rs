//! What a printed object shows of a token and of a base
//! (docs/guides/fetch-v1.md §8, "What a printed object shows"), over
//! `printed_objects` and `printing_ways` of the shared table: the options, what
//! is made from them, and the results, errors and warnings of calls with them,
//! each printed in every way Rust has.
//!
//! A unit test for the reason `registry_stub.rs` gives: the registry a test
//! starts is reached only through the fetch layer's test-only seam.

use std::collections::BTreeSet;
use std::fmt::Debug;
use std::io::{Read as _, Write as _};
use std::marker::PhantomData;
use std::net::TcpListener;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::Value as Json;

use crate::ocifetch::channel;
use crate::ocifetch::constants::{self, ENV_BASES_NAME, ENV_TOKEN_NAME};
use crate::ocifetch::ensure::entry_trust_support::{Build, Key, Loopback, Scratch, Site};
use crate::*;

/// The mark of the process that runs the test which sets the environment.
const ENV_ALONE: &str = "PRINTED_OBJECTS_ALONE";

/// The shared table, or `None` after a loud skip where it is not beside the crate.
fn table() -> Option<Json> {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/redirect-rules/cases.json");
    let Ok(text) = std::fs::read(&path) else {
        eprintln!(
            "SKIPPED (loudly): printed_object_tests: {} is not beside this crate",
            path.display()
        );
        return None;
    };
    Some(serde_json::from_slice(&text).expect("JSON"))
}

#[derive(Debug)]
struct Holder<T> {
    #[allow(dead_code)] // read by its Debug
    field: T,
}

/// `object` in every way `{:?}` and `{:#?}` print it: alone, by reference, as a
/// field and as an element.
fn debugged(object: &impl Debug) -> Vec<String> {
    let (held, listed) = (Holder { field: object }, vec![object]);
    vec![
        format!("{object:?}"),
        format!("{:?}", &object),
        format!("{held:?}"),
        format!("{listed:?}"),
        format!("{object:#?}"),
        format!("{:#?}", &object),
        format!("{held:#?}"),
        format!("{listed:#?}"),
    ]
}

/// The ways of the table that are Rust's are the ones [`debugged`] and the tests
/// below print in.
#[test]
fn every_way_of_the_table_is_known() {
    let Some(table) = table() else { return };
    let ways = table["printing_ways"].as_array().expect("the section");
    let rust: Vec<(&str, Json)> = ways
        .iter()
        .filter(|way| way["language"] == "rust")
        .map(|way| (way["way"].as_str().unwrap(), way["of"].clone()))
        .collect();
    let all = serde_json::json!(["value", "reference", "field", "element of a Vec"]);
    let value = serde_json::json!(["value"]);
    assert_eq!(
        rust,
        [
            ("{:?}", all.clone()),
            ("{:#?}", all),
            ("{}", value.clone()),
            ("serde::Serialize", value),
        ]
    );
}

/// Whether a type has `{}` and Serialize: the inherent constant answers where its
/// bound holds, and the trait's anywhere else.
struct Has<T>(PhantomData<T>);
struct Serializes<T>(PhantomData<T>);
impl<T: std::fmt::Display> Has<T> {
    const YES: bool = true;
}
impl<T: serde::Serialize> Serializes<T> {
    const YES: bool = true;
}
trait Otherwise {
    const YES: bool = false;
}
impl<T> Otherwise for Has<T> {}
impl<T> Otherwise for Serializes<T> {}

macro_rules! types {
    ($($name:ident)*) => {
        [$((stringify!($name), Has::<$name>::YES, Serializes::<$name>::YES)),*]
    };
}

/// No public type has Serialize, and the ones that have `{}` hold no option. The
/// list is every type `lib.rs` exports.
#[test]
fn no_public_type_serializes_and_no_option_displays() {
    const { assert!(Has::<String>::YES && Serializes::<String>::YES) };
    let types = types![
        Advisory AtMergeEntry BatchResult Block BuildInfo CacheFault CallError CancelToken
        Capabilities Column ColumnDefault CompileOptions Computed DeclinedLayer DeclinedSetting
        DeclinedTier DefaultKind DefaultSupport DeferDefaults DiscoverQueryParam DiscoveredColumn
        Discovery DocFlags EngineCell Error ErrorCodeEntry ErrorCodeTable EvalOptions FetchOptions
        Filter FilterOptions FilterOutcome FilterResult FilterRowError Format Framing Header
        InsertOptions InsertResult Library MergeReason Outcome ParamEncoding Posture RawText Reason
        Refusal RefusalSite Registry RegistryOptions Resolved Revocation RowOptions RowResult
        RowsOptions Schema SchemaDescription SchemaReplicated SchemaServer Server ServerProfile
        SetupOptions Source Span Status Transform Value Verdict VerdictBasis
    ];
    let source = include_str!("../../src/lib.rs");
    let mut exported = BTreeSet::new();
    for used in source.split("\npub use ").skip(1) {
        let used = used.split(';').next().unwrap();
        for word in used.split(|c: char| !c.is_alphanumeric() && c != '_') {
            let is_type = word.starts_with(|c: char| c.is_ascii_uppercase())
                && word.contains(|c: char| c.is_ascii_lowercase());
            if is_type && word != "Result" {
                exported.insert(word);
            }
        }
    }
    let listed: BTreeSet<&str> = types.iter().map(|(name, _, _)| *name).collect();
    assert_eq!(listed, exported);
    for (name, displays, serializes) in types {
        assert!(!serializes, "{name} has Serialize");
        let holds = ["FetchOptions", "RegistryOptions", "Registry", "Resolved"];
        assert!(!displays || !holds.contains(&name), "{name} has Display");
    }
}

/// A server that answers a request without `token` with a login of its own which
/// gives that token, and sends every other one on to `site`. Its base, and how
/// many requests held the token; the base answers as long as the server is held.
fn login(site: &Site, token: &str) -> (String, Arc<AtomicUsize>, Loopback) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let front = format!("http://{}", listener.local_addr().unwrap());
    let origin = site.base.strip_suffix("/chtypes/v2").unwrap().to_string();
    let used = Arc::new(AtomicUsize::new(0));
    let (count, own, token) = (used.clone(), front.clone(), token.to_string());
    let server = Loopback::on(listener, move |mut stream| {
        let (mut head, mut byte) = (Vec::new(), [0u8; 1]);
        while !head.ends_with(b"\r\n\r\n") && matches!(stream.read(&mut byte), Ok(1)) {
            head.push(byte[0]);
        }
        let head = String::from_utf8_lossy(&head).into_owned();
        let target = head.split(' ').nth(1).unwrap_or("");
        let (status, body) = if target.starts_with("/login") {
            ("200 OK".to_string(), format!("{{\"token\":\"{token}\"}}"))
        } else if head.contains(&token) {
            count.fetch_add(1, Ordering::SeqCst);
            let on = format!("307 Temporary Redirect\r\nLocation: {origin}{target}");
            (on, String::new())
        } else {
            let realm = format!("WWW-Authenticate: Bearer realm=\"{own}/login\"");
            (format!("401 Unauthorized\r\n{realm}"), String::new())
        };
        let length = format!("Content-Length: {}\r\nConnection: close", body.len());
        let _ = write!(stream, "HTTP/1.1 {status}\r\n{length}\r\n\r\n{body}");
    });
    (format!("{front}/chtypes/v2"), used, server)
}

/// The three objects that hold the options, each printed in every way.
fn objects(fetch: &FetchOptions) -> Vec<String> {
    let options = RegistryOptions {
        fetch: fetch.clone(),
        ..Default::default()
    };
    let registry = Registry::new(options.clone()).expect("construction opens nothing");
    let mut texts = debugged(fetch);
    texts.extend(debugged(&options));
    texts.extend(debugged(&registry));
    texts
}

/// What a fetch and an open with `fetch` return and print.
fn calls(fetch: FetchOptions, answers: bool, what: &str) -> Vec<String> {
    let mut registry = Registry::new(RegistryOptions {
        fetch,
        autofetch: Some(true),
        preload: Vec::new(),
    })
    .expect("construction opens nothing");
    let printed = Arc::new(Mutex::new(Vec::new()));
    let sink = printed.clone();
    registry.on_warning = Some(Box::new(move |warning: &str| {
        sink.lock().unwrap().push(warning.to_string());
    }));
    let mut texts = Vec::new();
    match registry.fetch("26.8") {
        Ok(resolved) => {
            assert!(answers, "{what}");
            texts.extend(debugged(&resolved));
        }
        Err(err) => {
            assert!(!answers, "{what}: {err}");
            texts.extend(debugged(&err));
            texts.push(err.to_string());
        }
    }
    // The build is no library, so an open ends in an error either way.
    let err = registry.for_version("26.8").expect_err(what);
    texts.extend(debugged(&err));
    texts.push(err.to_string());
    texts.extend(debugged(&registry));
    texts.extend(printed.lock().unwrap().drain(..));
    texts
}

/// A token and what a base must not show stand in no printed object, whether they
/// come from the option or from the variable; a base stands as the errors name it.
#[test]
fn no_printed_object_shows_a_token_or_the_secret_of_a_base() {
    const TEST: &str =
        "printed_object_tests::no_printed_object_shows_a_token_or_the_secret_of_a_base";
    let Some(table) = table() else { return };
    if std::env::var(ENV_ALONE).is_err() {
        // The environment is the whole process's, so the test has one of its own.
        let ran = std::process::Command::new(std::env::current_exe().unwrap())
            .args([TEST, "--exact", "--nocapture", "--test-threads=1"])
            .env(ENV_ALONE, "1")
            .output()
            .expect("starting this test binary again");
        let out = String::from_utf8_lossy(&ran.stdout);
        let err = String::from_utf8_lossy(&ran.stderr);
        print!("{out}");
        assert!(
            ran.status.success() && out.contains("test result: ok. 1 passed; 0 failed;"),
            "{TEST}, in a process of its own, did not pass: {err}"
        );
        return;
    }
    let set = |name: &str, value: Option<&str>| {
        // SAFETY: the only test of this process, between its calls.
        unsafe {
            match value {
                Some(value) => std::env::set_var(name, value),
                None => std::env::remove_var(name),
            }
        }
    };
    let _overrides = channel::allow_overrides_for_tests();
    let arch = match std::env::consts::ARCH {
        "x86_64" => "amd64",
        "aarch64" => "arm64",
        other => other,
    };
    let host = constants::PLATFORMS.iter().find(|p| {
        p.architecture == arch && p.os == std::env::consts::OS.replace("macos", "darwin")
    });
    let Some(host) = host else {
        eprintln!("SKIPPED (loudly): {TEST}: this host is not a chtypes platform");
        return;
    };
    let key = Key::new(1);
    let site = Site::start();
    let build = Build::on(host.key, "printed", "26.8.1.1", "20260801.000001");
    site.publish(&build, &[&key]);
    site.tag("26.8", &[&build]);
    let refusing = Site::start();
    refusing.tag("26.8", &[&build]);
    refusing.fail("manifests/26.8", 403);

    let rows = table["printed_objects"].as_array().expect("the section");
    assert!(rows.len() >= 9, "{} rows", rows.len());
    let mut texts_of: Vec<(String, Vec<String>)> = Vec::new();
    for row in rows {
        let name = row["name"].as_str().unwrap();
        let known = [
            "name",
            "token",
            "anonymous_token",
            "base",
            "printed",
            "same_as",
            "hidden",
        ];
        for member in row.as_object().unwrap().keys() {
            assert!(known.contains(&member.as_str()), "{name}: {member}");
        }
        let text = |member: &str| row[member].as_str();
        let hidden: Vec<&str> = row["hidden"]
            .as_array()
            .unwrap()
            .iter()
            .map(|marker| marker.as_str().unwrap())
            .collect();
        assert!(!hidden.is_empty(), "{name}");
        for from_variable in [false, true] {
            let what = format!("{name}, from the variable: {from_variable}");
            let scratch = Scratch::new("printed");
            let with = |base: Option<&str>| {
                let option =
                    |value: Option<&str>| value.filter(|_| !from_variable).map(ToString::to_string);
                let variable =
                    |value: Option<&'_ str>| value.filter(|_| from_variable).map(str::to_string);
                set(ENV_BASES_NAME, variable(base).as_deref());
                set(ENV_TOKEN_NAME, variable(text("token")).as_deref());
                FetchOptions {
                    bases: option(base).map(|base| vec![base]),
                    token: option(text("token")),
                    ..Default::default()
                }
            };
            let calling = |base: &str| FetchOptions {
                cache_dir: Some(scratch.cache().to_string_lossy().into_owned()),
                system_dirs: Some(vec![scratch.system()]),
                trusted_keys: Some(vec![key.hex.clone()]),
                ..with(Some(base))
            };
            let shown = objects(&with(text("base")));
            if let Some(printed) = text("printed") {
                for text in shown.iter().filter(|_| !from_variable) {
                    assert!(text.contains(&format!("{printed:?}")), "{what}: {text}");
                }
            }
            if text("token").is_some() && !from_variable {
                let unset = objects(&with(None).without_token());
                assert_ne!(shown, unset, "{what}: that there is a token shows");
            }
            let mut texts = shown.clone();
            if let Some(token) = text("anonymous_token") {
                let (base, used, _server) = login(&site, token);
                texts.extend(calls(calling(&base), true, &what));
                assert_ne!(used.load(Ordering::SeqCst), 0, "{what}: no token was used");
                let (base, used, _server) = login(&refusing, token);
                std::fs::remove_dir_all(scratch.cache()).unwrap();
                texts.extend(calls(calling(&base), false, &what));
                assert_ne!(used.load(Ordering::SeqCst), 0, "{what}: no token was used");
            } else if let Some(base) = text("base") {
                // A base that names a host is given as one on loopback, with the
                // same query or fragment, which no address has; any other one is
                // refused as it is.
                let named = "https://zz-host.test/zz-path";
                let end = base.strip_prefix(named);
                let base = end.map_or(base.to_string(), |end| format!("{}{end}", site.base));
                let answers = end == Some("");
                texts.extend(calls(calling(&base), answers, &what));
                if let Some(end) = end {
                    let _ = std::fs::remove_dir_all(scratch.cache());
                    let base = format!("{}{end}", refusing.base);
                    texts.extend(calls(calling(&base), false, &what));
                }
            } else {
                texts.extend(calls(calling(&site.base), true, &what));
                std::fs::remove_dir_all(scratch.cache()).unwrap();
                texts.extend(calls(calling(&refusing.base), false, &what));
            }
            for text in &texts {
                for marker in &hidden {
                    assert!(!text.contains(marker), "{what}: {marker} in {text}");
                }
            }
            if let Some(same) = text("same_as") {
                let same = format!("{same}, from the variable: {from_variable}");
                let (_, other) = texts_of.iter().find(|(of, _)| *of == same).unwrap();
                assert_eq!(&shown, other, "{what}");
            }
            texts_of.push((what, shown));
        }
    }
}

impl FetchOptions {
    fn without_token(self) -> FetchOptions {
        FetchOptions {
            token: None,
            ..self
        }
    }
}
