//! The `chtypes` command line on the production generation-2 channel
//! (docs/guides/fetch-v1.md, "Generation 2 after the lock"): what lets an
//! unsigned build through, and what does not.
//!
//! The built binary speaks the dev channel only, so this suite compiles the
//! binary's own parser and commands (`src/cli.rs`) beside the fetch layer and
//! runs them in a process of their own: this test binary, started again
//! ([`run`]), selects the channel, hands `cli::run` the arguments and exits with
//! its status. The registry is the shared fetch-v2 tree `installed-signer`, over
//! `file://`; its build 26.18.1.1 is signed by a key the call does not trust.
//! Without the fixtures beside this crate the test says so, loudly.

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

#[path = "../src/cli.rs"]
mod cli;

use std::path::{Path, PathBuf};
use std::process::Command;

use ocifetch::{channel, constants};

const TEST: &str = "an_unsigned_build_needs_the_flag";
/// The arguments of a process started by [`run`], one per line.
const ENV_ARGS: &str = "CLI_PRODV2_ARGS";
/// The build's spelling: every signature it has is another key's.
const UNSIGNED_BUILD: &str = "26.18.1.1";

/// `cli::run(args)` in a process of its own, with `env` over an environment that
/// sets none of the fetch settings: its status, stdout and stderr.
fn run(args: &[&str], env: &[(&str, &str)]) -> (i32, String, String) {
    let mut command = Command::new(std::env::current_exe().expect("this test binary"));
    command.args([TEST, "--exact", "--nocapture", "--test-threads=1"]);
    for (name, _) in std::env::vars_os() {
        if name.to_string_lossy().starts_with("CHTYPES_") {
            command.env_remove(name);
        }
    }
    let out = command
        .envs(env.iter().copied())
        .env(ENV_ARGS, args.join("\n"))
        .output()
        .expect("starting this test binary again");
    (
        out.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

fn count(text: &str, line: &str) -> usize {
    text.lines().filter(|l| *l == line).count()
}

#[test]
fn an_unsigned_build_needs_the_flag() {
    if let Ok(args) = std::env::var(ENV_ARGS) {
        // A process started by `run`: this is the program, and it ends here.
        let _prod = channel::use_prod_v2_for_tests();
        let args: Vec<String> = args.lines().map(str::to_string).collect();
        std::process::exit(cli::run(&args).into());
    }
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/fetch-v2");
    // Without the `..`, which no `file://` address may hold.
    let fixtures = fixtures.canonicalize().unwrap_or(fixtures);
    let tree: PathBuf = fixtures.join("trees/installed-signer/v2/chtypes/v1");
    if !tree.is_dir() {
        eprintln!(
            "SKIPPED (loudly): the shared fetch fixtures ({}) are not beside this crate",
            fixtures.display()
        );
        return;
    }
    let base = format!("file://{}", tree.display());
    let key = std::fs::read_to_string(fixtures.join("test-key/public.hex")).expect("the test key");
    let trust = [
        (constants::ENV_BASES_NAME, base.as_str()),
        (constants::ENV_TRUSTED_KEYS_NAME, key.trim()),
    ];
    let with_variable = [
        trust[0],
        trust[1],
        (constants::ENV_ALLOW_UNSIGNED_NAME, "1"),
    ];
    let scratch = std::env::temp_dir().join(format!("cli-prodv2-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&scratch);

    let hint = format!("({})", constants::TEXT_HINT_ALLOW_UNSIGNED);
    let taken = "chtypes: warning: no signature verified under a trusted key; this artifact is used unsigned because the call allows unsigned artifacts";
    let not_read = constants::TEXT_WARNING_VARIABLE_NOT_READ
        .replace("{name}", constants::ENV_ALLOW_UNSIGNED_NAME);
    for command in ["fetch", "resolve"] {
        let cache = scratch.join(command);
        let cache = cache.to_str().expect("a UTF-8 path");
        let plain: Vec<&str> = if command == "fetch" {
            let platform = ["--platform", "linux-arm64"];
            [&["fetch", UNSIGNED_BUILD, "--cache", cache], &platform[..]].concat()
        } else {
            vec!["resolve", UNSIGNED_BUILD, "--cache", cache]
        };
        let allowed = [plain.as_slice(), &["--allow-unsigned"]].concat();

        // Neither the flag nor the variable: refused, naming the flag.
        let (code, _, err) = run(&plain, &trust);
        assert_eq!(code, 1, "{command}: {err}");
        assert!(
            err.contains("CHTYPES_ARTIFACT_UNTRUSTED") && err.contains(&hint),
            "{command}: {err}"
        );
        assert!(
            !err.contains(constants::ENV_ALLOW_UNSIGNED_NAME) && count(&err, taken) == 0,
            "{command}: {err}"
        );

        // The variable alone changes nothing but one line.
        let (code, _, err) = run(&plain, &with_variable);
        assert_eq!(code, 1, "{command}, the variable: {err}");
        assert!(
            err.contains("CHTYPES_ARTIFACT_UNTRUSTED") && err.contains(&hint),
            "{command}, the variable: {err}"
        );
        assert_eq!(count(&err, &not_read), 1, "{command}: {err}");
        assert_eq!(
            err.matches(constants::ENV_ALLOW_UNSIGNED_NAME).count(),
            1,
            "{command}: {err}"
        );

        // The flag: taken, with the one warning.
        let (code, out, err) = run(&allowed, &trust);
        assert_eq!(code, 0, "{command} --allow-unsigned: {err}");
        assert_eq!(
            count(&err, taken),
            1,
            "{command} --allow-unsigned prints {err:?}"
        );
        assert_eq!(count(&err, &not_read), 0, "{command}: {err}");
        let answer = if command == "fetch" {
            cache
        } else {
            "resolved 26.18.1.1 linux-arm64 "
        };
        assert!(out.contains(answer), "{command} --allow-unsigned: {out}");

        // Beside the variable: the same, and that line.
        let _ = std::fs::remove_dir_all(cache);
        let (code, _, err) = run(&allowed, &with_variable);
        assert_eq!(code, 0, "{command}, both: {err}");
        assert_eq!(
            (count(&err, taken), count(&err, &not_read)),
            (1, 1),
            "{command}, both: {err}"
        );
    }

    // Two fetches in one process: each result has its own warning, and the
    // variable is named once.
    let cache = scratch.join("twice");
    let args = [
        "fetch",
        UNSIGNED_BUILD,
        UNSIGNED_BUILD,
        "--platform",
        "linux-arm64",
        "--allow-unsigned",
        "--cache",
        cache.to_str().expect("a UTF-8 path"),
    ];
    let (code, _, err) = run(&args, &with_variable);
    assert_eq!(code, 0, "two fetches: {err}");
    assert_eq!(
        (count(&err, taken), count(&err, &not_read)),
        (2, 1),
        "two fetches: {err}"
    );

    // No other command takes it.
    let cache = scratch.join("others");
    for command in ["list", "verify", "where", "prune"] {
        let args = [
            command,
            "--allow-unsigned",
            "--cache",
            cache.to_str().expect("a UTF-8 path"),
        ];
        let (code, _, err) = run(&args, &trust);
        assert_eq!(code, 2, "{command}: {err}");
        assert!(
            err.starts_with(&format!(
                "chtypes: --allow-unsigned does not apply to {command}\n"
            )),
            "{command}: {err}"
        );
    }
    let _ = std::fs::remove_dir_all(&scratch);
}

/// Every command refuses a base it cannot use, before any request, and repeats
/// nothing of it: the shared table's rows, through the variable, which is a list,
/// so that a comma in a password divides it. A wrong token is named first.
#[test]
fn no_command_prints_the_text_of_a_base_that_is_not_used() {
    let path =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/redirect-rules/cases.json");
    let Ok(table) = std::fs::read(&path) else {
        eprintln!(
            "SKIPPED (loudly): {} is not beside this crate",
            path.display()
        );
        return;
    };
    let table: serde_json::Value = serde_json::from_slice(&table).expect("JSON");
    let rows = table["malformed_bases"].as_array().expect("the section");
    assert!(rows.len() >= 47, "{} rows", rows.len());
    let scratch = std::env::temp_dir().join(format!("cli-prodv2-base-{}", std::process::id()));
    let cache = scratch.to_str().expect("a UTF-8 path");
    for (args, asks) in [
        (&["fetch", "26.8"][..], true),
        (&["fetch", "--all"], true),
        (&["fetch", "26.8", "--offline"], false),
        (&["resolve", "26.8"], true),
        (&["resolve", "26.8", "--json"], true),
        (&["list"], true),
        (&["list", "--offline"], false),
        (&["verify"], false),
        (&["where"], false),
        (&["where", "--all"], false),
        (&["prune", "--dry-run"], false),
    ] {
        let args = [args, &["--cache", cache]].concat();
        for row in rows {
            if row["option_only"] == true {
                continue;
            }
            let base = row["base"].as_str().or(row["setting"].as_str()).unwrap();
            let mut env = vec![(constants::ENV_BASES_NAME, base)];
            if row["with_token"] == true {
                env.push((constants::ENV_TOKEN_NAME, "a-token"));
            }
            let (code, out, err) = run(&args, &env);
            for hidden in row["hidden"].as_array().unwrap() {
                let hidden = hidden.as_str().unwrap();
                assert!(
                    !out.contains(hidden) && !err.contains(hidden),
                    "{args:?} {row}: {err}"
                );
            }
            let text = row["text"].as_str().unwrap();
            if let Some(refused) = row["code"].as_str() {
                assert_eq!(code, 7, "{args:?} {row}: {err}");
                let line = format!("chtypes: {refused}: {text}\n");
                assert!(err.contains(&line), "{args:?} {row}: {err}");
            } else if asks {
                assert!(code != 0 && err.contains(text), "{args:?} {row}: {err}");
            }
        }
        let base = (constants::ENV_BASES_NAME, "zz-user:zz-word@zz-host.test");
        let (_, _, err) = run(&args, &[base, (constants::ENV_TOKEN_NAME, "zz token")]);
        assert!(
            err.contains("CHTYPES_DOWNLOAD_TOKEN holds a line break"),
            "{args:?}: {err}"
        );
    }
    let _ = std::fs::remove_dir_all(&scratch);
}

/// A download token with a line break is refused by every command that reads one,
/// before a request, and no part of it is printed.
#[test]
fn no_command_prints_a_token_with_a_line_break() {
    use ocifetch::ensure::entry_trust_support::{Build, Key, PLATFORM, Scratch, Site};
    let _prod = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "cli-token-line-break");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    site.publish(&build, &[&key]);
    site.tag("26.8", &[&build]);
    let scratch = Scratch::new(name);
    let cache = scratch.cache();
    let cache = cache.to_str().expect("a UTF-8 path");
    for token in ["zz-token\nzz-token", "zz-token\r\nX-zz: 1", "zz-token\n"] {
        for args in [
            &["fetch", "26.8", "--platform", PLATFORM][..],
            &["resolve", "26.8"],
            &["resolve", "26.8", "--json"],
            &["list"],
        ] {
            let args = [args, &["--cache", cache]].concat();
            let env = [
                (constants::ENV_BASES_NAME, site.base.as_str()),
                (constants::ENV_TRUSTED_KEYS_NAME, key.hex.as_str()),
                (constants::ENV_TOKEN_NAME, token),
            ];
            let (code, out, err) = run(&args, &env);
            assert_eq!(code, 7, "{args:?}: {err}");
            assert_eq!(
                err,
                "chtypes: CHTYPES_SOURCE_INCOMPATIBLE: CHTYPES_DOWNLOAD_TOKEN holds a line break or another character that is not allowed\n",
                "{args:?}"
            );
            assert!(!out.contains("zz-"), "{args:?}: {out}");
        }
    }
    assert_eq!(site.requests(), Vec::<String>::new());
}

/// A base of `CHTYPES_ARTIFACTS_URL` whose port is none is passed over for the
/// next one, and nothing of it is printed or sent.
#[test]
fn a_command_passes_over_a_base_whose_port_cannot_be_used() {
    use ocifetch::ensure::entry_trust_support::{Build, Key, PLATFORM, Scratch, Site};
    let _prod = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "cli-unusable-port");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    site.publish(&build, &[&key]);
    site.tag("26.8", &[&build]);
    let bad = "https://zz-user:zz-word/x@zz-host.test/zz-path";
    let scratch = Scratch::new(name);
    let cache = scratch.cache();
    let cache = cache.to_str().expect("a UTF-8 path");
    for bases in [bad.to_string(), format!("{bad}, {}", site.base)] {
        for args in [
            &["resolve", "26.8"][..],
            &["fetch", "26.8", "--platform", PLATFORM],
        ] {
            let args = [args, &["--cache", cache]].concat();
            let env = [
                (constants::ENV_BASES_NAME, bases.as_str()),
                (constants::ENV_TRUSTED_KEYS_NAME, key.hex.as_str()),
            ];
            let (code, out, err) = run(&args, &env);
            assert!(
                !out.contains("zz-") && !err.contains("zz-"),
                "{args:?}: {err}"
            );
            if bases == bad {
                assert_ne!(code, 0, "{args:?}: {err}");
                assert!(
                    err.contains("CHTYPES_SOURCE_UNREACHABLE"),
                    "{args:?}: {err}"
                );
                assert!(err.contains("https://(unreadable host)"), "{args:?}: {err}");
            } else {
                assert_eq!(code, 0, "{args:?}: {err}");
            }
        }
    }
    let asked = site.requests();
    assert!(
        !asked.is_empty() && !asked.iter().any(|r| r.contains("zz-")),
        "{asked:?}"
    );
}
