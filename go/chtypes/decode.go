package chtypes

// decode.go — the document decoders (bindings-v1.md section 5). Each document
// is parsed once by the strict JSON reader the loader already uses (stock
// encoding/json, refusing a duplicate key at any depth), then read field by
// field. Absent is the default and an unknown key is ignored at every level
// (ABI v2 rule r2); a value of the wrong JSON type, a duplicate key, or a name
// carried both ways or neither is an *InternalError naming the document and
// the key. A vocabulary value the description does not list is that
// vocabulary's unknown(n), kept for that field alone (rule r3): it never fails
// the document, the row or the batch. Nothing is computed.

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"math"
	"strconv"
	"unicode/utf8"

	"github.com/wave-rf/chtypes/go/v2/internal/abi2"
)

const b64Suffix = "_b64"

// reader reads one document. The first problem sticks: every accessor after it
// returns zero values, and finish reports it once.
type reader struct {
	doc string
	err error
}

func (r *reader) fail(path, format string, args ...any) {
	if r.err == nil {
		r.err = internalError("the %s document: %s: %s", r.doc, path, fmt.Sprintf(format, args...))
	}
}

func parseDocument(doc string, raw []byte) (any, error) {
	if !isDocumentText(raw) {
		return nil, internalError("the %s document does not decode: a string in it is not valid UTF-8", doc)
	}
	v, err := abi2.DecodeStrictJSON(raw)
	if err != nil {
		return nil, internalError("the %s document does not decode: %v", doc, err)
	}
	return v, nil
}

// isDocumentText reports whether every string of a document is text: valid
// UTF-8, and no \u escape of a surrogate without its other half. encoding/json
// reads either as U+FFFD with no error, which would be another value.
func isDocumentText(raw []byte) bool {
	if !utf8.Valid(raw) {
		return false
	}
	if !bytes.Contains(raw, []byte(`\ud`)) && !bytes.Contains(raw, []byte(`\uD`)) {
		return true
	}
	surrogate := func(i int) (high, low bool) {
		if i+6 > len(raw) || raw[i] != '\\' || raw[i+1] != 'u' || raw[i+2]|0x20 != 'd' {
			return false, false
		}
		digit := raw[i+3] | 0x20
		return digit == '8' || digit == '9' || digit == 'a' || digit == 'b', digit >= 'c' && digit <= 'f'
	}
	for i := 0; i < len(raw); i++ {
		if raw[i] != '\\' {
			continue
		}
		switch high, low := surrogate(i); {
		case low:
			return false
		case high:
			if _, paired := surrogate(i + 6); !paired {
				return false
			}
			i += 11
		default:
			i++ // the escaped character, a backslash included
		}
	}
	return true
}

func (r *reader) object(v any, path string) map[string]any {
	if r.err != nil {
		return nil
	}
	m, ok := v.(map[string]any)
	if !ok {
		r.fail(path, "want a JSON object")
		return nil
	}
	return m
}

func (r *reader) array(v any, path string) []any {
	if r.err != nil || v == nil {
		return nil
	}
	a, ok := v.([]any)
	if !ok {
		r.fail(path, "want a JSON array")
		return nil
	}
	return a
}

// field returns the raw value of key, or nil when absent.
func (r *reader) field(m map[string]any, key string) any {
	if r.err != nil {
		return nil
	}
	return m[key]
}

// text reads a plain string field; absent is "".
func (r *reader) text(m map[string]any, key, path string) string {
	v := r.field(m, key)
	if v == nil {
		return ""
	}
	s, ok := v.(string)
	if !ok {
		r.fail(path+"."+key, "want a JSON string")
	}
	return s
}

// bytes reads a data-derived string field: "<key>" holds it as UTF-8 text, or
// "<key>_b64" holds the raw bytes in standard base64. Absent is "". Both
// present is an InternalError.
func (r *reader) bytes(m map[string]any, key, path string) string {
	if r.err != nil {
		return ""
	}
	s, _, err := byteField(m, key, path)
	if err != nil {
		r.fail(path+"."+key, "%v", err)
	}
	return s
}

// name reads a column name: exactly one of "<key>" and "<key>_b64".
func (r *reader) name(m map[string]any, key, path string) string {
	if r.err != nil {
		return ""
	}
	s, present, err := byteField(m, key, path)
	if err != nil {
		r.fail(path+"."+key, "%v", err)
		return ""
	}
	if !present {
		r.fail(path+"."+key, "a name needs %q or %q, found neither", key, key+b64Suffix)
	}
	return s
}

// byteField is the one rule for a byte string in a document.
func byteField(m map[string]any, key, path string) (value string, present bool, err error) {
	plain, havePlain := m[key]
	b64, haveB64 := m[key+b64Suffix]
	switch {
	case havePlain && haveB64:
		return "", true, fmt.Errorf("both %q and %q are present", key, key+b64Suffix)
	case havePlain:
		if plain == nil {
			return "", false, nil
		}
		s, ok := plain.(string)
		if !ok {
			return "", true, fmt.Errorf("want a JSON string")
		}
		return s, true, nil
	case haveB64:
		s, ok := b64.(string)
		if !ok {
			return "", true, fmt.Errorf("%q: want a JSON string", key+b64Suffix)
		}
		raw, derr := base64.StdEncoding.DecodeString(s)
		if derr != nil {
			return "", true, fmt.Errorf("%q is not standard base64: %w", key+b64Suffix, derr)
		}
		return string(raw), true, nil
	}
	return "", false, nil
}

// stringMap reads an object whose values are plain JSON strings (a server's
// settings or macros, the caller's own values given back): nil when absent, a
// non-nil map, even an empty one, when present, so absent and {} stay apart.
func (r *reader) stringMap(m map[string]any, key, path string) map[string]string {
	v := r.field(m, key)
	if v == nil {
		return nil
	}
	om := r.object(v, path+"."+key)
	if om == nil {
		return nil
	}
	out := make(map[string]string, len(om))
	for k, e := range om {
		switch s := e.(type) {
		case string:
			out[k] = s
		case map[string]any:
			// The object form of a value whose bytes are not UTF-8: {"b64": ...}.
			enc, ok := s["b64"].(string)
			if !ok || len(s) != 1 {
				r.fail(path+"."+key+"."+k, `want a JSON string or {"b64": "..."}`)
				return nil
			}
			raw, err := base64.StdEncoding.DecodeString(enc)
			if err != nil {
				r.fail(path+"."+key+"."+k, "b64 is not standard base64: %v", err)
				return nil
			}
			out[k] = string(raw)
		default:
			r.fail(path+"."+key+"."+k, `want a JSON string or {"b64": "..."}`)
			return nil
		}
	}
	return out
}

// nameList reads a list of names: each element a {"name"} or {"name_b64"}
// object, never a bare string.
func (r *reader) nameList(m map[string]any, key, path string) []string {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]string, 0, len(arr))
	for i, e := range arr {
		p := fmt.Sprintf("%s.%s[%d]", path, key, i)
		em := r.object(e, p)
		if em == nil {
			return nil
		}
		out = append(out, r.name(em, "name", p))
	}
	return out
}

// rawValue reads value_b64: the raw bytes of a scalar String or FixedString
// value, nil when absent.
func (r *reader) rawValue(m map[string]any, path string) *string {
	v := r.field(m, "value_b64")
	if v == nil {
		return nil
	}
	s, ok := v.(string)
	if !ok {
		r.fail(path+".value_b64", "want a JSON string")
		return nil
	}
	raw, err := base64.StdEncoding.DecodeString(s)
	if err != nil {
		r.fail(path+".value_b64", "not standard base64: %v", err)
		return nil
	}
	str := string(raw)
	return &str
}

// optBytes reads a data-derived string that may be absent: nil when absent.
func (r *reader) optBytes(m map[string]any, key, path string) *string {
	if r.err != nil {
		return nil
	}
	s, present, err := byteField(m, key, path)
	if err != nil {
		r.fail(path+"."+key, "%v", err)
		return nil
	}
	if !present {
		return nil
	}
	return &s
}

func (r *reader) number(v any, path string) (json.Number, bool) {
	switch n := v.(type) {
	case json.Number:
		return n, true
	case string: // an integer beyond 2^53 travels as a string
		return json.Number(n), true
	}
	r.fail(path, "want a JSON integer")
	return "", false
}

func (r *reader) u64(m map[string]any, key, path string) uint64 {
	v := r.field(m, key)
	if v == nil {
		return 0
	}
	return r.u64Of(v, path+"."+key)
}

func (r *reader) u64Of(v any, path string) uint64 {
	n, ok := r.number(v, path)
	if !ok {
		return 0
	}
	u, err := strconv.ParseUint(string(n), 10, 64)
	if err != nil {
		r.fail(path, "want an unsigned 64-bit integer, got %s", n)
	}
	return u
}

// optU64 reads an unsigned 64-bit integer that may be absent: nil when absent.
func (r *reader) optU64(m map[string]any, key, path string) *uint64 {
	v := r.field(m, key)
	if v == nil {
		return nil
	}
	n := r.u64Of(v, path+"."+key)
	return &n
}

func (r *reader) i32(m map[string]any, key, path string) int32 {
	v := r.field(m, key)
	if v == nil {
		return 0
	}
	n, ok := r.number(v, path+"."+key)
	if !ok {
		return 0
	}
	i, err := strconv.ParseInt(string(n), 10, 32)
	if err != nil || i < math.MinInt32 || i > math.MaxInt32 {
		r.fail(path+"."+key, "want a 32-bit integer, got %s", n)
	}
	return int32(i)
}

func (r *reader) int(m map[string]any, key, path string) int {
	v := r.field(m, key)
	if v == nil {
		return 0
	}
	return r.intOf(v, path+"."+key)
}

// intOf reads a non-negative integer (at most MaxInt32) that is present.
func (r *reader) intOf(v any, path string) int {
	n, ok := r.number(v, path)
	if !ok {
		return 0
	}
	i, err := strconv.ParseInt(string(n), 10, 64)
	if err != nil || i < 0 || i > math.MaxInt32 {
		r.fail(path, "want a non-negative integer, got %s", n)
	}
	return int(i)
}

// intList reads a list of non-negative integers: nil when absent.
func (r *reader) intList(m map[string]any, key, path string) []int {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]int, 0, len(arr))
	for i, e := range arr {
		out = append(out, r.intOf(e, fmt.Sprintf("%s.%s[%d]", path, key, i)))
	}
	return out
}

func (r *reader) boolean(m map[string]any, key, path string) bool {
	v := r.field(m, key)
	if v == nil {
		return false
	}
	b, ok := v.(bool)
	if !ok {
		r.fail(path+"."+key, "want a JSON boolean")
	}
	return b
}

// need refuses an object without a member the description says is always there:
// an absent one must not read as a value the library never gave.
func (r *reader) need(m map[string]any, path string, keys ...string) {
	for _, k := range keys {
		if r.err == nil && m[k] == nil {
			r.fail(path+"."+k, "missing")
		}
	}
}

// optBool reads a boolean that may be JSON null (unknown): nil for unknown,
// never false.
func (r *reader) optBool(m map[string]any, key, path string) *bool {
	v := r.field(m, key)
	if v == nil {
		return nil
	}
	b, ok := v.(bool)
	if !ok {
		r.fail(path+"."+key, "want a JSON boolean or null")
		return nil
	}
	return &b
}

func (r *reader) textList(m map[string]any, key, path string) []string {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]string, 0, len(arr))
	for i, e := range arr {
		s, ok := e.(string)
		if !ok {
			r.fail(fmt.Sprintf("%s.%s[%d]", path, key, i), "want a JSON string")
			return nil
		}
		out = append(out, s)
	}
	return out
}

func (r *reader) span(v any, path string) *Span {
	m := r.object(v, path)
	if m == nil {
		return nil
	}
	r.need(m, path, "off", "len")
	return &Span{Off: r.u64(m, "off", path), Len: r.u64(m, "len", path)}
}

// rowSpans reads row_spans: one entry per row, a span for an exported row and
// JSON null for a row not exported (nil here).
func (r *reader) rowSpans(m map[string]any, key, path string) []*Span {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]*Span, 0, len(arr))
	for i, e := range arr {
		if e == nil {
			out = append(out, nil)
			continue
		}
		out = append(out, r.span(e, fmt.Sprintf("%s.%s[%d]", path, key, i)))
	}
	return out
}

// rowPositions reads row_positions: one entry per row, its number in the
// export's block, and JSON null for a row not exported (nil here).
func (r *reader) rowPositions(m map[string]any, key, path string) []*uint64 {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]*uint64, len(arr))
	for i, e := range arr {
		if e != nil {
			n := r.u64Of(e, fmt.Sprintf("%s.%s[%d]", path, key, i))
			out[i] = &n
		}
	}
	return out
}

func (r *reader) spans(m map[string]any, key, path string) []Span {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]Span, 0, len(arr))
	for i, e := range arr {
		if s := r.span(e, fmt.Sprintf("%s.%s[%d]", path, key, i)); s != nil {
			out = append(out, *s)
		}
	}
	return out
}

// decodeTransforms reads a list of transform entries.
func (r *reader) transforms(m map[string]any, key, path string) []Transform {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]Transform, 0, len(arr))
	for i, e := range arr {
		p := fmt.Sprintf("%s.%s[%d]", path, key, i)
		em := r.object(e, p)
		if em == nil {
			return nil
		}
		reason := Reason(r.text(em, "reason", p))
		out = append(out, Transform{
			Column: r.name(em, "column", p),
			Input:  r.bytes(em, "input", p),
			Stored: r.bytes(em, "stored", p),
			Reason: reason,
			Lossy:  reason.Lossy(),
			Row:    r.int(em, "row", p),
		})
	}
	return out
}

// atMerge reads a batch's at_merge list: what an OPTIMIZE TABLE ... FINAL of
// the part would do to its rows. An unlisted reason is its unknown(n): kept,
// never a failure (r3).
func (r *reader) atMerge(m map[string]any, key, path string) []AtMergeEntry {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]AtMergeEntry, 0, len(arr))
	for i, e := range arr {
		p := fmt.Sprintf("%s.%s[%d]", path, key, i)
		em := r.object(e, p)
		if em == nil {
			return nil
		}
		out = append(out, AtMergeEntry{
			PartRow:   r.int(em, "part_row", p),
			Reason:    MergeReason(r.text(em, "reason", p)),
			Column:    r.optBytes(em, "column", p),
			Stored:    r.optBytes(em, "stored", p),
			InputRows: r.intList(em, "input_rows", p),
		})
	}
	return out
}

// declinedSettings reads a schema description's filter_declined_settings:
// each entry a name (name or name_b64), its tier and its layer, in the
// document's order. An unlisted tier or layer is its unknown(n): kept, never a
// failure (r3).
func (r *reader) declinedSettings(m map[string]any, key, path string) []DeclinedSetting {
	arr := r.array(r.field(m, key), path+"."+key)
	if arr == nil {
		return nil
	}
	out := make([]DeclinedSetting, 0, len(arr))
	for i, e := range arr {
		p := fmt.Sprintf("%s.%s[%d]", path, key, i)
		em := r.object(e, p)
		if em == nil {
			return nil
		}
		out = append(out, DeclinedSetting{
			Name:  r.name(em, "name", p),
			Tier:  DeclinedTier(r.text(em, "tier", p)),
			Layer: DeclinedLayer(r.text(em, "layer", p)),
		})
	}
	return out
}

// row reads one row document (a chs_preview_row document, or an entry of a
// batch's rows).
func (r *reader) row(m map[string]any, path string) RowResult {
	res := RowResult{
		Outcome:       parseRowOutcome(r.text(m, "outcome", path)),
		ErrCode:       r.i32(m, "code", path),
		ErrMsg:        r.bytes(m, "err", path),
		Reason:        r.text(m, "reason", path),
		RefusedAt:     RefusalSite(r.text(m, "refused_at", path)),
		RefusedRow:    r.optU64(m, "refused_row", path),
		Transformed:   r.transforms(m, "transformed", path),
		UnknownFields: r.nameList(m, "unknown_fields", path),
		VerdictCode:   r.i32(m, "verdict_code", path),
		VerdictReason: r.text(m, "verdict_reason", path),
		VerdictErr:    r.bytes(m, "verdict_err", path),
	}
	if arr := r.array(r.field(m, "cols"), path+".cols"); arr != nil {
		for i, e := range arr {
			p := fmt.Sprintf("%s.cols[%d]", path, i)
			cm := r.object(e, p)
			if cm == nil {
				break
			}
			// An unlisted src is its unknown(n): kept, never a failure (r3).
			// Every entry carries src and null: one without either is malformed,
			// and an absent null is never "not NULL".
			if r.need(cm, p, "src", "null"); r.err != nil {
				break
			}
			src := Source(r.text(cm, "src", p))
			v := Value{
				Column:     r.name(cm, "name", p),
				Text:       r.bytes(cm, "stored", p),
				Value:      r.rawValue(cm, p),
				Null:       r.boolean(cm, "null", p),
				Source:     src,
				IsStored:   src.IsStored(),
				NullInput:  r.boolean(cm, "null_input", p),
				Poison:     r.boolean(cm, "poison", p),
				DupDropped: r.boolean(cm, "dup_dropped", p),
			}
			res.Columns = append(res.Columns, v)
			if v.IsStored {
				res.Values = append(res.Values, v)
			}
		}
	}
	if arr := r.array(r.field(m, "computed"), path+".computed"); arr != nil {
		for i, e := range arr {
			p := fmt.Sprintf("%s.computed[%d]", path, i)
			cm := r.object(e, p)
			if cm == nil {
				break
			}
			res.Computed = append(res.Computed, Computed{
				Column: r.name(cm, "name", p),
				Kind:   r.text(cm, "kind", p),
				Text:   r.bytes(cm, "stored", p),
				Value:  r.rawValue(cm, p),
			})
		}
	}
	if v := r.field(m, "verdict"); v != nil {
		s, ok := v.(string)
		if !ok {
			r.fail(path+".verdict", "want a JSON string")
		} else {
			verdict := parseVerdict(s)
			res.Verdict = &verdict
		}
	}
	res.PartitionID = r.optBytes(m, "partition_id", path)
	if v := r.field(m, "input_span"); v != nil {
		res.InputSpan = r.span(v, path+".input_span")
	}
	return res
}

func decodeRow(raw []byte) (RowResult, error) {
	v, err := parseDocument("row", raw)
	if err != nil {
		return RowResult{}, err
	}
	r := &reader{doc: "row"}
	m := r.object(v, "$")
	res := r.row(m, "$")
	return res, r.err
}

func (r *reader) header(v any, path string) *Header {
	if v == nil {
		return nil
	}
	m := r.object(v, path)
	if m == nil {
		return nil
	}
	h := &Header{Consumed: r.boolean(m, "consumed", path), Lines: r.int(m, "lines", path)}
	if arr := r.array(r.field(m, "names"), path+".names"); arr != nil {
		h.Names = make([]string, 0, len(arr))
		for i, e := range arr {
			em := r.object(e, fmt.Sprintf("%s.names[%d]", path, i))
			if em == nil {
				break
			}
			h.Names = append(h.Names, r.name(em, "name", fmt.Sprintf("%s.names[%d]", path, i)))
		}
	}
	return h
}

// decodeBatchGeneric is the strict generic reader of a batch document: the
// whole document as a tree, read field by field. decodeBatch (decode_batch.go)
// answers first and falls back here for any document it will not judge.
func decodeBatchGeneric(raw []byte, payload []byte) (BatchResult, error) {
	res, _, err := readBatchGeneric(raw, payload)
	return res, err
}

func readBatchGeneric(raw, payload []byte) (res BatchResult, counted bool, err error) {
	v, err := parseDocument("batch", raw)
	if err != nil {
		return BatchResult{}, false, err
	}
	r := &reader{doc: "batch"}
	m := r.object(v, "$")
	res = BatchResult{
		Outcome:              parseBatchOutcome(r.text(m, "outcome", "$")),
		ErrCode:              r.i32(m, "code", "$"),
		ErrMsg:               r.bytes(m, "err", "$"),
		Reason:               r.text(m, "reason", "$"),
		RefusedAt:            RefusalSite(r.text(m, "refused_at", "$")),
		RefusedRow:           r.optU64(m, "refused_row", "$"),
		RowsRead:             r.u64(m, "rows_read", "$"),
		RowsSkipped:          r.u64(m, "rows_skipped", "$"),
		Transformed:          r.transforms(m, "transformed", "$"),
		Payload:              payload,
		Spans:                r.rowSpans(m, "row_spans", "$"),
		RowPositions:         r.rowPositions(m, "row_positions", "$"),
		ExportColumns:        r.nameList(m, "export_columns", "$"),
		ExportDeclined:       r.bytes(m, "export_declined", "$"),
		ExportDeclinedReason: r.text(m, "export_declined_reason", "$"),
		RowsPassed:           r.u64(m, "rows_passed", "$"),
		RowsCut:              r.u64(m, "rows_cut", "$"),
		Unconsumed:           r.spans(m, "unconsumed", "$"),
		// The call's own declined settings, and what a merge of the part would
		// do (ABI v2): both absent on a document that predates them.
		UnsupportedSettings: r.nameList(m, "unsupported_settings", "$"),
		AtMerge:             r.atMerge(m, "at_merge", "$"),
	}
	if arr := r.array(r.field(m, "rows"), "$.rows"); arr != nil {
		res.Rows = make([]RowResult, 0, len(arr))
		for i, e := range arr {
			p := fmt.Sprintf("$.rows[%d]", i)
			rm := r.object(e, p)
			if rm == nil {
				break
			}
			res.Rows = append(res.Rows, r.row(rm, p))
		}
	}
	if arr := r.array(r.field(m, "engine_rows"), "$.engine_rows"); arr != nil {
		res.EngineRows = make([][]EngineCell, 0, len(arr))
		for i, row := range arr {
			rp := fmt.Sprintf("$.engine_rows[%d]", i)
			if row == nil {
				r.fail(rp, "want a JSON array")
				break
			}
			cells := r.array(row, rp)
			if cells == nil && r.err == nil {
				cells = []any{}
			}
			out := make([]EngineCell, 0, len(cells))
			for j, c := range cells {
				p := fmt.Sprintf("%s[%d]", rp, j)
				cm := r.object(c, p)
				if cm == nil {
					break
				}
				r.need(cm, p, "null")
				out = append(out, EngineCell{
					Column: r.name(cm, "name", p),
					Text:   r.bytes(cm, "stored", p),
					Null:   r.boolean(cm, "null", p),
					Value:  r.rawValue(cm, p),
				})
			}
			res.EngineRows = append(res.EngineRows, out)
		}
	}
	if v := r.field(m, "partition_count"); v != nil {
		n := r.u64Of(v, "$.partition_count")
		res.PartitionCount = &n
	}
	res.Framing = r.framing(m, "$")
	// A declined export has no payload, no row map and no columns, whatever the
	// call returned (decode_batch.go does the same on the production path).
	if res.ExportDeclined != "" {
		res.Payload, res.Spans, res.RowPositions, res.ExportColumns = nil, nil, nil, nil
	}
	counted = r.field(m, "rows_passed") != nil && r.field(m, "rows_cut") != nil
	return res, counted, r.err
}

// framing reads the framing member of a batch or insert_result document; nil
// when the member is absent.
func (r *reader) framing(m map[string]any, path string) *Framing {
	v := r.field(m, "framing")
	if v == nil {
		return nil
	}
	fm := r.object(v, path+".framing")
	if fm == nil {
		return nil
	}
	f := &Framing{
		BomSkipped: r.optBool(fm, "bom_skipped", path+".framing"),
		Header:     r.header(r.field(fm, "header"), path+".framing.header"),
	}
	if c := r.field(fm, "container"); c != nil {
		s, ok := c.(string)
		if !ok {
			r.fail(path+".framing.container", "want a JSON string or null")
		}
		f.Container = s
	}
	return f
}

// decodeInsertResult reads an insert_result document (chs_preview_insert). It
// shares the batch's field readers, so a member means what it means there. The
// output is the out_rows buffer the call returned. The public Output (and
// ExportColumns) exist exactly when the outcome is accepted and an output was
// asked for; they are nil in every other case, even if the library handed back
// bytes, so the rule is keyed on the outcome and never on the buffer.
func decodeInsertResult(raw []byte, output []byte) (InsertResult, error) {
	v, err := parseDocument("insert_result", raw)
	if err != nil {
		return InsertResult{}, err
	}
	r := &reader{doc: "insert_result"}
	m := r.object(v, "$")
	res := InsertResult{
		Outcome:             parseBatchOutcome(r.text(m, "outcome", "$")),
		ErrCode:             r.i32(m, "code", "$"),
		ErrMsg:              r.bytes(m, "err", "$"),
		Reason:              r.text(m, "reason", "$"),
		RefusedAt:           RefusalSite(r.text(m, "refused_at", "$")),
		RowsRead:            r.u64(m, "rows_read", "$"),
		RowsSkipped:         r.u64(m, "rows_skipped", "$"),
		RowsPassed:          r.optU64(m, "rows_passed", "$"),
		RowsCut:             r.optU64(m, "rows_cut", "$"),
		RowsUndecided:       r.optU64(m, "rows_undecided", "$"),
		UnsupportedSettings: r.nameList(m, "unsupported_settings", "$"),
		PartitionCount:      r.optU64(m, "partition_count", "$"),
		ExportColumns:       r.nameList(m, "export_columns", "$"),
		Framing:             r.framing(m, "$"),
		Output:              output,
	}
	if res.Outcome != Accepted {
		res.Output = nil
		res.ExportColumns = nil
	}
	return res, r.err
}

func decodeFilterResult(raw []byte) (FilterResult, error) {
	v, err := parseDocument("filter_result", raw)
	if err != nil {
		return FilterResult{}, err
	}
	r := &reader{doc: "filter_result"}
	m := r.object(v, "$")
	res := FilterResult{
		Outcome:             parseFilterOutcome(r.text(m, "outcome", "$")),
		ErrCode:             r.i32(m, "code", "$"),
		ErrMsg:              r.bytes(m, "err", "$"),
		Reason:              r.text(m, "reason", "$"),
		RefusedAt:           RefusalSite(r.text(m, "refused_at", "$")),
		RefusedRow:          r.optU64(m, "refused_row", "$"),
		RowsRead:            r.u64(m, "rows_read", "$"),
		UnsupportedSettings: r.nameList(m, "unsupported_settings", "$"),
	}
	for _, c := range r.text(m, "verdicts", "$") {
		res.Verdicts = append(res.Verdicts, parseVerdict(string(c)))
	}
	if arr := r.array(r.field(m, "errors"), "$.errors"); arr != nil {
		for i, e := range arr {
			p := fmt.Sprintf("$.errors[%d]", i)
			em := r.object(e, p)
			if em == nil {
				break
			}
			res.Errors = append(res.Errors, FilterRowError{
				Row:    r.int(em, "row", p),
				Code:   r.i32(em, "code", p),
				Reason: r.text(em, "reason", p),
				Msg:    r.bytes(em, "err", p),
			})
		}
	}
	return res, r.err
}

func decodeSchemaDescription(raw []byte) (SchemaDescription, error) {
	v, err := parseDocument("schema_description", raw)
	if err != nil {
		return SchemaDescription{}, err
	}
	r := &reader{doc: "schema_description"}
	m := r.object(v, "$")
	var res SchemaDescription
	if arr := r.array(r.field(m, "columns"), "$.columns"); arr != nil {
		for i, e := range arr {
			p := fmt.Sprintf("$.columns[%d]", i)
			cm := r.object(e, p)
			if cm == nil {
				break
			}
			// An unlisted default_kind is its unknown(n): kept, never a failure (r3).
			kind := DefaultKind(r.text(cm, "default_kind", p))
			res.Columns = append(res.Columns, Column{
				Name:        r.name(cm, "name", p),
				Type:        r.bytes(cm, "type", p),
				DefaultKind: kind,
				DefaultExpr: r.bytes(cm, "default_expression", p),
				// Reserved members: absent until a build reports them. An unlisted
				// default_support is its unknown(n), kept (r3).
				DefaultSupport:       DefaultSupport(r.text(cm, "default_support", p)),
				DefaultSupportReason: r.text(cm, "default_support_reason", p),
				Reads:                r.nameList(cm, "reads", p),
			})
		}
	}
	// Present only for a schema compiled in the load posture; an unlisted
	// posture is its unknown(n), kept (r3).
	res.Posture = Posture(r.text(m, "posture", "$"))
	// Over every layer known at schema compile, with or without a server.
	res.FilterDeclinedSettings = r.declinedSettings(m, "filter_declined_settings", "$")
	// Both are absent on a schema compiled without a server, so that document
	// decodes exactly as it did before servers existed.
	if v := r.field(m, "server"); v != nil {
		if sm := r.object(v, "$.server"); sm != nil {
			res.Server = &SchemaServer{
				Timezone: r.text(sm, "timezone", "$.server"),
				Settings: r.stringMap(sm, "settings", "$.server"),
				Macros:   r.stringMap(sm, "macros", "$.server"),
			}
		}
	}
	if v := r.field(m, "replicated"); v != nil {
		if rm := r.object(v, "$.replicated"); rm != nil {
			res.Replicated = &SchemaReplicated{
				ZooKeeperPath: r.bytes(rm, "zookeeper_path", "$.replicated"),
				ReplicaName:   r.bytes(rm, "replica_name", "$.replicated"),
			}
		}
	}
	return res, r.err
}

func decodeDiscovery(raw []byte) (Discovery, error) {
	v, err := parseDocument("discovery", raw)
	if err != nil {
		return Discovery{}, err
	}
	r := &reader{doc: "discovery"}
	m := r.object(v, "$")
	res := Discovery{ColumnsSQL: r.bytes(m, "columns_sql", "$")}
	if arr := r.array(r.field(m, "columns"), "$.columns"); arr != nil {
		for i, e := range arr {
			p := fmt.Sprintf("$.columns[%d]", i)
			cm := r.object(e, p)
			if cm == nil {
				break
			}
			res.Columns = append(res.Columns, DiscoveredColumn{
				Name:        r.name(cm, "name", p),
				Declaration: r.bytes(cm, "declaration", p),
			})
		}
	}
	return res, r.err
}

func decodeErrorCodes(raw []byte) (*ErrorCodeTable, error) {
	v, err := parseDocument("error_code_table", raw)
	if err != nil {
		return nil, err
	}
	r := &reader{doc: "error_code_table"}
	arr := r.array(v, "$")
	if arr == nil && r.err == nil && v == nil {
		r.fail("$", "want a JSON array")
	}
	t := &ErrorCodeTable{byCode: map[int32]string{}, byName: map[string]int32{}}
	for i, e := range arr {
		p := fmt.Sprintf("$[%d]", i)
		em := r.object(e, p)
		if em == nil {
			break
		}
		r.need(em, p, "code", "name")
		code, name := r.i32(em, "code", p), r.text(em, "name", p)
		t.entries = append(t.entries, ErrorCodeEntry{Code: code, Name: name})
		t.byCode[code] = name
		t.byName[name] = code
	}
	return t, r.err
}

func decodeLiveHandles(raw []byte) (map[string]uint64, error) {
	v, err := parseDocument("live_handles", raw)
	if err != nil {
		return nil, err
	}
	r := &reader{doc: "live_handles"}
	m := r.object(v, "$")
	out := make(map[string]uint64, len(m))
	for k, e := range m {
		out[k] = r.u64Of(e, "$."+k)
	}
	return out, r.err
}

func decodeBuildInfo(raw []byte) (BuildInfo, error) {
	v, err := parseDocument("build_info", raw)
	if err != nil {
		return BuildInfo{}, err
	}
	r := &reader{doc: "build_info"}
	m := r.object(v, "$")
	r.need(m, "$", "schema", "abi", "abi_fingerprint", "clickhouse_version", "channel", "clickhouse_minor",
		"clickhouse_commit", "core_commit", "build", "inputs_sha256", "os", "arch", "toolchain", "capabilities")
	bi := BuildInfo{
		Schema:            r.int(m, "schema", "$"),
		ABI:               r.int(m, "abi", "$"),
		ABIFingerprint:    r.text(m, "abi_fingerprint", "$"),
		ClickHouseVersion: r.text(m, "clickhouse_version", "$"),
		Channel:           r.text(m, "channel", "$"),
		ClickHouseMinor:   r.text(m, "clickhouse_minor", "$"),
		ClickHouseCommit:  r.text(m, "clickhouse_commit", "$"),
		CoreCommit:        r.text(m, "core_commit", "$"),
		Build:             r.text(m, "build", "$"),
		InputsSHA256:      r.text(m, "inputs_sha256", "$"),
		OS:                r.text(m, "os", "$"),
		Arch:              r.text(m, "arch", "$"),
		Raw:               append([]byte(nil), raw...),
	}
	if tc := r.field(m, "toolchain"); tc != nil {
		if tm := r.object(tc, "$.toolchain"); tm != nil {
			bi.Toolchain = tm
		}
	}
	if cv := r.field(m, "capabilities"); cv != nil {
		if cm := r.object(cv, "$.capabilities"); cm != nil {
			r.need(cm, "$.capabilities", "input_formats", "export_formats", "doc_flags", "features")
			bi.Capabilities = Capabilities{
				InputFormats:  r.textList(cm, "input_formats", "$.capabilities"),
				ExportFormats: r.textList(cm, "export_formats", "$.capabilities"),
				DocFlags:      r.textList(cm, "doc_flags", "$.capabilities"),
				Features:      r.textList(cm, "features", "$.capabilities"),
			}
		}
	}
	return bi, r.err
}
