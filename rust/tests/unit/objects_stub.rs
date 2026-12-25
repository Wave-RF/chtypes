//! The objects of this crate over the generated ABI v2 stub. A clone of a
//! [`Schema`], [`Filter`], [`Block`] or [`Server`] shares one handle, which is
//! released exactly once, when the last owner goes, and never inside a call it
//! was given to. The stub counts what a live count can't show
//! (`chs_type_validate("!D:")`: second frees, and handles freed inside a call).
//! What the compiler refuses instead is in `objects_compile_fail.rs`.
//!
//! A unit test because it reads this crate's own signatures, and so the list
//! of places that take an object is complete. The cases share the stub's
//! counters: one at a time under `SERIAL`, on an image of this process's own.
//!
//! `CHTYPES_ABI2_STUBS` unset: the stub cases skip LOUDLY by name and pass.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard};

use serde_json::{Value as Json, json};

use crate::library::{Library, open_image};
use crate::{
    Block, CancelToken, CompileOptions, Error, EvalOptions, Filter, FilterOptions, Format,
    InsertOptions, RowOptions, RowsOptions, Schema, Server, ServerProfile,
};

const ENV_STUBS: &str = "CHTYPES_ABI2_STUBS";
const STMT: &str = "CREATE TABLE t (a UInt8) ENGINE = Memory";
const BODY: &[u8] = b"1\n";
/// The stub holds a call given this body until its token fires.
const HELD: &[u8] = b"!B:1\n";

static SERIAL: Mutex<()> = Mutex::new(());

struct World {
    lib: Arc<Library>,
    schema: Schema,
    filter: Filter,
    block: Block,
    copy: PathBuf,
    _serial: MutexGuard<'static, ()>,
}

impl Drop for World {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.copy);
    }
}

fn world(case: &str) -> Option<World> {
    let Some(dir) = std::env::var_os(ENV_STUBS).map(PathBuf::from) else {
        eprintln!(
            "SKIPPED (loudly): objects_stub::{case} needs {ENV_STUBS} (the ABI v2 stub directory); nothing was exercised"
        );
        return None;
    };
    let serial = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
    let copy = std::env::temp_dir().join(format!("objects-{}-{case}.so", std::process::id()));
    std::fs::copy(dir.join("ok.so"), &copy).expect("the ok stub copies");
    let lib = open_image(Path::new(&copy), None, None).expect("the ok stub opens");
    let schema = lib.compile_table(STMT, &CompileOptions::default()).unwrap();
    let filter = schema
        .compile_filter("a > 1", &FilterOptions::default())
        .unwrap();
    let block = schema
        .parse_block(Format::Csv, BODY, &RowOptions::default())
        .unwrap();
    Some(World {
        lib,
        schema,
        filter,
        block,
        copy,
        _serial: serial,
    })
}

impl World {
    fn probe(&self, directive: &str) -> Json {
        let doc = self
            .lib
            .validate_type(directive)
            .expect("the probe answers");
        serde_json::from_slice(doc.as_bytes()).expect("the probe is JSON")
    }

    fn live(&self, kind: &str) -> u64 {
        self.lib.live_handles().unwrap()[kind]
    }

    fn assert_clean(&self, case: &str) {
        let want = json!({"double_free": 0, "freed_in_call": 0});
        assert_eq!(self.probe("!D:"), want, "{case}");
    }

    fn server(&self) -> Server {
        self.lib.new_server(&ServerProfile::default()).unwrap()
    }

    /// Clone `made`, drop the original, use the clone, drop it: one release,
    /// and only then. The same with the two dropped by two threads at once.
    fn shares<T: Clone + Send>(&self, kind: &str, made: impl Fn() -> T, used: impl Fn(&T)) {
        let base = self.live(kind);
        let original = made();
        let clone = original.clone();
        assert_eq!(
            self.live(kind),
            base + 1,
            "{kind}: a clone is no second handle"
        );
        drop(original);
        assert_eq!(self.live(kind), base + 1, "{kind}: the clone still owns it");
        used(&clone);
        drop(clone);
        assert_eq!(self.live(kind), base, "{kind}: the last owner released it");

        let one = made();
        let two = one.clone();
        let start = std::sync::Barrier::new(2);
        std::thread::scope(|s| {
            for owner in [one, two] {
                let start = &start;
                s.spawn(move || {
                    start.wait();
                    drop(owner);
                });
            }
        });
        assert_eq!(self.live(kind), base, "{kind}: two threads at once");
        self.assert_clean(kind);
    }
}

#[test]
fn a_clone_shares_one_handle_released_once() {
    let Some(w) = world("a_clone_shares_one_handle_released_once") else {
        return;
    };
    w.shares(
        "chs_schema",
        || {
            w.lib
                .compile_table(STMT, &CompileOptions::default())
                .unwrap()
        },
        |s| {
            s.rows(Format::Csv, BODY, &RowsOptions::default()).unwrap();
        },
    );
    w.shares(
        "chs_filter",
        || {
            w.schema
                .compile_filter("a > 1", &FilterOptions::default())
                .unwrap()
        },
        |f| {
            f.rows(Format::Csv, BODY, &EvalOptions::default()).unwrap();
        },
    );
    w.shares(
        "chs_block",
        || {
            w.schema
                .parse_block(Format::Csv, BODY, &RowOptions::default())
                .unwrap()
        },
        |b| {
            w.filter.eval(b).unwrap();
        },
    );
    w.shares(
        "chs_server",
        || w.server(),
        |s| {
            let options = CompileOptions {
                server: Some(s.clone()),
                ..Default::default()
            };
            w.lib.compile_table(STMT, &options).unwrap();
        },
    );
    let _ = &w.block;
}

/// The options own the object they carry: with the caller's own dropped while
/// the call runs, the handle lives until the call returned and the options went.
#[test]
fn an_object_dropped_while_a_call_runs_is_released_after_it() {
    let Some(w) = world("an_object_dropped_while_a_call_runs_is_released_after_it") else {
        return;
    };
    type Call<'a> = Box<dyn FnOnce(CancelToken) -> Option<Error> + Send + 'a>;
    let filter = || {
        w.schema
            .compile_filter("a > 1", &FilterOptions::default())
            .unwrap()
    };
    let mut calls: Vec<(&str, &str, Box<dyn std::any::Any + Send>, Call)> = Vec::new();
    let f = filter();
    let given = f.clone();
    calls.push((
        "rows",
        "chs_filter",
        Box::new(f),
        Box::new(|cancel| {
            let options = RowsOptions {
                filter: Some(given),
                cancel: Some(cancel),
                ..Default::default()
            };
            w.schema.rows(Format::Csv, HELD, &options).err()
        }),
    ));
    let f = filter();
    let given = f.clone();
    calls.push((
        "insert",
        "chs_filter",
        Box::new(f),
        Box::new(|cancel| {
            let options = InsertOptions {
                filter: Some(given),
                cancel: Some(cancel),
                ..Default::default()
            };
            w.schema
                .insert(Format::Csv, HELD, Some(Format::Csv), &options)
                .err()
        }),
    ));
    let s = w.server();
    let given = s.clone();
    calls.push((
        "compile_table",
        "chs_server",
        Box::new(s),
        Box::new(|cancel| {
            let options = CompileOptions {
                server: Some(given),
                cancel: Some(cancel),
                ..Default::default()
            };
            w.lib.compile_table("!B:x", &options).err()
        }),
    ));

    for (name, kind, callers_own, call) in calls {
        let before = w.live(kind);
        let token = CancelToken::new();
        std::thread::scope(|scope| {
            let passed = token.clone();
            let running = scope.spawn(move || call(passed));
            for _ in 0..5000 {
                if w.probe("!C:")["inflight"] == 1 {
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(1));
            }
            drop(callers_own);
            let during = w.live(kind);
            token.cancel();
            let err = running.join().unwrap();
            assert_eq!(during, before, "{name}: released under the call");
            assert!(
                matches!(err, Some(Error::Canceled { .. })),
                "{name}: {err:?}"
            );
        });
        assert_eq!(
            w.live(kind),
            before - 1,
            "{name}: released once the call was over"
        );
        w.assert_clean(name);
    }
}

/// Every field and parameter of the public source whose type names a
/// [`Schema`], [`Filter`], [`Block`] or [`Server`], as `name: type`.
fn object_places(source: &str) -> Vec<String> {
    let mut found = Vec::new();
    for line in source.lines().map(str::trim) {
        let piece = line.strip_prefix("pub ").unwrap_or(line);
        if line.starts_with("//") || (piece.starts_with("fn ") && !line.starts_with("pub ")) {
            continue;
        }
        for part in piece.split([',', '(', ')', '{', '}']) {
            let Some((name, ty)) = part.trim().split_once(": ") else {
                continue;
            };
            let bare = ty
                .trim_start_matches('&')
                .trim_start_matches("Option<")
                .trim_start_matches('&');
            let bare = bare.rsplit("::").next().unwrap().trim_end_matches('>');
            let word = |s: &str| s.chars().all(|c| c.is_ascii_alphanumeric() || c == '_');
            if word(name) && ["Schema", "Filter", "Block", "Server"].contains(&bare) {
                found.push(format!("{name}: {ty}"));
            }
        }
    }
    found.sort();
    found
}

/// The places above and in `objects_compile_fail.rs` are all there are: a new
/// option or argument that takes an object fails here until it has its case.
#[test]
fn every_place_that_takes_an_object_has_a_case() {
    let mut source = [
        include_str!("../../src/schema.rs"),
        include_str!("../../src/library.rs"),
        include_str!("../../src/server.rs"),
        include_str!("../../src/registry.rs"),
        include_str!("../../src/setup.rs"),
    ]
    .join("\n");
    let known = [
        "block: &Block",
        "filter: Option<Filter>",
        "filter: Option<Filter>",
        "server: Option<crate::server::Server>",
    ];
    assert_eq!(object_places(&source), known);
    source
        .push_str("\n    pub right: Option<Schema>,\n    pub fn join(&self, other: &Filter) {}\n");
    let mut planted = known.to_vec();
    planted.extend(["other: &Filter", "right: Option<Schema>"]);
    planted.sort_unstable();
    assert_eq!(object_places(&source), planted);
}
