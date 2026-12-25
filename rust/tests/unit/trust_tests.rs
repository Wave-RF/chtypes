//! Unit tests of `src/ocifetch/trust.rs`: what one entry of a trust list may be,
//! in the option and in a `--trusted-keys` file, and the text of each refusal.
//! Compiled into that module under `cfg(test)` with `#[path]`, outside the
//! published crate. What each call does with its list is in
//! `ensure_trust_list.rs`.

use std::path::PathBuf;

use serde_json::{Value, json};

use super::super::ensure::entry_trust_support::Key;
use super::*;

const ED25519: &str = constants::SIGNATURE_ALGORITHM_ED25519;
const COMPOSITE: &str = constants::SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512;

/// Each algorithm, a key of it, and a key of the other one.
fn both() -> [(&'static str, Key, &'static str, Key); 2] {
    [
        (ED25519, Key::ed25519(1), COMPOSITE, Key::composite(1)),
        (COMPOSITE, Key::composite(1), ED25519, Key::ed25519(1)),
    ]
}

/// The refusal's text, once nothing it prints holds `entry`, or eight
/// characters in a row of it that the text would not hold anyway.
fn refusal(got: Result<Vec<TrustedKey>>, entry: &str, what: &str) -> String {
    let Err(e) = got else {
        panic!("{what}: accepted");
    };
    assert!(matches!(e, Error::InvalidInput(_)), "{what}: {e:?}");
    assert_eq!((e.code(), e.exit_code()), (None, Some(2)), "{what}");
    let shown = format!("{e} {e:?}");
    let chars: Vec<char> = entry.chars().collect();
    for part in chars.windows(8) {
        let part: String = part.iter().collect();
        // The names a text itself prints; the tag of an entry may be one.
        let name = |name: &&str| format!(" {name}:").contains(&part);
        let known = [ED25519, COMPOSITE].iter().any(name);
        assert!(known || !shown.contains(&part), "{what}: {shown}");
    }
    e.to_string()
}

fn small_order(algorithm: &str) -> String {
    let point = constants::ED25519_REFUSED_PUBLIC_KEYS_HEX[1];
    match algorithm {
        ED25519 => point.to_string(),
        _ => Key::composite(1).hex[..3904].to_string() + point,
    }
}

#[test]
fn an_option_entry_is_a_key_of_the_channels_algorithm() {
    for (algorithm, key, other, other_key) in both() {
        let _v2 = channel::use_prod_v2_for_tests();
        let _verifies = channel::use_signature_algorithm_for_tests(algorithm);
        let hex = &key.hex;
        for good in [
            hex.clone(),
            hex.to_uppercase(),
            format!("{algorithm}:{hex}"),
            format!("{algorithm}:{}", hex.to_uppercase()),
        ] {
            let got = trusted_keys(Some(&[good])).unwrap();
            assert_eq!(got.len(), 1);
            assert_eq!((&got[0].keyid, got[0].algorithm.name), (&key.id, algorithm));
        }
        let bytes = hex.len() / 2;
        let unknown = constants::TEXT_TRUST_UNKNOWN_ALGORITHM
            .replace("{n}", "2")
            .replace("{where}", constants::TEXT_TRUST_LIST_OPTION);
        let wrong = constants::TEXT_TRUST_WRONG_ALGORITHM
            .replace("{n}", "2")
            .replace("{where}", constants::TEXT_TRUST_LIST_OPTION)
            .replace("{got}", other)
            .replace("{want}", algorithm);
        let small = constants::TEXT_TRUST_SMALL_ORDER
            .replace("{n}", "2")
            .replace("{where}", constants::TEXT_TRUST_LIST_OPTION);
        let length = |got: usize| {
            constants::TEXT_TRUST_WRONG_LENGTH
                .replace("{n}", "2")
                .replace("{where}", constants::TEXT_TRUST_LIST_OPTION)
                .replace("{got}", &got.to_string())
                .replace("{algorithm}", algorithm)
                .replace("{want}", &bytes.to_string())
        };
        let not_hex = constants::TEXT_TRUST_NOT_HEX
            .replace("{n}", "2")
            .replace("{where}", constants::TEXT_TRUST_LIST_OPTION);
        for (entry, want) in [
            // The key of the other algorithm, with its name, without it, and
            // under this one's.
            (format!("{other}:{}", other_key.hex), wrong.clone()),
            // The tag is judged before the key.
            (format!("{other}:zz"), wrong),
            (other_key.hex.clone(), length(other_key.hex.len() / 2)),
            (
                format!("{algorithm}:{}", other_key.hex),
                length(other_key.hex.len() / 2),
            ),
            // A name is spelled exactly.
            (format!(":{hex}"), unknown.clone()),
            (
                format!("{}:{hex}", algorithm.to_lowercase()),
                unknown.clone(),
            ),
            (format!(" {algorithm}:{hex}"), unknown.clone()),
            (format!("zz-another-one:{hex}"), unknown),
            // It ends at the first colon.
            (format!("{algorithm}:{algorithm}:{hex}"), not_hex.clone()),
            // Nothing is trimmed.
            (format!(" {hex}"), not_hex.clone()),
            (format!("{hex}\n"), not_hex.clone()),
            (format!("{algorithm}: {hex}"), not_hex.clone()),
            (format!("0x{hex}"), not_hex.clone()),
            (hex[1..].to_string(), not_hex.clone()),
            (format!("+{}", &hex[1..]), not_hex.clone()),
            // Two bytes a character: a pair of bytes is half of one.
            (format!("a\u{e9}{}", &hex[3..]), not_hex.clone()),
            ("\u{e9}".repeat(bytes), not_hex.clone()),
            ("\u{1d7d8}".repeat(bytes / 2), not_hex),
            (String::new(), length(0)),
            (format!("{algorithm}:"), length(0)),
            (hex[2..].to_string(), length(bytes - 1)),
            (format!("{hex}00"), length(bytes + 1)),
            (small_order(algorithm), small),
        ] {
            let what = format!("{algorithm}: {:.60}", entry);
            let list = [hex.clone(), entry.clone()];
            assert_eq!(refusal(trusted_keys(Some(&list)), &entry, &what), want);
        }
    }
}

/// A file of its own, removed when dropped.
struct File(PathBuf);

impl File {
    fn new(bytes: &[u8]) -> File {
        static SEQ: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "zz-trusted-keys-{}-{}.json",
            std::process::id(),
            SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        std::fs::write(&path, bytes).unwrap();
        File(path)
    }

    fn read(&self) -> Result<Vec<TrustedKey>> {
        super::read(None, Some(&self.0)).map(|(keys, _)| keys)
    }
}

impl Drop for File {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn item(key: &Key, algorithm: &str) -> Value {
    json!({"keyid": key.id, "algorithm": algorithm, "public_key_hex": key.hex})
}

fn file_of(keys: Value) -> Value {
    json!({"schema": constants::TRUSTED_KEYS_FILE_SCHEMA, "keys": keys})
}

fn of_the_file(text: &str) -> String {
    text.replace("{where}", constants::TEXT_TRUST_LIST_FILE)
}

#[test]
fn a_trusted_keys_file_is_read_whole_then_entry_by_entry() {
    for (algorithm, key, other, other_key) in both() {
        let _v2 = channel::use_prod_v2_for_tests();
        let _verifies = channel::use_signature_algorithm_for_tests(algorithm);
        let second = match algorithm {
            ED25519 => Key::ed25519(2),
            _ => Key::composite(2),
        };
        let good = file_of(json!([item(&key, algorithm), item(&second, algorithm)]));
        let got = File::new(good.to_string().as_bytes()).read().unwrap();
        let ids: Vec<&str> = got.iter().map(|k| k.keyid.as_str()).collect();
        assert_eq!(ids, [&key.id, &second.id]);

        let with = |name: &str, value: Value| {
            let mut bad = item(&second, algorithm);
            bad[name] = value;
            file_of(json!([item(&key, algorithm), bad]))
        };
        let without = |name: &str| {
            let mut bad = item(&second, algorithm);
            bad.as_object_mut().unwrap().remove(name);
            file_of(json!([bad]))
        };
        let shape = of_the_file(constants::TEXT_TRUST_FILE_WRONG_SHAPE);
        let mut more = good.clone();
        more["zz-more"] = json!(1);
        let schema = |value: Value| json!({"schema": value, "keys": [item(&key, algorithm)]});
        for (doc, what) in [
            (json!([item(&key, algorithm)]), "no object"),
            (json!({"keys": [item(&key, algorithm)]}), "no schema"),
            (json!({"schema": 1}), "no keys"),
            (more, "another member"),
            (schema(json!(2)), "schema 2"),
            (schema(json!(1.0)), "schema 1.0"),
            (schema(json!("1")), "schema \"1\""),
            (schema(json!(true)), "schema true"),
            (schema(Value::Null), "schema null"),
            (file_of(json!({})), "keys an object"),
            (file_of(json!([key.hex])), "an entry that is text"),
            (with("zz-more", json!(1)), "another member of an entry"),
            (without("keyid"), "no keyid"),
            (without("algorithm"), "no algorithm"),
            (without("public_key_hex"), "no key"),
            (with("keyid", json!(1)), "a keyid that is a number"),
            (with("keyid", json!(second.id.to_uppercase() + "A")), "17"),
            (with("keyid", json!("ABCDEF0123456789")), "upper case id"),
            (with("algorithm", Value::Null), "an algorithm that is null"),
            (with("public_key_hex", json!("")), "an empty key"),
            (
                with("public_key_hex", json!(&second.hex[1..])),
                "half a byte",
            ),
            (
                with("public_key_hex", json!(second.hex.to_uppercase())),
                "upper",
            ),
            (
                with("public_key_hex", json!("\u{e9}".repeat(32))),
                "no ASCII",
            ),
            (
                with("public_key_hex", json!(format!(" {}", &second.hex[1..]))),
                "a blank",
            ),
        ] {
            let text = doc.to_string();
            let got = refusal(File::new(text.as_bytes()).read(), &second.hex, what);
            assert_eq!(got, shape, "{algorithm}: {what}");
        }
        // The number as it is written.
        for number in ["1.0", "1e0", "1E0", "10e-1", "-1", "01"] {
            let text = good
                .to_string()
                .replace("\"schema\":1", &format!("\"schema\":{number}"));
            assert!(text.contains(number));
            let got = refusal(File::new(text.as_bytes()).read(), &key.hex, number);
            let want = match number {
                "01" => of_the_file(constants::TEXT_TRUST_FILE_MALFORMED),
                _ => shape.clone(),
            };
            assert_eq!(got, want, "{algorithm}: schema {number}");
        }

        // The shape of every entry comes before what the first one says.
        let mixed = file_of(json!([item(&other_key, other), {"zz": 1}]));
        let got = File::new(mixed.to_string().as_bytes()).read();
        assert_eq!(refusal(got, &other_key.hex, "mixed"), shape);

        let nth = |text: &str| of_the_file(text).replace("{n}", "2");
        let length = |got: usize| {
            nth(constants::TEXT_TRUST_WRONG_LENGTH)
                .replace("{got}", &got.to_string())
                .replace("{algorithm}", algorithm)
                .replace("{want}", &(key.hex.len() / 2).to_string())
        };
        for (doc, want) in [
            (
                with("algorithm", json!("zz-another-one")),
                nth(constants::TEXT_TRUST_UNKNOWN_ALGORITHM),
            ),
            (
                with("algorithm", json!("")),
                nth(constants::TEXT_TRUST_UNKNOWN_ALGORITHM),
            ),
            (
                with("algorithm", json!(other)),
                nth(constants::TEXT_TRUST_WRONG_ALGORITHM)
                    .replace("{got}", other)
                    .replace("{want}", algorithm),
            ),
            (
                with("public_key_hex", json!(other_key.hex)),
                length(other_key.hex.len() / 2),
            ),
            (
                with("public_key_hex", json!(small_order(algorithm))),
                nth(constants::TEXT_TRUST_SMALL_ORDER),
            ),
            (
                with("keyid", json!(key.id)),
                nth(constants::TEXT_TRUST_WRONG_KEYID),
            ),
        ] {
            let got = File::new(doc.to_string().as_bytes()).read();
            assert_eq!(refusal(got, &second.hex, &want), want);
        }
    }
}

#[test]
fn a_trusted_keys_file_that_is_no_document_is_refused() {
    let _v2 = channel::use_prod_v2_for_tests();
    let key = Key::new(1);
    let name = channel::active().signature_algorithm;
    let good = file_of(json!([item(&key, name)])).to_string();
    let malformed = of_the_file(constants::TEXT_TRUST_FILE_MALFORMED);
    let repeated = good.replacen('{', "{\"schema\":1,", 1);
    let inner = good.replacen("{\"algorithm\"", "{\"keyid\":\"zz\",\"algorithm\"", 1);
    assert_ne!(inner, good);
    let mut latin = good.clone().into_bytes();
    latin.extend(b" \xff");
    for (bytes, what) in [
        (&b""[..], "empty"),
        (&b"zz"[..], "no JSON"),
        (&good.as_bytes()[..good.len() - 1], "cut"),
        (format!("{good}{good}").as_bytes(), "two documents"),
        (format!("\u{feff}{good}").as_bytes(), "a byte order mark"),
        (repeated.as_bytes(), "a repeated member"),
        (inner.as_bytes(), "a repeated member of an entry"),
        (&latin[..], "no UTF-8"),
    ] {
        let got = refusal(File::new(bytes).read(), &key.hex, what);
        assert_eq!(got, malformed, "{what}");
    }
    let none = File::new(file_of(json!([])).to_string().as_bytes()).read();
    let want = of_the_file(constants::TEXT_TRUST_FILE_NO_KEYS);
    assert_eq!(refusal(none, "", "no keys"), want);

    // The limit is the last size that is read.
    let limit = usize::try_from(constants::TRUSTED_KEYS_FILE_MAX_BYTES).unwrap();
    let padded = |size: usize| {
        let blanks = " ".repeat(size - good.len());
        File::new((good.clone() + &blanks).as_bytes()).read()
    };
    assert_eq!(padded(limit).unwrap()[0].keyid, key.id);
    let want =
        of_the_file(constants::TEXT_TRUST_FILE_TOO_LARGE).replace("{limit}", &limit.to_string());
    assert_eq!(refusal(padded(limit + 1), &key.hex, "too large"), want);

    // No file, and a directory: the path is not printed.
    let want = of_the_file(constants::TEXT_TRUST_FILE_UNREADABLE);
    for path in [
        std::env::temp_dir().join("zz-no-such-file"),
        std::env::temp_dir(),
    ] {
        let got = super::read(None, Some(&path)).map(|(keys, _)| keys);
        assert_eq!(refusal(got, &path.to_string_lossy(), "unreadable"), want);
    }
}

/// A signature counts under its key's algorithm alone, at its exact length.
#[test]
fn a_key_verifies_its_own_algorithm_alone() {
    let message = b"a message";
    let keys = [Key::ed25519(1), Key::composite(1)];
    for (i, key) in keys.iter().enumerate() {
        let trusted = TrustedKey::from_hex(&key.hex).unwrap();
        let good = key.sign(message);
        assert!(trusted.verifies(message, &good).unwrap());
        assert!(!trusted.verifies(b"another", &good).unwrap());
        let other = keys[1 - i].sign(message);
        assert!(!trusted.verifies(message, &other).unwrap());
        assert!(!trusted.verifies(message, &[]).unwrap());
        assert!(!trusted.verifies(message, &good[1..]).unwrap());
        assert!(!trusted.verifies(message, &good[..good.len() - 1]).unwrap());
        assert!(
            !trusted
                .verifies(message, &[&good[..], &[0]].concat())
                .unwrap()
        );
    }
}

/// The notice names the keys, is counted by entries, and is one line for one
/// operation; a list of the default's own keys gets none.
#[test]
fn a_replaced_list_is_named_once_an_operation() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (one, two) = (Key::new(1), Key::new(2));
    let options = |keys: &[&Key]| Options {
        trusted_keys: Some(keys.iter().map(|k| k.hex.clone()).collect()),
        ..Options::default()
    };
    let line = |n: &str, source: &str, ids: &str| {
        constants::TEXT_WARNING_TRUST_REPLACED
            .replace("{n}", n)
            .replace("{source}", source)
            .replace("{keyids}", ids)
            + "\n"
    };
    let said = |calls: &dyn Fn()| {
        channel::capture_warnings_for_tests();
        calls();
        channel::warning_text_for_tests()
    };
    let (a, b) = (one.id.as_str(), two.id.as_str());
    let option = constants::TEXT_TRUST_LIST_OPTION;
    let want = line("3", option, &format!("{a}, {b}, {a}"));
    let call = || drop(for_call(&options(&[&one, &two, &one])).unwrap());
    assert_eq!(said(&call), want);
    // Two calls of their own, then two of one operation, then two operations.
    assert_eq!(
        said(&|| [(); 2].iter().for_each(|()| call())),
        want.repeat(2)
    );
    let together = || {
        let _outer = operation();
        call();
        {
            let _inner = operation();
            call();
        }
        call();
    };
    assert_eq!(said(&together), want);
    assert_eq!(
        said(&|| [(); 2].iter().for_each(|()| together())),
        want.repeat(2)
    );
    // One that only reads the list says nothing.
    assert_eq!(said(&|| drop(listed(&options(&[&one])).unwrap())), "");

    let name = channel::active().signature_algorithm;
    let file = File::new(file_of(json!([item(&one, name)])).to_string().as_bytes());
    let from_file = Options {
        trusted_keys_file: Some(file.0.clone()),
        // The file is the list, not an addition to one.
        ..options(&[&two])
    };
    let got = said(&|| assert_eq!(for_call(&from_file).unwrap()[0].keyid, one.id));
    assert_eq!(got, line("1", constants::TEXT_TRUST_LIST_FILE, a));

    // A channel with a default list: the same keys, in any number, are no change.
    let _dev = channel::allow_overrides_for_tests();
    let own = || channel::DEV_KEY_HEX.to_string();
    let other = Key::new(1);
    for (list, named) in [
        (vec![own()], false),
        (vec![own(), own().to_uppercase()], false),
        (vec![own(), other.hex.clone()], true),
        (vec![other.hex.clone()], true),
    ] {
        let options = Options {
            trusted_keys: Some(list),
            ..Options::default()
        };
        let text = said(&|| drop(for_call(&options).unwrap()));
        assert_eq!(text.lines().count(), usize::from(named), "{text}");
    }
    // The v1 contract names none.
    let _v1 = channel::use_fetch_v1_for_tests();
    let option = Options {
        trusted_keys: Some(vec![Key::new(1).hex]),
        ..Options::default()
    };
    assert_eq!(said(&|| drop(for_call(&option).unwrap())), "");
}
