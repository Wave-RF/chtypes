//! `CHTYPES_ALLOW_UNSIGNED` allows nothing on any channel
//! (docs/guides/fetch-v1.md §4). A channel that honors overrides says once per
//! process that it does not read the variable; the dev channel names it as it
//! names every override it ignores. The shared fetch cases cover this where the
//! conformance suite runs; this suite covers it everywhere, from every call that
//! reads the settings.
//!
//! The environment is process-wide, so everything that sets it is ONE test, in
//! a process of its own ([`alone`]). The fetch layer is not public API, so this
//! suite compiles it under its own crate root, as tests/offline_env.rs does.

// The fetch layer's unit tests run in the library's own test program
// (src/lib.rs); here this macro leaves them out.
macro_rules! layer_unit_tests {
    ($($tests:tt)*) => {};
}

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use ocifetch::constants;
use ocifetch::ensure::{self, Options};
use ocifetch::{channel, resolve};

/// The mark a process started by [`alone`] carries.
const ENV_ALONE: &str = "UNSIGNED_ENV_ALONE";

/// Start this binary again for exactly `test`, on one thread, and pass when that
/// process does. `true` in that process, which goes on to the test's body;
/// `false` in the first one, which has nothing more to do.
fn alone(test: &str) -> bool {
    if std::env::var(ENV_ALONE).as_deref() == Ok(test) {
        return true;
    }
    let exe = std::env::current_exe().expect("the path of this test binary");
    let ran = std::process::Command::new(exe)
        .args([test, "--exact", "--nocapture", "--test-threads=1"])
        .env(ENV_ALONE, test)
        .output()
        .expect("starting this test binary again");
    let stdout = String::from_utf8_lossy(&ran.stdout);
    print!("{stdout}");
    eprint!("{}", String::from_utf8_lossy(&ran.stderr));
    // Its exit status alone would pass a process that ran no test.
    assert!(
        ran.status.success() && stdout.contains("test result: ok. 1 passed; 0 failed;"),
        "{test}, in a process of its own, did not pass ({}); its output is above",
        ran.status
    );
    false
}

fn set(name: &str, value: Option<&(impl AsRef<std::ffi::OsStr> + ?Sized)>) {
    // SAFETY: this is the only test in its process, so nothing else reads the
    // environment while it is set.
    unsafe {
        match value {
            Some(v) => std::env::set_var(name, v),
            None => std::env::remove_var(name),
        }
    }
}

/// The settings a caller names, nothing reachable and nothing installed.
fn options(cache: &std::path::Path, allow_unsigned: bool) -> Options {
    Options {
        platform: Some("linux-arm64".to_string()),
        cache_dir: Some(cache.to_string_lossy().into_owned()),
        system_dirs: Vec::new(),
        offline: true,
        allow_unsigned,
        ..Options::default()
    }
}

#[test]
fn the_variable_allows_nothing_and_is_named_once() {
    if !alone("the_variable_allows_nothing_and_is_named_once") {
        return;
    }
    const NAME: &str = constants::ENV_ALLOW_UNSIGNED_NAME;
    const NOT_READ: &str = "chtypes: WARNING: CHTYPES_ALLOW_UNSIGNED is set, and this channel does not read it; it is ignored\n";
    for name in [
        constants::ENV_BASES_NAME,
        constants::ENV_TRUSTED_KEYS_NAME,
        NAME,
    ] {
        set(name, None::<&str>);
    }
    let cache = std::env::temp_dir().join(format!("unsigned-env-{}", std::process::id()));

    let honoring: [fn() -> channel::ChannelGuard; 2] = [
        channel::use_fetch_v1_for_tests,
        channel::use_prod_v2_for_tests,
    ];
    for select in honoring {
        let _channel = select();
        let on = channel::active().name;
        for (value, named) in [
            (None, false),
            (Some(""), false),
            (Some("1"), true),
            (Some("0"), true),
            (Some("true"), true),
            (Some(" "), true),
        ] {
            let what = format!("{on}, {value:?}");
            set(NAME, value);
            assert!(!channel::allow_unsigned(false), "{what}");
            assert!(channel::allow_unsigned(true), "{what}: the option");
            // Twice through each call that reads the settings: one line.
            let calls: [(&str, &dyn Fn()); 5] = [
                ("ensure", &|| {
                    drop(ensure::ensure("26.8", options(&cache, false)))
                }),
                ("resolve", &|| {
                    drop(resolve::resolve("26.8", options(&cache, false)))
                }),
                ("resolve_installed", &|| {
                    drop(ensure::resolve_installed(
                        "26.8",
                        "linux-arm64",
                        options(&cache, true),
                    ))
                }),
                ("list_installed", &|| {
                    drop(ensure::list_installed(options(&cache, false)))
                }),
                ("fetch_signed", &|| {
                    let nowhere = ["file:///nonexistent/chtypes".to_string()];
                    drop(ensure::fetch_signed(
                        &nowhere,
                        "t",
                        constants::PREDICATE_TYPE_FIXTURES,
                        &mut options(&cache, false),
                    ))
                }),
            ];
            for (call, run) in calls {
                channel::capture_warnings_for_tests();
                run();
                run();
                assert_eq!(
                    channel::warning_text_for_tests(),
                    if named { NOT_READ } else { "" },
                    "{what}: {call}"
                );
            }
        }
    }

    // The dev channel: the variable and the option each get the line every
    // ignored override gets, and never the other text.
    let _dev = channel::use_dev_channel_for_tests();
    let ignored = |name: &str| format!("{}\n", channel::warning_text(name));
    for (value, option, want) in [
        (None, false, String::new()),
        (Some(""), false, String::new()),
        (Some("1"), false, ignored(NAME)),
        (Some(" "), false, ignored(NAME)),
        (None, true, ignored("the allow_unsigned option")),
        (
            Some("1"),
            true,
            ignored("the allow_unsigned option") + &ignored(NAME),
        ),
    ] {
        set(NAME, value);
        assert!(!channel::allow_unsigned(option));
        channel::capture_warnings_for_tests();
        for _ in 0..2 {
            drop(ensure::ensure("26.8", options(&cache, option)));
        }
        assert_eq!(
            channel::warning_text_for_tests(),
            want,
            "dev, {value:?}, option {option}"
        );
    }
    // The other two variables are still trimmed there: a space names nothing.
    set(NAME, None::<&str>);
    set(constants::ENV_BASES_NAME, Some(" "));
    set(constants::ENV_TRUSTED_KEYS_NAME, Some(" "));
    channel::capture_warnings_for_tests();
    drop(ensure::ensure("26.8", options(&cache, false)));
    assert_eq!(channel::warning_text_for_tests(), "");
    let _ = std::fs::remove_dir_all(&cache);
}

/// `CHTYPES_TRUSTED_KEYS` is the v1 contract's: the production generation-2
/// channel does not read it, whatever it holds, and says so once a process, under
/// the rule of `CHTYPES_ALLOW_UNSIGNED`; the dev channel names it as it names
/// every override it ignores.
#[test]
fn the_trusted_keys_variable_is_the_v1_contracts() {
    if !alone("the_trusted_keys_variable_is_the_v1_contracts") {
        return;
    }
    const NAME: &str = constants::ENV_TRUSTED_KEYS_NAME;
    for name in [
        constants::ENV_BASES_NAME,
        constants::ENV_ALLOW_UNSIGNED_NAME,
        NAME,
    ] {
        set(name, None::<&str>);
    }
    let cache = std::env::temp_dir().join(format!("trusted-env-{}", std::process::id()));
    let said = || {
        channel::capture_warnings_for_tests();
        let got = ensure::verify_installed(options(&cache, false));
        drop(ensure::ensure("26.8", options(&cache, false)));
        (got.err(), channel::warning_text_for_tests())
    };
    let key = constants::RELEASE_KEYS[0].ed25519_hex;
    for value in [
        None,
        Some(""),
        Some(key),
        Some("zz-key"),
        Some(" "),
        Some(","),
    ] {
        set(NAME, value);
        let not_empty = value.is_some_and(|v| !v.is_empty());
        {
            let _v2 = channel::use_prod_v2_for_tests();
            let (err, text) = said();
            let err = err.expect("no key is trusted").to_string();
            assert_eq!(err, constants::TEXT_TRUST_NO_DEFAULT, "v2, {value:?}");
            let line = constants::TEXT_WARNING_VARIABLE_NOT_READ.replace("{name}", NAME) + "\n";
            assert_eq!(
                text,
                if not_empty { line } else { String::new() },
                "v2, {value:?}"
            );
        }
        {
            let _v1 = channel::use_fetch_v1_for_tests();
            let (err, text) = said();
            assert_eq!(text, "", "v1, {value:?}");
            // A bad entry is refused by its place, and not printed.
            let want = (value == Some("zz-key")).then(|| {
                constants::TEXT_TRUST_NOT_HEX
                    .replace("{n}", "1")
                    .replace("{where}", constants::TEXT_TRUST_LIST_OPTION)
            });
            assert_eq!(err.map(|e| e.to_string()), want, "v1, {value:?}");
        }
        let _dev = channel::use_dev_channel_for_tests();
        let (err, text) = said();
        assert!(err.is_none(), "dev, {value:?}: {err:?}");
        let named = value.is_some_and(|v| !v.trim().is_empty());
        assert_eq!(
            text.contains(&channel::warning_text(NAME)),
            named,
            "dev, {value:?}: {text}"
        );
    }
    let _ = std::fs::remove_dir_all(&cache);
}

/// The bases `CHTYPES_ARTIFACTS_URL` names, as the shared table divides it: its
/// parts between the commas, without the four blanks at their ends, a part with
/// nothing left left out, and the channel's own base when no part is left. The dev
/// channel says that it ignores the variable exactly when it names a base.
#[test]
fn the_variable_names_the_bases_the_table_says() {
    if !alone("the_variable_names_the_bases_the_table_says") {
        return;
    }
    const NAME: &str = constants::ENV_BASES_NAME;
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/redirect-rules/cases.json");
    let Ok(table) = std::fs::read(&path) else {
        eprintln!(
            "SKIPPED (loudly): {} is not beside this crate",
            path.display()
        );
        return;
    };
    let table: serde_json::Value = serde_json::from_slice(&table).expect("JSON");
    let rows = table["base_settings"].as_array().expect("the section");
    assert!(rows.len() >= 18, "{} rows", rows.len());
    let cache = std::env::temp_dir().join(format!("bases-env-{}", std::process::id()));
    set(NAME, None::<&str>);
    set(constants::ENV_TRUSTED_KEYS_NAME, None::<&str>);
    set(constants::ENV_ALLOW_UNSIGNED_NAME, None::<&str>);
    let check = |want: &[&str], what: &str| {
        let own = {
            let _channel = channel::use_prod_v2_for_tests();
            let own: Vec<&str> = channel::active().bases.to_vec();
            let want = if want.is_empty() { &own[..] } else { want };
            assert_eq!(channel::bases(None), want, "{what}");
            let option = ["https://option.test/r".to_string()];
            assert_eq!(channel::bases(Some(&option)), option, "{what}");
            own
        };
        let _dev = channel::use_dev_channel_for_tests();
        assert_ne!(channel::bases(None), own, "{what}: the dev channel's own");
        channel::capture_warnings_for_tests();
        drop(ensure::ensure("26.8", options(&cache, false)));
        let ignored = format!("{}\n", channel::warning_text(NAME));
        let warned = if want.is_empty() { "" } else { &ignored };
        assert_eq!(channel::warning_text_for_tests(), warned, "{what}");
    };
    check(&[], "no variable");
    for row in rows {
        set(NAME, row["setting"].as_str());
        let want = row["bases"].as_array().expect("bases");
        let want: Vec<&str> = want.iter().map(|b| b.as_str().unwrap()).collect();
        check(&want, &row.to_string());
    }
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt as _;
        let setting = std::ffi::OsStr::from_bytes(b"https://a.test/\xff, https://b.test/r");
        set(NAME, Some(setting));
        check(&["https://a.test/\u{fffd}", "https://b.test/r"], "no UTF-8");
    }
    let _ = std::fs::remove_dir_all(&cache);
}
