//! An answer to a call that was given a filter is checked for a verdict on each
//! row and for its counts (`spec/abi-v2/docs.md`, `content:batch`,
//! `content:insert_result` and `content:filter_result`). One without them is no
//! answer: the call is an [`Error::Internal`], as for any document that breaks
//! the library's contract, and nothing of it is handed out. This reads the
//! document's shape and nothing else. Only an accepted outcome hands anything
//! out, so no other is an error here.

use crate::abi2::vocab_gen::{FilterOutcome, Outcome};
use crate::error::{Error, Result};
use crate::result::{BatchResult, FilterResult, InsertResult};

const NO_VERDICTS: &str = "the library's answer has no verdicts although a filter was given";

fn accepted(outcome: &Outcome) -> bool {
    matches!(outcome, Outcome::Accepted | Outcome::AcceptedPoisoned)
}

/// With a filter the document carries `rows_passed` and `rows_cut`, for an empty
/// body too (`counted` says it does), and every row carries a verdict, a
/// skipped one too, whatever the document groups.
pub(crate) fn batch(result: BatchResult, counted: bool) -> Result<BatchResult> {
    if accepted(&result.outcome) {
        if !counted {
            return Err(Error::internal(format!("{NO_VERDICTS} (batch)")));
        }
        if let Some(i) = result.rows.iter().position(|r| r.verdict.is_none()) {
            return Err(Error::internal(format!("{NO_VERDICTS} (batch, row {i})")));
        }
    }
    Ok(result)
}

/// With a filter the document carries `rows_passed`, `rows_cut` and
/// `rows_undecided`, for an empty body too.
pub(crate) fn insert(result: InsertResult) -> Result<InsertResult> {
    let counted = result.rows_passed.is_some()
        && result.rows_cut.is_some()
        && result.rows_undecided.is_some();
    if accepted(&result.outcome) && !counted {
        return Err(Error::internal(format!("{NO_VERDICTS} (insert_result)")));
    }
    Ok(result)
}

/// An evaluation that answers has one verdict per row read.
pub(crate) fn evaluation(result: FilterResult) -> Result<FilterResult> {
    if result.outcome == FilterOutcome::Ok && result.verdicts.len() as u64 != result.rows_read {
        return Err(Error::internal(format!(
            "{NO_VERDICTS} (filter_result, {} verdicts for {} rows)",
            result.verdicts.len(),
            result.rows_read
        )));
    }
    Ok(result)
}
