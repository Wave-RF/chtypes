package chtypes

// verdicts.go — an answer to a call that was given a filter is checked for a
// verdict on each row and for its counts (spec/abi-v2/docs.md, content:batch,
// content:insert_result and content:filter_result). An answer without them is
// no answer: the call is an *InternalError, as for any document that breaks the
// library's contract, and nothing of it is handed out. This reads the
// document's shape and nothing else. Only an accepted outcome hands anything
// out, so no other is an error here.

const noVerdicts = "the library's answer has no verdicts although a filter was given"

// checkBatchVerdicts: with a filter the document carries rows_passed and
// rows_cut, for an empty body too (counted says it does), and every row carries
// a verdict, a skipped one too, whatever the document groups.
func checkBatchVerdicts(r *BatchResult, counted bool) error {
	if r.Outcome != Accepted && r.Outcome != AcceptedPoisoned {
		return nil
	}
	if !counted {
		return internalError("%s (batch)", noVerdicts)
	}
	for i := range r.Rows {
		if r.Rows[i].Verdict == nil {
			return internalError("%s (batch, row %d)", noVerdicts, i)
		}
	}
	return nil
}

// checkInsertVerdicts: with a filter the document carries rows_passed, rows_cut
// and rows_undecided, for an empty body too.
func checkInsertVerdicts(r *InsertResult) error {
	if r.Outcome != Accepted && r.Outcome != AcceptedPoisoned {
		return nil
	}
	if r.RowsPassed == nil || r.RowsCut == nil || r.RowsUndecided == nil {
		return internalError("%s (insert_result)", noVerdicts)
	}
	return nil
}

// checkFilterVerdicts: an evaluation that answers has one verdict per row read.
func checkFilterVerdicts(r *FilterResult) error {
	if r.Outcome != FilterOK || uint64(len(r.Verdicts)) == r.RowsRead {
		return nil
	}
	return internalError("%s (filter_result, %d verdicts for %d rows)", noVerdicts, len(r.Verdicts), r.RowsRead)
}
