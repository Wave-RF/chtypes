//! The `chtypes` command line, run as the real binary (public issue #486): a
//! `verify` that verified nothing says so, a 0.x registry used as the cache is
//! named, and a read-only command writes nothing.
//!
//! The real binary is a build no test seam reaches, so every case here sees the
//! ABI v2 dev channel exactly as a user's 2.0.0-dev CLI speaks it
//! (spec/abi-v2/docs.md, rules r5 and r6): an explicit cache is read through its
//! `v2-dev` subroot, the default root is `${XDG_CACHE_HOME}/chtypes/v2-dev`,
//! `--lock`, `--frozen` and `--update` are refused before any network call, and
//! each ignored override is named exactly once. Nothing here reaches the
//! network.

// The fingerprint this binary speaks, from the generated constant itself, so
// the hand-written records below are the binary's own fingerprint's.
#[path = "../src/ocifetch/abi_fingerprint.rs"]
mod abi_fingerprint;
// The fixture test keys, generated beside the tests from
// spec/fetch-v1/constants.json's `test_keys`, so this suite holds no copy.
#[allow(dead_code)]
#[rustfmt::skip]
#[path = "unit/fixture_keys.rs"]
mod fixture_keys;

use std::path::{Path, PathBuf};
use std::process::Command;

/// The dev channel's cache directory: the default root's last element and an
/// explicit cache's subroot (rule r5).
const DEV: &str = "v2-dev";

/// The id of the one key the dev channel trusts (`channel::DEV_KEY_ID`).
const DEV_KEY_ID: &str = "824345f9bcf8e5bf";

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("cli-v1-test-{name}-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn run(args: &[&str]) -> (i32, String, String) {
    run_env(args, &[])
}

/// The real binary with `env` set over an environment that names no cache, no
/// base, no trust and no unsigned fetch of its own.
fn run_env(args: &[&str], env: &[(&str, &str)]) -> (i32, String, String) {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_chtypes"));
    cmd.args(args);
    for name in [
        "CHTYPES_CACHE",
        "CHTYPES_ARTIFACTS_URL",
        "CHTYPES_CACHE_STRICT",
        "CHTYPES_TRUSTED_KEYS",
        "CHTYPES_ALLOW_UNSIGNED",
    ] {
        cmd.env_remove(name);
    }
    for (k, v) in env {
        cmd.env(k, v);
    }
    let out = cmd.output().expect("run the chtypes binary");
    (
        out.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

fn zero_x_registry(root: &Path) {
    std::fs::create_dir_all(root.join("26.1")).unwrap();
    std::fs::write(root.join("26.1").join("manifest.json"), b"{}").unwrap();
}

#[test]
fn verify_of_nothing_says_so_and_names_a_zero_x_registry() {
    let base = scratch("verify");
    let empty = base.join("empty");
    std::fs::create_dir_all(&empty).unwrap();
    let (code, out, err) = run(&["verify", "--cache", empty.to_str().unwrap()]);
    assert_eq!((code, out.as_str()), (0, ""), "{err}");
    assert!(
        err.contains(&format!(
            "chtypes: verified 0 builds under {}\n",
            empty.join(DEV).display()
        )),
        "{err}"
    );

    // A 0.x registry where this CLI reads the explicit cache: its v2-dev subroot.
    let zero_x = base.join("zero-x");
    zero_x_registry(&zero_x.join(DEV));
    let hint = format!(
        "{} holds a 0.x registry (26.1/manifest.json); chtypes 1.x uses an OCI layout at",
        zero_x.join(DEV).display()
    );
    let (code, _, err) = run(&["verify", "--cache", zero_x.to_str().unwrap()]);
    assert!(code == 0 && err.contains(&hint), "{code} {err}");
    let (code, _, err) = run(&[
        "fetch",
        "26.1",
        "--offline",
        "--platform",
        "linux-arm64",
        "--cache",
        zero_x.to_str().unwrap(),
    ]);
    assert!(
        code == 1 && err.contains("CHTYPES_ARTIFACT_MISSING") && err.contains(&hint),
        "{code} {err}"
    );
    assert!(
        !zero_x.join(DEV).join("oci-layout").exists()
            && !zero_x.join(DEV).join("index.json").exists(),
        "a read-only command wrote into the 0.x registry"
    );
    let _ = std::fs::remove_dir_all(&base);
}

/// `--strict` (or `CHTYPES_CACHE_STRICT=1`) turns every command's cache fault
/// into `CHTYPES_CACHE_UNUSABLE` (exit 9) naming the path and the reason, and a
/// verify of nothing into `CHTYPES_ARTIFACT_MISSING` (exit 1) (public issue
/// #486).
#[test]
fn strict_flag() {
    let base = scratch("strict");
    let empty = base.join("empty");
    std::fs::create_dir_all(&empty).unwrap();
    let e = empty.to_str().unwrap();
    let (code, _, err) = run(&["verify", "--strict", "--cache", e]);
    assert!(
        code == 1 && err.contains("CHTYPES_ARTIFACT_MISSING"),
        "{code} {err}"
    );
    let out = Command::new(env!("CARGO_BIN_EXE_chtypes"))
        .args(["verify", "--cache", e])
        .env("CHTYPES_CACHE_STRICT", "1")
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(1));
    let (code, out, _) = run(&["where", "--strict", "--cache", e]);
    assert_eq!((code, out.trim()), (0, empty.join(DEV).to_str().unwrap()));
    let zero_x = base.join("zero-x");
    zero_x_registry(&zero_x.join(DEV));
    let z = zero_x.to_str().unwrap();
    let want = format!(
        "{} is unusable as a cache: layout_0x",
        zero_x.join(DEV).display()
    );
    for argv in [
        vec!["where", "--strict"],
        vec!["list", "--offline", "--strict"],
        vec!["verify", "--strict"],
        vec![
            "fetch",
            "26.1",
            "--offline",
            "--platform",
            "linux-arm64",
            "--strict",
        ],
    ] {
        let mut args = argv.clone();
        args.extend(["--cache", z]);
        let (code, out, err) = run(&args);
        assert!(
            code == 9
                && out.is_empty()
                && err.contains(&want)
                && err.contains("CHTYPES_CACHE_UNUSABLE"),
            "{argv:?}: {code} {out:?} {err}"
        );
    }
    let _ = std::fs::remove_dir_all(&base);
}

/// Rule r5: the default root, and an explicit cache from the environment or
/// `--cache`, each used through the v2-dev subroot, never as a whole layout.
#[test]
fn where_is_the_v2_dev_root_and_subroot() {
    let base = scratch("where");
    let xdg = base.join("xdg");
    let cache = base.join("cache");
    let (code, out, err) = run_env(&["where"], &[("XDG_CACHE_HOME", xdg.to_str().unwrap())]);
    assert_eq!(
        (code, out.trim()),
        (0, xdg.join("chtypes").join(DEV).to_str().unwrap()),
        "the default root: {err}"
    );
    let (code, out, err) = run_env(&["where"], &[("CHTYPES_CACHE", cache.to_str().unwrap())]);
    assert_eq!(
        (code, out.trim()),
        (0, cache.join(DEV).to_str().unwrap()),
        "CHTYPES_CACHE: {err}"
    );
    let (code, out, err) = run(&["where", "--cache", cache.to_str().unwrap()]);
    assert_eq!(
        (code, out.trim()),
        (0, cache.join(DEV).to_str().unwrap()),
        "--cache: {err}"
    );
    let _ = std::fs::remove_dir_all(&base);
}

/// Rule r6: `--lock`, `--frozen` and `--update` are refused, exit 2, before
/// anything else: no lock is written and no cache is made.
#[test]
fn lock_frozen_and_update_are_refused() {
    let base = scratch("pinning");
    let lock = base.join("chtypes.lock");
    let l = lock.to_str().unwrap();
    let cache = base.join("cache");
    for args in [
        vec!["fetch", "26.8", "--lock", l],
        vec!["fetch", "26.8", "--frozen"],
        vec!["fetch", "26.8", "--frozen", "--lock", l],
        vec!["fetch", "--update", "--lock", l],
        vec!["fetch", "--all", "--frozen"],
    ] {
        let (code, out, err) = run_env(&args, &[("CHTYPES_CACHE", cache.to_str().unwrap())]);
        assert!(
            code == 2
                && out.is_empty()
                && err.contains("refused by a 2.0.0-dev SDK")
                && err.contains("14 days"),
            "{args:?}: {code} stdout {out:?} stderr {err}"
        );
    }
    assert!(!lock.exists(), "a refused --lock wrote {}", lock.display());
    assert!(
        !cache.exists(),
        "a refused fetch made the cache {}",
        cache.display()
    );
    let _ = std::fs::remove_dir_all(&base);
}

/// Rule r6: every override in the environment is ignored and named exactly
/// once, and an offline fetch from an empty dev cache is
/// CHTYPES_ARTIFACT_MISSING (exit 1), whatever base, key or unsigned opt-in
/// the environment names.
#[test]
fn every_override_is_ignored_and_named_once() {
    let base = scratch("overrides");
    let cache = base.join("cache");
    // The fixture key (tests/fixtures/fetch-v1/test-key/public.hex), generated.
    let test_key = fixture_keys::TEST_KEYS[0].ed25519_hex;
    let (code, out, err) = run_env(
        &["fetch", "26.8", "--offline", "--platform", "linux-amd64"],
        &[
            ("CHTYPES_CACHE", cache.to_str().unwrap()),
            ("CHTYPES_ARTIFACTS_URL", "http://127.0.0.1:9/chtypes/v1"),
            ("CHTYPES_TRUSTED_KEYS", test_key),
            ("CHTYPES_ALLOW_UNSIGNED", "1"),
        ],
    );
    assert!(
        code == 1 && out.is_empty() && err.contains("CHTYPES_ARTIFACT_MISSING"),
        "an offline fetch from an empty dev cache: {code} {out:?} {err}"
    );
    for name in [
        "CHTYPES_ARTIFACTS_URL",
        "CHTYPES_TRUSTED_KEYS",
        "CHTYPES_ALLOW_UNSIGNED",
    ] {
        let n = err
            .matches(&format!("WARNING: {name} is set and IGNORED"))
            .count();
        assert_eq!(
            n, 1,
            "{name} was warned about {n} times, want exactly once:\n{err}"
        );
    }
    assert!(
        err.contains("https://registry-staging.wavehouse.dev/chtypes/v2-dev")
            && err.contains("824345f9bcf8e5bf"),
        "the warning does not name the base and the key it uses instead:\n{err}"
    );
    let _ = std::fs::remove_dir_all(&base);
}

/// `where --all` lists every directory searched, the cache root through its
/// v2-dev subroot first, one per line; the default output stays the root alone
/// (public issues #530 and #527).
#[test]
fn where_all_lists_the_search_dirs() {
    let base = scratch("where-all");
    let c = base.to_str().unwrap();
    let root = base.join(DEV);
    let want = format!(
        "{}\n/usr/local/share/chtypes/{DEV}\n/opt/chtypes/{DEV}\n",
        root.display()
    );
    let (code, out, err) = run(&["where", "--all", "--cache", c]);
    assert_eq!((code, out.as_str(), err.as_str()), (0, want.as_str(), ""));
    let (code, out, _) = run(&["where", "--cache", c]);
    assert_eq!((code, out), (0, format!("{}\n", root.display())));
    let _ = std::fs::remove_dir_all(&base);
}

/// CHTYPES_OFFLINE=1 is `--offline` (public issue #528): `list` asks the
/// registry for nothing (no "published" line), and `fetch` with nothing
/// installed is CHTYPES_ARTIFACT_MISSING, exit 1, not a network error, and no
/// cache is made (every request follows the layout's creation). The installed
/// build and the in-process mode are tests/offline_env.rs.
#[test]
fn offline_env_is_the_offline_flag() {
    let base = scratch("offline-env");
    let cache = base.join("cache");
    let env = [
        ("CHTYPES_CACHE", cache.to_str().unwrap()),
        ("CHTYPES_OFFLINE", "1"),
    ];
    let (code, out, err) = run_env(&["list"], &env);
    assert!(
        code == 0 && !out.contains("published"),
        "list under CHTYPES_OFFLINE=1: {code} {out:?} {err}"
    );
    let (code, out, err) = run_env(&["fetch", "26.8", "--platform", "linux-amd64"], &env);
    assert!(
        code == 1 && out.is_empty() && err.contains("CHTYPES_ARTIFACT_MISSING"),
        "fetch under CHTYPES_OFFLINE=1: {code} {out:?} {err}"
    );
    assert!(!cache.exists(), "an offline fetch made {}", cache.display());
    let _ = std::fs::remove_dir_all(&base);
}

/// `resolve` and `prune` usage errors exit 2 with nothing on stdout, and their
/// flags are refused by every other command (public issues #493 and #494).
#[test]
fn resolve_and_prune_usage_errors_exit_two() {
    let base = scratch("resolve-prune-usage");
    let cache = base.join("cache");
    for args in [
        vec!["resolve"],
        vec!["resolve", "26.8", "26.9"],
        vec!["resolve", "v26.8"],
        vec!["resolve", "26.8", "--platform", "linux-arm64"],
        vec!["resolve", "26.8", "--dry-run"],
        vec!["prune", "26.8"],
        vec!["prune", "--keep", "0"],
        vec!["prune", "--keep", "x"],
        vec!["prune", "--line", "26.8.15"],
        vec!["prune", "--line", "v26.8"],
        vec!["prune", "--offline"],
        vec!["prune", "--platform", "linux-arm64"],
        vec!["prune", "--json"],
        vec!["fetch", "26.8", "--json"],
        vec!["list", "--dry-run"],
    ] {
        let (code, out, err) = run_env(&args, &[("CHTYPES_CACHE", cache.to_str().unwrap())]);
        assert!(
            code == 2 && out.is_empty() && !err.is_empty(),
            "{args:?}: {code} stdout {out:?} stderr {err}"
        );
    }
    assert!(!cache.exists(), "a usage error made {}", cache.display());
    let _ = std::fs::remove_dir_all(&base);
}

/// The 64 hex digits of test record `n`'s manifest.
fn hex(n: u64) -> String {
    format!("{n:064x}")
}

/// One record of this binary's own fingerprint, written by hand where the dev
/// CLI reads the explicit cache `cache` (its v2-dev subroot), as a verified
/// install leaves it; `n` names its manifest. Returns the entry directory.
fn install_record(cache: &Path, n: u64, version: &str, build: &str) -> PathBuf {
    install_record_signed_by(cache, n, version, build, Some(DEV_KEY_ID))
}

/// [`install_record`] with `signed_by` as its record's signer.
fn install_record_signed_by(
    cache: &Path,
    n: u64,
    version: &str,
    build: &str,
    signed_by: Option<&str>,
) -> PathBuf {
    let entry = cache.join(DEV).join("unpacked/sha256").join(hex(n));
    std::fs::create_dir_all(&entry).unwrap();
    let record = serde_json::json!({
        "schema": 2,
        "platform": "linux-arm64",
        "version": version,
        "channel": null,
        "build": build,
        "library": "libchtypes.so",
        "library_sha256": "0".repeat(64),
        "library_bytes": 0,
        "digests": {
            "index": null,
            "manifest": format!("sha256:{}", hex(n)),
            "layer": format!("sha256:{}", hex(n + 1000)),
            "bundle": null,
            "bundle_manifest": null,
        },
        "signed_by": signed_by,
        "predicate": {
            "clickhouse_version": version,
            "build": build,
            "abi_fingerprint": abi_fingerprint::DEV_ABI_FINGERPRINT,
        },
    });
    std::fs::write(
        entry.join("verified.json"),
        serde_json::to_vec(&record).unwrap(),
    )
    .unwrap();
    entry
}

/// `resolve --offline` answers from the cache, one line per platform it has a
/// build for, and `--json` gives the same rows as one array; with nothing
/// installed it is CHTYPES_ARTIFACT_MISSING (exit 1). `prune` removes the
/// builds of a line newer ones supersede: a dry run names them and removes
/// nothing, `--line` and `--keep` narrow it (public issues #493 and #494). The
/// real binary reaches only the staging registry, so the online answer is the
/// conformance suite's (`resolve-build-*`).
#[test]
fn resolve_offline_and_prune_over_a_dev_cache() {
    let base = scratch("resolve-prune");
    let cache = base.join("cache");
    let c = cache.to_str().unwrap();
    let (code, out, err) = run(&["resolve", "26.8", "--offline", "--cache", c]);
    assert!(
        code == 1 && out.is_empty() && err.contains("CHTYPES_ARTIFACT_MISSING"),
        "resolve --offline with nothing installed: {code} {out:?} {err}"
    );

    let older = install_record(&cache, 1, "26.7.10.3", "20260710.000000");
    let line_newest = install_record(&cache, 2, "26.7.15.5", "20260715.000000");
    let newest = install_record(&cache, 3, "26.8.15.10", "20261001.183455");
    let (code, out, err) = run(&["resolve", "26.8", "--offline", "--cache", c]);
    let want = format!(
        "resolved 26.8.15.10 linux-arm64 20261001.183455 sha256:{}\n",
        hex(3)
    );
    assert_eq!((code, out.as_str()), (0, want.as_str()), "{err}");
    let (code, out, err) = run(&["resolve", "--json", "26.8", "--offline", "--cache", c]);
    let want = format!(
        "[{{\"platform\":\"linux-arm64\",\"version\":\"26.8.15.10\",\"build\":\"20261001.183455\",\"manifest\":\"sha256:{}\"}}]\n",
        hex(3)
    );
    assert_eq!((code, out.as_str()), (0, want.as_str()), "{err}");

    let would = format!("would-prune 26.7.10.3 linux-arm64 {}\n", older.display());
    let (code, out, err) = run(&["prune", "--dry-run", "--cache", c]);
    let summary = format!(
        "chtypes: would prune 1 build(s) under {}",
        cache.join(DEV).display()
    );
    assert!(
        code == 0 && out == would && err.contains(&summary),
        "prune --dry-run: {code} {out:?} {err}"
    );
    assert!(older.exists(), "the dry run removed {}", older.display());
    for args in [
        ["prune", "--line", "26.8", "--cache", c],
        ["prune", "--keep", "2", "--cache", c],
    ] {
        let (code, out, err) = run(&args);
        assert_eq!((code, out.as_str()), (0, ""), "{args:?}: {err}");
    }
    let (code, out, err) = run(&["prune", "--line", "26.7", "--cache", c]);
    assert!(
        code == 0
            && out == would.replacen("would-prune", "pruned", 1)
            && err.contains("chtypes: pruned 1 build(s) under "),
        "prune --line 26.7: {code} {out:?} {err}"
    );
    assert!(!older.exists(), "{} is still there", older.display());
    assert!(line_newest.exists() && newest.exists());
    let (code, out, err) = run(&["list", "--offline", "--cache", c]);
    assert!(
        code == 0
            && !out.contains("26.7.10.3")
            && out.contains("installed 26.7.15.5 ")
            && out.contains("installed 26.8.15.10 "),
        "list --offline after the prune: {code} {out:?} {err}"
    );
    let (code, out, err) = run(&["prune", "--cache", c]);
    assert_eq!(
        (code, out.as_str()),
        (0, ""),
        "a second prune: nothing left to prune: {err}"
    );
    let _ = std::fs::remove_dir_all(&base);
}

/// `fetch --all --offline` is every line installed for the platform, in numeric
/// order and with no request. A line held only by builds this CLI does not trust
/// fails, each with the reason its entry was not used, the lines after it are
/// still tried, and the command then exits with that failure. Nothing installed
/// is CHTYPES_ARTIFACT_MISSING, which names a 0.x registry like every such
/// answer.
#[test]
fn fetch_all_offline_is_every_installed_line() {
    let base = scratch("fetch-all-offline");
    let cache = base.join("cache");
    let c = cache.to_str().unwrap();
    let all = [
        "fetch",
        "--all",
        "--offline",
        "--platform",
        "linux-arm64",
        "--cache",
        c,
    ];
    let missing = "CHTYPES_ARTIFACT_MISSING: no build is installed for linux-arm64; offline";
    let (code, out, err) = run(&all);
    assert!(
        code == 1 && out.is_empty() && err.lines().any(|l| l.ends_with(missing)),
        "nothing installed: {code} {out:?} {err}"
    );
    std::fs::create_dir_all(cache.join(DEV)).unwrap();
    zero_x_registry(&cache.join(DEV));
    let (code, _, err) = run(&all);
    assert!(
        code == 1 && err.contains(missing) && !err.lines().any(|l| l.ends_with(missing)),
        "the 0.x hint follows the text: {code} {err}"
    );

    let ten = install_record(&cache, 1, "26.10.1.1", "20261001.000001");
    let three = install_record(&cache, 2, "26.3.1.1", "20260301.000001");
    let dirs = |dirs: &[&PathBuf]| -> String {
        dirs.iter().map(|d| format!("{}\n", d.display())).collect()
    };
    let (code, out, err) = run(&all);
    assert_eq!((code, out), (0, dirs(&[&three, &ten])), "{err}");

    install_record_signed_by(&cache, 3, "26.4.1.1", "20260401.000001", None);
    install_record_signed_by(
        &cache,
        4,
        "26.5.1.1",
        "20260501.000001",
        Some("00112233445566ff"),
    );
    let (code, out, err) = run(&all);
    assert_eq!(out, dirs(&[&three, &ten]), "{err}");
    let refused: Vec<&str> = err
        .lines()
        .filter(|l| l.contains("CHTYPES_ARTIFACT_UNTRUSTED"))
        .collect();
    assert_eq!(refused.len(), 2, "{err}");
    assert!(
        refused[0].ends_with("an entry installed without a signature was not used, and no other installed artifact satisfies 26.4 for linux-arm64")
            && refused[1].ends_with("an entry whose signer this call does not trust was not used, and no other installed artifact satisfies 26.5 for linux-arm64"),
        "{err}"
    );
    let (untrusted, _, _) = run(&[
        "fetch",
        "26.4",
        "--offline",
        "--platform",
        "linux-arm64",
        "--cache",
        c,
    ]);
    assert_ne!(untrusted, 0);
    assert_eq!(code, untrusted, "{err}");
    let _ = std::fs::remove_dir_all(&base);
}

/// `--allow-unsigned` reaches the option on `fetch` and `resolve` (the dev
/// channel this binary speaks names the option, once, as one it ignores), and
/// every other command refuses it with the usage status.
#[test]
fn allow_unsigned_flag_reaches_the_option() {
    let base = scratch("allow-unsigned");
    let cache = base.join("cache");
    let c = cache.to_str().unwrap();
    let named = "WARNING: the allow_unsigned option is set and IGNORED";
    for args in [
        &["fetch", "26.8", "--offline", "--cache", c][..],
        &["resolve", "26.8", "--offline", "--cache", c][..],
    ] {
        let (code, _, err) = run(args);
        assert!(code == 1 && !err.contains(named), "{args:?}: {code} {err}");
        let with: Vec<&str> = args.iter().copied().chain(["--allow-unsigned"]).collect();
        let (code, _, err) = run(&with);
        assert!(
            code == 1 && err.matches(named).count() == 1,
            "{with:?}: {code} {err}"
        );
    }
    for args in [
        &["list", "--offline", "--allow-unsigned", "--cache", c][..],
        &["verify", "--allow-unsigned", "--cache", c][..],
        &["where", "--allow-unsigned", "--cache", c][..],
        &["prune", "--allow-unsigned", "--cache", c][..],
    ] {
        let (code, out, err) = run(args);
        assert!(
            code == 2 && out.is_empty() && err.contains("--allow-unsigned"),
            "{args:?}: {code} {out:?} {err}"
        );
    }
    let _ = std::fs::remove_dir_all(&base);
}

/// `--trusted-keys <file>` is of `fetch`, `resolve` and `verify`. The dev channel
/// ignores it with one line, and never opens the file: here there is none.
#[test]
fn the_trusted_keys_flag_reaches_the_option() {
    let base = scratch("trusted-keys");
    let cache = base.join("cache");
    let c = cache.to_str().unwrap();
    let file = base.join("zz-no-such-file");
    let flag = ["--trusted-keys", file.to_str().unwrap()];
    let ignored = "chtypes: WARNING: the trusted_keys option is set and IGNORED";
    for args in [
        &["fetch", "26.8", "26.9", "--offline", "--cache", c][..],
        &["resolve", "26.8", "--offline", "--cache", c],
        &["verify", "--cache", c],
    ] {
        let (code, out, err) = run(args);
        let (with, with_out, with_err) = run(&[args, &flag].concat());
        assert_eq!((with, with_out), (code, out), "{args:?}: {with_err}");
        assert_eq!(with_err.matches(ignored).count(), 1, "{args:?}: {with_err}");
        let rest = with_err.lines().filter(|l| !l.starts_with(ignored));
        assert!(rest.eq(err.lines()), "{args:?}: {with_err}");
        assert!(!with_err.contains("zz-"), "{args:?}: {with_err}");
    }
    for command in ["list", "where", "prune"] {
        let (code, out, err) = run(&[&[command, "--cache", c][..], &flag].concat());
        let want = format!("chtypes: --trusted-keys does not apply to {command}\n");
        assert_eq!((code, out.as_str()), (2, ""), "{command}: {err}");
        assert!(err.starts_with(&want), "{command}: {err}");
    }
    let (code, _, err) = run(&["verify", "--trusted-keys"]);
    assert!(code == 2 && err.contains("--trusted-keys"), "{err}");
    let _ = std::fs::remove_dir_all(&base);
}

/// A base with user information is refused before any request, and no output
/// repeats any part of it. `--offline`: this binary's channel names a real
/// host.
#[test]
fn a_base_with_user_information_is_refused_and_not_printed() {
    let base = scratch("userinfo");
    let (code, out, err) = run_env(
        &[
            "resolve",
            "--json",
            "26.8",
            "--offline",
            "--cache",
            base.to_str().unwrap(),
        ],
        &[(
            "CHTYPES_ARTIFACTS_URL",
            "http://Zq7Marker:Zq7Marker@127.0.0.1:1/chtypes/v2",
        )],
    );
    assert_eq!((code, out.as_str()), (1, ""), "{err}");
    assert!(!err.is_empty());
    assert!(!err.contains("Zq7Marker"), "{err}");
    std::fs::remove_dir_all(&base).unwrap();
}

/// Text from outside prints with its control characters escaped, the same in
/// all four CLIs (`tests/fixtures/cli/printed-text.json`); a directory that a
/// script reads is always on one line.
#[test]
fn printed_text_holds_no_control_character() {
    let fixture =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/cli/printed-text.json");
    let Ok(bytes) = std::fs::read(&fixture) else {
        assert!(
            std::env::var("CHTYPES_REQUIRE_FIXTURES").as_deref() != Ok("1"),
            "CHTYPES_REQUIRE_FIXTURES=1 and {} is absent",
            fixture.display()
        );
        eprintln!(
            "SKIP: the shared cases are not in this tree ({})",
            fixture.display()
        );
        return;
    };
    let data: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(data["schema"], "chtypes.cli.printed-text/1");
    let cases = data["cases"].as_array().unwrap();
    assert!(cases.len() >= 8);
    let root = scratch("printed").display().to_string();
    for c in cases {
        let id = &c["id"];
        let given = format!("{root}/{}", c["text"].as_str().unwrap());
        let want = format!("{root}/{}", c["printed"].as_str().unwrap());
        let (code, _, err) = run(&["verify", "--cache", &given]);
        assert_eq!(code, 0, "{id}: {err}");
        assert!(
            err.contains(&format!("verified 0 builds under {want}/{DEV}\n")),
            "{id}: {err:?}"
        );
        let (code, _, err) = run(&["verify", "--strict", "--cache", &given]);
        assert_eq!(code, 1, "{id}: {err}");
        assert!(
            err.contains(&format!("no build is installed under {want}")),
            "{id}: {err:?}"
        );
        let (code, out, _) = run(&["where", "--cache", &given]);
        let line = c["one_line"].as_str().unwrap();
        assert_eq!((code, out), (0, format!("{root}/{line}/{DEV}\n")), "{id}");
    }
    // With a build installed: fetch prints its directory, list and prune a row.
    let mut installed = 0;
    for c in cases {
        let id = c["id"].as_str().unwrap();
        if !matches!(
            id,
            "escape-sequence" | "line-feed-and-tab" | "line-and-paragraph-separator"
        ) {
            continue;
        }
        installed += 1;
        let given = format!("{root}/{}", c["text"].as_str().unwrap());
        let want = format!("{root}/{}", c["one_line"].as_str().unwrap());
        let row = |n: u64, version: &str, build: &str| {
            let entry = install_record(Path::new(&given), n, version, build);
            format!("{want}{}", &entry.to_str().unwrap()[given.len()..])
        };
        let old = row(1, "26.7.10.3", "20260710.000000");
        let new = row(2, "26.7.15.5", "20260715.000000");
        let args = ["fetch", "26.7", "--offline", "--platform", "linux-arm64"];
        let (_, out, err) = run(&[&args[..], &["--cache", &given]].concat());
        assert_eq!(out, format!("{new}\n"), "{id}: {err}");
        let (_, out, err) = run(&["list", "--offline", "--cache", &given]);
        assert_eq!(out.matches('\n').count(), 2, "{id}: {out:?} {err}");
        for line in [&old, &new] {
            assert!(out.contains(&format!(" {line}\n")), "{id}: {out:?}");
        }
        let (_, out, err) = run(&["prune", "--dry-run", "--cache", &given]);
        let want = format!("would-prune 26.7.10.3 linux-arm64 {old}\n");
        assert_eq!(out, want, "{id}: {err}");
    }
    assert_eq!(installed, 3);
    std::fs::remove_dir_all(&root).unwrap();
}

/// A cache directory whose name is not UTF-8 is used, and its own bytes are what
/// a script reads where it is alone on its line; in a row, and in a line for
/// people, such a byte is `\xNN`. As an argument it is a usage error. Only a file
/// system that takes such a name can hold a build in it.
#[test]
fn a_directory_that_is_not_utf8_prints_as_its_own_bytes() {
    use std::ffi::OsStr;
    use std::os::unix::ffi::OsStrExt as _;
    let root = scratch("not-utf8");
    let given = root.join(OsStr::from_bytes(b"a\xff\xc3\xa9\nb"));
    let print = |args: &[&OsStr], cache: Option<&Path>| {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_chtypes"));
        cmd.args(args).env_remove("CHTYPES_CACHE_STRICT");
        cmd.env_remove("CHTYPES_CACHE").env("HOME", &given);
        cmd.env_remove("XDG_CACHE_HOME");
        if let Some(cache) = cache {
            cmd.env("CHTYPES_CACHE", cache);
        }
        let out = cmd.output().expect("run the chtypes binary");
        let err = String::from_utf8(out.stderr).expect("text on standard error");
        (out.status.code(), out.stdout, err)
    };
    let parent = root.as_os_str().as_bytes();
    let line = |rest: &str| [parent, b"/a\xff\xc3\xa9\\u{a}b", rest.as_bytes(), b"\n"].concat();
    let where_ = [OsStr::new("where")];
    let (code, out, err) = print(&where_, Some(&given));
    assert_eq!((code, out), (Some(0), line("/v2-dev")), "{err}");
    let (code, out, err) = print(&where_, None);
    let default = line("/.cache/chtypes/v2-dev");
    assert_eq!((code, out), (Some(0), default), "{err}");
    let (_, out, _) = print(&[where_[0], OsStr::new("--all")], Some(&given));
    assert!(out.starts_with(&line("/v2-dev")));

    let (code, _, err) = print(&[OsStr::new("verify")], Some(&given));
    assert_eq!(code, Some(0), "{err}");
    let shown = format!("{}/a\\xffé\nb/v2-dev", root.display());
    assert!(
        err.contains(&format!("verified 0 builds under {shown}\n")),
        "{err:?}"
    );
    let argument = [where_[0], OsStr::new("--cache"), given.as_os_str()];
    let (code, out, err) = print(&argument, None);
    assert_eq!((code, out), (Some(2), Vec::new()), "{err}");
    assert!(err.starts_with("chtypes: an argument is not valid UTF-8 "));

    if std::fs::create_dir(&given).is_ok() {
        let entry = install_record(&given, 1, "26.7.10.3", "20260710.000000");
        let entry = entry.strip_prefix(&given).unwrap().to_str().unwrap();
        let fetch = ["fetch", "26.7", "--offline", "--platform", "linux-arm64"];
        let (_, out, err) = print(&fetch.map(OsStr::new), Some(&given));
        assert_eq!(out, line(&format!("/{entry}")), "{err}");
        let (_, out, err) = print(&["list", "--offline"].map(OsStr::new), Some(&given));
        let row = format!(
            "installed 26.7.10.3 linux-arm64 {}/a\\xffé\\u{{a}}b/{entry}\n",
            root.display()
        );
        assert_eq!(String::from_utf8_lossy(&out), row, "{err}");
    } else {
        eprintln!("SKIPPED (loudly): this file system takes no name that is not UTF-8");
    }
    std::fs::remove_dir_all(&root).unwrap();
}
