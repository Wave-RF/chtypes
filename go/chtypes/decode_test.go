package chtypes

import (
	"errors"
	"fmt"
	"strings"
	"testing"
)

// The decoders are driven with documents written by hand in the shape of
// spec/abi-v2/docs: what they prove is the decoding rules of bindings-v1.md
// section 5 (names as bytes whichever way they arrive, unknown as nil, vocab
// facts read from the generated tables, duplicate keys refused), not the
// library's behavior.

const rowDoc = `{
  "outcome": "accepted",
  "code": 0,
  "err": "",
  "input_span": {"off": 0, "len": 12},
  "cols": [
    {"name": "a", "src": "input", "null": false, "input": "1", "stored": "1"},
    {"name_b64": "/wA=", "src": "default_generated", "null": true, "stored": "x"},
    {"name": "e", "src": "ephemeral_input", "null": false, "stored": "9"},
    {"name": "s", "src": "input", "null": false, "stored_b64": "/wCA", "value_b64": "/wCA"},
    {"name": "a\u0000b", "src": "absent", "null": false, "stored_b64": "/wE="}
  ],
  "transformed": [
    {"column": "a", "input": "300", "stored": "44", "reason": "overflow_wrap", "row": 0},
    {"column_b64": "/w==", "input": "1.0", "stored": "1", "reason": "reformat", "row": 2},
    {"column": "z", "input": "q", "stored": "r", "reason": "a_reason_nobody_listed", "row": 3}
  ],
  "unknown_fields": [{"name": "u1"}, {"name_b64": "/v8="}],
  "unsupported_settings": [{"name": "s1"}],
  "computed": [{"name": "m", "kind": "MATERIALIZED", "stored": "5"}],
  "verdict": "t",
  "verdict_code": 0,
  "partition_id": "all"
}`

func TestDecodeRowDefaultOverride(t *testing.T) {
	r, err := decodeRow([]byte(`{"outcome":"accepted","code":0,"cols":[
		{"name":"a","null":false,"src":"default_override","stored":"5"},
		{"name":"b","null":false,"src":"default_deferred","stored":""}]}`))
	if err != nil {
		t.Fatal(err)
	}
	if v := r.Columns[0]; v.Source != SourceDefaultOverride || !v.IsStored || v.Text != "5" {
		t.Errorf("default_override entry = %+v, want stored with text 5", v)
	}
	if r.Columns[1].IsStored {
		t.Errorf("default_deferred read as stored")
	}
	if len(r.Values) != 1 || r.Values[0].Column != "a" {
		t.Errorf("Values = %+v, want only the override cell", r.Values)
	}
}

func TestDecodeRow(t *testing.T) {
	r, err := decodeRow([]byte(rowDoc))
	if err != nil {
		t.Fatal(err)
	}
	if r.Outcome != Accepted {
		t.Errorf("Outcome = %q", r.Outcome)
	}
	if len(r.Columns) != 5 {
		t.Fatalf("Columns = %d, want 5", len(r.Columns))
	}
	// A name is bytes whichever way it arrives: base64 raw bytes, and NUL.
	if got := r.Columns[1].Column; got != "\xff\x00" {
		t.Errorf("name_b64 = %q, want the decoded raw bytes", got)
	}
	if got := r.Columns[4].Column; got != "a\x00b" {
		t.Errorf("name with NUL = %q", got)
	}
	if got := r.Columns[4].Text; got != "\xff\x01" {
		t.Errorf("stored_b64 = %q", got)
	}
	// Values is the subset whose is_stored is true, in order: ephemeral_input
	// is the one entry that is not.
	if len(r.Values) != 4 {
		t.Fatalf("Values = %d, want 4 (every entry but ephemeral_input)", len(r.Values))
	}
	for _, v := range r.Values {
		if v.Source == SourceEphemeralInput {
			t.Errorf("Values holds an unstored entry: %+v", v)
		}
	}
	if !r.Columns[1].IsStored || r.Columns[1].Source != SourceDefaultGenerated || !r.Columns[1].Null {
		t.Errorf("default_generated entry = %+v, want stored and null", r.Columns[1])
	}
	if r.Columns[2].IsStored {
		t.Errorf("ephemeral_input read as stored")
	}
	if v := r.Columns[3]; v.Value == nil || *v.Value != "\xff\x00\x80" || v.Text != "\xff\x00\x80" {
		t.Errorf("a String value carries its raw bytes beside the rendering: %+v", v)
	}
	if r.Columns[0].Value != nil {
		t.Errorf("an entry with no value_b64 has no Value: %+v", r.Columns[0])
	}
	if len(r.Transformed) != 3 {
		t.Fatalf("Transformed = %d", len(r.Transformed))
	}
	if tr := r.Transformed[0]; tr.Reason != ReasonOverflowWrap || !tr.Lossy || tr.Row != 0 {
		t.Errorf("transform 0 = %+v", tr)
	}
	if tr := r.Transformed[1]; tr.Reason != ReasonReformat || tr.Lossy || tr.Column != "\xff" || tr.Row != 2 {
		t.Errorf("transform 1 = %+v, want a lossless reformat on a raw-byte column", tr)
	}
	// A reason the table does not list keeps its spelling and takes the
	// fallback's lossy fact (value_changed is lossy).
	if tr := r.Transformed[2]; tr.Reason != "a_reason_nobody_listed" || !tr.Lossy {
		t.Errorf("transform 2 = %+v, want the fallback's lossy fact", tr)
	}
	if len(r.UnknownFields) != 2 || r.UnknownFields[0] != "u1" || r.UnknownFields[1] != "\xfe\xff" {
		t.Errorf("UnknownFields = %q", r.UnknownFields)
	}
	if len(r.Computed) != 1 || r.Computed[0].Text != "5" {
		t.Errorf("Computed = %+v", r.Computed)
	}
	if r.Verdict == nil || *r.Verdict != VerdictTrue || !r.Verdict.Answered() {
		t.Errorf("Verdict = %v", r.Verdict)
	}
	if r.PartitionID == nil || *r.PartitionID != "all" {
		t.Errorf("PartitionID = %v", r.PartitionID)
	}
	if r.InputSpan == nil || r.InputSpan.Len != 12 {
		t.Errorf("InputSpan = %v", r.InputSpan)
	}
}

func TestDecodeRowAbsentIsDefault(t *testing.T) {
	r, err := decodeRow([]byte(`{"outcome": "rejected", "code": 53, "err": "boom", "future_field": [1,2]}`))
	if err != nil {
		t.Fatal(err)
	}
	if r.Outcome != Rejected || r.ErrCode != 53 || r.ErrMsg != "boom" {
		t.Errorf("row = %+v", r)
	}
	if r.Verdict != nil || r.PartitionID != nil || r.InputSpan != nil {
		t.Errorf("an absent optional is nil, got %+v", r)
	}
}

func TestDecodeRowRefusals(t *testing.T) {
	cases := map[string]string{
		"unknown field as a bare string": `{"unknown_fields": ["u"]}`,
		"duplicate key":                  `{"outcome": "accepted", "outcome": "rejected"}`,
		"duplicate key, nested":          `{"cols": [{"name": "a", "name": "b", "src": "input"}]}`,
		"name both ways":                 `{"cols": [{"name": "a", "name_b64": "YQ==", "src": "input"}]}`,
		"name neither way":               `{"cols": [{"src": "input"}]}`,
		"name, bad base64":               `{"cols": [{"name_b64": "!!", "src": "input"}]}`,
		"wrong type":                     `{"code": "7x"}`,
		"cols not an array":              `{"cols": {"name": "a"}}`,
		"source absent":                  `{"cols": [{"name": "a"}]}`,
		"not an object":                  `[1]`,
		"not JSON":                       `{`,
		"trailing data":                  `{} {}`,
		"stored both ways":               `{"cols": [{"name": "a", "src": "input", "stored": "1", "stored_b64": "MQ=="}]}`,
	}
	for name, doc := range cases {
		_, err := decodeRow([]byte(doc))
		var ie *InternalError
		if !errors.As(err, &ie) {
			t.Errorf("%s: err = %v, want an *InternalError", name, err)
			continue
		}
		if !strings.Contains(ie.Error(), "row") {
			t.Errorf("%s: the message does not name the document: %v", name, ie)
		}
	}
}

func TestDecodeBatch(t *testing.T) {
	doc := `{
	  "outcome": "accepted_poisoned", "code": 0, "err": "",
	  "rows_read": 2, "rows_skipped": 1,
	  "rows": [{"outcome": "accepted", "input_span": {"off": 0, "len": 3}}, {"outcome": "skipped", "input_span": {"off": 3, "len": 4}, "err": "bad"}],
	  "transformed": [{"column": "a", "input": "1", "stored": "2", "reason": "date_clamp", "row": 1}],
	  "engine_rows": [[{"name":"a","stored":"1","null":false},{"name_b64":"/w==","stored_b64":"/wA=","value_b64":"/wA=","null":false},{"name":"n","null":true}]],
	  "row_spans": [{"off": 0, "len": 5}],
	  "export_declined": "",
	  "rows_passed": 1, "rows_cut": 0,
	  "partition_count": 4,
	  "unconsumed": [{"off": 9, "len": 2}],
	  "framing": {"bom_skipped": null, "container": null, "header": null}
	}`
	b, err := decodeBatch([]byte(doc), []byte("payload"))
	if err != nil {
		t.Fatal(err)
	}
	if b.Outcome != AcceptedPoisoned || b.RowsRead != 2 || b.RowsSkipped != 1 || len(b.Rows) != 2 {
		t.Errorf("batch = %+v", b)
	}
	if b.Rows[1].Outcome != Skipped || b.Rows[1].ErrMsg != "bad" {
		t.Errorf("row 1 = %+v", b.Rows[1])
	}
	if string(b.Payload) != "payload" || len(b.Spans) != 1 || b.Spans[0].Len != 5 {
		t.Errorf("payload/spans = %q %v", b.Payload, b.Spans)
	}
	if len(b.Transformed) != 1 || b.Transformed[0].Reason != ReasonDateClamp || b.Transformed[0].Row != 1 {
		t.Errorf("Transformed = %+v: the library's flat list, not stamped here", b.Transformed)
	}
	if len(b.EngineRows) != 1 || len(b.EngineRows[0]) != 3 {
		t.Fatalf("EngineRows = %+v: each engine row is a list of cells", b.EngineRows)
	}
	if c := b.EngineRows[0][1]; c.Column != "\xff" || c.Text != "\xff\x00" || c.Value == nil || *c.Value != "\xff\x00" || c.Null {
		t.Errorf("cell 1 = %+v", c)
	}
	if c := b.EngineRows[0][2]; !c.Null || c.Value != nil {
		t.Errorf("cell 2 = %+v", c)
	}
	if b.PartitionCount == nil || *b.PartitionCount != 4 {
		t.Errorf("PartitionCount = %v", b.PartitionCount)
	}
	if len(b.Unconsumed) != 1 || b.Unconsumed[0].Off != 9 {
		t.Errorf("Unconsumed = %v", b.Unconsumed)
	}
	// Unknown is never false and never empty.
	if b.Framing == nil || b.Framing.BomSkipped != nil || b.Framing.Header != nil || b.Framing.Container != "" {
		t.Errorf("Framing = %+v, want BomSkipped and Header nil (unknown)", b.Framing)
	}
}

// batchSettingsDoc is a batch naming its own unsupported_settings (public issue
// #544). It has no unknown member, so the fast decoder answers it too
// (decode_equivalence_test.go compares the two on it).
const batchSettingsDoc = `{
  "outcome": "accepted",
  "unsupported_settings": [{"name": "session_timezone"}, {"name_b64": "/w=="}]
}`

// ABI v2's batch unsupported_settings (public issue #544): the call's own
// declined settings, as bytes; absent, null and empty name none.
func TestDecodeBatchUnsupportedSettings(t *testing.T) {
	b, err := decodeBatch([]byte(batchSettingsDoc), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(b.UnsupportedSettings) != 2 || b.UnsupportedSettings[0] != "session_timezone" || b.UnsupportedSettings[1] != "\xff" {
		t.Errorf("UnsupportedSettings = %q, want the call's own declined settings as bytes", b.UnsupportedSettings)
	}
	for _, doc := range []string{`{"outcome":"accepted"}`, `{"outcome":"accepted","unsupported_settings":null}`} {
		b, err = decodeBatch([]byte(doc), nil)
		if err != nil || b.UnsupportedSettings != nil {
			t.Errorf("%s: UnsupportedSettings = %#v, %v; want nil", doc, b.UnsupportedSettings, err)
		}
	}
	b, err = decodeBatch([]byte(`{"outcome":"accepted","unsupported_settings":[]}`), nil)
	if err != nil || len(b.UnsupportedSettings) != 0 {
		t.Errorf("empty list = %+v, %v", b, err)
	}
	_, err = decodeBatch([]byte(`{"unsupported_settings":["session_timezone"]}`), nil)
	var ie *InternalError
	if !errors.As(err, &ie) {
		t.Errorf("a bare string: err = %v, want an *InternalError", err)
	}
}

func TestDecodeBatchFramingKnown(t *testing.T) {
	doc := `{"outcome":"accepted","rows":[],"unconsumed":[],"framing":{"bom_skipped":false,"container":"array","header":{"consumed":true,"lines":1,"names":[{"name":"a"},{"name_b64":"/w=="}]}}}`
	b, err := decodeBatch([]byte(doc), nil)
	if err != nil {
		t.Fatal(err)
	}
	f := b.Framing
	if f == nil || f.BomSkipped == nil || *f.BomSkipped || f.Container != "array" || f.Header == nil {
		t.Fatalf("Framing = %+v", f)
	}
	if !f.Header.Consumed || f.Header.Lines != 1 || len(f.Header.Names) != 2 || f.Header.Names[1] != "\xff" {
		t.Errorf("Header = %+v", f.Header)
	}
	if b.Payload != nil {
		t.Errorf("an absent export buffer is nil, got %v", b.Payload)
	}
	b, err = decodeBatch([]byte(`{"outcome":"accepted"}`), []byte{})
	if err != nil || b.Payload == nil || len(b.Payload) != 0 {
		t.Errorf("an empty export buffer is non-nil and empty: %v %v", b.Payload, err)
	}
}

func TestDecodeBatchBigIntegerAsString(t *testing.T) {
	b, err := decodeBatch([]byte(`{"outcome":"accepted","rows_read":"18446744073709551615"}`), nil)
	if err != nil || b.RowsRead != 18446744073709551615 {
		t.Errorf("RowsRead = %d, %v", b.RowsRead, err)
	}
}

// ABI v2 rule r3: an unlisted outcome or verdict is kept as its unknown(n),
// never replaced by its fallback, and the fallback's fail-closed reading
// stays: an unknown outcome is never accepted, an unknown verdict never
// answered.
func TestUnknownOutcomesAreKeptAndFailClosed(t *testing.T) {
	b, err := decodeBatch([]byte(`{"outcome":"something_new"}`), nil)
	if err != nil || b.Outcome != "something_new" || b.Outcome.Known() || b.Outcome == Accepted {
		t.Errorf("an unknown batch outcome = %q, %v, want it kept as unknown(n)", b.Outcome, err)
	}
	f, err := decodeFilterResult([]byte(`{"outcome":"something_new","verdicts":"tfedx"}`))
	if err != nil || f.Outcome != "something_new" || f.Outcome.Known() || f.Outcome == FilterOK {
		t.Errorf("an unknown filter outcome = %q, %v", f.Outcome, err)
	}
	if len(f.Verdicts) != 5 || f.Verdicts[4] != "x" || f.Verdicts[4].Known() {
		t.Errorf("Verdicts = %q: an unknown verdict is kept as unknown(n)", f.Verdicts)
	}
	want := []bool{true, true, false, false, false}
	for i, v := range f.Verdicts {
		if v.Answered() != want[i] {
			t.Errorf("verdict %d (%q).Answered() = %v", i, v, v.Answered())
		}
	}
}

func TestDecodeNameLists(t *testing.T) {
	f, err := decodeFilterResult([]byte(`{"outcome":"ok","unsupported_settings":[{"name":"a"},{"name_b64":"/w=="}],"errors":[{"row":0,"code":1,"err_b64":"/w=="}]}`))
	if err != nil || len(f.UnsupportedSettings) != 2 || f.UnsupportedSettings[1] != "\xff" || f.Errors[0].Msg != "\xff" {
		t.Errorf("%+v, %v", f, err)
	}
	for _, bad := range []string{`{"unsupported_settings":[{"name":"a","name_b64":"YQ=="}]}`, `{"unsupported_settings":[{}]}`} {
		if _, err := decodeFilterResult([]byte(bad)); err == nil {
			t.Errorf("%s: both forms or neither is an InternalError", bad)
		}
	}
}

func TestDecodeFilterResult(t *testing.T) {
	f, err := decodeFilterResult([]byte(`{"outcome":"ok","rows_read":3,"verdicts":"tfe","errors":[{"row":2,"code":53,"err":"x"}],"unsupported_settings":[{"name":"s"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	if f.Outcome != FilterOK || f.RowsRead != 3 || len(f.Verdicts) != 3 || len(f.Errors) != 1 || f.Errors[0].Code != 53 || f.Errors[0].Msg != "x" {
		t.Errorf("filter result = %+v", f)
	}
}

func TestDecodeSchemaDescriptionAndDiscovery(t *testing.T) {
	d, err := decodeSchemaDescription([]byte(`{"columns":[{"name":"a","type":"UInt8","default_kind":"DEFAULT","default_expression":"1"},{"name_b64":"/w==","type":"String","default_kind":""}]}`))
	if err != nil {
		t.Fatal(err)
	}
	if len(d.Columns) != 2 || d.Columns[0].DefaultKind != KindDefault || d.Columns[0].DefaultExpr != "1" ||
		d.Columns[1].Name != "\xff" || d.Columns[1].DefaultKind != KindNone {
		t.Errorf("description = %+v", d)
	}
	// ABI v2 rule r3: a default_kind the description does not list is its
	// unknown(n), kept for that column, and never fails the document.
	if u, err := decodeSchemaDescription([]byte(`{"columns":[{"name":"a","default_kind":"BOGUS"},{"name":"b","default_kind":"ALIAS"}]}`)); err != nil ||
		len(u.Columns) != 2 || u.Columns[0].DefaultKind != "BOGUS" || u.Columns[0].DefaultKind.Known() ||
		u.Columns[1].DefaultKind != KindAlias {
		t.Errorf("an unlisted default_kind = %+v, %v: want it kept as unknown(n), the next column decoded", u, err)
	}
	dc, err := decodeDiscovery([]byte(`{"columns":[{"name":"a","declaration":"` + "`a` UInt8" + `"}]}`))
	if err != nil || len(dc.Columns) != 1 || dc.Columns[0].Declaration != "`a` UInt8" {
		t.Errorf("discovery = %+v, %v", dc, err)
	}
}

func TestDecodeErrorCodesAndLiveHandles(t *testing.T) {
	tab, err := decodeErrorCodes([]byte(`[{"code":0,"name":"OK"},{"code":53,"name":"TYPE_MISMATCH"}]`))
	if err != nil {
		t.Fatal(err)
	}
	if n, ok := tab.Name(53); !ok || n != "TYPE_MISMATCH" {
		t.Errorf("Name(53) = %q, %v", n, ok)
	}
	if c, ok := tab.Code("OK"); !ok || c != 0 {
		t.Errorf("Code(OK) = %d, %v", c, ok)
	}
	if _, ok := tab.Name(999); ok {
		t.Error("an unknown code is absent, never synthesized")
	}
	if _, ok := tab.Code("ok"); ok {
		t.Error("names match exactly")
	}
	if len(tab.All()) != 2 {
		t.Errorf("All = %v", tab.All())
	}
	if _, err := decodeErrorCodes([]byte(`{"code":1}`)); err == nil {
		t.Error("an error-code table is an array")
	}
	h, err := decodeLiveHandles([]byte(`{"chs_schema":2,"chs_filter":0}`))
	if err != nil || h["chs_schema"] != 2 || h["chs_filter"] != 0 {
		t.Errorf("live handles = %v, %v", h, err)
	}
}

func TestDecodeBuildInfo(t *testing.T) {
	raw := `{"schema":1,"abi":1,"abi_fingerprint":"sha256:00","clickhouse_version":"26.8.1.2","channel":"lts","clickhouse_minor":"26.8","clickhouse_commit":"c","core_commit":"d","build":"b","inputs_sha256":"i","os":"linux","arch":"amd64","toolchain":{"cc":"clang"},"capabilities":{"input_formats":["CSV"],"export_formats":["CSV"],"doc_flags":["values"],"features":["default_generators"]}}`
	bi, err := decodeBuildInfo([]byte(raw))
	if err != nil {
		t.Fatal(err)
	}
	if bi.ClickHouseVersion != "26.8.1.2" || bi.ClickHouseMinor != "26.8" || bi.Channel != "lts" || bi.ABI != 1 ||
		bi.Toolchain["cc"] != "clang" || len(bi.Capabilities.Features) != 1 || string(bi.Raw) != raw {
		t.Errorf("build info = %+v", bi)
	}
}

// A declined export's payload is absent, decided from the document's
// export_declined and never from the buffer: the library returns a NULL
// out_export for a declined export (builds up to 20261011.105019 returned a
// non-NULL zero-length buffer), and an accepted zero-row export is present and
// empty. Both decoders agree.
func TestDeclinedExportPayloadIsAbsent(t *testing.T) {
	decoders := map[string]func([]byte, []byte) (BatchResult, error){
		"decodeBatch":        decodeBatch,
		"decodeBatchGeneric": decodeBatchGeneric,
	}
	for name, decode := range decoders {
		t.Run(name, func(t *testing.T) {
			empty := []byte{} // the non-NULL, zero-length buffer
			for _, doc := range []string{
				`{"outcome":"rejected","row_spans":[{"off":0,"len":1}],"export_declined":"only accepted batches export"}`,
				`{"outcome":"rejected","export_declined_b64":"/w=="}`,
			} {
				b, err := decode([]byte(doc), empty)
				if err != nil {
					t.Fatal(err)
				}
				if b.Payload != nil || b.Spans != nil || b.ExportDeclined == "" {
					t.Errorf("declined: Payload nil = %v, Spans = %v, ExportDeclined = %q", b.Payload == nil, b.Spans, b.ExportDeclined)
				}
				// Even a non-empty buffer: the document decides.
				if b, _ = decode([]byte(doc), []byte("x")); b.Payload != nil {
					t.Errorf("declined with a non-empty buffer: Payload = %q", b.Payload)
				}
			}
			b, err := decode([]byte(`{"outcome":"accepted","row_spans":[],"export_declined":""}`), empty)
			if err != nil {
				t.Fatal(err)
			}
			if b.Payload == nil || len(b.Payload) != 0 || b.Spans == nil || b.ExportDeclined != "" {
				t.Errorf("accepted zero-row: Payload nil = %v, len = %d, Spans nil = %v", b.Payload == nil, len(b.Payload), b.Spans == nil)
			}
			if b, _ = decode([]byte(`{"outcome":"accepted"}`), nil); b.Payload != nil {
				t.Errorf("no export asked for: Payload = %q, want nil", b.Payload)
			}
		})
	}
}

// Spec batch 2: a refusal or decline names its code (CodeDeclined is -2), its
// catalog id and where it sits; a batch fast path and the generic reader agree.
func TestDecodeBatchRefusalMembers(t *testing.T) {
	doc := `{"outcome":"unsupported","code":-2,"reason":"preview-batch-zone-mismatch","refused_at":"body_read","refused_row":3,"rows_read":0,"rows":[]}`
	for name, dec := range map[string]func([]byte, []byte) (BatchResult, error){"production": decodeBatch, "generic": decodeBatchGeneric} {
		b, err := dec([]byte(doc), nil)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if b.ErrCode != CodeDeclined || b.Reason != "preview-batch-zone-mismatch" || b.RefusedAt != RefusedAtBodyRead || !b.RefusedAt.Known() ||
			b.RefusedRow == nil || *b.RefusedRow != 3 {
			t.Errorf("%s: batch = %+v", name, b)
		}
		b, err = dec([]byte(`{"outcome":"accepted","code":0,"rows_read":1}`), nil)
		if err != nil || b.Reason != "" || b.RefusedAt != "" || b.RefusedRow != nil {
			t.Errorf("%s: an accepted batch carries no refusal members: %+v, %v", name, b, err)
		}
		// An unlisted site is its unknown(n): kept, never a failure (r3).
		b, err = dec([]byte(`{"outcome":"rejected","refused_at":"a_site_nobody_listed"}`), nil)
		if err != nil || b.RefusedAt != "a_site_nobody_listed" || b.RefusedAt.Known() {
			t.Errorf("%s: unlisted site = %+v, %v", name, b.RefusedAt, err)
		}
	}
}

func TestDecodeBatchExportMembers(t *testing.T) {
	doc := `{"outcome":"accepted","rows_read":3,"row_spans":[{"off":0,"len":5},null,{"off":5,"len":6}],"export_columns":[{"name":"a"},{"name_b64":"/w=="}]}`
	for name, dec := range map[string]func([]byte, []byte) (BatchResult, error){"production": decodeBatch, "generic": decodeBatchGeneric} {
		b, err := dec([]byte(doc), []byte("0123456789a"))
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if len(b.Spans) != 3 || b.Spans[0] == nil || b.Spans[1] != nil || b.Spans[2] == nil || b.Spans[2].Off != 5 || b.Spans[2].Len != 6 {
			t.Errorf("%s: spans = %v: a row not exported is a nil entry, aligned with Rows", name, b.Spans)
		}
		if len(b.ExportColumns) != 2 || b.ExportColumns[0] != "a" || b.ExportColumns[1] != "\xff" {
			t.Errorf("%s: export_columns = %q", name, b.ExportColumns)
		}
		d, err := dec([]byte(`{"outcome":"unsupported","export_declined":"nope","export_declined_reason":"export-batch-not-accepted","row_spans":[null]}`), []byte("x"))
		if err != nil || d.ExportDeclined != "nope" || d.ExportDeclinedReason != "export-batch-not-accepted" || d.Payload != nil || d.Spans != nil || d.ExportColumns != nil {
			t.Errorf("%s: declined export = %+v, %v", name, d, err)
		}
	}
}

func TestDecodeRowRefusalMembers(t *testing.T) {
	r, err := decodeRow([]byte(`{"outcome":"unsupported","code":-2,"reason":"drawn-value","refused_at":"row","refused_row":0,"verdict":"d","verdict_code":-2,"verdict_reason":"defer-defaults-reader"}`))
	if err != nil {
		t.Fatal(err)
	}
	if r.ErrCode != CodeDeclined || r.Reason != "drawn-value" || r.RefusedAt != RefusedAtRow || r.RefusedRow == nil || *r.RefusedRow != 0 ||
		r.Verdict == nil || *r.Verdict != VerdictDecline || r.VerdictCode != CodeDeclined || r.VerdictReason != "defer-defaults-reader" {
		t.Errorf("row = %+v", r)
	}
}

func TestDecodeFilterResultRefusalMembers(t *testing.T) {
	f, err := decodeFilterResult([]byte(`{"outcome":"unsupported","code":-2,"reason":"filter-zone","refused_at":"call","rows_read":0,"verdicts":"","errors":[{"row":0,"code":-2,"reason":"drawn-value","err":"x"}],"unsupported_settings":[]}`))
	if err != nil {
		t.Fatal(err)
	}
	if f.ErrCode != CodeDeclined || f.Reason != "filter-zone" || f.RefusedAt != RefusedAtCall || f.RefusedRow != nil ||
		len(f.Errors) != 1 || f.Errors[0].Code != CodeDeclined || f.Errors[0].Reason != "drawn-value" {
		t.Errorf("filter result = %+v", f)
	}
}

func TestDecodeSchemaDescriptionBatch2(t *testing.T) {
	d, err := decodeSchemaDescription([]byte(`{"columns":[
	  {"name":"a","type":"Int32","default_kind":"MATERIALIZED","default_support":"deferred","default_support_reason":"r-x"},
	  {"name":"b","type":"Int32","default_kind":"DEFAULT","default_support":"a_support_nobody_listed"}],
	  "filter_declined_settings":[],"posture":"load",
	  "server":{"timezone":"UTC","settings":{"s":"v","t":{"b64":"/w=="}}}}`))
	if err != nil {
		t.Fatal(err)
	}
	if d.Posture != PostureLoad || len(d.Columns) != 2 {
		t.Fatalf("description = %+v", d)
	}
	if c := d.Columns[0]; c.DefaultSupport != DefaultSupportDeferred || c.DefaultSupportReason != "r-x" {
		t.Errorf("column 0 = %+v", c)
	}
	if c := d.Columns[1]; c.DefaultSupport != "a_support_nobody_listed" || c.DefaultSupport.Known() {
		t.Errorf("column 1 = %+v: an unlisted support is its unknown(n)", c)
	}
	if d.Server == nil || d.Server.Settings["s"] != "v" || d.Server.Settings["t"] != "\xff" {
		t.Errorf("server = %+v: a settings value in the b64 form is its bytes", d.Server)
	}
	// Absent members: a create-posture schema, and a build that reports no default_support.
	d, err = decodeSchemaDescription([]byte(`{"columns":[{"name":"a","type":"Int32","default_kind":""}],"filter_declined_settings":[]}`))
	if err != nil || d.Posture != "" || d.Columns[0].DefaultSupport != "" {
		t.Errorf("absent members = %+v, %v", d, err)
	}
	// A b64 settings value that is not the one-member object form is an InternalError.
	_, err = decodeSchemaDescription([]byte(`{"columns":[],"server":{"settings":{"t":{"b64":"/w==","x":1}}}}`))
	var ie *InternalError
	if !errors.As(err, &ie) {
		t.Errorf("a malformed b64 value = %v, want an *InternalError", err)
	}
}

// TestAnEntryThatIsNotStoredShowsNoValue: both shapes a library writes for a
// source that is not stored, through both readers, show no value, no NULL and
// no Computed entry; and is_stored in the document is the fact of its src.
func TestAnEntryThatIsNotStoredShowsNoValue(t *testing.T) {
	facts := map[Source]bool{
		SourceInput: true, SourceDefault: true, SourceDefaultSubstituted: true, SourceInputSubstituted: true, SourceDefaultGenerated: true,
		SourceAbsent: true, SourceMaterializedInput: true, SourceDefaultOverride: true,
		SourceSkipped: false, SourceEphemeralInput: false, SourceDefaultExprUnsupported: false,
		SourceDefaultVolatileUnresolved: false, SourceDefaultPending: false, SourceDefaultDeferred: false,
		SourceMaterializedDeferred: false,
	}
	shapes := map[string]string{
		"no stored, null false":  `"null":false`,
		"stored null, null true": `"stored":"null","value_b64":"bnVsbA==","null":true`,
	}
	for src, stored := range facts {
		for shape, members := range shapes {
			row := fmt.Sprintf(`{"outcome":"accepted","code":0,"computed":[],"cols":[{"name":"id","src":%q,"is_stored":%v,%s}]}`, src, stored, members)
			single, err := decodeRow([]byte(row))
			if err != nil {
				t.Fatal(err)
			}
			doc := []byte(`{"outcome":"accepted","code":0,"rows_read":1,"rows_skipped":0,"rows":[` + row + `]}`)
			fast, ok := decodeBatchFast(doc, nil)
			if !ok {
				t.Fatalf("%s, %s: the fast reader declined the document", src, shape)
			}
			slow, err := decodeBatchGeneric(doc, nil)
			if err != nil {
				t.Fatal(err)
			}
			for reader, r := range map[string]RowResult{"row": single, "fast": fast.Rows[0], "generic": slow.Rows[0]} {
				v := r.Columns[0]
				if v.IsStored != stored || (len(r.Values) == 1) != stored {
					t.Errorf("%s, %s, %s: IsStored = %v with %d Values, the document says %v", src, shape, reader, v.IsStored, len(r.Values), stored)
				}
				if !stored && (v.Text != "" || v.Value != nil || v.Null || len(r.Computed) != 0) {
					t.Errorf("%s, %s, %s: %+v, want no value and no NULL", src, shape, reader, v)
				}
				if stored && v.Null != (shape == "stored null, null true") {
					t.Errorf("%s, %s, %s: Null = %v", src, shape, reader, v.Null)
				}
			}
		}
	}
}

// TestAnAbsentCountStaysAbsent: a batch and an insert with an undecided row
// carry no partition_count, no engine_rows and no partition_id, and each reads
// as nil, never as 0 or empty; a count of 0 reads as 0.
func TestAnAbsentCountStaysAbsent(t *testing.T) {
	batch := []byte(`{"outcome":"accepted","code":0,"rows_read":1,"rows_skipped":0,"rows_passed":0,"rows_cut":1,
	"rows":[{"outcome":"accepted","code":0,"verdict":"d","verdict_code":-2,"verdict_reason":"filter-clock-read"}]}`)
	fast, ok := decodeBatchFast(batch, nil)
	if !ok {
		t.Fatal("the fast reader declined the document")
	}
	slow, err := decodeBatchGeneric(batch, nil)
	if err != nil {
		t.Fatal(err)
	}
	for name, b := range map[string]BatchResult{"fast": fast, "generic": slow} {
		if b.PartitionCount != nil || b.EngineRows != nil || b.Rows[0].PartitionID != nil {
			t.Errorf("%s: PartitionCount %v, EngineRows %v, PartitionID %v, want nil for each", name, b.PartitionCount, b.EngineRows, b.Rows[0].PartitionID)
		}
	}
	const insert = `{"outcome":%q,"code":0,"rows_read":1,"rows_skipped":0,"rows_undecided":1%s}`
	ins, err := decodeInsertResult([]byte(fmt.Sprintf(insert, "accepted", "")), nil)
	if err != nil || ins.PartitionCount != nil {
		t.Errorf("insert, absent: PartitionCount = %v, %v, want nil", ins.PartitionCount, err)
	}
	ins, err = decodeInsertResult([]byte(fmt.Sprintf(insert, "rejected", `,"partition_count":0`)), nil)
	if err != nil || ins.PartitionCount == nil || *ins.PartitionCount != 0 {
		t.Errorf("insert, 0: PartitionCount = %v, %v, want 0", ins.PartitionCount, err)
	}
}
