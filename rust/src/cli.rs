//! `chtypes`: the command line over the v1 fetch layer
//! (`docs/guides/fetch-v1.md`), spelled identically in every SDK.
//!
//! The version says which channel the command speaks, and the last paragraph of
//! `chtypes --help` says what that means. A development version, 2.0.0-dev.N, is
//! UNSTABLE, staging only, not for production: it speaks the ABI v2 dev channel
//! (`spec/abi-v2/docs.md`, rules r5 and r6), so it fetches only from
//! `https://registry-staging.wavehouse.dev/chtypes/v2-dev` and trusts only the
//! staging key; every option and variable that names another registry or another
//! key, or that allows an unsigned artifact, is ignored with one warning;
//! `--lock`, `--frozen` and `--update` are refused before any network call; and
//! its cache is `v2-dev`, under an explicit cache or
//! `${XDG_CACHE_HOME:-~/.cache}/chtypes`. A released version speaks the production
//! channel, which has overrides and pins, and its cache is `v2`
//! (`docs/guides/fetch-v1.md`, "Generation 2 after the lock").
//!
//! ```text
//! chtypes fetch <spelling>... | --all  [--platform <key>] [--cache <dir>] [--lock <file>] [--frozen] [--offline] [--update] [--strict]
//!                                      [--allow-revoked] [--require-revocation-check] [--allow-unsigned] [--trusted-keys <file>]
//! chtypes verify [--cache <dir>] [--strict] [--trusted-keys <file>]   re-verify the installed cache
//! chtypes list [--cache <dir>] [--offline] [--strict]   installed builds, and the published lines unless --offline
//! chtypes where [--cache <dir>] [--strict] [--all]  the cache root; --all: every directory searched
//! chtypes resolve <spelling> [--json] [--cache <dir>] [--offline] [--strict] [--allow-unsigned] [--trusted-keys <file>]   what each platform resolves to; installs nothing
//! chtypes prune [--line <line>] [--keep <n>] [--dry-run] [--cache <dir>] [--strict]   remove superseded builds
//! ```
//!
//! Progress and warnings go to stderr; results go to stdout. Exit statuses
//! come from the fetch layer's error table (`docs/guides/fetch-v1.md` §8, the
//! generated `ERROR_EXIT_CODES`); a usage error exits 2.
//!
//! `src/main.rs` is the program. The commands are a module of their own so that
//! a test can compile them in beside the fetch layer and run the same parser on
//! a channel the built program does not speak (`tests/cli_prodv2.rs`).

use std::io::Write as _;
use std::path::{Path, PathBuf};

use crate::ocifetch;
use crate::ocifetch::constants;
use crate::ocifetch::ensure::{self, Options, Resolved};
use crate::ocifetch::error::{EXIT_USAGE, Error};
use crate::ocifetch::oci::VersionRequest;
use crate::ocifetch::printed::{one_line, one_line_bytes, printed, shown_path};

/// The usage text but for its last paragraph, the channel's.
const USAGE_HEAD: &str = "\
chtypes: fetch, verify, list, resolve and prune ClickHouse artifacts for the chtypes SDKs

  chtypes fetch <spelling>... [--platform <os-arch>] [--cache <dir>] [--lock <file>] [--frozen] [--offline] [--update] [--strict]
                              [--allow-revoked] [--require-revocation-check] [--allow-unsigned] [--trusted-keys <file>]
  chtypes fetch --all         [--platform <os-arch>] [--cache <dir>] [--lock <file>] [--frozen] [--offline] [--update] [--strict]
                              [--allow-revoked] [--require-revocation-check] [--allow-unsigned] [--trusted-keys <file>]
  chtypes verify [--cache <dir>] [--strict] [--trusted-keys <file>]
                                      re-verify the installed cache
  chtypes list [--cache <dir>] [--offline] [--strict]  installed builds; without --offline, published lines too
  chtypes where [--cache <dir>] [--strict] [--all]     the cache root; --all: every directory searched
  chtypes resolve <spelling> [--json] [--cache <dir>] [--offline] [--strict] [--allow-unsigned]
                                      [--trusted-keys <file>]
                                      the build and manifest each platform resolves to, verified; installs nothing
  chtypes prune  [--line <line>] [--keep <n>] [--dry-run] [--cache <dir>] [--strict]
                                      remove the builds of each line newer ones supersede, keeping the newest n (default 1)
  chtypes --version                         chtypes <version>
  chtypes -h | --help                       this text

A <spelling> is a two-, three- or four-part version (26.8, 26.8.15, 26.8.15.10):
no 'v' prefix and no channel suffix. --all fetches every line (two-part tag)
the registry publishes, or offline every line installed. --lock writes the lock
after a fetch; --frozen fetches exactly what the lock pins (default file
chtypes.lock) and does no discovery;
--offline (or CHTYPES_OFFLINE=1) reads the cache only; --update re-resolves every locked request and
rewrites the lock (it requires --lock). `fetch` prints each installed directory.
`resolve` prints `resolved <version> <platform> <build> <manifest>` for each
platform the registry offers (--json: one JSON array), each signed statement
verified and no layer downloaded. `prune` removes, from the cache only, the
builds of each line and platform that n newer ones supersede, never one a
running process holds (`in-use`); --dry-run prints what would go.
--strict (or CHTYPES_CACHE_STRICT=1): a cache that cannot be read is
CHTYPES_CACHE_UNUSABLE, never not-installed.
--allow-revoked: use a revoked build anyway, with a warning (this call only;
never a lock or an update). --require-revocation-check: a revocation status
that cannot be read is an error, not a warning. --allow-unsigned (fetch and
resolve): use a build no trusted signature covers, with a warning (this call
only; never a build a lock pins). --trusted-keys (fetch, resolve and verify):
trust the public keys this JSON file lists instead of the default trust list.

Environment: CHTYPES_CACHE, CHTYPES_DOWNLOAD_TOKEN, CHTYPES_CACHE_STRICT,
CHTYPES_OFFLINE=1 (the same as --offline).

";

/// The usage text: its last paragraph is the active channel's.
fn usage_text() -> String {
    format!("{USAGE_HEAD}{}", ocifetch::help::help_notice())
}

/// A line on stderr, through [`printed`].
macro_rules! say {
    ($($arg:tt)*) => { eprintln!("{}", printed(&format!($($arg)*))) };
}

/// A line on stdout, through [`printed`].
macro_rules! out {
    ($($arg:tt)*) => { println!("{}", printed(&format!($($arg)*))) };
}

/// A directory alone on its line, for a script to read.
fn print_dir(dir: &Path) {
    let mut line = one_line_bytes(dir);
    line.push(b'\n');
    let written = std::io::stdout().lock().write_all(&line);
    written.expect("printing to standard output");
}

/// One line of JSON. `serde_json` writes U+007F to U+009F as they are, so they
/// are escaped here.
fn json_line<T: serde::Serialize>(doc: &T) -> serde_json::Result<String> {
    let mut out = String::new();
    for c in serde_json::to_string(doc)?.chars() {
        if c.is_control() {
            out.push_str(&format!("\\u{:04x}", u32::from(c)));
        } else {
            out.push(c);
        }
    }
    Ok(out)
}

/// A usage problem, reported on stderr with exit status 2.
struct Usage(String);

#[derive(Default)]
struct Args {
    command: String,
    spellings: Vec<String>,
    all: bool,
    platform: Option<String>,
    lock: Option<PathBuf>,
    cache: Option<String>,
    frozen: bool,
    offline: bool,
    update: bool,
    strict: bool,
    /// `fetch --allow-revoked`.
    allow_revoked: bool,
    /// `fetch --require-revocation-check`.
    require_revocation_check: bool,
    /// `fetch --allow-unsigned` and `resolve --allow-unsigned`.
    allow_unsigned: bool,
    /// `--trusted-keys <file>` of `fetch`, `resolve` and `verify`.
    trusted_keys: Option<PathBuf>,
    /// `resolve --json`.
    json: bool,
    /// `prune --dry-run`.
    dry_run: bool,
    /// `prune --line <line>`.
    line: Option<String>,
    /// `prune --keep <n>`, as given: `cmd_prune` checks it.
    keep: Option<String>,
}

/// The flags of `resolve` and `prune` alone, which every other command
/// refuses.
const RESOLVE_AND_PRUNE_FLAGS: &[&str] = &["--json", "--dry-run", "--line", "--keep"];

/// The flags of `fetch` alone, which every other command refuses
/// (build-level revocation).
const REVOCATION_FLAGS: &[&str] = &["--allow-revoked", "--require-revocation-check"];

fn parse(argv: &[String]) -> Result<Args, Usage> {
    let mut args = Args::default();
    let mut it = argv.iter();
    let Some(command) = it.next() else {
        return Err(Usage(String::new()));
    };
    args.command = command.clone();
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--all" => args.all = true,
            "--frozen" => args.frozen = true,
            "--offline" => args.offline = true,
            "--update" => args.update = true,
            "--strict" => args.strict = true,
            "--allow-revoked" => args.allow_revoked = true,
            "--require-revocation-check" => args.require_revocation_check = true,
            "--allow-unsigned" => args.allow_unsigned = true,
            "--json" => args.json = true,
            "--dry-run" => args.dry_run = true,
            "--platform" | "--lock" | "--cache" | "--line" | "--keep" | "--trusted-keys" => {
                let value = it
                    .next()
                    .filter(|v| !v.starts_with("--"))
                    .cloned()
                    .ok_or_else(|| Usage(format!("{arg} needs a value")))?;
                match arg.as_str() {
                    "--platform" => args.platform = Some(value),
                    "--cache" => args.cache = Some(value),
                    "--line" => args.line = Some(value),
                    "--keep" => args.keep = Some(value),
                    "--trusted-keys" => args.trusted_keys = Some(PathBuf::from(value)),
                    _ => args.lock = Some(PathBuf::from(value)),
                }
            }
            other if other.starts_with('-') => {
                return Err(Usage(format!("unknown flag: {other}")));
            }
            other => args.spellings.push(other.to_string()),
        }
    }
    Ok(args)
}

fn options(args: &Args) -> Options {
    let lock_path = args.lock.clone().or_else(|| {
        args.frozen
            .then(|| PathBuf::from(constants::LOCK_DEFAULT_FILE))
    });
    Options {
        platform: args.platform.clone(),
        cache_dir: args.cache.clone(),
        offline: args.offline,
        frozen: args.frozen,
        update: args.update,
        lock_write: args.lock.is_some() && !args.frozen,
        lock_path,
        strict_cache: args.strict.then_some(true),
        allow_revoked: args.allow_revoked,
        require_revocation_check: args.require_revocation_check,
        allow_unsigned: args.allow_unsigned,
        trusted_keys_file: args.trusted_keys.clone(),
        ..Options::default()
    }
}

/// An error's own exit status, from the generated table.
fn exit_for(err: &Error) -> u8 {
    // The table has an entry for every code this module can raise; a drift
    // between the two reads as a plain failure, never as success.
    err.exit_code().unwrap_or(1)
}

/// The exit status the generated table gives `code`.
fn exit_for_code(code: &str) -> u8 {
    constants::ERROR_EXIT_CODES
        .iter()
        .find(|entry| entry.code == code)
        .map_or(1, |entry| entry.exit_code)
}

fn report(err: &Error) -> u8 {
    // A text all four command lines share begins with the program's name.
    let text = err.to_string();
    say!(
        "chtypes: {}",
        text.strip_prefix("chtypes: ").unwrap_or(&text)
    );
    exit_for(err)
}

/// A warning of the fetch layer on a line of its own. Its texts begin with
/// `chtypes: `, some with `WARNING: ` after it, for a program that prints them as
/// they are; a line of this command says each once.
fn print_warning(warning: &str) {
    let text = warning.strip_prefix("chtypes: ").unwrap_or(warning);
    let text = text.strip_prefix("WARNING: ").unwrap_or(text);
    say!("chtypes: warning: {text}");
}

fn print_resolved(resolved: &Resolved) {
    for warning in &resolved.warnings {
        print_warning(warning);
    }
    say!(
        "chtypes: {} {} ({}){}",
        resolved.version,
        resolved.platform,
        resolved.source,
        if resolved.already_installed {
            ", already installed"
        } else {
            ""
        }
    );
    print_dir(&resolved.dir);
}

/// Run the command line `argv` (without the program's name) and return its exit
/// status.
pub fn run(argv: &[String]) -> u8 {
    // -h and --help print the usage to stdout and exit 0 wherever they appear.
    if argv
        .iter()
        .take_while(|a| a.as_str() != "--")
        .any(|a| a == "-h" || a == "--help")
    {
        print!("{}", usage_text());
        return 0;
    }
    if argv.first().map(String::as_str) == Some("--version") {
        out!("chtypes {}", env!("CARGO_PKG_VERSION"));
        return 0;
    }
    let args = match parse(argv) {
        Ok(a) => a,
        Err(Usage(message)) => return usage(&message),
    };
    // One command is one operation, however many versions it names.
    let _operation = ocifetch::trust::operation();
    let result = match args.command.as_str() {
        "fetch" => cmd_fetch(&args),
        "verify" => cmd_verify(&args),
        "list" => cmd_list(&args),
        "where" => cmd_where(&args),
        "resolve" => cmd_resolve(&args),
        "prune" => cmd_prune(&args),
        other => Err(Usage(format!("unknown command: {other}"))),
    };
    match result {
        Ok(code) => code,
        Err(Usage(message)) => usage(&message),
    }
}

fn usage(message: &str) -> u8 {
    if !message.is_empty() {
        say!("chtypes: {message}");
    }
    eprint!("{}", usage_text());
    EXIT_USAGE
}

/// An argument is not UTF-8, which no flag's value can be: a cache directory with
/// such a name is given in `CHTYPES_CACHE`.
#[allow(dead_code)]
pub fn not_text() -> u8 {
    usage("an argument is not valid UTF-8 (CHTYPES_CACHE takes a directory of any name)")
}

/// `--platform` is a `fetch` flag only.
fn no_platform(command: &str, args: &Args) -> Result<(), Usage> {
    match args.platform {
        Some(_) => Err(Usage(format!(
            "--platform applies to fetch only, not {command}"
        ))),
        None => Ok(()),
    }
}

/// Refuse the first flag in `refused` that `args` sets: it does not apply to
/// `command`.
fn refuse_flags(command: &str, args: &Args, refused: &[&str]) -> Result<(), Usage> {
    let set = [
        ("--all", args.all),
        ("--platform", args.platform.is_some()),
        ("--lock", args.lock.is_some()),
        ("--frozen", args.frozen),
        ("--offline", args.offline),
        ("--update", args.update),
        ("--json", args.json),
        ("--dry-run", args.dry_run),
        ("--line", args.line.is_some()),
        ("--keep", args.keep.is_some()),
        ("--allow-revoked", args.allow_revoked),
        ("--require-revocation-check", args.require_revocation_check),
        ("--allow-unsigned", args.allow_unsigned),
        ("--trusted-keys", args.trusted_keys.is_some()),
    ];
    match set.into_iter().find(|&(flag, on)| {
        on && (refused.contains(&flag)
            || (command != "fetch" && REVOCATION_FLAGS.contains(&flag))
            || (command != "fetch" && command != "resolve" && flag == "--allow-unsigned")
            || (!["fetch", "resolve", "verify"].contains(&command) && flag == "--trusted-keys"))
    }) {
        Some((flag, _)) => Err(Usage(format!("{flag} does not apply to {command}"))),
        None => Ok(()),
    }
}

fn cmd_fetch(args: &Args) -> Result<u8, Usage> {
    // A dev SDK pins nothing: the refusal comes before anything else, every
    // other check of the arguments and the network above all
    // (spec/abi-v2/docs.md, rule r6).
    if let Some(refusal) = ocifetch::channel::refuse_pinning(&options(args)) {
        return Err(Usage(refusal));
    }
    refuse_flags("fetch", args, RESOLVE_AND_PRUNE_FLAGS)?;
    if args.all && !args.spellings.is_empty() {
        return Err(Usage(format!(
            "--all fetches every published line; drop the spelling ({})",
            args.spellings.join(" ")
        )));
    }
    if !args.all && args.spellings.is_empty() {
        return Err(Usage("a version spelling is required (or --all)".into()));
    }
    if args.update && args.lock.is_none() {
        return Err(Usage("--update requires --lock".into()));
    }
    if args.offline && args.update {
        return Err(Usage(
            "--update must reach the registry; it cannot combine with --offline".into(),
        ));
    }
    if args.frozen && args.update {
        return Err(Usage(
            "--frozen fetches what the lock pins; --update rewrites it: pass one".into(),
        ));
    }
    // Every spelling is checked before the first fetch: a typo in the third
    // argument must not cost the first two downloads.
    for spelling in &args.spellings {
        match VersionRequest::parse(spelling) {
            Ok(r) if !r.is_literal() => {}
            Ok(_) => {
                return Err(Usage(format!(
                    "{spelling:?} is not a version spelling (two, three or four numeric parts)"
                )));
            }
            Err(e) => return Err(Usage(e.to_string())),
        }
    }
    // Offline, `--all` is every line already installed, with no request.
    let installed_only = args.all && ocifetch::channel::offline_mode(args.offline);
    if args.all {
        // A server is asked for its lines only by a call that can use them.
        if let Err(e) = ensure::check_resources(options(args)) {
            return Ok(report(&e));
        }
    }
    let spellings = if args.all {
        let lines = if installed_only {
            ensure::installed_lines(options(args))
        } else {
            ocifetch::tags::published_versions(&options(args))
        };
        match lines {
            Ok(lines) => lines,
            Err(e) => return Ok(report(&e)),
        }
    } else {
        args.spellings.clone()
    };
    let mut untrusted = 0;
    for spelling in &spellings {
        match ensure::ensure(spelling, options(args)) {
            Ok(resolved) => print_resolved(&resolved),
            // A line held only by builds this command does not trust never
            // hides the lines after it: it fails the command at the end.
            Err(e @ Error::ArtifactUntrusted(_)) if installed_only => untrusted = report(&e),
            Err(e) => return Ok(report(&e)),
        }
    }
    Ok(untrusted)
}

fn cmd_verify(args: &Args) -> Result<u8, Usage> {
    no_platform("verify", args)?;
    refuse_flags("verify", args, RESOLVE_AND_PRUNE_FLAGS)?;
    if !args.spellings.is_empty() || args.all {
        return Err(Usage("verify takes no arguments".into()));
    }
    let results = match ensure::verify_installed(options(args)) {
        Ok(r) => r,
        Err(e) => return Ok(report(&e)),
    };
    if results.is_empty() {
        // An empty pass must never look like a good one (public issue #486):
        // say that nothing was verified, and why when the cache says why. In
        // strict mode it is a failure, so a mounted cache can be health-checked.
        let root = ocifetch::layout::cache_root(args.cache.as_deref())
            .map(|r| shown_path(&r))
            .unwrap_or_default();
        say!("chtypes: verified 0 builds under {root}");
        print_notes(args);
        if ocifetch::faults::strict_mode(options(args).strict_cache) {
            return Ok(report(&Error::ArtifactMissing(format!(
                "no build is installed under {root}, and strict mode needs one"
            ))));
        }
        return Ok(0);
    }
    print_notes(args);
    let mut bad = 0usize;
    let mut revoked = 0usize;
    for r in &results {
        if r.revocation.is_some() {
            // A build a stored revocation refuses (docs/guides/fetch-v1.md,
            // "Build-level revocation"); it is reported whatever its bytes say.
            revoked += 1;
            say!(
                "REVOKED {} {} {}: {}",
                r.version,
                r.platform,
                shown_path(&r.dir),
                r.detail
            );
        } else if !r.ok {
            bad += 1;
            say!("chtypes: CORRUPT {}: {}", shown_path(&r.dir), r.detail);
        }
    }
    // Exit 11 wins over a mismatch's: a revocation is the more specific finding.
    Ok(if revoked > 0 {
        exit_for_code(constants::code::ARTIFACT_REVOKED)
    } else if bad == 0 {
        0
    } else {
        exit_for(&Error::ArtifactCorrupt(String::new()))
    })
}

fn cmd_list(args: &Args) -> Result<u8, Usage> {
    no_platform("list", args)?;
    refuse_flags("list", args, RESOLVE_AND_PRUNE_FLAGS)?;
    if !args.spellings.is_empty() || args.all {
        return Err(Usage("list takes no arguments".into()));
    }
    match ensure::list_installed(options(args)) {
        Ok(list) => {
            for r in list {
                out!(
                    "installed {} {} {}",
                    r.version,
                    r.platform,
                    one_line(&r.dir)
                );
            }
        }
        Err(e) => return Ok(report(&e)),
    }
    print_notes(args);
    if ocifetch::channel::offline_mode(args.offline) {
        return Ok(0);
    }
    match ocifetch::tags::published_versions(&options(args)) {
        Ok(versions) => {
            for v in versions {
                out!("published {v} support unknown");
            }
            Ok(0)
        }
        Err(e) => Ok(report(&e)),
    }
}

fn cmd_where(args: &Args) -> Result<u8, Usage> {
    no_platform("where", args)?;
    refuse_flags("where", args, RESOLVE_AND_PRUNE_FLAGS)?;
    if !args.spellings.is_empty() {
        return Err(Usage("where takes no arguments".into()));
    }
    if let Err(e) = ensure::check_source(&options(args)) {
        return Ok(report(&e));
    }
    if ocifetch::faults::strict_mode(options(args).strict_cache) {
        // Strict mode checks the root before naming it.
        if let Err(e) = ensure::probe_cache(options(args)) {
            return Ok(report(&e));
        }
    }
    if args.all {
        // Every directory searched, the cache root first (public issue #530).
        return match ensure::search_dirs(&options(args)) {
            Ok(dirs) => {
                for dir in dirs {
                    print_dir(&dir);
                }
                Ok(0)
            }
            Err(e) => Ok(report(&e)),
        };
    }
    match ocifetch::layout::cache_root(args.cache.as_deref()) {
        Ok(root) => {
            print_dir(&root);
            Ok(0)
        }
        Err(e) => Ok(report(&e)),
    }
}

/// One `chtypes resolve --json` element: the same members, in the same order,
/// from every binding's CLI.
#[derive(serde::Serialize)]
struct ResolutionJson<'a> {
    platform: &'a str,
    version: &'a str,
    build: &'a str,
    manifest: &'a str,
}

/// `chtypes resolve` (public issue #493): what a spelling resolves to on every
/// platform, verified, with nothing installed; `--offline` asks the cache.
fn cmd_resolve(args: &Args) -> Result<u8, Usage> {
    refuse_flags(
        "resolve",
        args,
        &[
            "--all",
            "--platform",
            "--lock",
            "--frozen",
            "--update",
            "--dry-run",
            "--line",
            "--keep",
        ],
    )?;
    let [spelling] = args.spellings.as_slice() else {
        return Err(Usage(format!(
            "resolve takes exactly one version spelling (got {})",
            args.spellings.len()
        )));
    };
    match VersionRequest::parse(spelling) {
        Ok(r) if !r.is_literal() => {}
        Ok(_) => {
            return Err(Usage(format!(
                "{spelling:?} is not a version spelling (two, three or four numeric parts)"
            )));
        }
        Err(e) => return Err(Usage(e.to_string())),
    }
    let (resolutions, warnings) = match ocifetch::resolve::resolve(spelling, options(args)) {
        Ok(answer) => answer,
        Err(e) => return Ok(report(&e)),
    };
    for warning in &warnings {
        print_warning(warning);
    }
    if args.json {
        let doc: Vec<ResolutionJson<'_>> = resolutions
            .iter()
            .map(|r| ResolutionJson {
                platform: &r.platform,
                version: &r.version,
                build: &r.build,
                manifest: &r.manifest,
            })
            .collect();
        match json_line(&doc) {
            Ok(line) => out!("{line}"),
            Err(e) => return Ok(report(&Error::from(e))),
        }
        return Ok(0);
    }
    for r in &resolutions {
        out!(
            "resolved {} {} {} {}",
            r.version,
            r.platform,
            r.build,
            r.manifest
        );
    }
    Ok(0)
}

/// `chtypes prune` (public issue #494): remove, from the cache only, the
/// builds of each line and platform newer ones supersede, keeping the newest
/// `--keep` (default 1), and never one a running process holds.
fn cmd_prune(args: &Args) -> Result<u8, Usage> {
    refuse_flags(
        "prune",
        args,
        &[
            "--all",
            "--platform",
            "--lock",
            "--frozen",
            "--offline",
            "--update",
            "--json",
        ],
    )?;
    if !args.spellings.is_empty() {
        return Err(Usage(format!(
            "prune takes no positional arguments ({}); a line is --line <line>",
            args.spellings.join(" ")
        )));
    }
    let keep = match args.keep.as_deref() {
        None => 1,
        Some(given) => match given.parse::<usize>() {
            Ok(n) if n >= 1 => n,
            _ => return Err(Usage(format!("--keep is at least 1, not {given}"))),
        },
    };
    if let Some(line) = args
        .line
        .as_deref()
        .filter(|l| !ocifetch::prune::is_line(l))
    {
        return Err(Usage(format!(
            "--line takes a two-part line such as 26.8, not {line:?}"
        )));
    }
    let results =
        match ocifetch::prune::prune(options(args), args.line.as_deref(), keep, args.dry_run) {
            Ok(results) => results,
            Err(e) => return Ok(report(&e)),
        };
    let mut removed = 0usize;
    for r in &results {
        let word = if r.in_use {
            "in-use"
        } else if args.dry_run {
            "would-prune"
        } else {
            "pruned"
        };
        if !r.in_use {
            removed += 1;
        }
        out!("{word} {} {} {}", r.version, r.platform, one_line(&r.dir));
    }
    print_notes(args);
    let root = ocifetch::layout::cache_root(args.cache.as_deref())
        .map(|r| shown_path(&r))
        .unwrap_or_default();
    if args.dry_run {
        say!("chtypes: would prune {removed} build(s) under {root}");
    } else {
        say!("chtypes: pruned {removed} build(s) under {root}");
    }
    Ok(0)
}

/// What the cache says about itself in the default mode: a warning per root
/// or entry it could not read, and the 0.x hint.
fn print_notes(args: &Args) {
    for note in ensure::missing_notes(&options(args)) {
        say!("chtypes: {note}");
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_line_of_json_holds_no_control_character() {
        let text: String = ('\0'..='\u{a0}').collect();
        let line = super::json_line(&[&text]).unwrap();
        assert!(!line.contains(char::is_control), "{line:?}");
        let back: Vec<String> = serde_json::from_str(&line).unwrap();
        assert_eq!(back, [text]);
    }
}
