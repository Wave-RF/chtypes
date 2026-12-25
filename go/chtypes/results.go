package chtypes

// results.go — the result types (bindings-v1.md section 5). Every field is a
// field of the document the library returned, or the bytes of an output
// buffer; a decoder adds no field, computes no field and drops none it was
// asked to expose. A Go string is a byte string, so every name, rendering and
// message here is built from copied bytes and may hold NUL or invalid UTF-8.

// Span is a byte range: {off, len}.
type Span struct {
	Off uint64
	Len uint64
}

// Value is one entry of a row's columns.
type Value struct {
	// Column is the column's name, from name or name_b64.
	Column string
	// Text is ClickHouse's own rendering of the stored value, from stored.
	Text string
	// Value is the raw bytes of a scalar String or FixedString value, from
	// value_b64, as a byte string (bindings-v1.md section 3); nil otherwise
	// (absent for NULL and for a value nested in another type, a recorded 1.0
	// gap), so an absent value differs from an empty one. Text is always the
	// rendering.
	Value *string
	// Null is the library's own verdict, poison included.
	Null bool
	// Source is where the value came from, from src.
	Source Source
	// IsStored is the description's is_stored fact for Source.
	IsStored bool
	// NullInput is whether the input field was the format's NULL literal (a
	// JSON null, a TSV \N), from null_input; false when the document carries
	// none. It is a fact about the input, where Null is one about the stored
	// value: the two differ where a NULL literal is read into a column that
	// is not Nullable.
	NullInput bool
	// Poison is whether the stored value is one the server cannot read back
	// (the batch is then accepted_poisoned and exports nothing), from poison;
	// false when the document carries none.
	Poison bool
	// DupDropped is whether the reader dropped a duplicate key for this
	// column, from dup_dropped; false when the document carries none. At
	// default settings a repeated top-level JSONEachRow key that arrives after
	// every column has been read is skipped: the first value is stored,
	// DupDropped is true, and a duplicate_key_dropped transform is reported. A
	// repeat while a column is still unread is refused with 117, and a
	// repeated key inside a Map value keeps both keys.
	DupDropped bool
}

// Transform is one silent change the library reports.
type Transform struct {
	Column string
	Input  string
	Stored string
	// Reason is a transform_reason value, and Lossy the description's own
	// lossy fact for it.
	Reason Reason
	Lossy  bool
	// Row is the row's index in the body, 0 in a single-row result.
	Row int
}

// Computed is a value the server computes for a column, such as a
// MATERIALIZED one.
type Computed struct {
	Column string
	Kind   string
	Text   string
	// Value is the raw bytes, as Value.Value.
	Value *string
}

// EngineCell is one cell of a stored row after the engine's insert-time merge.
type EngineCell struct {
	Column string
	Text   string
	Null   bool
	// Value is the raw bytes, as Value.Value.
	Value *string
}

// AtMergeEntry is one thing an OPTIMIZE TABLE ... FINAL of the part the INSERT
// writes would do to one of its rows, at the call's clock instant: an entry of
// the batch's at_merge list. EngineRows stays exactly what the INSERT writer
// produces, so the two never contradict each other.
type AtMergeEntry struct {
	// PartRow indexes EngineRows: the part's row, not the input body's (the
	// document's part_row).
	PartRow int
	// Reason is a merge_reason value. One the description does not list is its
	// unknown(n), kept as it came (rule r3).
	Reason MergeReason
	// Column is the column a MergeTTLColumnReset resets, from column or
	// column_b64; nil when the entry names none.
	Column *string
	// Stored is the column's value after the reset, from stored or stored_b64:
	// nil when the document carries none, which it omits when the column's
	// DEFAULT reads the clock or a generator and the value is decided at the
	// merge.
	Stored *string
	// InputRows is the input rows, each by its index in the body, that formed
	// the part's row; nil when the document carries none.
	InputRows []int
}

// RowResult is one row's verdict and, as the flags ask, its columns.
type RowResult struct {
	// Outcome is final: the library applies every promotion.
	Outcome Outcome
	// ErrCode is the document's code: ClickHouse's own error code, 0 only on a
	// success, and CodeDeclined (-2) where this build declined the row.
	ErrCode int32
	ErrMsg  string
	// Reason is the decline's catalog id (spec/abi-v2/declines/declines.json),
	// from reason; "" when the document carries none, which it does exactly where
	// ErrCode is CodeDeclined. Key on it, never on ErrMsg.
	Reason string
	// RefusedAt is where a single-row result's refusal sits, from refused_at: ""
	// for an accepted or skipped row. The rows of a batch carry neither this nor
	// RefusedRow: the batch's own say where.
	RefusedAt RefusalSite
	// RefusedRow is the row index of a RefusedAtRow refusal, from refused_row; nil
	// when the document carries none.
	RefusedRow *uint64
	// Columns is every entry of cols, in document order; Values is the subset
	// whose IsStored is true.
	Columns       []Value
	Values        []Value
	Transformed   []Transform
	UnknownFields []string
	Computed      []Computed
	// Verdict is present only with an attached filter.
	Verdict     *Verdict
	VerdictCode int32
	// VerdictReason is the catalog id of a declined verdict (VerdictCode is
	// CodeDeclined), from verdict_reason; "" when the document carries none.
	VerdictReason string
	VerdictErr    string
	// PartitionID is nil when the document carries none; it is bytes.
	PartitionID *string
	// InputSpan is the bytes the reader consumed for this record.
	InputSpan *Span
}

// Header is the header lines the reader consumed.
type Header struct {
	Consumed bool
	Lines    int
	Names    []string
}

// Framing is what the reader decided about the body's framing. Unknown is
// never false and never empty: BomSkipped and Header are nil when the vendored
// reader does not expose the fact (the document's JSON null).
type Framing struct {
	BomSkipped *bool
	// Container is "array", "stream", or "" for none.
	Container string
	Header    *Header
}

// BatchResult is a body's verdict, counts and per-row documents.
type BatchResult struct {
	Outcome Outcome
	// ErrCode is the document's code, as RowResult.ErrCode.
	ErrCode int32
	ErrMsg  string
	// Reason is the catalog id of a declined batch (ErrCode is CodeDeclined),
	// from reason; "" when the document carries none.
	Reason string
	// RefusedAt is where a refusal or decline sits, from refused_at: "" for an
	// accepted batch. A RefusedAtRow one names its row in RefusedRow (below
	// RowsRead); nil otherwise.
	RefusedAt   RefusalSite
	RefusedRow  *uint64
	Rows        []RowResult
	RowsRead    uint64
	RowsSkipped uint64
	// Transformed is every transform in the batch with its Row, as the
	// library lists them.
	Transformed []Transform
	// UnsupportedSettings is the call's own settings the library declined,
	// from the batch's top-level unsupported_settings; nil when it names none.
	UnsupportedSettings []string
	// EngineRows is each stored row after the engine's insert-time merge, a
	// list of cells; nil when the document carries none.
	EngineRows [][]EngineCell
	// AtMerge is what an OPTIMIZE TABLE ... FINAL of the part would do to its
	// rows, at least: a later background merge can remove more as more rows
	// expire. A row both removed and reset lists only MergeTTLDelete. nil when
	// the document carries none (nothing would happen).
	AtMerge []AtMergeEntry
	// Payload is the export buffer: nil when no export was asked for or it was
	// declined (decided from ExportDeclined, never from the buffer: the library
	// returns a NULL out_export for a declined export, and builds up to
	// 20261011.105019 returned a zero-length buffer), non-nil and empty for an
	// accepted batch with zero rows.
	Payload []byte
	// Spans is each row's place in Payload, from row_spans: one entry per
	// Rows entry, index-aligned, nil for a row not exported (a skipped row, or a
	// row a filter cut). The slice itself is nil when absent, and always nil when
	// the export was declined.
	Spans []*Span
	// RowPositions is each row's number in a Native export, from row_positions,
	// where no byte range of Payload holds one row: one entry per Rows entry,
	// index-aligned, the row's index from 0 in the export's one block, and nil for
	// a row not exported (a skipped row, or a row a filter cut). The slice itself
	// is nil when absent (any other format, which has Spans), and always nil when
	// the export was declined.
	RowPositions []*uint64
	// ExportColumns is the export's one column list, in the order every line
	// carries its columns, from export_columns; nil when the document carries
	// none (no export ran).
	ExportColumns []string
	// ExportDeclined names the cause of a declined export, and ExportDeclinedReason
	// its catalog id, from export_declined_reason; both "" when the export ran or
	// none was asked for.
	ExportDeclined       string
	ExportDeclinedReason string
	RowsPassed           uint64
	RowsCut              uint64
	PartitionCount       *uint64
	// Unconsumed is the byte ranges the reader's error recovery skipped. It
	// does not account for every record: a skipped row's InputSpan can cover
	// more than one input record, so verdicts can be fewer than records while
	// this is empty, and an independent record count can be fooled too. A
	// caller that needs every record accounted for declines a body with any
	// skipped row or any Unconsumed range (docs/guides/batches.md).
	Unconsumed []Span
	Framing    *Framing
}

// InsertResult is the result of Schema.Insert (chs_preview_insert): the whole
// body's outcome, its counts and the output's column list, and nothing per
// row. Every member has the meaning the member of the same name has in
// BatchResult. A refusal or decline is a result here, never an error.
type InsertResult struct {
	Outcome Outcome
	// ErrCode and ErrMsg are the document's code and ClickHouse's own message,
	// verbatim ("" when none), as BatchResult's.
	ErrCode int32
	ErrMsg  string
	// Reason is the catalog id of a decline; RefusedAt says where a refusal or
	// decline sits. Both are "" when the document carries none.
	Reason    string
	RefusedAt RefusalSite
	RowsRead  uint64
	// RowsSkipped is the rows the reader skipped.
	RowsSkipped uint64
	// RowsPassed (the t rows, which are the output's rows), RowsCut (the f
	// rows and the d rows) and RowsUndecided (the d rows, counted inside
	// RowsCut) are present exactly when a filter was attached; nil otherwise.
	RowsPassed, RowsCut, RowsUndecided *uint64
	UnsupportedSettings                []string
	Framing                            *Framing
	// PartitionCount is present on a schema with a partition key; nil otherwise.
	PartitionCount *uint64
	// ExportColumns is the output's positional column list: present exactly
	// when an output was asked for and the outcome is accepted.
	ExportColumns []string
	// Output is the output rows in the asked format (non-nil, possibly empty).
	// It exists exactly when Outcome is Accepted and an output format was asked
	// for; it is nil otherwise, decided from the outcome and never from the
	// buffer. A declined output is the whole call's decline (Outcome
	// Unsupported, CodeDeclined, RefusedAt body_step), with no output.
	Output []byte
}

// FilterRowError is one itemized row error of a filter evaluation.
type FilterRowError struct {
	Row  int
	Code int32
	// Reason is the catalog id where Code is CodeDeclined, from reason; "" when
	// the entry carries none.
	Reason string
	Msg    string
}

// FilterResult is a filter evaluation.
type FilterResult struct {
	Outcome FilterOutcome
	// ErrCode is the document's code, as RowResult.ErrCode.
	ErrCode int32
	ErrMsg  string
	// Reason, RefusedAt and RefusedRow are the batch's (see BatchResult): where a
	// refused or declined evaluation sits, and its catalog id.
	Reason              string
	RefusedAt           RefusalSite
	RefusedRow          *uint64
	RowsRead            uint64
	UnsupportedSettings []string
	// Verdicts is one verdict per row. A verdict counts only when Outcome is
	// FilterOK; for any other outcome, treat every verdict as VerdictDecline,
	// whatever the verdict string holds. Under FilterOK, a caller enforcing
	// visibility fails closed on every verdict whose Answered is false.
	Verdicts []Verdict
	Errors   []FilterRowError
}

// Column is one column of a schema's description.
type Column struct {
	Name string
	// Type is the canonical type. It can differ between ClickHouse lines, so a
	// cross-line schema hash is taken over the caller's own statement.
	Type        string
	DefaultKind DefaultKind
	DefaultExpr string
	// DefaultSupport is what this build does with the column's DEFAULT, from
	// default_support (reserved: "" when the build reports none), and
	// DefaultSupportReason the catalog id behind a DefaultSupportDeclined one.
	DefaultSupport       DefaultSupport
	DefaultSupportReason string
	// Reads is the columns the column's expression reads, from reads (reserved:
	// nil when the build reports none).
	Reads []string
}

// SchemaDescription is a schema's columns, in declared order, the settings
// its filters decline, and the server it was compiled on.
type SchemaDescription struct {
	Columns []Column
	// Posture is how the schema's statement was compiled, from posture, which the
	// document carries only for PostureLoad: "" is PostureCreate.
	Posture Posture
	// FilterDeclinedSettings is the settings the schema compiles under that
	// this build's filters do not honor in a WHERE, over every layer known at
	// schema compile (the defaults Setup set, the server profile and the
	// schema's own settings), from filter_declined_settings; empty when it
	// lists none. One entry per name, at the highest layer that sets it,
	// ordered by layer and then by name bytes, as the library wrote it. A
	// schema that lists any is one CompileFilter declines (*UnsupportedError),
	// and a consumer that streams rows refuses such a tenant
	// (spec/abi-v2/where-settings/README.md).
	FilterDeclinedSettings []DeclinedSetting
	// Server is the server the schema was compiled on, from server: nil
	// exactly when it was compiled without one.
	Server *SchemaServer
	// Replicated is the ZooKeeper path and replica name of a Replicated
	// engine on a server, from replicated: nil when the document carries none.
	Replicated *SchemaReplicated
}

// SchemaServer is the server a schema was compiled on, as the library holds
// it. Its strings are the caller's own profile values given back, so they are
// plain text, not data-derived.
type SchemaServer struct {
	// Timezone is the zone the schema's types bind: the profile's, or else the
	// image zone (Setup's), exactly as chs_initialize spelled it.
	Timezone string
	// Settings is the server's settings as the profile gave them (a value that
	// was not UTF-8 comes back as its bytes); the library reports {} (an empty
	// map) when it gave none.
	Settings map[string]string
	// Macros is the server's macro set: nil exactly when the profile carried
	// no macros (unknown), and non-nil, even empty, when it did (the complete
	// set).
	Macros map[string]string
}

// DeclinedSetting is one setting the schema compiles under that this build's
// filters do not honor in a WHERE: an entry of the schema description's
// filter_declined_settings.
type DeclinedSetting struct {
	// Name is the setting's name, from name or name_b64 (a byte string).
	Name string
	// Tier is the tier this build line's WHERE-settings list gives it. One the
	// description does not list is its unknown(n), kept as it came (rule r3).
	Tier DeclinedTier
	// Layer is the settings layer the entry comes from, the highest one that
	// sets the name. One the description does not list is its unknown(n),
	// kept as it came (rule r3).
	Layer DeclinedLayer
}

// SchemaReplicated is what ClickHouse's own TableZnodeInfo resolved for a
// Replicated engine, fully expanded, to compare with the server's own
// system.replicas. Both expand DDL bytes, so both are byte strings.
type SchemaReplicated struct {
	ZooKeeperPath string
	ReplicaName   string
}

// DiscoveredColumn is one column read from a server's system.columns rows.
type DiscoveredColumn struct {
	Name string
	// Declaration is the column declaration as ClickHouse's own formatter
	// writes it.
	Declaration string
}

// Discovery is the columns of a server's table, in system.columns position
// order.
type Discovery struct {
	Columns []DiscoveredColumn
	// ColumnsSQL is the declarations joined for a CREATE TABLE.
	ColumnsSQL string
}

// Capabilities is what a build supports, from its own build_info.
type Capabilities struct {
	// InputFormats and ExportFormats are ClickHouse format names, from this
	// build's own format factory; compare with Format.ChName.
	InputFormats  []string
	ExportFormats []string
	DocFlags      []string
	// Features is open: an entry is a build-level feature, the first being
	// "default_generators".
	Features []string
}

// BuildInfo is the library's own account of itself, from chs_build_info.
type BuildInfo struct {
	Schema            int
	ABI               int
	ABIFingerprint    string
	ClickHouseVersion string
	Channel           string
	ClickHouseMinor   string
	ClickHouseCommit  string
	CoreCommit        string
	Build             string
	InputsSHA256      string
	OS                string
	Arch              string
	// Toolchain is the parsed object, uninterpreted.
	Toolchain    map[string]any
	Capabilities Capabilities
	// Raw is the exact bytes the library returned.
	Raw []byte
}

// ErrorCodeEntry is one code of this build's error-code table.
type ErrorCodeEntry struct {
	Code int32
	Name string
}

// ErrorCodeTable is this build's own error-code table, from chs_error_codes.
type ErrorCodeTable struct {
	entries []ErrorCodeEntry
	byCode  map[int32]string
	byName  map[string]int32
}

// Name is the name of a code. An unknown code is absent, never synthesized.
// Every code is absent from a table no Library answered (nil, or a zero value).
func (t *ErrorCodeTable) Name(code int32) (string, bool) {
	if t == nil {
		return "", false
	}
	n, ok := t.byCode[code]
	return n, ok
}

// Code is the code of a name; names match exactly. An unknown name is absent,
// and so is every name in a table no Library answered (nil, or a zero value).
func (t *ErrorCodeTable) Code(name string) (int32, bool) {
	if t == nil {
		return 0, false
	}
	c, ok := t.byName[name]
	return c, ok
}

// All is every entry, in ascending code order. It is empty for a table
// no Library answered (nil, or a zero value).
func (t *ErrorCodeTable) All() []ErrorCodeEntry {
	if t == nil {
		return nil
	}
	return append([]ErrorCodeEntry(nil), t.entries...)
}
