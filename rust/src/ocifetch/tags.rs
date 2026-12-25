//! `GET /v2/<repository>/tags/list`: the tags a registry publishes, filtered
//! to the published lines (two-part tags). The CLI's `list` and `fetch --all` read it; the
//! fetch layer's resolve never does (`--frozen` makes no discovery request,
//! docs/guides/fetch-v1.md §6).

use super::checked;
use super::constants;
use super::ensure::{Options, configured_bases};
use super::error::{Error, Result};
use super::http::{AuthConfig, Client, Fault};
use super::json;
use super::oci::{self, Failures, Source, Step, VersionRequest};

#[derive(serde::Deserialize)]
struct TagList {
    #[serde(default)]
    tags: Option<Vec<String>>,
}

/// The lines (two-part tags, no leading zeros) the first base that answers
/// publishes, oldest first, in numeric order. Every other tag (three- and
/// four-part versions, aliases, the `sha256-<hex>` fallback tags, a literal
/// channel name) is dropped. A base that answers 404 is skipped; no base answering is
/// `CHTYPES_ARTIFACT_UNPUBLISHED`.
pub fn published_versions(options: &Options) -> Result<Vec<String>> {
    if let Some(platform) = &options.platform {
        checked::asked_platform(platform)?;
    }
    let (auth, bases) =
        AuthConfig::configured(options.token.as_deref(), &configured_bases(options))?;
    let client = Client::new();
    let source = Source {
        bases: &bases,
        client: &client,
        auth: &auth,
        budget: super::http::Budget::default(),
    };
    let mut failures = Failures::default();
    let mut end: Option<Result<Vec<String>>> = None;
    oci::over_bases(&source, |i, base| {
        let max = constants::TAGS_LIST_MAX_BYTES;
        let answer = match oci::ask_base(&source, base, "tags/list", &[], max, false) {
            Ok(answer) => answer,
            // A retired repository (a 410, §2) is permanent: never a reason
            // to try the next base.
            Err(fault) if fault.ends_call() => {
                end = Some(Err(fault.error));
                return Step::Done;
            }
            Err(fault) => return failures.note(i, fault),
        };
        let url = &answer.url;
        match answer.status {
            200 => {
                let list = json::strict::<TagList>(&answer.body)
                    .map_err(|e| Error::ArtifactCorrupt(format!("{url} is not a tag list: {e}")));
                end = Some(list.map(lines));
                Step::Done
            }
            // A base that refuses the request is the answer too (§7).
            401 | 403 => {
                end = Some(Err(oci::status_error(&answer)));
                Step::Done
            }
            404 => {
                let error = Error::ArtifactUnpublished(format!("no tag list at {url}"));
                failures.note(i, Fault::answered(error))
            }
            _ => failures.note(i, Fault::answered(oci::status_error(&answer))),
        }
    });
    end.unwrap_or_else(|| {
        Err(failures.verdict(bases.len(), false).unwrap_or_else(|| {
            Error::ArtifactUnpublished("no base publishes a tag list".to_string())
        }))
    })
}

/// The two-part tags of `list`, in numeric order.
fn lines(list: TagList) -> Vec<String> {
    let mut versions: Vec<(Vec<u64>, String)> = list
        .tags
        .unwrap_or_default()
        .into_iter()
        .filter_map(|tag| match VersionRequest::parse(&tag) {
            Ok(r) if !r.is_literal() && r.components.len() == 2 => Some((r.components, tag)),
            _ => None,
        })
        .collect();
    versions.sort();
    versions.into_iter().map(|(_, tag)| tag).collect()
}
