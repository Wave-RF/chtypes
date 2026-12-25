//! OCI distribution: wire URLs, the image index/manifest shapes, platform
//! selection and the version-spelling rules (layout-v2 spec §5.1, §7.1;
//! plan §1.1.2 "Resolve").

use std::collections::HashMap;

use serde::Deserialize;

use super::checked::{self, Address};
use super::constants;
use super::error::{Error, Result};
use super::http::{Answer, Ask, AuthConfig, Budget, Class, Client, Fault};
use super::json;
use super::printed;
use super::url;

/// One descriptor, as both the index's `manifests[]` and the referrers API's
/// response use it.
#[derive(Deserialize, Clone, Debug)]
pub struct Descriptor {
    #[serde(rename = "mediaType")]
    pub media_type: String,
    /// Empty when the entry names none: one entry that cannot be used does not
    /// make the document around it unreadable, and nothing is ever asked for by
    /// a name that is no digest ([`fetch_by_digest`]).
    #[serde(default, deserialize_with = "null_as_empty")]
    pub digest: String,
    #[serde(default)]
    pub size: u64,
    #[serde(rename = "artifactType")]
    pub artifact_type: Option<String>,
    pub platform: Option<PlatformDescriptor>,
    pub annotations: Option<HashMap<String, String>>,
}

#[derive(Deserialize, Clone, Debug)]
pub struct PlatformDescriptor {
    pub architecture: String,
    pub os: String,
}

/// An OCI image index (`application/vnd.oci.image.index.v1+json`): the
/// result of a manifest-by-tag lookup, one entry per platform.
#[derive(Deserialize, Clone, Debug)]
pub struct Index {
    #[serde(rename = "schemaVersion", default)]
    pub schema_version: u32,
    #[serde(rename = "mediaType")]
    pub media_type: Option<String>,
    /// `null` (an `oras`-written empty layout) reads as an empty list.
    #[serde(default, deserialize_with = "null_as_empty")]
    pub manifests: Vec<Descriptor>,
}

fn null_as_empty<'de, D, T>(d: D) -> std::result::Result<T, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de> + Default,
{
    Ok(Option::<T>::deserialize(d)?.unwrap_or_default())
}

/// An OCI image manifest (`application/vnd.oci.image.manifest.v1+json`):
/// one platform's config, layer and (when present) its `subject`.
#[derive(Deserialize, Clone, Debug)]
pub struct Manifest {
    #[serde(rename = "schemaVersion", default)]
    pub schema_version: u32,
    #[serde(rename = "mediaType")]
    pub media_type: Option<String>,
    #[serde(rename = "artifactType")]
    pub artifact_type: Option<String>,
    pub config: Option<Descriptor>,
    #[serde(default)]
    pub layers: Vec<Descriptor>,
    pub subject: Option<Descriptor>,
    pub annotations: Option<HashMap<String, String>>,
}

/// The source this fetch runs against: an ordered base list plus the client
/// and auth used for `http`/`https` bases. `file://` bases are read directly
/// off disk and never touch `client`.
pub struct Source<'a> {
    pub bases: &'a [String],
    pub client: &'a Client,
    pub auth: &'a AuthConfig,
    /// The retry table, or the installed-build revocation check's own budget
    /// (one attempt, no backoff, one deadline; [`Budget`]).
    pub budget: Budget,
}

/// The URL of `suffix` (e.g. `"manifests/26.8"`, `"blobs/sha256:abcd…"`) at one
/// registry's address.
///
/// An `http` or `https` address names the host and repository
/// (`https://registry.wavehouse.dev/chtypes/v1`); the OCI distribution spec's
/// literal `/v2/` segment stands between the two, so the request is
/// `https://registry.wavehouse.dev/v2/chtypes/v1/<suffix>`. A `file://` one names
/// the repository's folder (`.../trees/basic/v2/chtypes/v1`), and `suffix` is
/// below it.
fn wire_url(address: &Address, suffix: &str) -> String {
    let text = &address.text;
    let divided = url::divide_scheme(text).and_then(|(scheme, rest)| {
        let (authority, repository) = rest.split_once('/')?;
        Some((scheme, authority, repository))
    });
    match divided.filter(|_| address.folder.is_none()) {
        Some((scheme, authority, repository)) => {
            format!("{scheme}://{authority}/v2/{repository}/{suffix}")
        }
        None => format!("{text}/{suffix}"),
    }
}

/// `GET` bytes for `suffix` against one base, `file://` or `http(s)://`.
/// Returns `(status, body)`; what a `file://` base does not have is a 404 there
/// too, so callers share one branch for both.
pub fn get_from_base(
    source: &Source<'_>,
    base: &str,
    suffix: &str,
    extra_headers: &[(String, String)],
    max_bytes: u64,
) -> Result<(u16, Vec<u8>)> {
    let answer = ask_base(source, base, suffix, extra_headers, max_bytes, false)?;
    Ok((answer.status, answer.body))
}

/// [`Client::ask`] for `suffix` against one base, under the source's budget.
pub fn ask_base(
    source: &Source<'_>,
    base: &str,
    suffix: &str,
    headers: &[(String, String)],
    max_bytes: u64,
    retry_404: bool,
) -> std::result::Result<Answer, Fault> {
    // The one place an address becomes a URL: it takes no other than a checked one.
    let address = checked::address(base).map_err(Fault::answered)?;
    if !address.port_usable {
        return Err(Fault {
            error: Error::SourceUnreachable(format!(
                "the base {} has a port that cannot be used",
                url::shown(base)
            )),
            // An address that cannot be reached has not answered.
            class: Some(Class::Other),
        });
    }
    let url = wire_url(&address, suffix);
    let ask = Ask {
        headers,
        auth: source.auth,
        max_bytes,
        budget: source.budget,
        retry_404,
    };
    match &address.folder {
        Some(folder) => source.client.read(&url, folder, suffix, &ask),
        None => source.client.ask(&url, &ask),
    }
}

/// What asking one base came to.
pub enum Step {
    /// The loop over the bases ends.
    Done,
    /// The base did not have it, or did not answer: with the class of the
    /// transport failure when it gave no whole answer.
    Next(Option<Class>),
}

/// Asks each base in order until `ask` says [`Step::Done`], and reports whether
/// one did.
///
/// A base whose host does not resolve is passed over without waiting. It is
/// asked again only when no base answered: after a wait each time, as long as
/// the call has any left for that ([`Client::wait_for_dns`]). A single-attempt
/// source never waits.
pub fn over_bases(source: &Source<'_>, mut ask: impl FnMut(usize, &str) -> Step) -> bool {
    let mut order: Vec<usize> = (0..source.bases.len()).collect();
    loop {
        let mut answered = false;
        let mut again = Vec::new();
        for i in order {
            match ask(i, &source.bases[i]) {
                Step::Done => return true,
                Step::Next(Some(Class::Dns)) => {
                    source.client.note_unresolved();
                    again.push(i);
                }
                Step::Next(class) => answered |= class.is_none(),
            }
        }
        let wait = !answered && !again.is_empty() && !source.budget.single;
        if !wait || !source.client.wait_for_dns() {
            return false;
        }
        order = again;
    }
}

/// Each base's last failure of one request, by the base's place in the list.
#[derive(Default)]
pub struct Failures(std::collections::BTreeMap<usize, (Error, Option<Class>)>);

impl Failures {
    /// Notes the failure of base `i`, and says to go on to the next.
    pub fn note(&mut self, i: usize, fault: Fault) -> Step {
        let class = fault.class;
        self.0.insert(i, (fault.error, class));
        Step::Next(class)
    }

    /// Base `i`, asked again, has answered: its failure is no more.
    pub fn answered(&mut self, i: usize) {
        self.0.remove(&i);
    }

    /// Each base's failure, by the base's place in the list.
    pub fn each(&self) -> impl Iterator<Item = (usize, &Error)> {
        self.0.iter().map(|(i, (e, _))| (*i, e))
    }

    /// The last base's.
    pub fn last(&self) -> Option<&Error> {
        self.0.values().next_back().map(|(e, _)| e)
    }

    /// The failure the request ends with. It is the one of the host that did
    /// not resolve when none of the `bases` answered, because it is what the
    /// call waited for; else the last base's; and in a lookup of a build's
    /// `signature` the first that is not temporary, so that the order of the
    /// bases does not decide between a refusal and an outage.
    pub fn verdict(&self, bases: usize, signature: bool) -> Option<Error> {
        let transport = |(_, class): &&(Error, Option<Class>)| class.is_some();
        if self.0.len() == bases && self.0.values().all(|f| transport(&f)) {
            let unresolved = |f: &&(Error, Option<Class>)| f.1 == Some(Class::Dns);
            if let Some((e, _)) = self.0.values().rfind(unresolved) {
                return Some(e.clone());
            }
        }
        let lasting = |(e, _): &&(Error, Option<Class>)| !matches!(e, Error::SourceUnreachable(_));
        self.0
            .values()
            .find(|f| signature && lasting(f))
            .or_else(|| self.0.values().next_back())
            .map(|(e, _)| e.clone())
    }
}

/// Where a lookup came from: which base satisfied it, as [`url::shown`] names it,
/// used only for `Resolved.source` and diagnostics.
pub struct Fetched {
    pub bytes: Vec<u8>,
    pub base: String,
}

/// What a request asks for, which decides what a failure of one base means.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Search {
    /// Any document. The failure is the last base's.
    Content,
    /// A document whose exact size its descriptor gives, and which is read no
    /// further. A longer one is not the digest's own, so, like one that hashes
    /// to another, it is not a reason to try the next base.
    Described,
    /// A document of a build's signature or revocation (docs/guides/fetch-v1.md
    /// §4). A body over the cap is treated as for `Described`, a base that
    /// refuses the request (a 401 or a 403) is passed over, and the failure is
    /// the one [`Failures::verdict`] picks.
    Signature,
}

/// What a 404 means.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Missing {
    /// The base does not have the tag.
    Tag,
    /// As for a tag, and a 404 from every base is an answer of its own.
    Alias,
    /// A document something else names: the base is at fault, and the last one
    /// is asked again.
    Digest,
}

/// Fetches `suffix` from the first base that has it (docs/guides/fetch-v1.md §2,
/// §7). A temporary failure, a redirect that is not followed and a 404 move on
/// to the next base. A retired repository (a 410) ends the loop, and so do a 401
/// and a 403, each with its own code, except in a signature lookup. `Ok(None)` is
/// [`Missing::Alias`]'s 404 from every base.
fn across_bases(
    source: &Source<'_>,
    suffix: &str,
    max_bytes: u64,
    missing: Missing,
    search: Search,
) -> std::result::Result<Option<Fetched>, Miss> {
    let accept = manifest_accept_header();
    let last = source.bases.len().saturating_sub(1);
    let mut failures = Failures::default();
    let mut answered = false;
    let mut end: Option<std::result::Result<Fetched, Error>> = None;
    over_bases(source, |i, base| {
        let retry_404 = missing == Missing::Digest && i == last;
        let answer = match ask_base(source, base, suffix, &accept, max_bytes, retry_404) {
            Ok(answer) => answer,
            Err(fault) => {
                let over = matches!(fault.error, Error::ArtifactCorrupt(_));
                if fault.ends_call() || (over && search != Search::Content) {
                    // Other bytes than the digest's are no answer for it.
                    answered = fault.error.is_gone();
                    end = Some(Err(fault.error));
                    return Step::Done;
                }
                return failures.note(i, fault);
            }
        };
        match answer.status {
            200 => {
                end = Some(Ok(Fetched {
                    bytes: answer.body,
                    base: url::shown(base),
                }));
                Step::Done
            }
            404 => {
                answered = true;
                let url = &answer.url;
                let error = match missing {
                    Missing::Alias => return Step::Next(None),
                    Missing::Tag => Error::ArtifactUnpublished(format!("no tag at {url}")),
                    Missing::Digest => Error::SourceUnreachable(format!(
                        "{url} answered 404: a listed digest that 404s is a host fault"
                    )),
                };
                failures.note(i, Fault::answered(error))
            }
            401 | 403 if search != Search::Signature => {
                end = Some(Err(status_error(&answer)));
                Step::Done
            }
            _ => failures.note(i, Fault::answered(status_error(&answer))),
        }
    });
    let error = match end {
        Some(Ok(found)) => return Ok(Some(found)),
        Some(Err(error)) => error,
        None => match failures.verdict(source.bases.len(), search == Search::Signature) {
            Some(error) => error,
            None if missing == Missing::Alias && !source.bases.is_empty() => return Ok(None),
            None => Error::SourceUnreachable("no base URL is configured".to_string()),
        },
    };
    Err(Miss {
        error: Box::new(error),
        answered,
        unreadable: None,
    })
}

/// Fetch a manifest or index **by tag**, across the base list: a 404 moves
/// to the next base, and `ArtifactUnpublished` once every base 404s
/// (layout-v2 §7.5, A5).
pub fn fetch_by_tag(source: &Source<'_>, tag: &str) -> Result<Fetched> {
    let suffix = format!("manifests/{tag}");
    let max = constants::MANIFEST_MAX_BYTES;
    let found = across_bases(source, &suffix, max, Missing::Tag, Search::Content)?;
    found.ok_or_else(|| Error::ArtifactUnpublished("no base publishes the tag".to_string()))
}

/// The tag resolve of a version request (docs/guides/fetch-v1.md §3). Under a
/// contract with an alias fingerprint (the dev channel) a version spelling
/// resolves `<tag>--fp-<fingerprint>` first ([`fetch_alias`]), and its tag
/// ([`fetch_by_tag`]) only when every base answered the alias 404. What the
/// alias names is then checked exactly as the tag's answer would be.
///
/// The `bool` is `alias_absent`: the alias was asked for and every base
/// answered it 404, so the registry has no build at this SDK's fingerprint,
/// and the build the tag names is checked against it
/// ([`super::channel::ahead_of_registry`]).
pub fn fetch_by_request(source: &Source<'_>, request: &VersionRequest) -> Result<(Fetched, bool)> {
    let Some(alias) = super::channel::alias_tag(request) else {
        return Ok((fetch_by_tag(source, &request.tag())?, false));
    };
    match fetch_alias(source, &alias)? {
        Some(found) => Ok((found, false)),
        None => Ok((fetch_by_tag(source, &request.tag())?, true)),
    }
}

/// Fetch the dev channel's alias tag across the base list: `Ok(None)` only
/// when EVERY base answered 404, the one outcome its caller answers with the
/// tag itself. Any other failure on any base (a 5xx or a transport error once
/// the retries are spent, a 401, a 403) is returned as that failure, so a
/// transient error can never route a request to the tag, which may name a
/// build of another fingerprint.
pub fn fetch_alias(source: &Source<'_>, alias: &str) -> Result<Option<Fetched>> {
    let suffix = format!("manifests/{alias}");
    let max = constants::MANIFEST_MAX_BYTES;
    Ok(across_bases(
        source,
        &suffix,
        max,
        Missing::Alias,
        Search::Content,
    )?)
}

/// A non-200, non-404 answer as the shared error code it names
/// (docs/guides/fetch-v1.md §8): 401 `SourceUnauthorized`, 403
/// `SourceForbidden`, anything else `SourceUnreachable`.
pub fn status_error(answer: &Answer) -> Error {
    let (url, status) = (&answer.url, answer.status);
    let why = answer.why.map(|w| format!("; {w}")).unwrap_or_default();
    match status {
        401 => Error::SourceUnauthorized(format!("{url} returned 401{why}")),
        403 => Error::SourceForbidden(format!("{url} returned 403")),
        _ => Error::SourceUnreachable(format!("{url} returned unexpected status {status}")),
    }
}

/// Fetch a manifest **by digest**, across the base list: a 404 moves to the
/// next base; on the last base, it is retried within the standard budget
/// before `SourceUnreachable` ("a listed digest that 404s is a host fault",
/// layout-v2 §7.5).
pub fn fetch_by_digest(
    source: &Source<'_>,
    digest: &str,
    max_bytes: u64,
    search: Search,
) -> std::result::Result<Fetched, Miss> {
    fetch_bytes_by_digest(source, "manifests", digest, max_bytes, search)
}

/// As [`fetch_by_digest`], for a blob rather than a manifest.
pub fn fetch_blob_by_digest(
    source: &Source<'_>,
    digest: &str,
    max_bytes: u64,
    search: Search,
) -> std::result::Result<Fetched, Miss> {
    fetch_bytes_by_digest(source, "blobs", digest, max_bytes, search)
}

/// Fetches the blob `descriptor` names, of at most `max_bytes`: read no further
/// than the size the descriptor gives, and of exactly that size.
pub fn fetch_described(
    source: &Source<'_>,
    descriptor: &Descriptor,
    max_bytes: u64,
    what: &str,
) -> std::result::Result<Fetched, Miss> {
    let size = descriptor.size;
    if size > max_bytes {
        return Err(Miss::of_document(Error::ArtifactCorrupt(format!(
            "{what} is declared as {size} bytes, over its limit of {max_bytes} bytes"
        ))));
    }
    let found = fetch_blob_by_digest(source, &descriptor.digest, size, Search::Described)?;
    if found.bytes.len() as u64 != size {
        return Err(Miss::of_document(Error::ArtifactCorrupt(format!(
            "{what} is {} bytes, and its descriptor says {size}",
            found.bytes.len()
        ))));
    }
    Ok(found)
}

/// Why a digest could not be fetched.
#[derive(Debug)]
pub struct Miss {
    /// The fetch's own error.
    pub error: Box<Error>,
    /// Whether a base answered for the digest: with a 404, or with the digest's
    /// own bytes, which are no such document. False means that it was never
    /// read, because no base could be, or because one served other bytes, so
    /// nothing is known about it.
    pub answered: bool,
    /// Why the digest's own bytes are no manifest at all: no JSON, no object, or
    /// with a repeated key.
    pub unreadable: Option<json::JsonError>,
}

impl Miss {
    /// What a document that was read, and is not what was asked for, comes to.
    pub fn of_document(error: Error) -> Miss {
        Miss {
            error: Box::new(error),
            answered: true,
            unreadable: None,
        }
    }

    /// [`Fault::ends_call`], for what was asked for by its digest: no other
    /// candidate is asked for after it either.
    pub fn ends_call(&self) -> bool {
        let refused = matches!(*self.error, Error::SourceIncompatible(_)) && !self.answered;
        self.error.is_gone() || refused
    }
}

impl From<Miss> for Error {
    fn from(miss: Miss) -> Error {
        *miss.error
    }
}

fn fetch_bytes_by_digest(
    source: &Source<'_>,
    route: &str,
    digest: &str,
    max_bytes: u64,
    search: Search,
) -> std::result::Result<Fetched, Miss> {
    let miss = |error: Error| Miss {
        error: Box::new(error),
        answered: false,
        unreadable: None,
    };
    // What a document is named by goes into a URL only when it is a digest.
    checked::registry_digest(digest).map_err(miss)?;
    let suffix = format!("{route}/{digest}");
    let found = across_bases(source, &suffix, max_bytes, Missing::Digest, search)?
        .ok_or_else(|| miss(Error::SourceUnreachable(format!("{digest} was not found"))))?;
    // Other bytes are never a reason to try the next base.
    verify_digest(&found.bytes, digest).map_err(miss)?;
    Ok(found)
}

/// Every `GET …/manifests/<ref>` — by tag or by digest, the fallback tag
/// included — sends this (delivery-side review, 2026-10-02): our own host
/// ignores it, but a mirror may need it to answer with the right shape.
pub fn manifest_accept_header() -> Vec<(String, String)> {
    vec![(
        "Accept".to_string(),
        format!(
            "{}, {}",
            constants::MEDIA_TYPE_INDEX,
            constants::MEDIA_TYPE_MANIFEST
        ),
    )]
}

/// The lowercase-hex sha256 of `bytes` (no `sha256:` prefix).
pub fn sha256_hex(bytes: &[u8]) -> String {
    use sha2::{Digest as _, Sha256};
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for b in digest.as_slice() {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

/// Verify `bytes` hashes to `digest` (`"sha256:<hex>"`). Size is implicitly
/// covered: a size mismatch cannot produce the same hash.
pub fn verify_digest(bytes: &[u8], digest: &str) -> Result<()> {
    checked::registry_digest(digest)?;
    let got = sha256_hex(bytes);
    if digest != format!("sha256:{got}") {
        return Err(Error::ArtifactCorrupt(format!(
            "digest mismatch: got sha256:{got}, want {digest}"
        )));
    }
    Ok(())
}

/// Pick the descriptor matching `platform` out of an index's `manifests[]`.
/// `ArtifactCorrupt` on more than one match (a duplicate platform),
/// `ArtifactUnpublished` naming what the index does offer when there is none.
pub fn select_platform<'a>(index: &'a Index, platform_key: &str) -> Result<&'a Descriptor> {
    let platform = constants::PLATFORMS
        .iter()
        .find(|p| p.key == platform_key)
        .ok_or_else(|| Error::InvalidInput(format!("unknown platform {platform_key:?}")))?;
    let mut matches = index.manifests.iter().filter(|d| {
        d.platform
            .as_ref()
            .is_some_and(|p| p.os == platform.os && p.architecture == platform.architecture)
    });
    let first = matches.next();
    if matches.next().is_some() {
        return Err(Error::ArtifactCorrupt(format!(
            "index lists more than one manifest for platform {platform_key}"
        )));
    }
    first.ok_or_else(|| {
        // The platforms this SDK knows by name; the others are counted.
        let mut offered = Vec::new();
        let mut others = 0;
        for p in index.manifests.iter().filter_map(|d| d.platform.as_ref()) {
            let known = constants::PLATFORMS
                .iter()
                .find(|k| k.os == p.os && k.architecture == p.architecture);
            match known {
                Some(k) => offered.push(k.key.to_string()),
                None => others += 1,
            }
        }
        if others > 0 {
            offered.push(format!("{others} this SDK does not know"));
        }
        Error::ArtifactUnpublished(format!(
            "no manifest for platform {platform_key} (index offers: {})",
            offered.join(", ")
        ))
    })
}

/// A parsed version request. A spelling matching `constants::SPELLING_REGEX`
/// (2, 3 or 4 numeric components) is a numeric request; anything else that
/// does not carry one of the two documented mistakes (a `v` prefix, an
/// `-lts`/`-stable` suffix) is looked up verbatim as an arbitrary OCI tag —
/// the same path Go takes (`validateSpelling`). A literal request carries no
/// version constraint: nothing checks the resolved predicate's version
/// against it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct VersionRequest {
    pub components: Vec<u64>,
    /// `Some(tag)` for a non-numeric spelling.
    pub literal: Option<String>,
}

impl VersionRequest {
    /// Refuses, as a usage error, what is no version and no tag, a bare digest
    /// included: a build is pinned by its digest through a lock.
    pub fn parse(spelling: &str) -> Result<VersionRequest> {
        if !checked::is_tag(spelling) {
            return Err(Error::InvalidInput(format!(
                "{spelling:?} is not a version or a tag"
            )));
        }
        if spelling.starts_with('v') {
            return Err(Error::InvalidInput(format!(
                "version {spelling:?} is refused: this SDK spells versions without a leading 'v' (try {:?})",
                spelling.trim_start_matches('v')
            )));
        }
        for suffix in ["-lts", "-stable"] {
            if spelling.ends_with(suffix) {
                return Err(Error::InvalidInput(format!(
                    "version {spelling:?} is refused: the channel is not part of the version spelling (try {:?})",
                    spelling.trim_end_matches(suffix)
                )));
            }
        }
        let parts: Vec<&str> = spelling.split('.').collect();
        let numeric = (2..=4).contains(&parts.len())
            && parts.iter().all(|p| {
                !p.is_empty()
                    && p.bytes().all(|b| b.is_ascii_digit())
                    && (*p == "0" || !p.starts_with('0'))
            });
        if !numeric {
            return Ok(VersionRequest {
                components: Vec::new(),
                literal: Some(spelling.to_string()),
            });
        }
        let components = parts
            .iter()
            .map(|p| {
                p.parse::<u64>().map_err(|_| {
                    Error::InvalidInput(format!("version {spelling:?} has an oversized component"))
                })
            })
            .collect::<Result<Vec<u64>>>()?;
        Ok(VersionRequest {
            components,
            literal: None,
        })
    }

    /// A non-numeric spelling, looked up as an arbitrary tag.
    pub fn is_literal(&self) -> bool {
        self.literal.is_some()
    }

    /// Exactly four components: the request names one build, not a line.
    pub fn is_exact(&self) -> bool {
        self.components.len() == 4
    }

    /// Whether `version` (e.g. `"26.8.15.10"`) lies within this request: a
    /// component-wise prefix for a floating request, equality for an exact
    /// one (layout-v2 §7.2). A literal request matches nothing here: it
    /// names a tag, not a version range.
    pub fn matches(&self, version: &str) -> bool {
        if self.is_literal() {
            return false;
        }
        let parts: Vec<&str> = version.split('.').collect();
        if parts.len() != 4 {
            return false;
        }
        for (i, want) in self.components.iter().enumerate() {
            let Some(got) = parts.get(i).and_then(|p| p.parse::<u64>().ok()) else {
                return false;
            };
            if got != *want {
                return false;
            }
        }
        true
    }

    pub fn tag(&self) -> String {
        if let Some(lit) = &self.literal {
            return lit.clone();
        }
        self.components
            .iter()
            .map(u64::to_string)
            .collect::<Vec<_>>()
            .join(".")
    }
}

/// Check a parsed platform manifest against what v1 accepts
/// (docs/guides/fetch-v1.md §3): the manifest's own `mediaType`, exactly one
/// layer, that layer's `mediaType`, and the digests it names. An unrecognized `mediaType` is
/// `SourceIncompatible` (a newer or foreign producer), not corruption.
pub fn check_platform_manifest(manifest: &Manifest, what: &str) -> Result<()> {
    if manifest.media_type.as_deref() != Some(constants::MEDIA_TYPE_MANIFEST) {
        return Err(Error::SourceIncompatible(format!(
            "{what} has another mediaType than {}",
            constants::MEDIA_TYPE_MANIFEST
        )));
    }
    if manifest.layers.len() != 1 {
        return Err(Error::ArtifactCorrupt(format!(
            "{what} carries {} layers, want exactly 1",
            manifest.layers.len()
        )));
    }
    if manifest.layers[0].media_type != constants::MEDIA_TYPE_LAYER {
        return Err(Error::SourceIncompatible(format!(
            "{what} has a layer of another mediaType than {}",
            constants::MEDIA_TYPE_LAYER
        )));
    }
    let named = manifest.layers.iter().chain(&manifest.config);
    for descriptor in named {
        checked::registry_digest(&descriptor.digest)?;
    }
    Ok(())
}

/// A platform manifest a call uses: its bytes, which its digest covers, what they
/// say, and the base that served them.
pub struct PlatformManifest {
    pub bytes: Vec<u8>,
    pub manifest: Manifest,
    pub base: String,
}

/// Fetches and checks the platform manifest `digest`.
pub fn fetch_platform_manifest(source: &Source<'_>, digest: &str) -> Result<PlatformManifest> {
    let max = constants::MANIFEST_MAX_BYTES;
    let Fetched { bytes, base } = fetch_by_digest(source, digest, max, Search::Content)?;
    let what = format!("manifest {digest}");
    let manifest = parse_manifest(&bytes, &what)?;
    check_platform_manifest(&manifest, &what)?;
    Ok(PlatformManifest {
        bytes,
        manifest,
        base,
    })
}

/// Parse a manifest, whose digest was verified.
pub fn parse_manifest(bytes: &[u8], what: &str) -> Result<Manifest> {
    json::strict(bytes)
        .map_err(|e| Error::ArtifactCorrupt(format!("{what} is not valid JSON: {e}")))
}

/// Parse an index fetched by tag, and check its own `mediaType` and the digest and
/// the platform of every entry. A platform this SDK does not know is well formed,
/// and passed over ([`select_platform`]).
pub fn parse_index(bytes: &[u8], what: &str) -> Result<Index> {
    let index: Index = json::strict(bytes)
        .map_err(|e| Error::ArtifactCorrupt(format!("{what} is not valid JSON: {e}")))?;
    if index.media_type.as_deref() != Some(constants::MEDIA_TYPE_INDEX) {
        return Err(Error::SourceIncompatible(format!(
            "{what} has another mediaType than {}",
            constants::MEDIA_TYPE_INDEX
        )));
    }
    for entry in &index.manifests {
        checked::registry_digest(&entry.digest)?;
        let Some(platform) = &entry.platform else {
            continue;
        };
        let name = format!("{}-{}", platform.os, platform.architecture);
        if !checked::is_platform(&name) {
            return Err(Error::ArtifactCorrupt(format!(
                "{what} has an entry for {}, which is no platform",
                printed::length_and_hash(&name)
            )));
        }
    }
    Ok(index)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_url_inserts_v2_for_http() {
        let address = checked::address("https://registry.wavehouse.dev/chtypes/v1").unwrap();
        let u = wire_url(&address, "manifests/26.8");
        assert_eq!(
            u,
            "https://registry.wavehouse.dev/v2/chtypes/v1/manifests/26.8"
        );
    }

    #[test]
    fn wire_url_appends_directly_for_file() {
        let address = checked::address("file:///tmp/trees/basic/v2/chtypes/v1").unwrap();
        let u = wire_url(&address, "manifests/26.8");
        assert_eq!(u, "file:///tmp/trees/basic/v2/chtypes/v1/manifests/26.8");
    }

    #[test]
    fn version_request_floating_matches_prefix() {
        let r = VersionRequest::parse("26.8").unwrap();
        assert!(r.matches("26.8.15.10"));
        assert!(!r.matches("26.7.15.10"));
        assert!(!r.is_exact());
    }

    #[test]
    fn version_request_exact_requires_equality() {
        let r = VersionRequest::parse("26.8.15.10").unwrap();
        assert!(r.matches("26.8.15.10"));
        assert!(!r.matches("26.8.15.11"));
        assert!(r.is_exact());
    }

    #[test]
    fn non_numeric_spelling_is_a_literal_tag() {
        let r = VersionRequest::parse("t-untrusted-key").unwrap();
        assert!(r.is_literal());
        assert_eq!(r.tag(), "t-untrusted-key");
        assert!(!r.matches("26.8.15.10"));
        assert!(!VersionRequest::parse("26.8").unwrap().is_literal());
    }

    #[test]
    fn version_request_refuses_v_prefix_and_channel_suffix() {
        assert!(VersionRequest::parse("v26.8").is_err());
        assert!(VersionRequest::parse("26.8.15.10-lts").is_err());
    }
}
