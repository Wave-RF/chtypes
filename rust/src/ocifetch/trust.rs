//! Which public keys one call trusts, and whether it can verify their
//! signatures (docs/guides/fetch-v1.md §4).
//!
//! A channel verifies exactly one signature algorithm, and every key a call
//! trusts is of that algorithm. [`for_call`] is what a call that judges a
//! signature or an installed entry's record asks, before its first request and
//! offline too: it reads the list, refuses an entry the channel cannot use,
//! refuses a call that would trust no key at all, and proves that this build
//! verifies the channel's algorithm. [`listed`] only reads the list.
//!
//! No text here holds any part of what a caller wrote: an entry is named by its
//! place in its list.

use std::cell::Cell;
use std::io::Read as _;
use std::marker::PhantomData;
use std::path::Path;

use ed25519_dalek::Verifier as _;
use sha2::{Digest, Sha256};

use super::channel;
use super::composite;
use super::constants::{self, SignatureAlgorithm};
use super::ensure::Options;
use super::error::{Error, Result};
use super::json;

/// A public key a call trusts, and the one algorithm it is used with.
#[derive(Clone)]
pub struct TrustedKey {
    /// `constants::KEYID_ALGORITHM` over the raw key: the first 16 hex
    /// characters of its sha256.
    pub keyid: String,
    pub algorithm: &'static SignatureAlgorithm,
    /// The raw key, as long as its algorithm's keys are.
    pub key: Vec<u8>,
}

impl TrustedKey {
    fn new(algorithm: &'static SignatureAlgorithm, key: Vec<u8>) -> TrustedKey {
        let digest = Sha256::digest(&key);
        TrustedKey {
            keyid: digest[..8].iter().map(|b| format!("{b:02x}")).collect(),
            algorithm,
            key,
        }
    }

    /// The key `hex` spells, of the algorithm whose keys are that long: for a
    /// test that needs a key and speaks no channel.
    #[cfg(test)]
    pub fn from_hex(hex: &str) -> Result<TrustedKey> {
        let key = raw_key(hex.trim()).expect("a test key is hex");
        let algorithm = constants::SIGNATURE_ALGORITHMS
            .iter()
            .find(|a| a.public_key_bytes == key.len())
            .expect("a test key is as long as an algorithm's");
        checked_key(algorithm, key).map_err(|fault| fault.at(Place::Option, 1))
    }

    /// Whether `signature` is this key's signature of `message`, by this key's
    /// algorithm alone. A signature of another length is none. An error says
    /// that this build cannot tell, never that the signature is wrong.
    pub fn verifies(&self, message: &[u8], signature: &[u8]) -> Result<bool> {
        if signature.len() != self.algorithm.signature_bytes {
            return Ok(false);
        }
        match self.algorithm.name {
            constants::SIGNATURE_ALGORITHM_ED25519 => {
                Ok(verifies_ed25519(&self.key, message, signature))
            }
            constants::SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512 => {
                composite::verifier().verify(&self.key, message, signature)
            }
            _ => Err(no_verifier(self.algorithm)),
        }
    }
}

fn verifies_ed25519(key: &[u8], message: &[u8], signature: &[u8]) -> bool {
    let Ok(key) = ed25519_dalek::VerifyingKey::try_from(key) else {
        return false;
    };
    let Ok(signature) = ed25519_dalek::Signature::from_slice(signature) else {
        return false;
    };
    key.verify(message, &signature).is_ok()
}

/// An algorithm of the constants that nothing here verifies.
fn no_verifier(algorithm: &SignatureAlgorithm) -> Error {
    composite::unavailable(
        algorithm.name,
        "this version has no code for it",
        "use a version of chtypes that has",
    )
}

/// Whether the Ed25519 key that ends a raw public key, a whole Ed25519 key or a
/// composite one, names a point of small order. Anyone can sign for such a key,
/// so no trust list may hold one.
pub fn small_order_key(public_key: &[u8]) -> bool {
    let at = public_key
        .len()
        .saturating_sub(constants::ED25519_PUBLIC_KEY_BYTES);
    let hex: String = public_key[at..]
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    constants::ED25519_REFUSED_PUBLIC_KEYS_HEX.contains(&hex.as_str())
}

/// Where a call's own list was given.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Place {
    Option,
    File,
}

impl Place {
    fn text(self) -> &'static str {
        match self {
            Place::Option => constants::TEXT_TRUST_LIST_OPTION,
            Place::File => constants::TEXT_TRUST_LIST_FILE,
        }
    }

    /// A refusal of the whole list.
    fn refusal(self, text: &str) -> Error {
        Error::InvalidInput(text.replace("{where}", self.text()))
    }
}

/// Why one entry is refused.
#[derive(Clone, Copy)]
enum EntryFault {
    UnknownAlgorithm,
    WrongAlgorithm {
        got: &'static SignatureAlgorithm,
        want: &'static SignatureAlgorithm,
    },
    NotHex,
    WrongLength {
        got: usize,
        algorithm: &'static SignatureAlgorithm,
    },
    SmallOrder,
    WrongKeyid,
}

impl EntryFault {
    /// The refusal of the `n`th entry, counted from 1, of the list at `place`.
    fn at(self, place: Place, n: usize) -> Error {
        let text = match self {
            EntryFault::UnknownAlgorithm => constants::TEXT_TRUST_UNKNOWN_ALGORITHM.to_string(),
            EntryFault::WrongAlgorithm { got, want } => constants::TEXT_TRUST_WRONG_ALGORITHM
                .replace("{got}", got.name)
                .replace("{want}", want.name),
            EntryFault::NotHex => constants::TEXT_TRUST_NOT_HEX.to_string(),
            EntryFault::WrongLength { got, algorithm } => constants::TEXT_TRUST_WRONG_LENGTH
                .replace("{got}", &got.to_string())
                .replace("{algorithm}", algorithm.name)
                .replace("{want}", &algorithm.public_key_bytes.to_string()),
            EntryFault::SmallOrder => constants::TEXT_TRUST_SMALL_ORDER.to_string(),
            EntryFault::WrongKeyid => constants::TEXT_TRUST_WRONG_KEYID.to_string(),
        };
        place.refusal(&text.replace("{n}", &n.to_string()))
    }
}

/// The algorithm the constants call `name`, spelled exactly so.
fn algorithm_named(name: &str) -> Option<&'static SignatureAlgorithm> {
    constants::SIGNATURE_ALGORITHMS
        .iter()
        .find(|a| a.name == name)
}

/// The one algorithm the active channel verifies.
fn channel_algorithm() -> &'static SignatureAlgorithm {
    algorithm_named(channel::active().signature_algorithm)
        .expect("a channel's algorithm is one of the constants'")
}

/// The bytes `hex` spells, in either case, or `None` when it is not hex. It goes
/// by bytes, so no text can split a character.
fn raw_key(hex: &str) -> Option<Vec<u8>> {
    let digit = |b: u8| char::from(b).to_digit(16);
    let hex = hex.as_bytes();
    if !hex.len().is_multiple_of(2) {
        return None;
    }
    hex.chunks_exact(2)
        .map(|pair| u8::try_from(digit(pair[0])? * 16 + digit(pair[1])?).ok())
        .collect()
}

/// `key` as a trusted key of `algorithm`.
fn checked_key(
    algorithm: &'static SignatureAlgorithm,
    key: Vec<u8>,
) -> std::result::Result<TrustedKey, EntryFault> {
    if key.len() != algorithm.public_key_bytes {
        return Err(EntryFault::WrongLength {
            got: key.len(),
            algorithm,
        });
    }
    if small_order_key(&key) {
        return Err(EntryFault::SmallOrder);
    }
    Ok(TrustedKey::new(algorithm, key))
}

/// One entry of a list: the algorithm it names, or the channel's own when it
/// names none, then its key.
fn entry(tag: Option<&str>, hex: &str) -> std::result::Result<TrustedKey, EntryFault> {
    let want = channel_algorithm();
    if let Some(tag) = tag {
        let got = algorithm_named(tag).ok_or(EntryFault::UnknownAlgorithm)?;
        if got.name != want.name {
            return Err(EntryFault::WrongAlgorithm { got, want });
        }
    }
    checked_key(want, raw_key(hex).ok_or(EntryFault::NotHex)?)
}

/// The keys of the trusted-keys option: each entry `[<algorithm>:]<hex>`.
fn of_option(list: &[String]) -> Result<Vec<TrustedKey>> {
    list.iter()
        .enumerate()
        .map(|(i, text)| {
            match text.split_once(':') {
                Some((tag, hex)) => entry(Some(tag), hex),
                None => entry(None, text),
            }
            .map_err(|fault| fault.at(Place::Option, i + 1))
        })
        .collect()
}

/// One entry of a trusted-keys file.
struct FileEntry<'a> {
    keyid: &'a str,
    algorithm: &'a str,
    public_key_hex: &'a str,
}

/// The entries of a trusted-keys file, or `None` when it has another shape than
/// `spec/fetch-v1/schema/trusted-keys.schema.json` gives it. An algorithm no
/// one knows and an empty list are refusals of their own.
fn file_entries(doc: &serde_json::Value) -> Option<Vec<FileEntry<'_>>> {
    let lower_hex = |text: &str| {
        text.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    };
    let doc = doc.as_object().filter(|doc| doc.len() == 2)?;
    // The integer: 1.0 and 1e0 are floats, and no schema number.
    if doc.get("schema")?.as_u64()? != constants::TRUSTED_KEYS_FILE_SCHEMA {
        return None;
    }
    doc.get("keys")?
        .as_array()?
        .iter()
        .map(|item| {
            let item = item.as_object().filter(|item| item.len() == 3)?;
            let text = |name: &str| item.get(name)?.as_str();
            let read = FileEntry {
                keyid: text("keyid")?,
                algorithm: text("algorithm")?,
                public_key_hex: text("public_key_hex")?,
            };
            let hex = read.public_key_hex;
            let shaped = read.keyid.len() == 16
                && lower_hex(read.keyid)
                && !hex.is_empty()
                && hex.len().is_multiple_of(2)
                && lower_hex(hex);
            shaped.then_some(read)
        })
        .collect()
}

/// The keys of the trusted-keys file `path`: the document first, as strictly as
/// every other document a call reads, then its shape, then each entry.
fn of_file(path: &Path) -> Result<Vec<TrustedKey>> {
    let refused = |text: &str| Place::File.refusal(text);
    let max = constants::TRUSTED_KEYS_FILE_MAX_BYTES;
    let mut bytes = Vec::new();
    std::fs::File::open(path)
        .and_then(|file| file.take(max + 1).read_to_end(&mut bytes))
        .map_err(|_| refused(constants::TEXT_TRUST_FILE_UNREADABLE))?;
    if bytes.len() as u64 > max {
        let text = constants::TEXT_TRUST_FILE_TOO_LARGE.replace("{limit}", &max.to_string());
        return Err(refused(&text));
    }
    let malformed = || refused(constants::TEXT_TRUST_FILE_MALFORMED);
    let text = std::str::from_utf8(&bytes).map_err(|_| malformed())?;
    json::check_no_repeated_key(&bytes).map_err(|_| malformed())?;
    let doc: serde_json::Value = serde_json::from_str(text).map_err(|_| malformed())?;
    let entries =
        file_entries(&doc).ok_or_else(|| refused(constants::TEXT_TRUST_FILE_WRONG_SHAPE))?;
    if entries.is_empty() {
        return Err(refused(constants::TEXT_TRUST_FILE_NO_KEYS));
    }
    entries
        .iter()
        .enumerate()
        .map(|(i, listed)| {
            entry(Some(listed.algorithm), listed.public_key_hex)
                .and_then(|key| {
                    if key.keyid == listed.keyid {
                        Ok(key)
                    } else {
                        Err(EntryFault::WrongKeyid)
                    }
                })
                .map_err(|fault| fault.at(Place::File, i + 1))
        })
        .collect()
}

/// The active channel's default trust list.
fn default_keys() -> Result<Vec<TrustedKey>> {
    channel::active()
        .keys
        .iter()
        .map(|listed| {
            entry(Some(listed.algorithm), listed.public_key_hex)
                .ok()
                .filter(|key| key.keyid == listed.keyid)
                .ok_or_else(|| {
                    Error::InvalidInput(
                        "chtypes: this build's default trust list cannot be used".to_string(),
                    )
                })
        })
        .collect()
}

/// The list a call reads and where the caller gave it: its `--trusted-keys`
/// file or its option, which REPLACE the default and never add to it, else the
/// channel's default. An option with no entry counts as not given. The v1
/// contract also reads `$CHTYPES_TRUSTED_KEYS`; the dev channel reads nothing
/// but its default.
fn read(
    option: Option<&[String]>,
    file: Option<&Path>,
) -> Result<(Vec<TrustedKey>, Option<Place>)> {
    let active = channel::active();
    if active.overridable {
        if let Some(path) = file {
            return Ok((of_file(path)?, Some(Place::File)));
        }
        if let Some(list) = option.filter(|list| !list.is_empty()) {
            return Ok((of_option(list)?, Some(Place::Option)));
        }
        if active.v1_contract {
            let from_env = channel::trusted_keys_from_env();
            if !from_env.is_empty() {
                return Ok((of_option(&from_env)?, None));
            }
        }
    }
    Ok((default_keys()?, None))
}

/// The keys of the trusted-keys option `explicit`, or of the channel's default
/// list, as [`read`] chooses; empty when neither names one.
pub fn trusted_keys(explicit: Option<&[String]>) -> Result<Vec<TrustedKey>> {
    read(explicit, None).map(|(keys, _)| keys)
}

/// The trust list of a call that judges no signature and no record against it:
/// a list it cannot read is still refused.
pub fn listed(options: &Options) -> Result<Vec<TrustedKey>> {
    let file = options.trusted_keys_file.as_deref();
    read(options.trusted_keys.as_deref(), file).map(|(keys, _)| keys)
}

/// The trust list of a call that judges a signature or a record, ready to use,
/// or the call's configuration error. It makes no request, and a call asks it
/// before its first one.
///
/// With no key to trust, only a call whose own option allows unsigned builds
/// goes on. With one, this build must verify the channel's algorithm.
pub fn for_call(options: &Options) -> Result<Vec<TrustedKey>> {
    let file = options.trusted_keys_file.as_deref();
    let (keys, place) = read(options.trusted_keys.as_deref(), file)?;
    if keys.is_empty() {
        if channel::allow_unsigned(options.allow_unsigned) {
            return Ok(keys);
        }
        return Err(Error::InvalidInput(
            constants::TEXT_TRUST_NO_DEFAULT.to_string(),
        ));
    }
    require(channel_algorithm())?;
    if let Some(place) = place {
        name_replaced_list(&keys, place);
    }
    Ok(keys)
}

/// Whether this build verifies `algorithm`'s signatures, by its known answer.
fn require(algorithm: &'static SignatureAlgorithm) -> Result<()> {
    match algorithm.name {
        constants::SIGNATURE_ALGORITHM_ED25519 => Ok(()),
        constants::SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512 => composite::verifier().require(),
        _ => Err(no_verifier(algorithm)),
    }
}

/// Names on standard error, once per [`operation`], the keys that replace the
/// channel's default list, unless they are the same set of keys.
fn name_replaced_list(keys: &[TrustedKey], place: Place) {
    let active = channel::active();
    if active.v1_contract {
        return;
    }
    let in_default = |key: &TrustedKey| active.keys.iter().any(|d| d.keyid == key.keyid);
    let in_keys = |keyid: &str| keys.iter().any(|key| key.keyid == keyid);
    if keys.iter().all(in_default) && active.keys.iter().all(|d| in_keys(d.keyid)) {
        return;
    }
    if said_already() {
        return;
    }
    let keyids: Vec<&str> = keys.iter().map(|key| key.keyid.as_str()).collect();
    let text = constants::TEXT_WARNING_TRUST_REPLACED
        .replace("{n}", &keys.len().to_string())
        .replace("{source}", place.text())
        .replace("{keyids}", &keyids.join(", "));
    channel::notice(&text);
}

thread_local! {
    /// How many [`Operation`]s this thread is in, and whether the notice of the
    /// outermost was printed.
    static OPERATION: Cell<(usize, bool)> = const { Cell::new((0, false)) };
}

/// What a caller of the crate, or of the command line, asked for once, however
/// many calls of the fetch layer it takes. It ends when dropped.
#[must_use = "the operation ends when this guard drops"]
pub struct Operation(PhantomData<*const ()>);

/// Begins an operation on this thread, or joins the one it is in.
pub fn operation() -> Operation {
    OPERATION.with(|cell| {
        let (depth, said) = cell.get();
        cell.set((depth + 1, depth > 0 && said));
    });
    Operation(PhantomData)
}

impl Drop for Operation {
    fn drop(&mut self) {
        OPERATION.with(|cell| {
            let (depth, said) = cell.get();
            cell.set((depth.saturating_sub(1), said));
        });
    }
}

/// Whether the operation this thread is in printed its notice before; it is
/// taken as printed from now on. A call outside any operation is one of its own.
fn said_already() -> bool {
    OPERATION.with(|cell| {
        let (depth, said) = cell.get();
        if depth == 0 {
            return false;
        }
        cell.set((depth, true));
        said
    })
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/trust_tests.rs"]
    mod tests;
}
