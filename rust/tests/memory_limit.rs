//! `insert_options.memory_limit_bytes` on a real library, already installed:
//! nothing is fetched, and without one the test SKIPS LOUDLY by name. The
//! library judges the text of a limit: one that is not its decimal form is
//! refused, at every call that takes the document, and a well-formed one is
//! honored. The option itself takes a number, so the texts go through
//! `insert_options_extra`.

use chtypes::{
    CompileOptions, Error, EvalOptions, FilterOptions, FilterOutcome, Format, InsertOptions,
    Outcome, Registry, RegistryOptions, RowOptions, RowsOptions,
};

const BODY: &[u8] = b"{\"a\":1}\n";
const JSON: Format = Format::JsonEachRow;

#[test]
fn a_memory_limit_text_is_judged_by_the_library() {
    let registry = Registry::new(RegistryOptions {
        autofetch: Some(false),
        ..RegistryOptions::default()
    })
    .unwrap();
    for line in ["26.3", "26.8", "26.10"] {
        let library = match registry.for_version(line) {
            Err(Error::ArtifactMissing(_)) => {
                eprintln!("SKIP: memory_limit: no library is installed for {line}");
                continue;
            }
            other => other.unwrap(),
        };
        let schema = library
            .compile_table(
                "CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a",
                &CompileOptions::default(),
            )
            .unwrap();
        let filter = schema
            .compile_filter("a < 10", &FilterOptions::default())
            .unwrap();

        for text in ["-1", "007", "1e3", "", "1000000000000000000"] {
            let extra = vec![("memory_limit_bytes".to_string(), format!("\"{text}\""))];
            let row = RowOptions {
                insert_options_extra: extra.clone(),
                ..RowOptions::default()
            };
            let rows = RowsOptions {
                insert_options_extra: extra.clone(),
                ..RowsOptions::default()
            };
            let insert = InsertOptions {
                insert_options_extra: extra.clone(),
                ..InsertOptions::default()
            };
            let eval = EvalOptions {
                insert_options_extra: extra,
                ..EvalOptions::default()
            };
            for (call, got) in [
                ("row", schema.row(JSON, BODY, &row).map(drop)),
                ("rows", schema.rows(JSON, BODY, &rows).map(drop)),
                ("insert", schema.insert(JSON, BODY, None, &insert).map(drop)),
                (
                    "parse_block",
                    schema.parse_block(JSON, BODY, &row).map(drop),
                ),
                ("filter rows", filter.rows(JSON, BODY, &eval).map(drop)),
            ] {
                assert!(
                    matches!(&got, Err(e @ Error::Usage(_)) if e.to_string().contains("memory_limit_bytes")),
                    "{line}: {call} with the limit {text:?}: {got:?}"
                );
            }
        }

        let limit = Some(512 << 20);
        let row = RowOptions {
            memory_limit_bytes: limit,
            ..RowOptions::default()
        };
        let got = schema.row(JSON, BODY, &row).unwrap();
        assert_eq!(got.outcome, Outcome::Accepted, "{line}: {got:?}");
        schema.parse_block(JSON, BODY, &row).unwrap();
        let rows = RowsOptions {
            memory_limit_bytes: limit,
            ..RowsOptions::default()
        };
        let got = schema.rows(JSON, BODY, &rows).unwrap();
        assert_eq!(got.outcome, Outcome::Accepted, "{line}: {got:?}");
        let insert = InsertOptions {
            memory_limit_bytes: limit,
            ..InsertOptions::default()
        };
        let got = schema.insert(JSON, BODY, None, &insert).unwrap();
        assert_eq!(got.outcome, Outcome::Accepted, "{line}: {got:?}");
        let eval = EvalOptions {
            memory_limit_bytes: limit,
            ..EvalOptions::default()
        };
        let got = filter.rows(JSON, BODY, &eval).unwrap();
        assert_eq!(got.outcome, FilterOutcome::Ok, "{line}: {got:?}");
    }
}
