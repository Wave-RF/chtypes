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

// The fetch layer's unit tests run in the library's own test program
// (src/lib.rs); here this macro leaves them out.
macro_rules! layer_unit_tests {
    ($($tests:tt)*) => {};
}

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

#[path = "../src/cli.rs"]
mod cli;

use std::path::{Path, PathBuf};
use std::process::Command;

use ocifetch::{channel, constants, trust};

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
    // The test harness prints one line of its own before the program's.
    let stdout = String::from_utf8_lossy(&out.stdout).into_owned();
    let harness = format!("\nrunning 1 test\ntest {TEST} ... ");
    (
        out.status.code().unwrap_or(-1),
        stdout.strip_prefix(&harness).unwrap_or(&stdout).to_string(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

/// A trusted-keys file of the one key `hex`, beside `dir`: what `--trusted-keys`
/// names in these tests.
fn trust_file(dir: &Path, hex: &str) -> String {
    let _prod = channel::use_prod_v2_for_tests();
    let key = trust::trusted_keys(Some(&[hex.to_string()])).expect("a key of this channel");
    let path = dir.with_extension("trusted-keys.json");
    let entry = serde_json::json!({
        "keyid": key[0].keyid,
        "algorithm": key[0].algorithm.name,
        "public_key_hex": hex,
    });
    let file = serde_json::json!({"schema": 1, "keys": [entry]});
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(&path, file.to_string()).unwrap();
    path.to_str().expect("a UTF-8 path").to_string()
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
    let bases = [(constants::ENV_BASES_NAME, base.as_str())];
    let with_variable = [bases[0], (constants::ENV_ALLOW_UNSIGNED_NAME, "1")];
    let scratch = std::env::temp_dir().join(format!("cli-prodv2-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&scratch);
    let trusted = trust_file(&scratch, key.trim());
    let trusted = ["--trusted-keys", trusted.as_str()];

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
        let plain = [plain.as_slice(), &trusted].concat();
        let allowed = [plain.as_slice(), &["--allow-unsigned"]].concat();

        // Neither the flag nor the variable: refused, naming the flag.
        let (code, _, err) = run(&plain, &bases);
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
        let (code, out, err) = run(&allowed, &bases);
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
        trusted[0],
        trusted[1],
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
        let (code, _, err) = run(&args, &bases);
        assert_eq!(code, 2, "{command}: {err}");
        assert!(
            err.starts_with(&format!(
                "chtypes: --allow-unsigned does not apply to {command}\n"
            )),
            "{command}: {err}"
        );
    }
    let _ = std::fs::remove_dir_all(&scratch);
    let _ = std::fs::remove_file(trusted[1]);
}

/// The commands that need a key to trust say so and end with exit status 2,
/// before any request; the others need none. A list that replaces the default one
/// is named once a command, however many versions it fetches, and a file that
/// cannot be used is refused without a word of it.
#[test]
fn the_commands_and_their_trust_list() {
    use ocifetch::ensure::entry_trust_support::{Build, Key, PLATFORM, Scratch, Site};
    let _prod = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "cli-trust-list");
    let site = Site::start();
    let older = Build::new(name, "26.8.1.1", "20260801.000001");
    let newer = Build::new(name, "26.9.1.1", "20260901.000001");
    for (build, line) in [(&older, "26.8"), (&newer, "26.9")] {
        site.publish(build, &[&key]);
        site.tag(line, &[build]);
    }
    site.serve(
        "tags/list",
        br#"{"name":"chtypes/v2","tags":["26.8","26.9"]}"#,
    );
    let scratch = Scratch::new(name);
    let cache = scratch.cache();
    let trusted = trust_file(&cache, &key.hex);
    let cache = cache.to_str().expect("a UTF-8 path");
    let env = [(constants::ENV_BASES_NAME, site.base.as_str())];
    let run = |args: &[&str], more: &[&str]| run(&[args, &["--cache", cache], more].concat(), &env);

    let no_key = format!("{}\n", constants::TEXT_TRUST_NO_DEFAULT);
    let judging = [
        &["fetch", "26.8", "26.9", "--platform", PLATFORM][..],
        &["fetch", "--all", "--platform", PLATFORM],
        &["fetch", "--all", "--offline", "--platform", PLATFORM],
        &["fetch", "26.8", "--offline", "--platform", PLATFORM],
        &["resolve", "26.8"],
        &["resolve", "26.8", "--offline"],
        &["verify"],
        &["prune"],
        &["prune", "--dry-run"],
    ];
    for args in judging {
        let (code, out, err) = run(args, &[]);
        assert_eq!((code, out.as_str()), (2, ""), "{args:?}: {err}");
        assert_eq!(err, no_key, "{args:?}");
        assert_eq!(site.requests(), Vec::<String>::new(), "{args:?}");
    }
    for args in [
        &["where"][..],
        &["where", "--all"],
        &["where", "--strict"],
        &["list"],
        &["list", "--offline"],
    ] {
        let (code, _, err) = run(args, &[]);
        assert_eq!((code, err.as_str()), (0, ""), "{args:?}");
    }
    let _ = site.requests();

    let replaced = constants::TEXT_WARNING_TRUST_REPLACED
        .replace("{n}", "1")
        .replace("{source}", constants::TEXT_TRUST_LIST_FILE)
        .replace("{keyids}", &key.id);
    let flag = ["--trusted-keys", trusted.as_str()];
    for args in judging.iter().filter(|args| args[0] != "prune") {
        let (code, out, err) = run(args, &flag);
        assert_eq!(code, 0, "{args:?}: {err}");
        assert_eq!(count(&err, &replaced), 1, "{args:?}: {err}");
        assert!(!out.is_empty() || args[0] == "verify", "{args:?}: {err}");
    }
    let _ = site.requests();

    // Another key's file: the build is not trusted, and not installed.
    let other = Key::new(2);
    let path = scratch.dir.join("other");
    let others = trust_file(&path, &other.hex);
    let (code, _, err) = run(&["resolve", "26.8"], &["--trusted-keys", &others]);
    assert_eq!(code, 1, "{err}");
    assert!(err.contains("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
    let _ = site.requests();

    let refused = |text: &str| {
        text.replace("{where}", constants::TEXT_TRUST_LIST_FILE)
            .replace("{n}", "1")
            + "\n"
    };
    let good = std::fs::read_to_string(&trusted).unwrap();
    let bad = scratch.dir.join("zz-bad.json");
    for (body, want) in [
        (None, constants::TEXT_TRUST_FILE_UNREADABLE),
        (Some("zz"), constants::TEXT_TRUST_FILE_MALFORMED),
        (Some("{}"), constants::TEXT_TRUST_FILE_WRONG_SHAPE),
        (
            Some(&*good.replace(&key.id, &other.id)),
            constants::TEXT_TRUST_WRONG_KEYID,
        ),
    ] {
        if let Some(body) = body {
            std::fs::write(&bad, body).unwrap();
        }
        for args in judging.iter().filter(|args| args[0] != "prune") {
            let (code, out, err) = run(args, &["--trusted-keys", bad.to_str().unwrap()]);
            assert_eq!((code, out.as_str()), (2, ""), "{args:?}: {err}");
            assert_eq!(err, refused(want), "{args:?}");
            assert_eq!(site.requests(), Vec::<String>::new(), "{args:?}");
        }
    }
}

/// The shared files of `--trusted-keys`: what a command makes of each one.
#[test]
fn the_shared_trusted_keys_files() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/fetch-v2/trusted-keys");
    let Ok(table) = std::fs::read(dir.join("cases.json")) else {
        eprintln!(
            "SKIPPED (loudly): {} is not beside this crate",
            dir.display()
        );
        return;
    };
    let table: serde_json::Value = serde_json::from_slice(&table).expect("JSON");
    let rows = table["cases"].as_array().expect("cases");
    assert!(!rows.is_empty());
    let cache = std::env::temp_dir().join(format!("cli-prodv2-files-{}", std::process::id()));
    let mut wrong = Vec::new();
    for row in rows {
        let file = dir.join(row["file"].as_str().unwrap_or("no-such-file"));
        let args = ["verify", "--cache", cache.to_str().unwrap()];
        let flag = ["--trusted-keys", file.to_str().unwrap()];
        let (code, _, err) = run(&[&args[..], &flag].concat(), &[]);
        let ok = row["ok"].as_bool().expect("ok");
        let text = row["text"].as_str().expect("text");
        let line = format!("{text}\n");
        // A command that goes on has a line of its own, that it verified nothing.
        let whole = if ok {
            err.starts_with(&line)
        } else {
            err == line
        };
        if code != if ok { 0 } else { 2 } || !whole {
            let name = row["name"].as_str().expect("a name");
            wrong.push(format!("wrong file {name}: status {code}, {err}"));
        }
    }
    let _ = std::fs::remove_dir_all(&cache);
    assert!(wrong.is_empty(), "\n{}", wrong.join("\n"));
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
    let key = {
        let _prod = channel::use_prod_v2_for_tests();
        ocifetch::ensure::entry_trust_support::Key::new(1)
    };
    let trusted = trust_file(&scratch, &key.hex);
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
        let mut args = [args, &["--cache", cache]].concat();
        if ["fetch", "resolve", "verify"].contains(&args[0]) {
            args.extend(["--trusted-keys", trusted.as_str()]);
        }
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
    let _ = std::fs::remove_file(&trusted);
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
    let trusted = trust_file(&cache, &key.hex);
    let cache = cache.to_str().expect("a UTF-8 path");
    for token in ["zz-token\nzz-token", "zz-token\r\nX-zz: 1", "zz-token\n"] {
        for args in [
            &["fetch", "26.8", "--platform", PLATFORM][..],
            &["resolve", "26.8"],
            &["resolve", "26.8", "--json"],
            &["list"],
        ] {
            let mut args = [args, &["--cache", cache]].concat();
            if args[0] != "list" {
                args.extend(["--trusted-keys", trusted.as_str()]);
            }
            let env = [
                (constants::ENV_BASES_NAME, site.base.as_str()),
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
    let trusted = trust_file(&cache, &key.hex);
    let cache = cache.to_str().expect("a UTF-8 path");
    for bases in [bad.to_string(), format!("{bad}, {}", site.base)] {
        for args in [
            &["resolve", "26.8"][..],
            &["fetch", "26.8", "--platform", PLATFORM],
        ] {
            let mut args = [args, &["--cache", cache]].concat();
            if args[0] != "list" {
                args.extend(["--trusted-keys", trusted.as_str()]);
            }
            let env = [(constants::ENV_BASES_NAME, bases.as_str())];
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
