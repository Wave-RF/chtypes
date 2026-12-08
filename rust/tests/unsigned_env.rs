//! `CHTYPES_ALLOW_UNSIGNED` and the untrusted message's hint, by channel
//! (docs/guides/fetch-v1.md, "Generation 2 after the lock"). The v1 contract
//! reads the variable, exactly `1`; the production generation-2 channel does
//! not, and names it once with the shared warning; the `allow_unsigned` option
//! allows unsigned artifacts on both. A message about an artifact no trusted
//! signature covers names the CLI flag and the option where they get past the
//! check, never the variable, and on the dev channel suggests nothing.
//!
//! The environment is process-wide, so everything that sets it is ONE test.
//! The fetch layer is not public API, so this suite compiles it under its own
//! crate root, as tests/offline_env.rs does. The fetches go to the shared
//! fetch fixtures through the fixture server (scripts/fetch-v1/server.py);
//! without them that part skips, loudly.

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use std::io::{BufRead, BufReader};
use std::path::Path;
use std::process::{Child, Command, Stdio};

use ocifetch::channel;
use ocifetch::constants;
use ocifetch::ensure::{self, Options};
use ocifetch::error::Error;

const CASE: &str = "no-bundle-allow-unsigned";
const SPELLING: &str = "t-no-bundle-allow-unsigned";

struct Server(Child);

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn set(value: Option<&str>) {
    // SAFETY: this is the only test in this binary, so nothing else reads the
    // environment while it is set.
    unsafe {
        match value {
            Some(v) => std::env::set_var(constants::ENV_ALLOW_UNSIGNED_NAME, v),
            None => std::env::remove_var(constants::ENV_ALLOW_UNSIGNED_NAME),
        }
    }
}

/// A fetch of the fixtures' unsigned artifact from `port`'s server, trusting
/// the test key, into `cache`.
fn fetch(port: u16, cache: &Path, test_key: &str, allow_unsigned: bool) -> Result<(), Error> {
    ensure::reset_revocation_memo_for_tests();
    ensure::ensure(
        SPELLING,
        Options {
            platform: Some("linux-arm64".to_string()),
            bases: Some(vec![format!("http://127.0.0.1:{port}/s-{CASE}/chtypes/v1")]),
            cache_dir: Some(cache.to_string_lossy().into_owned()),
            system_dirs: Vec::new(),
            trusted_keys: Some(vec![test_key.to_string()]),
            allow_unsigned,
            ..Options::default()
        },
    )
    .map(|r| {
        assert!(
            r.warnings.iter().any(|w| w == constants::WARNING_UNSIGNED),
            "served without the unsigned warning: {:?}",
            r.warnings
        );
    })
}

fn want_untrusted_naming_the_flag(what: &str, got: Result<(), Error>) {
    match got {
        Err(Error::ArtifactUntrusted(m))
            if m.contains(constants::HINT_ALLOW_UNSIGNED)
                && !m.contains(constants::ENV_ALLOW_UNSIGNED_NAME) => {}
        other => panic!(
            "{what} = {other:?}; want CHTYPES_ARTIFACT_UNTRUSTED naming the flag and never the variable"
        ),
    }
}

/// Starts the fixture server over `corpus`, or `None` (after a loud skip line)
/// when the fixtures are not beside this crate.
fn serve(corpus: &str) -> Option<(Server, u16, String)> {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()?
        .to_path_buf();
    let fixtures = root.join("tests").join("fixtures").join(corpus);
    let script = root.join("scripts").join("fetch-v1").join("server.py");
    if !fixtures.join("cases.json").is_file() || !script.is_file() {
        eprintln!(
            "SKIPPED (loudly): the shared fetch fixtures ({}) are not beside this crate; the fetches were not exercised",
            fixtures.display()
        );
        return None;
    }
    let mut child = Command::new("python3")
        .arg(&script)
        .arg("--fixtures")
        .arg(&fixtures)
        .arg("--port")
        .arg("0")
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("starting the fixture server");
    let mut reader = BufReader::new(child.stdout.take().expect("the server's stdout"));
    let server = Server(child);
    let mut line = String::new();
    reader
        .read_line(&mut line)
        .expect("the server's first line");
    let fields: Vec<&str> = line.split_whitespace().collect();
    assert!(
        fields.len() == 3 && fields[0] == "LISTENING",
        "server.py printed {line:?}"
    );
    let port = fields[1].parse().expect("a port number");
    std::thread::spawn(move || {
        let _ = std::io::copy(&mut reader, &mut std::io::sink());
    });
    let key = std::fs::read_to_string(fixtures.join("test-key").join("public.hex"))
        .expect("the test key")
        .trim()
        .to_string();
    Some((server, port, key))
}

#[test]
fn the_unsigned_variable_and_the_hint_by_channel() {
    let base = std::env::temp_dir().join(format!("unsigned-env-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&base);
    let not_read = channel::not_read_text(constants::ENV_ALLOW_UNSIGNED_NAME);
    assert!(constants::HINT_ALLOW_UNSIGNED.contains("--allow-unsigned"));
    assert!(!constants::HINT_ALLOW_UNSIGNED.contains(constants::ENV_ALLOW_UNSIGNED_NAME));

    // The dev channel: no setting gets past the check, so the hint is empty.
    {
        let _dev = channel::use_dev_channel_for_tests();
        assert_eq!(channel::untrusted_hint(), "");
    }

    // The v1 contract reads the variable, exactly `1`, and names nothing.
    {
        let _v1 = channel::use_fetch_v1_for_tests();
        channel::capture_warnings_for_tests();
        for (value, want) in [("1", true), ("true", false), ("yes", false), ("on", false)] {
            set(Some(value));
            assert_eq!(channel::allow_unsigned(false), want, "{value}");
            channel::warn_overrides(&Options::default());
        }
        assert_eq!(channel::warning_text_for_tests(), "");
        assert_eq!(
            channel::untrusted_hint(),
            format!(" ({})", constants::HINT_ALLOW_UNSIGNED)
        );
        if let Some((_server, port, key)) = serve("fetch-v1") {
            set(Some("true"));
            want_untrusted_naming_the_flag(
                "v1, the variable set to true",
                fetch(port, &base.join("v1-a"), &key, false),
            );
            set(Some("1"));
            fetch(port, &base.join("v1-b"), &key, false).expect("v1, the variable set to 1");
        }
    }

    // The production generation-2 channel: any non-empty value is named once,
    // and ignored; the option still allows unsigned artifacts.
    {
        let _prod = channel::use_prod_v2_for_tests();
        channel::capture_warnings_for_tests();
        for value in ["1", "yes"] {
            set(Some(value));
            assert!(!channel::allow_unsigned(false), "{value}");
            assert!(channel::allow_unsigned(true), "the option, {value}");
            channel::warn_overrides(&Options::default());
            channel::warn_overrides(&Options::default());
        }
        assert_eq!(channel::warning_text_for_tests(), format!("{not_read}\n"));
        if let Some((_server, port, key)) = serve("fetch-v2") {
            set(Some("1"));
            channel::capture_warnings_for_tests();
            for i in 0..2 {
                want_untrusted_naming_the_flag(
                    &format!("production, the variable set, fetch {i}"),
                    fetch(port, &base.join("v2-a"), &key, false),
                );
            }
            assert_eq!(channel::warning_text_for_tests(), format!("{not_read}\n"));
            fetch(port, &base.join("v2-b"), &key, true).expect("production, the option");
        }
    }
    set(None);
    let _ = std::fs::remove_dir_all(&base);
}
