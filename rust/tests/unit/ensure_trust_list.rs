//! What every call that judges a signature or an installed entry's record does
//! with its trust list (docs/guides/fetch-v1.md §4): which signatures count,
//! under each algorithm a channel may have, and which calls stop before their
//! first request. Compiled into `ensure` under `cfg(test)` with `#[path]`,
//! outside the published crate. The registry, its builds and its keys are made in
//! the test (`entry_trust_support.rs`).

use std::sync::LazyLock;
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::{Value, json};

use super::super::composite::test_support::{CompositeSigner, break_after};
use super::super::resolve::resolve;
use super::super::revocation::MEMO_TEST_LOCK;
use super::entry_trust_support::{Build, Key, PLATFORM, Scratch, Site, digest};
use super::entry_trust_tests::{Call, every_call, seed, write_lock};
use super::*;

const ED25519: &str = constants::SIGNATURE_ALGORITHM_ED25519;
const COMPOSITE: &str = constants::SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512;
/// The bytes of a composite signature's ML-DSA half.
const MLDSA: usize = constants::MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES;

/// One way to sign the bytes a signature covers.
type Sign = Box<dyn Fn(&[u8]) -> Vec<u8>>;

/// The seed of the key every call here trusts.
const TRUSTED: u8 = 1;

/// The key a call on a channel of `algorithm` trusts. Its Ed25519 key is the
/// same one under both: alone, and as the composite key's second half.
fn trusted(algorithm: &str) -> Key {
    match algorithm {
        ED25519 => Key::ed25519(!TRUSTED),
        _ => Key::composite(TRUSTED),
    }
}

/// Each signature a bundle may carry on a channel of `algorithm`: its name, the
/// signature, and whether it counts.
fn forms(algorithm: &str) -> Vec<(&'static str, Sign, bool)> {
    use ed25519_dalek::Signer as _;
    static OWN: LazyLock<CompositeSigner> = LazyLock::new(|| CompositeSigner::new(TRUSTED));
    static ANOTHER: LazyLock<CompositeSigner> = LazyLock::new(|| CompositeSigner::new(TRUSTED + 1));
    let whole = |m: &[u8]| OWN.sign(m);
    let others = |m: &[u8]| ANOTHER.sign(m);
    let alone = |m: &[u8]| OWN.ed25519_half().sign(m).to_bytes().to_vec();
    let longer = |mut s: Vec<u8>| {
        s.push(0);
        s
    };
    let shorter = |mut s: Vec<u8>| {
        s.pop();
        s
    };
    let form = |name, sign: Sign, counts| (name, sign, counts);
    let mut forms = vec![
        form("the composite", Box::new(whole), algorithm == COMPOSITE),
        form("Ed25519 alone", Box::new(alone), algorithm == ED25519),
        form(
            "the composite's Ed25519 half",
            Box::new(move |m| whole(m).split_off(MLDSA)),
            false,
        ),
        form(
            "the composite's ML-DSA half",
            Box::new(move |m| whole(m)[..MLDSA].to_vec()),
            false,
        ),
        form("no signature", Box::new(|_| Vec::new()), false),
        form("another key's", Box::new(others), false),
        form(
            "of another message",
            Box::new(move |_| whole(b"another message")),
            false,
        ),
    ];
    if algorithm == ED25519 {
        forms.extend([
            form("a longer one", Box::new(move |m| longer(alone(m))), false),
            form("a shorter one", Box::new(move |m| shorter(alone(m))), false),
            form(
                "a changed one",
                Box::new(move |m| {
                    let mut s = alone(m);
                    s[0] ^= 1;
                    s
                }),
                false,
            ),
            form(
                "Ed25519 alone as a composite's second half",
                Box::new(move |m| [vec![0; MLDSA], alone(m)].concat()),
                false,
            ),
        ]);
    } else {
        let join = |a: &[u8], b: &[u8]| [a, b].concat();
        forms.extend([
            form("a longer one", Box::new(move |m| longer(whole(m))), false),
            form("a shorter one", Box::new(move |m| shorter(whole(m))), false),
            form(
                "another key's ML-DSA half",
                Box::new(move |m| join(&others(m)[..MLDSA], &whole(m)[MLDSA..])),
                false,
            ),
            form(
                "another key's Ed25519 half",
                Box::new(move |m| join(&whole(m)[..MLDSA], &others(m)[MLDSA..])),
                false,
            ),
            form(
                "zeros for the ML-DSA half",
                Box::new(move |m| join(&[0; MLDSA], &whole(m)[MLDSA..])),
                false,
            ),
            form(
                "zeros for the Ed25519 half",
                Box::new(move |m| join(&whole(m)[..MLDSA], &[0; 64])),
                false,
            ),
            form(
                "Ed25519 of the message itself as the second half",
                Box::new(move |m| join(&whole(m)[..MLDSA], &alone(m))),
                false,
            ),
            form(
                "the halves swapped",
                Box::new(move |m| {
                    let s = whole(m);
                    join(&s[MLDSA..], &s[..MLDSA])
                }),
                false,
            ),
        ]);
    }
    forms
}

/// What a call made of the signature under test.
#[derive(Debug)]
enum Verdict {
    Counts,
    Ignored,
    Failed(Error),
}

/// A build's own signature, or a document's: it counts, or nothing is trusted.
fn of_a_signature<T>(got: Result<T>) -> Verdict {
    match got {
        Ok(_) => Verdict::Counts,
        Err(Error::ArtifactUntrusted(_)) => Verdict::Ignored,
        Err(e) => Verdict::Failed(e),
    }
}

/// A revocation's: it refuses the build, or the build is used.
fn of_a_revocation<T>(got: Result<T>) -> Verdict {
    match got {
        Ok(_) => Verdict::Ignored,
        Err(Error::ArtifactRevoked(_)) => Verdict::Counts,
        Err(e) => Verdict::Failed(e),
    }
}

/// What a place is given: the trusted key, how the signature under test is made,
/// and whether the call allows unsigned builds.
struct Given<'a> {
    key: &'a Key,
    /// A second key the call trusts.
    also: Option<&'a Key>,
    sign: &'a dyn Fn(&[u8]) -> Vec<u8>,
    allow_unsigned: bool,
    /// How often the verifier works once the call runs; `None`: always.
    working: Option<usize>,
}

impl Given<'_> {
    /// `statement` in a bundle that carries the signature under test.
    fn bundle(&self, statement: &Value) -> Vec<u8> {
        let payload = serde_json::to_vec(statement).unwrap();
        self.key.bundle_signed(&payload, |pae| (self.sign)(pae))
    }

    fn options(&self, scratch: &Scratch, sites: &[&Site]) -> Options {
        let keys = std::iter::once(self.key).chain(self.also);
        Options {
            allow_unsigned: self.allow_unsigned,
            trusted_keys: Some(keys.map(|key| key.hex.clone()).collect()),
            ..scratch.options(sites, self.key)
        }
    }

    fn call<T>(&self, call: impl FnOnce() -> T) -> T {
        let _broken = self.working.map(break_after);
        call()
    }
}

/// A build no other call here saw.
fn new_build() -> Build {
    static SEQ: AtomicUsize = AtomicUsize::new(0);
    let name = format!("trust-list-{}", SEQ.fetch_add(1, Ordering::Relaxed));
    Build::new(&name, "26.8.1.1", "20260801.000001")
}

/// `build` under "26.8", with these referrers.
fn site_of(build: &Build, bundles: &[(&str, Vec<u8>)]) -> Site {
    let site = Site::start();
    site.publish_with(build, bundles);
    site.tag("26.8", &[build]);
    site
}

/// A registry whose build has a good signature, and a revocation that carries the
/// signature under test.
fn revoked_site(given: &Given<'_>, build: &Build) -> Site {
    site_of(
        build,
        &[
            (constants::MEDIA_TYPE_BUNDLE, build.signature(given.key)),
            (
                constants::REVOCATION_ARTIFACT_TYPE,
                given.bundle(&build.revocation_statement()),
            ),
        ],
    )
}

/// `build` installed under the trusted key, with a stored revocation that carries
/// the signature under test when `stored`.
fn installed(given: &Given<'_>, build: &Build, stored: bool) -> Scratch {
    let scratch = Scratch::new("trust-list");
    let dir = build.plant(&scratch.root(), &given.key.id, &build.library);
    if stored {
        let record = given.bundle(&build.revocation_statement());
        std::fs::write(dir.join(constants::CACHE_REVOCATION_RECORD), record).unwrap();
    }
    scratch
}

type Place = (&'static str, fn(&Given<'_>) -> Verdict);

/// Every place that judges a signature, each through the call that leads to it.
const PLACES: &[Place] = &[
    ("a build, fetched", |g| {
        let build = new_build();
        let site = site_of(
            &build,
            &[(constants::MEDIA_TYPE_BUNDLE, g.bundle(&build.statement()))],
        );
        let scratch = Scratch::new("trust-list");
        let got = of_a_signature(g.call(|| ensure("26.8", g.options(&scratch, &[&site]))));
        let there = build.entry(&scratch.root()).exists();
        assert_eq!(there, matches!(got, Verdict::Counts), "{got:?}");
        got
    }),
    ("a build, resolved", |g| {
        let build = new_build();
        let site = site_of(
            &build,
            &[(constants::MEDIA_TYPE_BUNDLE, g.bundle(&build.statement()))],
        );
        let scratch = Scratch::new("trust-list");
        of_a_signature(g.call(|| resolve("26.8", g.options(&scratch, &[&site]))))
    }),
    ("a build, locked", |g| {
        let build = new_build();
        let site = site_of(
            &build,
            &[(constants::MEDIA_TYPE_BUNDLE, g.bundle(&build.statement()))],
        );
        let scratch = Scratch::new("trust-list");
        let lock = scratch.dir.join("chtypes.lock");
        let options = Options {
            lock_path: Some(lock.clone()),
            lock_write: true,
            ..g.options(&scratch, &[&site])
        };
        let got = of_a_signature(g.call(|| ensure("26.8", options)));
        assert_eq!(lock.exists(), matches!(got, Verdict::Counts), "{got:?}");
        got
    }),
    ("the build a lock pins, fetched", |g| {
        let build = new_build();
        let bundle = g.bundle(&build.statement());
        let pin = digest(&bundle);
        let site = site_of(&build, &[(constants::MEDIA_TYPE_BUNDLE, bundle)]);
        let scratch = Scratch::new("trust-list");
        let lock = scratch.dir.join("chtypes.lock");
        write_lock(&lock, &build, &pin);
        let options = Options {
            lock_path: Some(lock),
            frozen: true,
            ..g.options(&scratch, &[&site])
        };
        of_a_signature(g.call(|| ensure("26.8", options)))
    }),
    ("the build a lock pins, among the cache's blobs", |g| {
        let build = new_build();
        let bundle = g.bundle(&build.statement());
        let scratch = Scratch::new("trust-list");
        seed(&scratch.root(), &build, &bundle);
        let lock = scratch.dir.join("chtypes.lock");
        write_lock(&lock, &build, &digest(&bundle));
        let options = Options {
            lock_path: Some(lock),
            offline: true,
            ..g.options(&scratch, &[])
        };
        of_a_signature(g.call(|| ensure("26.8", options)))
    }),
    ("the same beside an entry of another signer", |g| {
        let build = new_build();
        let bundle = g.bundle(&build.statement());
        let scratch = Scratch::new("trust-list");
        seed(&scratch.root(), &build, &bundle);
        build.plant(&scratch.root(), "00112233445566ff", b"another library");
        let lock = scratch.dir.join("chtypes.lock");
        write_lock(&lock, &build, &digest(&bundle));
        let options = Options {
            lock_path: Some(lock),
            offline: true,
            ..g.options(&scratch, &[])
        };
        of_a_signature(g.call(|| ensure("26.8", options)))
    }),
    ("a build among the cache's blobs", |g| {
        let build = new_build();
        let scratch = Scratch::new("trust-list");
        seed(&scratch.root(), &build, &g.bundle(&build.statement()));
        let options = g.options(&scratch, &[]);
        match g.call(|| resolve_installed("26.8", PLATFORM, options)) {
            Ok(Some(_)) => Verdict::Counts,
            Ok(None) => Verdict::Ignored,
            Err(e) => Verdict::Failed(e),
        }
    }),
    ("a goldens document", |g| {
        let build = new_build();
        let content = br#"{"cases":[]}"#;
        let site = Site::start();
        let listed = site.document(
            &build.manifest,
            constants::GOLDENS_ARTIFACT_TYPE,
            constants::GOLDENS_ARTIFACT_TYPE,
            content,
        );
        site.list(&build.manifest, std::slice::from_ref(&listed));
        document(
            g,
            &site,
            &listed,
            content,
            constants::PREDICATE_TYPE_GOLDENS,
            &build.manifest,
        )
    }),
    ("a fixtures document", |g| {
        let content = b"a fixtures document";
        let site = Site::start();
        let listed = site.document(&digest(b"{}"), "application/json", "text/plain", content);
        let own = listed["digest"].as_str().unwrap().to_string();
        document(
            g,
            &site,
            &listed,
            content,
            constants::PREDICATE_TYPE_FIXTURES,
            &own,
        )
    }),
    ("a revocation, of a fetch", |g| {
        let build = new_build();
        let site = revoked_site(g, &build);
        let scratch = Scratch::new("trust-list");
        of_a_revocation(g.call(|| ensure("26.8", g.options(&scratch, &[&site]))))
    }),
    ("a revocation, of an installed build", |g| {
        let build = new_build();
        let site = revoked_site(g, &build);
        let scratch = installed(g, &build, false);
        let found = resolve_installed("26.8", PLATFORM, g.options(&scratch, &[]));
        let found = found.unwrap().expect("the installed build");
        of_a_revocation(g.call(|| check_installed(&found, g.options(&scratch, &[&site]))))
    }),
    ("a revocation, of an untrusted build", |g| {
        let build = new_build();
        let revocation = g.bundle(&build.revocation_statement());
        let site = site_of(
            &build,
            &[
                (
                    constants::MEDIA_TYPE_BUNDLE,
                    build.signature(&stranger(g.key)),
                ),
                (constants::REVOCATION_ARTIFACT_TYPE, revocation),
            ],
        );
        let scratch = Scratch::new("trust-list");
        match g.call(|| ensure("26.8", g.options(&scratch, &[&site]))) {
            Err(Error::ArtifactUntrusted(_)) if !g.allow_unsigned => Verdict::Ignored,
            got => of_a_revocation(got),
        }
    }),
    ("a stored revocation, of an offline fetch", |g| {
        let scratch = installed(g, &new_build(), true);
        let options = Options {
            offline: true,
            ..g.options(&scratch, &[])
        };
        of_a_revocation(g.call(|| ensure("26.8", options)))
    }),
    ("a stored revocation, of an open", |g| {
        let scratch = installed(g, &new_build(), true);
        let found = layout::list_verified(&scratch.root()).unwrap();
        assert_eq!(found.len(), 1);
        let options = || Options {
            offline: true,
            ..g.options(&scratch, &[])
        };
        let found = resolve_installed("26.8", PLATFORM, options());
        let found = found.unwrap().expect("the installed build");
        of_a_revocation(g.call(|| check_installed(&found, options())))
    }),
    ("a stored revocation, of verify", |g| {
        let scratch = installed(g, &new_build(), true);
        match g.call(|| verify_installed(g.options(&scratch, &[]))) {
            Ok(results) => {
                assert_eq!(results.len(), 1);
                match results[0].revocation {
                    Some(_) => Verdict::Counts,
                    None => Verdict::Ignored,
                }
            }
            Err(e) => Verdict::Failed(e),
        }
    }),
];

/// A signed document's place: `listed`, signed as `given` says.
fn document(
    given: &Given<'_>,
    site: &Site,
    listed: &Value,
    content: &[u8],
    predicate_type: &str,
    reference: &str,
) -> Verdict {
    let bundle = given.bundle(&json!({
        "_type": constants::STATEMENT_TYPE,
        "subject": [{"name": "document", "digest": {"sha256": oci::sha256_hex(content)}}],
        "predicateType": predicate_type,
        "predicate": {"revision": 1},
    }));
    let own = listed["digest"].as_str().unwrap();
    site.refer(own, &[(constants::MEDIA_TYPE_BUNDLE, bundle)]);
    let scratch = Scratch::new("trust-list");
    let bases = [site.base.clone()];
    let mut options = given.options(&scratch, &[site]);
    of_a_signature(given.call(|| fetch_signed(&bases, reference, predicate_type, &mut options)))
}

/// A key of `key`'s algorithm that no call here trusts.
fn stranger(key: &Key) -> Key {
    if key.hex.len() == 2 * constants::ED25519_PUBLIC_KEY_BYTES {
        Key::ed25519(9)
    } else {
        Key::composite(9)
    }
}

/// Every place takes exactly its channel's one algorithm, whole and by the
/// trusted key.
#[test]
fn a_signature_counts_only_whole_and_under_its_channels_algorithm() {
    let _alone = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut wrong = Vec::new();
    for algorithm in [ED25519, COMPOSITE] {
        let _v2 = channel::use_prod_v2_for_tests();
        let _verifies = channel::use_signature_algorithm_for_tests(algorithm);
        let key = trusted(algorithm);
        let forms = forms(algorithm);
        assert_eq!(forms.iter().filter(|(_, _, counts)| *counts).count(), 1);
        for (place, judge) in PLACES {
            for (form, sign, counts) in &forms {
                let given = Given {
                    key: &key,
                    also: None,
                    sign,
                    allow_unsigned: false,
                    working: None,
                };
                match (judge(&given), counts) {
                    (Verdict::Counts, true) | (Verdict::Ignored, false) => {}
                    (got, _) => wrong.push(format!("{algorithm}, {place}, {form}: {got:?}")),
                }
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

/// Both halves of a composite signature are one key's: a half by each of two keys
/// a call trusts is no signature.
#[test]
fn both_halves_come_from_one_trusted_key() {
    let _alone = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let _v2 = channel::use_prod_v2_for_tests();
    let _verifies = channel::use_signature_algorithm_for_tests(COMPOSITE);
    let (one, two) = (Key::composite(TRUSTED), Key::composite(TRUSTED + 1));
    let join = |a: &Key, b: &Key, m: &[u8]| [&a.sign(m)[..MLDSA], &b.sign(m)[MLDSA..]].concat();
    type Form<'a> = (&'a str, &'a dyn Fn(&[u8]) -> Vec<u8>, bool);
    let forms: [Form<'_>; 4] = [
        ("the first key's", &|m| join(&one, &one, m), true),
        ("the second key's", &|m| join(&two, &two, m), true),
        (
            "the first's, then the second's",
            &|m| join(&one, &two, m),
            false,
        ),
        (
            "the second's, then the first's",
            &|m| join(&two, &one, m),
            false,
        ),
    ];
    let mut wrong = Vec::new();
    for (place, judge) in PLACES {
        for (form, sign, counts) in forms {
            for (key, also) in [(&one, &two), (&two, &one)] {
                let given = Given {
                    key,
                    also: Some(also),
                    sign,
                    allow_unsigned: false,
                    working: None,
                };
                match (judge(&given), counts) {
                    (Verdict::Counts, true) | (Verdict::Ignored, false) => {}
                    (got, _) => wrong.push(format!("{place}, {form}: {got:?}")),
                }
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

/// A verifier that stops working ends every call as a configuration error,
/// whichever signature it was asked of: never as one that does not verify, which
/// a call may go past, and never as one that does.
#[test]
fn a_verifier_that_breaks_in_a_call_is_the_calls_error() {
    let _alone = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let _v2 = channel::use_prod_v2_for_tests();
    let _verifies = channel::use_signature_algorithm_for_tests(COMPOSITE);
    let key = trusted(COMPOSITE);
    let sign = |m: &[u8]| key.sign(m);
    let mut wrong = Vec::new();
    for (place, judge) in PLACES {
        for allow_unsigned in [false, true] {
            // Working for no use, for one, and so on, until the call has all it asks.
            let mut uses = 0;
            loop {
                let got = judge(&Given {
                    key: &key,
                    also: None,
                    sign: &sign,
                    allow_unsigned,
                    working: Some(uses),
                });
                match got {
                    Verdict::Failed(Error::CannotVerify(m)) => {
                        assert!(m.contains(COMPOSITE), "{m}");
                    }
                    Verdict::Counts => break,
                    other => wrong.push(format!(
                        "{place}, unsigned {allow_unsigned}, broken after {uses}: {other:?}"
                    )),
                }
                uses += 1;
                assert!(uses < 20, "{place}: the call never ends well");
            }
            // The check before the first request, then at least one signature.
            assert!(uses >= 2, "{place}: {uses} uses");
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

/// Of [`every_call`], those that judge no signature and no record.
const JUDGE_NOTHING: &[&str] = &[
    "list tags",
    "list_installed",
    "installed_lines",
    "missing_notes",
];

/// [`every_call`], and the calls of a lock, a goldens document and an open that
/// it leaves out.
fn calls<'a>(scratch: &'a Scratch, installed: &'a Resolved) -> Vec<Call<'a>> {
    let mut calls = every_call(scratch, installed);
    let lock = || Some(scratch.dir.join("chtypes.lock"));
    calls.push((
        "a lock written",
        true,
        Box::new(move |o| {
            let o = Options {
                lock_path: lock(),
                lock_write: true,
                ..o
            };
            ensure("26.8", o).err()
        }),
    ));
    for offline in [false, true] {
        calls.push((
            "a frozen fetch",
            !offline,
            Box::new(move |o| {
                let o = Options {
                    lock_path: lock(),
                    frozen: true,
                    offline,
                    ..o
                };
                ensure("26.8", o).err()
            }),
        ));
    }
    calls.push((
        "goldens",
        true,
        Box::new(|mut o| {
            let bases = o.bases.clone().unwrap();
            let of = &installed.digests.manifest;
            fetch_signed(&bases, of, constants::PREDICATE_TYPE_GOLDENS, &mut o).err()
        }),
    ));
    calls.push((
        "offline resolve",
        false,
        Box::new(|o| resolve("26.8", Options { offline: true, ..o }).err()),
    ));
    calls.push((
        "check_installed",
        true,
        Box::new(|o| check_installed(installed, o).err()),
    ));
    calls.push((
        "offline check_installed",
        false,
        Box::new(|o| check_installed(installed, Options { offline: true, ..o }).err()),
    ));
    calls.push((
        "check_resources",
        false,
        Box::new(|o| check_resources(o).err()),
    ));
    calls
}

/// Before its first request, and offline too, every call that judges a signature
/// or a record refuses a list it cannot use, an empty default list, and an
/// algorithm this build cannot verify; one that judges neither goes on without a
/// key, and still refuses an entry it cannot read.
#[test]
fn a_call_that_judges_a_signature_checks_its_list_before_any_request() {
    let _alone = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    for algorithm in [ED25519, COMPOSITE] {
        let _v2 = channel::use_prod_v2_for_tests();
        let _verifies = channel::use_signature_algorithm_for_tests(algorithm);
        let key = trusted(algorithm);
        let build = new_build();
        let site = site_of(
            &build,
            &[(constants::MEDIA_TYPE_BUNDLE, build.signature(&key))],
        );
        let scratch = Scratch::new("trust-list");
        build.plant(&scratch.root(), &key.id, &build.library);
        write_lock(
            &scratch.dir.join("chtypes.lock"),
            &build,
            &digest(&build.signature(&key)),
        );
        let options = |keys: Option<Vec<String>>| Options {
            trusted_keys: keys,
            ..scratch.options(&[&site], &key)
        };
        let found = resolve_installed("26.8", PLATFORM, options(Some(vec![key.hex.clone()])));
        let found = found.unwrap().expect("the installed build");
        let calls = calls(&scratch, &found);
        assert_eq!(calls.len(), 21);
        let _ = site.requests();
        for (name, _, call) in &calls {
            let judges = !JUDGE_NOTHING.contains(name);
            let what = format!("{algorithm}, {name}");
            let same = |got: Option<Error>, want: &str| {
                let got = got.unwrap_or_else(|| panic!("{what}: no error"));
                assert_eq!(
                    (got.code(), got.exit_code()),
                    (None, Some(2)),
                    "{what}: {got:?}"
                );
                assert!(got.to_string().contains(want), "{what}: {got}");
                assert_eq!(site.requests(), Vec::<String>::new(), "{what}: a request");
            };
            let is_usage = |got: &Option<Error>| got.as_ref().is_some_and(|e| e.code().is_none());

            // The empty default list.
            let got = call(options(None));
            if judges {
                same(got, constants::TEXT_TRUST_NO_DEFAULT);
            } else {
                assert!(!is_usage(&got), "{what}: {got:?}");
                let _ = site.requests();
            }
            // An entry that is no key, in the option and as a file. The tag
            // listing and the notes take no list.
            if !["list tags", "missing_notes"].contains(name) {
                let want = constants::TEXT_TRUST_NOT_HEX
                    .replace("{n}", "1")
                    .replace("{where}", constants::TEXT_TRUST_LIST_OPTION);
                same(call(options(Some(vec!["zz".to_string()]))), &want);
                let file = Options {
                    trusted_keys_file: Some(scratch.dir.join("zz-no-such-file")),
                    ..options(None)
                };
                same(call(file), "the --trusted-keys file: it cannot be read");
            }
            // A build that cannot verify the channel's algorithm.
            if judges && algorithm == COMPOSITE {
                let _broken = break_after(0);
                let got = call(options(Some(vec![key.hex.clone()])));
                assert!(matches!(got, Some(Error::CannotVerify(_))), "{what}");
                same(got, "which this channel requires");
            }
            // Unsigned builds allowed by the call itself: no key is needed, and
            // no verifier.
            let _broken = break_after(0);
            let got = call(Options {
                allow_unsigned: true,
                ..options(None)
            });
            assert!(!is_usage(&got), "{what}: {got:?}");
            let _ = site.requests();
        }
    }
}

/// The dev channel trusts its own key whatever a call names: it never opens the
/// file, and says once that it ignores the option.
#[test]
fn the_dev_channel_never_opens_a_trusted_keys_file() {
    let _dev = channel::use_dev_channel_for_tests();
    let scratch = Scratch::new("trust-list-dev");
    let options = || Options {
        trusted_keys_file: Some(scratch.dir.join("zz-no-such-file")),
        cache_dir: Some(scratch.cache().to_string_lossy().into_owned()),
        system_dirs: Vec::new(),
        offline: true,
        ..Options::default()
    };
    channel::capture_warnings_for_tests();
    for _ in 0..2 {
        assert_eq!(verify_installed(options()).unwrap().len(), 0);
    }
    assert_eq!(
        channel::warning_text_for_tests(),
        format!("{}\n", channel::warning_text("the trusted_keys option"))
    );
}
