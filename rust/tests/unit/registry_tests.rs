//! Unit tests of `src/registry.rs`, compiled into that module under `cfg(test)`
//! with `#[path]`, so they keep their module path (`registry::tests`). The
//! source sits under `tests/`, with the rest of the test code, outside the
//! published crate.

use super::*;

#[test]
fn a_registry_is_shareable_and_constructing_one_opens_nothing() {
    fn send_sync<T: Send + Sync>() {}
    send_sync::<Registry>();
    let r = Registry::new(RegistryOptions {
        autofetch: Some(false),
        ..Default::default()
    })
    .expect("construction opens nothing");
    assert!(r.libraries().is_empty());
}

#[test]
fn a_refused_spelling_is_misuse_raised_before_anything_is_read() {
    let r = Registry::new(RegistryOptions {
        autofetch: Some(false),
        ..Default::default()
    })
    .unwrap();
    for bad in ["v25.8", "25.8-lts", "26.8-stable"] {
        let err = r.for_version(bad).unwrap_err();
        assert!(matches!(err, Error::Usage(_)), "{bad:?} gave {err:?}");
    }
}

#[test]
fn a_missing_request_names_the_request_and_the_platform() {
    let dir = std::env::temp_dir().join(format!("chtypes_registry_test_{}", std::process::id()));
    let r = Registry::new(RegistryOptions {
        fetch: FetchOptions {
            cache_dir: Some(dir.to_string_lossy().into_owned()),
            system_dirs: Some(Vec::new()),
            offline: true,
            ..Default::default()
        },
        autofetch: Some(false),
        ..Default::default()
    })
    .unwrap();
    let err = r.for_version("25.8").unwrap_err();
    let Error::ArtifactMissing(m) = &err else {
        panic!("want ArtifactMissing, got {err:?}")
    };
    assert!(m.contains("25.8") && m.contains(&host_platform()), "{m}");
    let _ = std::fs::remove_dir_all(dir);
}

/// The registry's own MISSING carries the fetch layer's 0.x hint, the same
/// sentence the offline fetch gives (public issue #486).
#[test]
fn a_missing_request_from_a_zero_x_registry_names_it() {
    // The 0.x upgrade hint is the v1 contract's: a dev SDK reads an
    // explicit cache through its v2-dev subroot, where no 0.x registry sits.
    let _v1 = crate::ocifetch::channel::use_fetch_v1_for_tests();
    let dir = std::env::temp_dir().join(format!(
        "chtypes_registry_zero_x_{}_{:?}",
        std::process::id(),
        std::thread::current().id()
    ));
    std::fs::create_dir_all(dir.join("26.1")).unwrap();
    std::fs::write(dir.join("26.1").join("manifest.json"), b"{}").unwrap();
    let r = Registry::new(RegistryOptions {
        fetch: FetchOptions {
            cache_dir: Some(dir.to_string_lossy().into_owned()),
            system_dirs: Some(Vec::new()),
            ..Default::default()
        },
        autofetch: Some(false),
        ..Default::default()
    })
    .unwrap();
    let err = r.for_version("26.1").unwrap_err();
    let Error::ArtifactMissing(m) = &err else {
        panic!("want ArtifactMissing, got {err:?}")
    };
    let hint = format!(
        "{} holds a 0.x registry (26.1/manifest.json); chtypes 1.x uses an OCI layout at",
        dir.display()
    );
    assert!(m.contains(&hint), "{m}");
    assert!(
        !dir.join("oci-layout").exists(),
        "a lookup wrote into the 0.x registry"
    );
    let _ = std::fs::remove_dir_all(dir);
}

/// With `strict_cache`, a 0.x registry is `Error::CacheUnusable` naming
/// the path and the reason, from `for_version` and `installed` alike
/// (public issue #486).
#[test]
fn a_strict_registry_refuses_a_zero_x_registry_as_cache_unusable() {
    // The v1 contract's cache, used whole (see the test above).
    let _v1 = crate::ocifetch::channel::use_fetch_v1_for_tests();
    let dir = std::env::temp_dir().join(format!(
        "chtypes_registry_strict_{}_{:?}",
        std::process::id(),
        std::thread::current().id()
    ));
    std::fs::create_dir_all(dir.join("26.1")).unwrap();
    std::fs::write(dir.join("26.1").join("manifest.json"), b"{}").unwrap();
    let r = Registry::new(RegistryOptions {
        fetch: FetchOptions {
            cache_dir: Some(dir.to_string_lossy().into_owned()),
            system_dirs: Some(Vec::new()),
            strict_cache: Some(true),
            ..Default::default()
        },
        autofetch: Some(false),
        ..Default::default()
    })
    .unwrap();
    let err = r.for_version("26.1").unwrap_err();
    let Error::CacheUnusable(f) = &err else {
        panic!("want CacheUnusable, got {err:?}")
    };
    assert_eq!(
        (f.path.as_path(), f.reason.as_str(), f.os_error.as_deref()),
        (dir.as_path(), "layout_0x", None)
    );
    assert_eq!(err.code(), Some("CHTYPES_CACHE_UNUSABLE"));
    assert!(matches!(r.installed(), Err(Error::CacheUnusable(_))));
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn a_library_outside_its_request_is_refused_as_corrupt() {
    let path = Path::new("/cache/unpacked/sha256/x/libchtypes.so");
    for ok in ["26.8", "26.8.5", "26.8.5.1", "a-literal-tag"] {
        assert!(check_within_request("26.8.5.1", path, ok).is_ok(), "{ok}");
    }
    for bad in ["26.3", "26.3.4.1", "26.8.5.2", "26.80", "26.8.15"] {
        match check_within_request("26.8.5.1", path, bad) {
            Err(Error::ArtifactCorrupt(r)) => {
                assert_eq!(r.reason, "build_info_mismatch:clickhouse_version");
                assert_eq!(r.want.as_deref(), Some(bad));
                assert_eq!(r.got.as_deref(), Some("26.8.5.1"));
            }
            other => panic!("{bad}: want ArtifactCorrupt, got {other:?}"),
        }
    }
}
