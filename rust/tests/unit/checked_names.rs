//! `src/ocifetch/checked.rs` against the shared table, every row of it.

use serde_json::Value;

use super::*;

/// What this SDK answers for one name of a list: whether it is allowed, and for an
/// address whether its port can be used.
type Judge = fn(&str) -> (bool, bool);

/// Every row of `tests/fixtures/checked-names/cases.json`, each list by its one
/// check. A list no check reads, and one without a row, fail.
#[test]
fn checked_names_table() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/checked-names/cases.json");
    let table: Value = serde_json::from_slice(&std::fs::read(path).expect("the shared table"))
        .expect("the shared table is JSON");
    let judges: [(&str, Judge); 5] = [
        ("tags", |t| (is_tag(t), true)),
        ("digests", |t| (is_digest(t), true)),
        ("platforms", |t| (is_platform(t), true)),
        ("repositories", |t| (is_repository(t), true)),
        ("addresses", |t| match address(t) {
            Ok(address) => (true, address.port_usable),
            Err(_) => (false, true),
        }),
    ];
    let (mut rows, mut lists, mut wrong) = (0, 0, Vec::new());
    for (list, value) in table.as_object().expect("an object") {
        let Some(cases) = value.as_array() else {
            continue;
        };
        let judge = judges.iter().find(|(name, _)| name == list);
        let (_, judge) = judge.unwrap_or_else(|| panic!("no check reads the list {list}"));
        assert!(!cases.is_empty(), "{list} has no row");
        lists += 1;
        for case in cases {
            rows += 1;
            let text = case["text"].as_str().expect("a text");
            let allowed = case["allowed"].as_bool().expect("a verdict");
            let usable = case["unreachable"] != true;
            if judge(text) != (allowed, usable) {
                wrong.push(format!("{list} {}: {:?}", case["id"], judge(text)));
            }
        }
    }
    assert_eq!(lists, judges.len(), "the table lacks a list");
    assert!(wrong.is_empty(), "{} rows: {wrong:#?}", wrong.len());
    println!("checked-names: {rows} rows read");
}

/// Of several addresses the first that is none is named, whatever is wrong with
/// it, and before any that is malformed in another way.
#[test]
fn several_addresses_are_refused_in_the_order_of_the_list() {
    let good = "https://a.test/r";
    let malformed = "https://a.test/no repository";
    let user = "https://zz-user:zz-word@zz-host.test/zz-path";
    let (scheme, no_url, no_host) = ("ftp://a.test/r", "zz-host.test/zz-path", "https:///r");
    let said = |bases: &[&str]| {
        let bases: Vec<String> = bases.iter().map(ToString::to_string).collect();
        addresses(&bases).unwrap_err().to_string()
    };
    let kinds = [
        (scheme, "has a scheme that is not https, http or file"),
        (user, "was given with user information"),
        (no_url, "the base (not shown) is not a URL"),
        (no_host, "names no host"),
    ];
    for (first, why) in kinds {
        for (second, _) in kinds {
            for list in [
                [good, first, second, malformed],
                [malformed, good, first, second],
                [malformed, first, malformed, second],
            ] {
                let said = said(&list);
                assert!(said.contains(why), "{list:?}: {said}");
            }
        }
    }
    assert!(said(&[good, malformed]).ends_with("the base (not shown) is malformed"));
}

/// The form every later step uses, and the folder a `file://` address names.
#[test]
fn an_address_is_used_in_one_form() {
    for (base, text, folder) in [
        ("HTTPS://A.Test/r//", "https://A.Test/r", None),
        ("https://a.test:0443/r", "https://a.test:0443/r", None),
        ("File:///srv/r/", "file:///srv/r", Some("/srv/r")),
        (
            "file:///srv/a%2Cb%20c",
            "file:///srv/a%2Cb%20c",
            Some("/srv/a,b c"),
        ),
        (
            "file:///srv/%252e%252e",
            "file:///srv/%252e%252e",
            Some("/srv/%2e%2e"),
        ),
    ] {
        let got = address(base).expect(base);
        assert_eq!((got.text.as_str(), got.port_usable), (text, true), "{base}");
        assert_eq!(got.folder, folder.map(PathBuf::from), "{base}");
        // What was let through is let through again, unchanged.
        assert_eq!(address(&got.text).ok(), Some(got), "{base}");
    }
}
