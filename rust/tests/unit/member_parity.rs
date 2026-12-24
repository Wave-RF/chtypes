//! Every member of the ABI's documents reaches a caller under the name
//! `docs/reference/bindings-v1.md` gives it, and every option builds the member
//! it is named for. The shared fixture `tests/fixtures/abi-v2/members.json` is
//! generated from the description and that page by
//! `scripts/abi-v2/check-member-parity.py`, and the four bindings read the same
//! file.
//!
//! Rust has no reflection, so [`record!`] names each result type's fields in a
//! destructuring pattern with no `..`: a field added to or removed from a type
//! stops this file from compiling until the list here follows it, and the test
//! then compares the list with the reference's.
//!
//! This is a unit test of the crate (src/lib.rs declares it with `#[path]`)
//! because the decoders are crate-internal. It needs no library.

use std::collections::{BTreeMap, BTreeSet};

use base64::Engine as _;
use serde_json::{Map, Value as Json, json};

use crate::options::{InsertMembers, filter_options, schema_options};
use crate::raw::RawText;
use crate::result::*;
use crate::server::server_profile_json;
use crate::{
    ColumnDefault, DeclinedLayer, DeclinedTier, DefaultKind, DefaultSupport, DeferDefaults,
    FilterOutcome, Outcome, ParamEncoding, Posture, Reason, RefusalSite, ServerProfile, Source,
    Verdict, decode,
};

/// The key a record's tree carries its type's name under.
const TYPE: &str = "$type";

/// A decoded result as JSON, in the fixture's own terms: text that is not
/// UTF-8 is `{"b64"}`, and what is absent is null.
trait Tree {
    fn tree(&self) -> Json;
}

macro_rules! plain {
    ($($t:ty),*) => { $(impl Tree for $t { fn tree(&self) -> Json { json!(self) } })* };
}
plain!(bool, i32, i64, u64, String, Json);

macro_rules! word {
    ($($t:ty),*) => { $(impl Tree for $t { fn tree(&self) -> Json { json!(self.as_str()) } })* };
}
word!(
    DeclinedLayer,
    DeclinedTier,
    DefaultKind,
    DefaultSupport,
    FilterOutcome,
    Outcome,
    Posture,
    Reason,
    RefusalSite,
    Source,
    Verdict
);

fn bytes_tree(bytes: &[u8]) -> Json {
    match std::str::from_utf8(bytes) {
        Ok(s) => json!(s),
        Err(_) => json!({"b64": base64::engine::general_purpose::STANDARD.encode(bytes)}),
    }
}

impl Tree for RawText {
    fn tree(&self) -> Json {
        bytes_tree(self.as_bytes())
    }
}

/// `payload`, `output` and `raw`: whole buffers, which the document only
/// accompanies.
impl Tree for Vec<u8> {
    fn tree(&self) -> Json {
        bytes_tree(self)
    }
}

impl<T: Tree> Tree for Option<T> {
    fn tree(&self) -> Json {
        self.as_ref().map_or(Json::Null, Tree::tree)
    }
}

impl<T: Tree> Tree for BTreeMap<String, T> {
    fn tree(&self) -> Json {
        self.iter().map(|(k, v)| (k.clone(), v.tree())).collect()
    }
}

macro_rules! list {
    ($($t:ty),*) => { $(impl Tree for Vec<$t> {
        fn tree(&self) -> Json { self.iter().map(Tree::tree).collect() }
    })* };
}

macro_rules! record {
    ($($t:ident { $($f:ident),* $(,)? })*) => { $(impl Tree for $t {
        fn tree(&self) -> Json {
            let $t { $($f),* } = self;
            let mut o = Map::new();
            o.insert(TYPE.to_string(), json!(stringify!($t)));
            $(o.insert(stringify!($f).trim_start_matches("r#").to_string(), $f.tree());)*
            Json::Object(o)
        }
    })* };
}

list!(
    String,
    RawText,
    u64,
    Value,
    Transform,
    Computed,
    EngineCell,
    Vec<EngineCell>,
    RowResult,
    Span,
    Option<Span>,
    Verdict,
    FilterRowError,
    Column,
    DeclinedSetting,
    DiscoveredColumn,
    Option<u64>
);

record! {
    Span { off, len }
    Value { column, text, null, source, is_stored, value, null_input, poison, dup_dropped }
    Transform { column, input, stored, reason, lossy, row }
    Computed { column, kind, text, value }
    EngineCell { column, text, null, value }
    RowResult {
        outcome, err_code, err_msg, reason, refused_at, refused_row, columns, values, transformed,
        unknown_fields, computed, verdict, verdict_code, verdict_reason, verdict_err, partition_id,
        input_span,
    }
    Header { consumed, lines, names }
    Framing { bom_skipped, container, header }
    BatchResult {
        outcome, err_code, err_msg, reason, refused_at, refused_row, rows, rows_read, rows_skipped,
        transformed, unsupported_settings, engine_rows, payload, spans, row_positions, export_columns,
        export_declined, export_declined_reason, rows_passed, rows_cut, partition_count, unconsumed,
        framing,
    }
    InsertResult {
        outcome, err_code, err_msg, reason, refused_at, refused_row, rows_read, rows_skipped, rows_passed,
        rows_cut, rows_undecided, rows_undecided_reasons, unsupported_settings, framing, partition_count, export_columns,
        output,
    }
    FilterRowError { row, code, reason, msg }
    FilterResult {
        outcome, err_code, err_msg, reason, refused_at, refused_row, rows_read,
        unsupported_settings, verdicts, errors,
    }
    Column { name, r#type, default_kind, default_expr, default_support, default_support_reason }
    SchemaDescription { columns, posture, filter_declined_settings, server, replicated }
    SchemaServer { timezone, settings }
    DeclinedSetting { name, tier, layer }
    SchemaReplicated { zookeeper_path, replica_name }
    DiscoveredColumn { name, declaration }
    Discovery { columns, columns_sql }
    Capabilities { input_formats, export_formats, doc_flags, features }
    BuildInfo {
        schema, abi, abi_fingerprint, clickhouse_version, channel, clickhouse_minor,
        clickhouse_commit, core_commit, build, inputs_sha256, os, arch, toolchain, capabilities, raw,
    }
    ErrorCodeEntry { code, name }
}

fn fixture() -> Option<Json> {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/abi-v2/members.json");
    match std::fs::read(&path) {
        Ok(bytes) => {
            let doc: Json = serde_json::from_slice(&bytes).expect("the member fixture is JSON");
            assert_eq!(doc["schema"], "chtypes.abi-v2.members-fixture/1");
            Some(doc)
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            assert!(
                std::env::var("CHTYPES_REQUIRE_FIXTURES").as_deref() != Ok("1"),
                "CHTYPES_REQUIRE_FIXTURES=1 and the member fixture is absent: {}",
                path.display()
            );
            eprintln!(
                "SKIP: member fixture absent ({}): the shared fixture is not in this tree",
                path.display()
            );
            None
        }
        Err(e) => panic!("{}: {e}", path.display()),
    }
}

/// Decoded results against the fixture's, field by field.
struct Check<'a> {
    types: &'a Json,
    bad: Vec<String>,
    seen: BTreeSet<String>,
    values: usize,
}

impl Check<'_> {
    fn compare(&mut self, at: &str, want: &Json, got: &Json) {
        match (want, got) {
            (Json::Null, Json::Null | Json::Bool(false)) => {}
            (Json::Null, Json::Number(n)) if n.as_u64() == Some(0) => {}
            (Json::Null, Json::String(s)) if s.is_empty() => {}
            (Json::Null, Json::Array(a)) if a.is_empty() => {}
            (Json::Null, _) => self.bad.push(format!("{at}: {got}, want nothing")),
            (_, Json::Object(o)) if o.contains_key(TYPE) => self.record(at, want, o),
            (Json::Array(w), Json::Array(g)) if w.len() == g.len() => {
                for (i, (w, g)) in w.iter().zip(g).enumerate() {
                    self.compare(&format!("{at}[{i}]"), w, g);
                }
            }
            _ => {
                self.values += 1;
                if want != got {
                    self.bad.push(format!("{at}: {got}, want {want}"));
                }
            }
        }
    }

    fn record(&mut self, at: &str, want: &Json, got: &Map<String, Json>) {
        let name = got[TYPE].as_str().unwrap_or_default();
        let Some(fields) = self.types[name].as_array() else {
            self.bad.push(format!(
                "{at}: {name} is not a result type of the reference"
            ));
            return;
        };
        if self.seen.insert(name.to_string()) {
            let listed: BTreeSet<&str> = fields.iter().filter_map(|f| f["rust"].as_str()).collect();
            let have: BTreeSet<&str> = got
                .keys()
                .map(String::as_str)
                .filter(|k| *k != TYPE)
                .collect();
            for f in listed.difference(&have) {
                self.bad.push(format!(
                    "{name} has no field {f}, which the reference gives it"
                ));
            }
            for f in have.difference(&listed) {
                self.bad
                    .push(format!("{name}.{f} is not a field the reference gives it"));
            }
        }
        for f in fields {
            let (key, rust) = (f["field"].as_str().unwrap(), f["rust"].as_str().unwrap());
            let derived = f["from"].is_null() && want.get(key).is_none();
            if let (Some(g), false) = (got.get(rust), derived) {
                self.compare(&format!("{at}.{rust}"), &want[key], g);
            }
        }
    }
}

#[test]
fn every_document_member_is_the_field_the_reference_names() {
    let Some(data) = fixture() else { return };
    let mut check = Check {
        types: &data["types"],
        bad: Vec::new(),
        seen: BTreeSet::new(),
        values: 0,
    };
    for s in data["documents"].as_array().unwrap() {
        let id = s["id"].as_str().unwrap();
        let raw = serde_json::to_vec(&s["doc"]).unwrap();
        let got = match s["document"].as_str().unwrap() {
            "row" => decode::row(&raw).map(|v| v.tree()),
            "batch" => decode::batch(&raw, None).map(|v| v.tree()),
            "insert_result" => decode::insert_result(&raw, None).map(|v| v.tree()),
            "filter_result" => decode::filter_result(&raw).map(|v| v.tree()),
            "schema_description" => decode::schema_description(&raw).map(|v| v.tree()),
            "discovery" => decode::discovery(&raw).map(|v| v.tree()),
            "error_code_table" => {
                decode::error_code_table(&raw).map(|v| v.iter().map(Tree::tree).collect())
            }
            "build_info" => Ok(decode::build_info(s["doc"].as_object().unwrap(), &raw)
                .unwrap_or_else(|e| panic!("{id}: {e}"))
                .tree()),
            other => panic!("{id}: this test reads no {other} document"),
        };
        let got = got.unwrap_or_else(|e| panic!("{id}: {e}"));
        check.compare(id, &s["want"], &got);
    }
    for t in data["types"].as_object().unwrap().keys() {
        if !check.seen.contains(t) {
            check.bad.push(format!("no sample reached {t}"));
        }
    }
    assert!(check.bad.is_empty(), "{}", check.bad.join("\n"));
    assert!(check.values >= 1000, "only {} values", check.values);
}

fn bytes_of(entry: &Json, key: &str) -> Vec<u8> {
    match entry[key].as_str() {
        Some(s) => s.as_bytes().to_vec(),
        None => base64::engine::general_purpose::STANDARD
            .decode(entry[format!("{key}_b64")].as_str().unwrap())
            .unwrap(),
    }
}

fn string_map(v: &Json) -> Option<BTreeMap<String, String>> {
    serde_json::from_value(v.clone()).unwrap()
}

#[test]
fn every_option_builds_the_member_it_is_named_for() {
    let Some(data) = fixture() else { return };
    let inputs = data["inputs"].as_object().unwrap();
    let text = |v: &Json| v.as_str().unwrap().to_string();
    for (name, want) in inputs {
        let got = match name.as_str() {
            "insert_options" => {
                let entries = |key: &str| want[key].as_array().unwrap().clone();
                let names: Vec<Vec<u8>> = entries("insertable_columns")
                    .iter()
                    .map(|e| bytes_of(e, "name"))
                    .collect();
                let defaults: Vec<ColumnDefault> = entries("column_defaults")
                    .iter()
                    .map(|e| ColumnDefault {
                        name: bytes_of(e, "name"),
                        value: bytes_of(e, "value"),
                    })
                    .collect();
                InsertMembers {
                    insertable_columns: Some(&names),
                    column_defaults: Some(&defaults),
                    defer_defaults: [DeferDefaults::None, DeferDefaults::Server]
                        .into_iter()
                        .find(|b| want["defer_defaults"] == b.as_str()),
                    memory_limit_bytes: text(&want["memory_limit_bytes"]).parse().ok(),
                    cancel: want["cancel"].as_str(),
                    extra: &[],
                }
                .document()
            }
            "schema_options" => schema_options(
                Some(&Posture::from_wire(want["posture"].as_str().unwrap())),
                want["cancel"].as_str(),
                &[],
            ),
            "filter_options" => filter_options(
                [ParamEncoding::Escaped, ParamEncoding::Raw]
                    .into_iter()
                    .find(|e| want["param_encoding"] == e.as_str()),
                &[],
            ),
            "server_profile" => server_profile_json(&ServerProfile {
                timezone: Some(text(&want["timezone"])),
                settings: string_map(&want["settings"])
                    .map(|m| m.into_iter().map(|(k, v)| (k, v.into())).collect()),
            }),
            other => panic!("this test builds no {other} document"),
        };
        let got: Json = serde_json::from_slice(&got.unwrap()).unwrap();
        assert_eq!(&got, want, "{name}");
    }
    assert_eq!(inputs.len(), 4);
}

/// Every member, as `document.member`, of every document
/// `spec/abi-v2/abi.json` marks as an options document.
fn described_members() -> BTreeSet<String> {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../spec/abi-v2/abi.json");
    let bytes = std::fs::read(&path).expect("spec/abi-v2/abi.json is readable");
    let abi: Json = serde_json::from_slice(&bytes).expect("spec/abi-v2/abi.json is JSON");
    let mut out = BTreeSet::new();
    for (name, document) in abi["inputs"].as_object().unwrap() {
        if document["options"].as_bool().unwrap() {
            for key in document["schema"]["properties"].as_object().unwrap().keys() {
                out.insert(format!("{name}.{key}"));
            }
        }
    }
    assert!(
        !out.is_empty(),
        "spec/abi-v2/abi.json lists no options member"
    );
    out
}

/// An extra member never replaces one the call sets itself: over every member
/// of every options document the clash is misuse naming the key, and the same
/// key alone still goes through.
#[test]
fn an_extra_member_never_replaces_one_the_call_sets() {
    let Some(data) = fixture() else { return };
    let names = [b"a".to_vec()];
    let defaults = [ColumnDefault {
        name: b"a".to_vec(),
        value: b"1".to_vec(),
    }];
    let none = || InsertMembers {
        insertable_columns: None,
        column_defaults: None,
        defer_defaults: None,
        memory_limit_bytes: None,
        cancel: None,
        extra: &[],
    };
    let mut tried = BTreeSet::new();
    for (name, want) in data["inputs"].as_object().unwrap() {
        if name == "server_profile" {
            continue; // a struct: it takes no other member
        }
        for (key, value) in want.as_object().unwrap() {
            tried.insert(format!("{name}.{key}"));
            let extra = [(key.clone(), value.to_string())];
            let build = |own: bool| match (name.as_str(), key.as_str()) {
                ("schema_options", "posture") => {
                    schema_options(own.then_some(&Posture::Load), None, &extra)
                }
                ("schema_options", "cancel") => schema_options(None, own.then_some("c"), &extra),
                ("filter_options", "param_encoding") => {
                    filter_options(own.then_some(ParamEncoding::Raw), &extra)
                }
                ("insert_options", _) => {
                    let mut m = InsertMembers {
                        extra: &extra,
                        ..none()
                    };
                    match key.as_str() {
                        _ if !own => {}
                        "insertable_columns" => m.insertable_columns = Some(&names),
                        "column_defaults" => m.column_defaults = Some(&defaults),
                        "defer_defaults" => m.defer_defaults = Some(DeferDefaults::Server),
                        "memory_limit_bytes" => m.memory_limit_bytes = Some(1),
                        "cancel" => m.cancel = Some("c"),
                        other => panic!("insert_options.{other} has no option"),
                    }
                    m.document()
                }
                other => panic!("{other:?} has no option"),
            };
            match build(true) {
                Err(crate::Error::Usage(e)) => assert!(
                    e.message.to_lossy().contains(key.as_str()),
                    "{name}.{key}: {e:?}"
                ),
                other => panic!("{name}.{key}: {other:?}, want misuse"),
            }
            let alone: Json = serde_json::from_slice(&build(false).unwrap()).unwrap();
            assert_eq!(alone, json!({ key.as_str(): value }), "{name}");
        }
    }
    let described = described_members();
    let missed: Vec<_> = described.difference(&tried).collect();
    assert!(
        missed.is_empty(),
        "in spec/abi-v2/abi.json and not tried: {missed:?}"
    );
    let unknown: Vec<_> = tried.difference(&described).collect();
    assert!(
        unknown.is_empty(),
        "tried and not in spec/abi-v2/abi.json: {unknown:?}"
    );
}
