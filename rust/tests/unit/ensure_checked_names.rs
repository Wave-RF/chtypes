//! Unit tests of `src/ocifetch/ensure.rs`, `tags.rs`, `oci.rs` and `http.rs`:
//! where a call judges what it was given (docs/guides/fetch-v1.md §2 and §3,
//! "Checked names"): before a request, before the cache, and in one order.
//! Compiled into `ensure` under `cfg(test)` with `#[path]`, outside the published
//! crate. The registry, its builds and its keys are made in the test
//! (`entry_trust_support.rs`); the names themselves are the shared table's
//! (`checked_names.rs`).

use std::path::Path;
use std::time::{Duration, Instant};

use super::super::http::Client;
use super::super::lock::{self, Lock, LockEntry};
use super::super::{resolve, tags};
use super::entry_trust_support::{Build, Key, PLATFORM, Scratch, Site, digest};
use super::*;

/// A registry that serves `build` as "26.8", signed by `key`, and a tag list.
fn registry(build: &Build, key: &Key) -> Site {
    let site = Site::start();
    site.publish(build, &[key]);
    site.tag("26.8", &[build]);
    site.serve("tags/list", br#"{"name":"chtypes/v2","tags":["26.8"]}"#);
    site
}

/// One call a caller makes with the bases it gives.
type Call<'a> = (&'a str, Box<dyn Fn(Options) -> Result<()> + 'a>);

/// The calls that read a download token: a fetch, a resolve, a list, and the
/// fetch of a signed document.
fn calls(build: &Build) -> Vec<Call<'_>> {
    vec![
        ("fetch", Box::new(|o| ensure("26.8", o).map(|_| ()))),
        (
            "resolve",
            Box::new(|o| resolve::resolve("26.8", o).map(|_| ())),
        ),
        (
            "list",
            Box::new(|o| tags::published_versions(&o).map(|_| ())),
        ),
        (
            "fetch_signed",
            Box::new(|mut o| {
                let bases = o.bases.clone().unwrap();
                let kind = constants::PREDICATE_TYPE_FIXTURES;
                fetch_signed(&bases, &build.manifest, kind, &mut o).map(|_| ())
            }),
        ),
    ]
}

/// A download token with a line break is refused by every call that reads one,
/// before a request, and no part of it is printed.
#[test]
fn a_token_with_a_line_break_is_refused_and_not_printed() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "token-line-break");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    for token in [
        "Zq7Marker\nZq7Marker",
        "Zq7Marker\r\nX-Zq7Marker: 1",
        "Zq7Marker\n",
        "\rZq7Marker",
    ] {
        for (what, call) in calls(&build) {
            let scratch = Scratch::new(name);
            let err = call(Options {
                token: Some(token.to_string()),
                ..scratch.options(&[&site], &key)
            })
            .expect_err(what);
            assert_eq!(
                format!("{err} {err:?}"),
                "CHTYPES_SOURCE_INCOMPATIBLE: the token option holds a line break or another character that is not allowed \
                 SourceIncompatible(\"the token option holds a line break or another character that is not allowed\")",
                "{what} {token:?}"
            );
            assert!(!scratch.cache().exists(), "{what} {token:?}");
        }
    }
    assert_eq!(site.requests(), Vec::<String>::new());
}

/// A base whose port cannot be used takes no time: it is not asked, and not
/// asked again, and the base after it answers. The clock is the real one.
#[test]
fn a_base_whose_port_cannot_be_used_is_passed_over_at_once() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "unusable-port");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    for port in ["", "0", "65536", "000443", "4a3", "Zq7Marker"] {
        let bad = format!("https://a.test:{port}/chtypes/v2");
        for (what, call) in calls(&build).into_iter().take(3) {
            let what = format!("{what}, port {port:?}");
            let scratch = Scratch::new(name);
            let options = |bases: &[&str]| Options {
                bases: Some(bases.iter().map(ToString::to_string).collect()),
                clock: None,
                ..scratch.options(&[], &key)
            };
            let started = Instant::now();
            call(options(&[&bad, &site.base])).expect(&what);
            assert!(!site.requests().is_empty(), "{what}");
            let alone = call(options(&[&bad])).expect_err(&what);
            let took = started.elapsed();
            assert_eq!(alone.code(), Some("CHTYPES_SOURCE_UNREACHABLE"), "{what}");
            let text = alone.to_string();
            let why = "https://(unreadable host) has a port that cannot be used";
            assert!(
                text.contains(why) && !text.contains("Zq7"),
                "{what}: {text}"
            );
            assert!(took < Duration::from_secs(1), "{what}: {took:?}");
        }
    }
}

/// An empty list of bases is none given: the default ones are used.
#[test]
fn an_empty_list_of_bases_is_none_given() {
    let _v2 = channel::use_prod_v2_for_tests();
    let given = |bases: Option<Vec<String>>| {
        configured_bases(&Options {
            bases,
            ..Options::default()
        })
    };
    assert!(!given(None).is_empty());
    assert_eq!(given(Some(Vec::new())), given(None));
}

/// A call judges what was asked for, then every address, then the lock, and only
/// then makes its cache; a call that refuses makes none, and asks nobody.
#[test]
fn a_call_judges_in_one_order_before_the_cache() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "judging-order");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let bad_base = "https://a.test/no repository";
    let (asked, address, pinned) = (
        None,
        Some("CHTYPES_SOURCE_INCOMPATIBLE"),
        Some("CHTYPES_ARTIFACT_PINNED"),
    );
    for offline in [false, true] {
        for (request, platform, base, want) in [
            ("26.8/x", PLATFORM, bad_base, asked),
            ("26.8", "Linux-arm64", bad_base, asked),
            ("26.8", "plan9-arm64", bad_base, asked),
            ("26.8", PLATFORM, bad_base, address),
            ("26.8", PLATFORM, site.base.as_str(), pinned),
        ] {
            for mode in ["plain", "frozen", "update", "lock_write"] {
                if offline && matches!(mode, "update" | "lock_write") {
                    continue;
                }
                let what = format!("{request} {platform} {want:?} {mode} offline {offline}");
                let scratch = Scratch::new(name);
                let lock_path = scratch.dir.join("chtypes.lock");
                write_lock(&lock_path, &build, "sha256:Zq7");
                let err = ensure(
                    request,
                    Options {
                        platform: Some(platform.to_string()),
                        // The bad one second: every address is judged.
                        bases: Some(vec![site.base.clone(), base.to_string()]),
                        lock_path: Some(lock_path),
                        offline,
                        frozen: mode == "frozen",
                        update: mode == "update",
                        lock_write: mode == "lock_write",
                        ..scratch.options(&[], &key)
                    },
                )
                .expect_err(&what);
                assert_eq!(err.code(), want, "{what}: {err}");
                if want == pinned {
                    let text = err.to_string();
                    let names = text.contains("26.8") && text.contains(PLATFORM);
                    assert!(names && !text.contains("Zq7"), "{what}: {text}");
                }
                assert!(!scratch.cache().exists(), "{what}");
            }
        }
    }
    let scratch = Scratch::new(name);
    let options = |platform: &str, base: &str| Options {
        platform: Some(platform.to_string()),
        bases: Some(vec![base.to_string()]),
        ..scratch.options(&[], &key)
    };
    let list = |o: Options| tags::published_versions(&o).unwrap_err();
    assert_eq!(list(options("Linux", bad_base)).code(), asked);
    assert_eq!(list(options(PLATFORM, bad_base)).code(), address);
    let find = |o: Options| resolve_installed("26.8", PLATFORM, o).unwrap_err();
    assert_eq!(find(options(PLATFORM, bad_base)).code(), address);
    assert_eq!(site.requests(), Vec::<String>::new());
}

/// A lock that pins "26.8" to `build`, but for its layer.
fn write_lock(path: &Path, build: &Build, layer: &str) {
    let mut lock = Lock::default();
    let entry = LockEntry {
        version: build.version.clone(),
        build: build.build.clone(),
        manifest: build.manifest.clone(),
        layer: layer.to_string(),
        bundle: digest(b"a bundle"),
        index: None,
    };
    lock.set_entry("26.8", PLATFORM, entry);
    lock::write(path, &lock).unwrap();
}

/// The fetch of a signed document takes a digest, and judges its repository
/// argument as any address.
#[test]
fn a_signed_fetch_takes_a_digest_and_an_address() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "signed-fetch-names");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let scratch = Scratch::new(name);
    for kind in [
        constants::PREDICATE_TYPE_FIXTURES,
        constants::PREDICATE_TYPE_GOLDENS,
    ] {
        let fetch = |base: &str, reference: &str| {
            let mut options = scratch.options(&[], &key);
            let bases = [site.base.clone(), base.to_string()];
            fetch_signed(&bases, reference, kind, &mut options).unwrap_err()
        };
        for reference in ["26.8", "latest", "", &build.manifest[7..], "sha512:00"] {
            let err = fetch("https://a.test/no repository", reference);
            assert!(matches!(err, Error::InvalidInput(_)), "{reference}: {err}");
            assert_eq!((err.code(), err.exit_code()), (None, Some(2)));
        }
        for base in ["https://a.test", "https://a.test/R", "https://a.test/r?x"] {
            let err = fetch(base, &build.manifest);
            let want = "CHTYPES_SOURCE_INCOMPATIBLE: the base (not shown) is malformed";
            assert_eq!(err.to_string(), want, "{base}");
        }
    }
    assert_eq!(site.requests(), Vec::<String>::new());
}

/// What a `file://` base's links may lead to: a file in the base's own folder,
/// whatever path that folder was named by. One that leads out ends the call, and
/// one that leads nowhere is a missing file. Its path is decoded once.
#[test]
fn a_file_base_is_read_in_its_own_folder() {
    let scratch = Scratch::new("file-links");
    let at = |path: &str| scratch.dir.join(path);
    std::fs::create_dir_all(at("out")).unwrap();
    std::fs::write(at("out/secret"), b"outside").unwrap();
    std::fs::create_dir_all(at("a,b c%2C/tags")).unwrap();
    std::fs::write(at("a,b c%2C/tags/real"), b"inside").unwrap();
    let link = |to: &str, from: &str| std::os::unix::fs::symlink(to, at(from)).unwrap();
    link("real", "a,b c%2C/tags/link");
    link("../../out/secret", "a,b c%2C/tags/file-out");
    link("nowhere", "a,b c%2C/tags/dangling");
    link("../out", "a,b c%2C/blobs");
    link("a,b c%2C", "other-name");
    let dir = scratch.dir.canonicalize().unwrap();
    let client = Client::new();
    let auth = AuthConfig::default();
    for folder in ["a%2Cb%20c%252C", "a,b c%252C", "other-name"] {
        let base = format!("file://{}/{folder}", dir.display());
        let bases = [base.clone(), base.clone()];
        let source = Source {
            bases: &bases,
            client: &client,
            auth: &auth,
            budget: super::super::http::Budget::default(),
        };
        let read = |suffix: &str| oci::get_from_base(&source, &base, suffix, &[], 64);
        for name in ["tags/real", "tags/link"] {
            assert_eq!(read(name).unwrap(), (200, b"inside".to_vec()), "{base}");
        }
        for name in ["tags/dangling", "tags/none", "tags"] {
            assert_eq!(read(name).unwrap().0, 404, "{base} {name}");
        }
        for name in ["tags/file-out", "blobs/secret"] {
            let err = read(name).unwrap_err();
            assert_eq!(err.code(), Some("CHTYPES_SOURCE_INCOMPATIBLE"), "{err}");
            let text = err.to_string();
            let why = "a link leads out of the registry's folder";
            assert!(text.contains(why) && !text.contains("out/secret"), "{text}");
        }
    }
}

/// A link out of a base's folder ends the call: the base after it is not asked.
#[test]
fn a_link_out_of_a_file_base_ends_the_call() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "file-link-ends");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let scratch = Scratch::new(name);
    let folder = scratch.dir.canonicalize().unwrap().join("mirror");
    let outside = scratch.dir.join("outside");
    std::fs::create_dir_all(folder.join("manifests")).unwrap();
    std::fs::create_dir_all(folder.join("tags")).unwrap();
    std::fs::write(&outside, b"{}").unwrap();
    for from in ["manifests/26.8", "tags/list"] {
        std::os::unix::fs::symlink(&outside, folder.join(from)).unwrap();
    }
    for (what, call) in calls(&build).into_iter().take(3) {
        let err = call(Options {
            bases: Some(vec![
                format!("file://{}", folder.display()),
                site.base.clone(),
            ]),
            ..scratch.options(&[], &key)
        })
        .expect_err(what);
        assert_eq!(err.code(), Some("CHTYPES_SOURCE_INCOMPATIBLE"), "{what}");
        assert_eq!(site.requests(), Vec::<String>::new(), "{what}");
    }
}
