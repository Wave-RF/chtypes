//! The row numbers of a Native export (`row_positions`) on a real library,
//! against the cases all four bindings read:
//! `tests/fixtures/abi-v2/row-positions.json`. It uses the builds already
//! installed and fetches nothing; without one it SKIPS LOUDLY by name.

use chtypes::{
    CompileOptions, Error, FilterOptions, Format, RawText, Registry, RegistryOptions, RowsOptions,
};
use serde_json::Value as Json;

#[test]
fn row_positions_index_the_native_block() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../tests/fixtures/abi-v2/row-positions.json"
    );
    let Ok(raw) = std::fs::read(path) else {
        eprintln!("SKIP: row_positions: no shared fixtures here (a copy of rust/ alone)");
        return;
    };
    let data: Json = serde_json::from_slice(&raw).unwrap();
    let cases = data["cases"].as_array().unwrap();
    assert!(cases.len() >= 10);
    let registry = Registry::new(RegistryOptions {
        autofetch: Some(false),
        ..RegistryOptions::default()
    })
    .unwrap();
    let mut ran = 0;
    for line in ["26.3", "26.8", "26.10"] {
        let library = match registry.for_version(line) {
            Err(Error::ArtifactMissing(_)) => continue,
            other => other.unwrap(),
        };
        ran += 1;
        let schema = library
            .compile_table(data["table"].as_str().unwrap(), &CompileOptions::default())
            .unwrap();
        for c in cases {
            let settings = c["settings"].as_object().unwrap().iter();
            let options = RowsOptions {
                settings: settings
                    .map(|(k, v)| (k.clone(), RawText::from(v.as_str().unwrap())))
                    .collect(),
                filter: c["filter"]
                    .as_str()
                    .map(|f| schema.compile_filter(f, &FilterOptions::default()).unwrap()),
                export: Some(Format::Native),
                ..RowsOptions::default()
            };
            let body = c["body"].as_str().unwrap().as_bytes();
            let got = schema.rows(Format::JsonEachRow, body, &options).unwrap();
            let want: Option<Vec<Option<u64>>> =
                serde_json::from_value(c["row_positions"].clone()).unwrap();
            assert_eq!(got.row_positions, want, "{line}: {}", c["id"]);
            // The block's first column is `a`, a UInt8: two counts, a name, a
            // type, then one byte a row.
            let block = got.payload.unwrap_or_default();
            let exported = match block.get(1) {
                None => &[][..],
                Some(&rows) => &block[10..10 + usize::from(rows)],
            };
            let want: Vec<u8> = serde_json::from_value(c["exported"].clone()).unwrap();
            assert_eq!(exported, want, "{line}: {}", c["id"]);
        }
    }
    if ran == 0 {
        eprintln!("SKIP: row_positions: no library is installed for 26.3, 26.8 or 26.10");
    }
}
