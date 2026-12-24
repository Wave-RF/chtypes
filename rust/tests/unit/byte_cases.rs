//! The bytes a caller gives reach the library exactly. The cases are
//! `tests/fixtures/abi-v2/byte-cases.json`, which the four bindings read; what
//! arrived is what the stub library says it received.
//!
//! A `String` holds only UTF-8, so a key and a time zone that are not cannot be
//! written in Rust at all, and neither can a lone surrogate: those cases are
//! the type's. `CHTYPES_ABI2_STUBS` unset: this suite skips LOUDLY by name.

use std::path::{Path, PathBuf};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use serde_json::Value as Json;

use crate::library::open_image;
use crate::options::ColumnDefault;
use crate::raw::RawText;
use crate::server::{ServerProfile, server_profile_json};
use crate::setup::{SetupOptions, recorded_of};
use crate::{
    CompileOptions, Error, EvalOptions, FilterOptions, Format, InsertOptions, ParamEncoding,
    Result, RowOptions, RowsOptions,
};

const ENV_STUBS: &str = "CHTYPES_ABI2_STUBS";
const JER: Format = Format::JsonEachRow;
const CREATE: &str = "CREATE TABLE t (x Int32) ENGINE = Memory";

fn fixture() -> Option<Json> {
    let path =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/abi-v2/byte-cases.json");
    match std::fs::read(&path) {
        Ok(bytes) => {
            let doc: Json = serde_json::from_slice(&bytes).expect("the byte cases are JSON");
            assert_eq!(doc["schema"], "chtypes.abi-v2.byte-cases/1");
            assert!(doc["values"].as_array().unwrap().len() >= 260);
            assert!(doc["sql"].as_array().unwrap().len() >= 5);
            Some(doc)
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            assert!(
                std::env::var("CHTYPES_REQUIRE_FIXTURES").as_deref() != Ok("1"),
                "CHTYPES_REQUIRE_FIXTURES=1 and the byte cases are absent: {}",
                path.display()
            );
            eprintln!(
                "SKIP: byte cases absent ({}): the shared fixture is not in this tree",
                path.display()
            );
            None
        }
        Err(e) => panic!("{}: {e}", path.display()),
    }
}

fn cases(data: &Json, group: &str) -> Vec<(String, Vec<u8>)> {
    data[group]
        .as_array()
        .unwrap()
        .iter()
        .map(|c| {
            (
                c["id"].as_str().unwrap().to_string(),
                STANDARD.decode(c["b64"].as_str().unwrap()).unwrap(),
            )
        })
        .collect()
}

/// The argument the stub answered with: the message of its refusal.
fn arrived<T>(answer: Result<T>) -> Vec<u8> {
    match answer {
        Err(Error::Schema(e)) => e.message.as_bytes().to_vec(),
        Err(e) => panic!("want the stub's answer, got {e:?}"),
        Ok(_) => panic!("want the stub's answer, got a result"),
    }
}

/// One byte-string member: a JSON string, or its base64 form.
fn member(plain: Option<&Json>, b64: Option<&Json>) -> Vec<u8> {
    match plain.and_then(Json::as_str) {
        Some(s) => s.as_bytes().to_vec(),
        None => STANDARD
            .decode(b64.and_then(Json::as_str).expect("text or base64"))
            .unwrap(),
    }
}

#[test]
fn the_bytes_given_are_the_bytes_that_arrive_over_the_stub() {
    let Some(data) = fixture() else { return };
    let Some(dir) = std::env::var_os(ENV_STUBS).map(PathBuf::from) else {
        eprintln!(
            "SKIPPED (loudly): byte_cases needs {ENV_STUBS} (the ABI v2 stub directory); nothing was exercised"
        );
        return;
    };
    let manifest: Json =
        serde_json::from_slice(&std::fs::read(dir.join("stubs.json")).unwrap()).unwrap();
    let file = manifest["variants"]["ok"]["path"]
        .as_str()
        .expect("ok variant");
    let lib = open_image(&dir.join(Path::new(file).file_name().unwrap()), None, None)
        .expect("the ok stub opens");
    let schema = lib
        .compile_table(CREATE, &CompileOptions::default())
        .unwrap();
    let filter = schema
        .compile_filter("x = 1", &FilterOptions::default())
        .unwrap();

    let values = cases(&data, "values");
    let given: Vec<(String, RawText)> = values
        .iter()
        .map(|(id, v)| (id.clone(), v.clone().into()))
        .collect();
    let settings = given.clone();
    let ask: &[u8] = b"!A:settings";
    let params = |param_encoding| {
        arrived(schema.compile_filter(
            "!A:query_params",
            &FilterOptions {
                params: given.clone(),
                param_encoding,
                ..Default::default()
            },
        ))
    };
    let row_options = RowOptions {
        settings: settings.clone(),
        ..Default::default()
    };
    let profile: Json = serde_json::from_slice(
        &server_profile_json(&ServerProfile {
            settings: Some(given.clone()),
            ..Default::default()
        })
        .unwrap(),
    )
    .unwrap();
    let defaults = SetupOptions {
        timezone: None,
        defaults: given.clone(),
    };
    let docs: Vec<(&str, Vec<u8>)> = vec![
        (
            "compile",
            arrived(lib.compile_table(
                ask,
                &CompileOptions {
                    settings: settings.clone(),
                    ..Default::default()
                },
            )),
        ),
        ("row", arrived(schema.row(JER, ask, &row_options))),
        (
            "rows",
            arrived(schema.rows(
                JER,
                ask,
                &RowsOptions {
                    settings: settings.clone(),
                    ..Default::default()
                },
            )),
        ),
        (
            "insert",
            arrived(schema.insert(
                JER,
                ask,
                Some(JER),
                &InsertOptions {
                    settings: settings.clone(),
                    ..Default::default()
                },
            )),
        ),
        (
            "parse_block",
            arrived(schema.parse_block(JER, ask, &row_options)),
        ),
        (
            "filter rows",
            arrived(filter.rows(
                JER,
                ask,
                &EvalOptions {
                    settings: settings.clone(),
                    ..Default::default()
                },
            )),
        ),
        (
            "filter",
            arrived(schema.compile_filter(
                ask,
                &FilterOptions {
                    settings: settings.clone(),
                    ..Default::default()
                },
            )),
        ),
        ("params", params(None)),
        ("params escaped", params(Some(ParamEncoding::Escaped))),
        ("params raw", params(Some(ParamEncoding::Raw))),
        (
            "server profile",
            serde_json::to_vec(&profile["settings"]).unwrap(),
        ),
        (
            "setup defaults",
            recorded_of(&defaults).unwrap().defaults.unwrap(),
        ),
    ];
    for (what, doc) in docs {
        let got: Json = serde_json::from_slice(&doc).unwrap();
        let got = got.as_object().unwrap();
        assert_eq!(got.len(), values.len(), "{what}");
        for (id, want) in &values {
            assert_eq!(
                &member(Some(&got[id]), got[id].get("b64")),
                want,
                "{what}: {id}"
            );
        }
    }

    // Column names, and the names and values of column defaults.
    let names: Vec<Vec<u8>> = values.iter().map(|(_, v)| v.clone()).collect();
    let column_defaults = names
        .iter()
        .map(|n| ColumnDefault {
            name: n.clone(),
            value: n.clone(),
        })
        .collect();
    let columns = RowsOptions {
        columns: names.clone(),
        insertable_columns: Some(names.clone()),
        column_defaults: Some(column_defaults),
        ..Default::default()
    };
    let list = |v: &Json, key: &str| -> Vec<Vec<u8>> {
        v.as_array()
            .unwrap()
            .iter()
            .map(|e| member(e.get(key), e.get(format!("{key}_b64"))))
            .collect()
    };
    let doc: Json =
        serde_json::from_slice(&arrived(schema.rows(JER, b"!A:columns", &columns))).unwrap();
    assert_eq!(list(&doc, "name"), names);
    let doc: Json =
        serde_json::from_slice(&arrived(schema.rows(JER, b"!A:options", &columns))).unwrap();
    assert_eq!(list(&doc["insertable_columns"], "name"), names);
    assert_eq!(list(&doc["column_defaults"], "name"), names);
    assert_eq!(list(&doc["column_defaults"], "value"), names);

    // SQL text: the stub's refusal repeats what follows its third colon.
    for (id, text) in cases(&data, "sql") {
        let given = [b"!S:CHS_REJECTED:0::".as_slice(), &text].concat();
        for (what, got) in [
            (
                "CREATE TABLE",
                arrived(lib.compile_table(&given, &CompileOptions::default())),
            ),
            (
                "filter",
                arrived(schema.compile_filter(&given, &FilterOptions::default())),
            ),
            ("type", arrived(lib.validate_type(&given))),
            ("name", arrived(lib.quote_identifier(&given))),
            (
                "name, needed",
                arrived(lib.quote_identifier_if_needed(&given)),
            ),
            ("literal", arrived(lib.quote_literal(&given))),
        ] {
            assert_eq!(got, text, "{what}: {id}");
        }
        if let Ok(zone) = String::from_utf8(text.clone()) {
            let options = SetupOptions {
                timezone: Some(zone),
                ..Default::default()
            };
            assert_eq!(recorded_of(&options).unwrap().timezone, text, "zone: {id}");
        }
    }

    // A key is text, and arrives as given.
    for c in data["keys"].as_array().unwrap() {
        let raw = STANDARD.decode(c["b64"].as_str().unwrap()).unwrap();
        assert_eq!(std::str::from_utf8(&raw).is_ok(), c["utf8"], "{c}");
        let Ok(key) = String::from_utf8(raw) else {
            continue;
        };
        let options = FilterOptions::default()
            .setting(key.as_str(), "1")
            .param(key.clone(), "1".to_string());
        for ask in ["!A:settings", "!A:query_params"] {
            let doc: Json =
                serde_json::from_slice(&arrived(schema.compile_filter(ask, &options))).unwrap();
            assert_eq!(doc, serde_json::json!({ key.as_str(): "1" }), "{ask}");
        }
    }
}

/// A `&str`, a `String` and bytes all go in as they are, and a value reads back
/// as bytes, with its text only where it is text.
#[test]
fn a_setting_value_is_given_as_text_or_bytes_and_reads_back_as_bytes() {
    let text = String::from("5");
    let profile = ServerProfile::default()
        .setting("a", "1")
        .setting("b", String::from("2"))
        .setting("c", b"\xff")
        .setting("d", vec![0x33])
        .setting("e", b"4".as_slice())
        .setting("f", &text);
    let settings = profile.settings.as_ref().unwrap();
    assert_eq!(settings[1].1.as_bytes(), b"2");
    assert_eq!(settings[1].1.as_str(), Some("2"));
    assert_eq!(settings[2].1.as_bytes(), b"\xff");
    assert_eq!(settings[2].1.as_str(), None);
    assert_eq!(
        server_profile_json(&profile).unwrap(),
        br#"{"settings":{"a":"1","b":"2","c":{"b64":"/w=="},"d":"3","e":"4","f":"5"}}"#
    );
    let setup = SetupOptions::default()
        .default_setting("a", "1")
        .default_setting("c", b"\xff");
    assert_eq!(
        recorded_of(&setup).unwrap().defaults.unwrap(),
        br#"{"a":"1","c":{"b64":"/w=="}}"#
    );
    let twice = SetupOptions::default()
        .default_setting("a", "1")
        .default_setting("a", b"\xff");
    assert!(matches!(recorded_of(&twice), Err(Error::Usage(_))));
}

/// An error prints its message's bytes: every byte that is not valid UTF-8 as
/// `\xNN` and a backslash as two, as the other bindings do.
#[test]
fn an_error_shows_the_bytes_of_its_message() {
    let Some(data) = fixture() else { return };
    let shown = data["shown"].as_array().unwrap();
    assert!(shown.len() >= 15);
    for (c, (id, bytes)) in shown.iter().zip(cases(&data, "shown")) {
        let want = c["text"].as_str().unwrap();
        assert_eq!(RawText::from(bytes.as_slice()).to_string(), want, "{id}");
        for status in [crate::status::REJECTED, 99] {
            let e = Error::from_call(crate::abi2::calls_gen::RawCallError {
                status,
                ch_code: 0,
                ch_name: String::new(),
                message: bytes.clone(),
                column: bytes.clone(),
                reason: String::new(),
            });
            let printed = e.to_string();
            assert!(
                printed.ends_with(&format!("{want} [column {want}]")),
                "{id}: {printed}"
            );
            let (Error::Schema(e) | Error::Internal(e)) = e else {
                panic!("{id}: {printed}")
            };
            assert!(e.message.as_bytes().ends_with(&bytes), "{id}");
        }
    }
}
