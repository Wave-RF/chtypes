//! An open over an installed build the registry's trust list does not cover:
//! with autofetch on it fetches the signed build, with autofetch off it is
//! refused, and every warning of the build an open loads is printed once.
//!
//! A unit test for the reason `registry_stub.rs` gives: a key of the test's own
//! is trusted only through the fetch layer's test-only seam. The registry, its
//! builds and its keys are made in the test
//! (`tests/unit/entry_trust_support.rs`). The tests that need no loaded library
//! serve bytes no loader accepts, so each ends in the loader's refusal, which is
//! how far an open that found its build gets. The one that proves a memoized
//! open prints nothing loads the `ok` stub, and skips LOUDLY without
//! `CHTYPES_ABI2_STUBS`.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::Value;

use crate::ocifetch::channel;
use crate::ocifetch::constants;
use crate::ocifetch::ensure::entry_trust_support::{Build, Key, LIBRARY, Scratch, Site, digest};
use crate::registry_stub_tests::ENV_STUBS;
use crate::{Error, FetchOptions, Registry, RegistryOptions};

const A: &str = "chtypes: no referrer signature verified under a trusted key; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned";

/// What an entry written by hand holds as its library.
const PLANTED: &[u8] = b"the library of an entry written by hand\n";

/// This host as a chtypes platform, or `None` after a loud skip.
fn host(test: &str) -> Option<&'static str> {
    let arch = match std::env::consts::ARCH {
        "x86_64" => "amd64",
        "aarch64" => "arm64",
        other => other,
    };
    let os = match std::env::consts::OS {
        "macos" => "darwin",
        other => other,
    };
    let found = constants::PLATFORMS
        .iter()
        .find(|p| p.os == os && p.architecture == arch);
    if found.is_none() {
        eprintln!(
            "SKIPPED (loudly): registry_entry_trust_tests::{test}: this host ({os}-{arch}) is not a chtypes platform; nothing was exercised"
        );
    }
    found.map(|p| p.key)
}

/// A registry over `site` and the cache of `scratch` that trusts `key`, and
/// what it prints.
fn registry(
    scratch: &Scratch,
    site: &Site,
    key: &Key,
    autofetch: bool,
    allow_unsigned: bool,
) -> (Registry, Arc<Mutex<Vec<String>>>) {
    let mut registry = Registry::new(RegistryOptions {
        fetch: FetchOptions {
            bases: Some(vec![site.base.clone()]),
            cache_dir: Some(scratch.cache().to_string_lossy().into_owned()),
            system_dirs: Some(vec![scratch.system()]),
            trusted_keys: Some(vec![key.hex.clone()]),
            allow_unsigned,
            ..Default::default()
        },
        autofetch: Some(autofetch),
        preload: Vec::new(),
    })
    .expect("construction opens nothing");
    let printed = Arc::new(Mutex::new(Vec::new()));
    let sink = printed.clone();
    registry.on_warning = Some(Box::new(move |warning: &str| {
        sink.lock().unwrap().push(warning.to_string());
    }));
    (registry, printed)
}

fn times_a(printed: &Mutex<Vec<String>>) -> usize {
    printed.lock().unwrap().iter().filter(|w| *w == A).count()
}

fn library_bytes(dir: &Path) -> Vec<u8> {
    std::fs::read(dir.join(LIBRARY)).unwrap()
}

/// With autofetch on, an entry the registry does not trust is no answer: the
/// open fetches the signed build, which takes the entry's place before anything
/// is loaded. With autofetch off the open is refused with the shared text.
#[test]
fn an_open_never_loads_an_entry_the_registry_does_not_trust() {
    let _overrides = channel::allow_overrides_for_tests();
    let name = "an_open_never_loads_an_entry_the_registry_does_not_trust";
    let Some(platform) = host(name) else { return };
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, kind) in [
        ("", "an entry installed without a signature"),
        (
            other.id.as_str(),
            "an entry whose signer this call does not trust",
        ),
    ] {
        let scratch = Scratch::new("open-untrusted");
        let site = Site::start();
        let build = Build::on(platform, name, "26.8.1.1", "20260801.000001");
        site.publish(&build, &[&trusted]);
        site.tag("26.8", &[&build]);
        let dir = build.plant(&scratch.root(), signed_by, PLANTED);

        let (closed, printed) = registry(&scratch, &site, &trusted, false, false);
        let err = closed.for_version("26.8").expect_err("a refusal");
        assert!(matches!(err, Error::ArtifactUntrusted(_)), "{err:?}");
        let want = format!(
            "{kind} was not used, and no other installed artifact satisfies 26.8 for {platform}"
        );
        assert!(err.to_string().contains(&want), "{err}");
        assert_eq!(site.requests(), Vec::<String>::new(), "no request is made");
        assert_eq!(library_bytes(&dir), PLANTED);

        let (open, warned) = registry(&scratch, &site, &trusted, true, false);
        let err = open.for_version("26.8").expect_err("no loadable library");
        assert!(
            !matches!(err, Error::ArtifactUntrusted(_)),
            "the open went on to its load: {err:?}"
        );
        assert_eq!(library_bytes(&dir), build.library);
        assert_eq!(times_a(&printed) + times_a(&warned), 0);
    }
}

/// With allow-unsigned, the warning of an untrusted build an open uses is
/// printed once: when it was installed already (no signature is looked for),
/// and when the open fetches it.
#[test]
fn an_open_prints_the_unsigned_warning_once() {
    let _overrides = channel::allow_overrides_for_tests();
    let name = "an_open_prints_the_unsigned_warning_once";
    let Some(platform) = host(name) else { return };
    let trusted = Key::new(1);
    for installed in [true, false] {
        let scratch = Scratch::new("open-warns");
        let site = Site::start();
        // Each branch has a build of its own: the revocation check's answer is
        // kept per manifest for the whole process.
        let tag = if installed {
            "20260801.000001"
        } else {
            "20260801.000002"
        };
        let build = Build::on(platform, name, "26.8.1.1", tag);
        site.publish(&build, &[]);
        site.tag("26.8", &[&build]);
        if installed {
            build.plant(&scratch.root(), "", &build.library);
        }
        let (registry, printed) = registry(&scratch, &site, &trusted, true, true);
        let err = registry
            .for_version("26.8")
            .expect_err("no loadable library");
        assert!(!matches!(err, Error::ArtifactUntrusted(_)), "{err:?}");
        assert_eq!(times_a(&printed), 1, "installed {installed}: {printed:?}");
        let asked = site.requests();
        assert_eq!(
            asked.contains(&"manifests/26.8".to_string()),
            !installed,
            "installed {installed}: {asked:?}"
        );
    }
}

/// An open prints what the lookup says of the directories it searched too: here,
/// a system directory that cannot be listed.
#[test]
fn an_open_prints_the_cache_warnings() {
    let _overrides = channel::allow_overrides_for_tests();
    let name = "an_open_prints_the_cache_warnings";
    let Some(platform) = host(name) else { return };
    let trusted = Key::new(1);
    let scratch = Scratch::new("open-cache-warns");
    let site = Site::start();
    let build = Build::on(platform, name, "26.8.1.1", "20260801.000001");
    build.plant(&scratch.root(), &trusted.id, &build.library);
    std::fs::create_dir_all(scratch.system()).unwrap();
    let unusable = scratch.system().join("unpacked");
    std::fs::write(&unusable, b"not a directory").unwrap();
    let (registry, printed) = registry(&scratch, &site, &trusted, true, false);
    registry
        .for_version("26.8")
        .expect_err("no loadable library");
    let printed = printed.lock().unwrap();
    let named = unusable.to_string_lossy().into_owned();
    assert_eq!(
        printed.iter().filter(|w| w.contains(&named)).count(),
        1,
        "{printed:?}"
    );
}

/// An open answered by a library already loaded prints nothing.
#[test]
fn a_memoized_open_prints_no_warning() {
    let _overrides = channel::allow_overrides_for_tests();
    let name = "a_memoized_open_prints_no_warning";
    let Some(dir) = std::env::var_os(ENV_STUBS).map(PathBuf::from) else {
        eprintln!(
            "SKIPPED (loudly): registry_entry_trust_tests::{name} needs {ENV_STUBS} (the ABI v2 stub directory); nothing was exercised"
        );
        return;
    };
    let Some(platform) = host(name) else { return };
    let stubs: Value =
        serde_json::from_slice(&std::fs::read(dir.join("stubs.json")).expect("read stubs.json"))
            .expect("parse stubs.json");
    let ok = &stubs["variants"]["ok"];
    let file = Path::new(ok["path"].as_str().expect("ok path"))
        .file_name()
        .expect("file name")
        .to_owned();
    let library = std::fs::read(dir.join(file)).expect("read the ok stub");
    let field = |key: &str| ok["predicate"][key].as_str().expect(key).to_string();
    let mut build = Build::of(
        platform,
        &field("clickhouse_version"),
        &field("build"),
        library,
    );
    for (key, value) in ok["predicate"].as_object().expect("a predicate") {
        if !key.starts_with("library") {
            build.predicate[key] = value.clone();
        }
    }
    build.config_bytes = serde_json::to_vec(&build.predicate).unwrap();
    build.config = digest(&build.config_bytes);
    build.set_config(serde_json::json!({
        "mediaType": constants::MEDIA_TYPE_CONFIG,
        "digest": build.config,
        "size": build.config_bytes.len(),
    }));
    let scratch = Scratch::new("open-memoized");
    let site = Site::start();
    site.publish(&build, &[]);
    site.tag("26.8", &[&build]);
    let (registry, printed) = registry(&scratch, &site, &Key::new(1), true, true);
    let first = registry.for_version("26.8").expect("the stub opens");
    assert_eq!(times_a(&printed), 1, "{printed:?}");
    let warned = printed.lock().unwrap().len();
    let second = registry.for_version("26.8").expect("the loaded library");
    assert!(Arc::ptr_eq(&first, &second));
    assert_eq!(printed.lock().unwrap().len(), warned, "{printed:?}");
}
