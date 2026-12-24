//! The result types, one to one with the library's documents
//! (`docs/reference/bindings-v1.md` §5).
//!
//! Every field is a field of the document the library returned, or the bytes
//! of an output buffer. Nothing is computed here: whether a reason is lossy,
//! whether a source is stored and whether a verdict is an answer are the
//! description's own facts, read from the generated vocabularies, never from a
//! list this crate keeps.
//!
//! **Bytes are bytes.** A column name, a message and a rendered value are
//! [`RawText`]: the bytes are authoritative and the UTF-8 view is fallible.
//! The only strings are the ASCII the ABI promises (a setting name, a
//! capability) and one lossy display form per error; every vocabulary value is
//! its generated type, whose `Unknown` member keeps a value the description
//! does not list (rule r3).
//!
//! The result types are `#[non_exhaustive]`: a later minor can add a document
//! field without breaking a caller.

use std::collections::BTreeMap;

use crate::abi2::vocab_gen::{
    DeclinedLayer, DeclinedTier, DefaultKind, DefaultSupport, FilterOutcome, MergeReason, Outcome,
    Posture, Reason, RefusalSite, Source, Verdict,
};
use crate::raw::RawText;

/// A byte range of the input (or of an export): `off` and `len`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
#[non_exhaustive]
pub struct Span {
    /// Where the range starts.
    pub off: u64,
    /// How many bytes it covers.
    pub len: u64,
}

/// One column's entry of a row document (`cols`).
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Value {
    /// The column's name (from `name` or `name_b64`).
    pub column: RawText,
    /// ClickHouse's own rendering of the value (from `stored`). Empty when the
    /// document carried none.
    pub text: RawText,
    /// Whether the stored value is NULL: the library decides it, poison
    /// included.
    pub null: bool,
    /// Where the value came from (`src`, a `value_src` value). One the
    /// description does not list is [`Source::Unknown`] (rule r3).
    pub source: Source,
    /// The description's `is_stored` fact for [`Value::source`]; `false` for
    /// an unknown source.
    pub is_stored: bool,
    /// The raw bytes of a scalar `String` or `FixedString` value (from
    /// `value_b64`), whether or not they are valid UTF-8; `None` otherwise. A
    /// value nested in another type has none in 1.0.
    pub value: Option<RawText>,
    /// Whether the input field was the format's NULL literal (a JSON `null`, a
    /// TSV `\N`), from `null_input`; `false` when the document carries none. A
    /// fact about the input, where [`Value::null`] is one about the stored
    /// value: the two differ where a NULL literal is read into a column that
    /// is not Nullable.
    pub null_input: bool,
    /// Whether the stored value is one the server cannot read back (the batch
    /// is then `accepted_poisoned` and exports nothing), from `poison`;
    /// `false` when the document carries none.
    pub poison: bool,
    /// Whether the reader dropped a duplicate key for this column, from
    /// `dup_dropped`; `false` when the document carries none. At default
    /// settings a repeated top-level JSONEachRow key that arrives after every
    /// column has been read is skipped: the first value is stored, this is
    /// `true`, and a `duplicate_key_dropped` transform is reported. A repeat
    /// while a column is still unread is refused with 117, and a repeated key
    /// inside a Map value keeps both keys.
    pub dup_dropped: bool,
}

/// One transformation: a value the library stored differently from the input.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct Transform {
    /// The column (from `column` or `column_b64`).
    pub column: RawText,
    /// The input, as the document renders it.
    pub input: RawText,
    /// What was stored.
    pub stored: RawText,
    /// A `transform_reason` value. One the description does not list is
    /// [`Reason::Unknown`] (rule r3).
    pub reason: Reason,
    /// The description's `lossy` fact for [`Transform::reason`]; an unknown
    /// reason reports its fallback's, lossy.
    pub lossy: bool,
    /// The row's index in the body; 0 in a single-row result.
    pub row: u64,
}

/// One computed (MATERIALIZED) value.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct Computed {
    /// The column (from `name` or `name_b64`).
    pub column: RawText,
    /// What kind of computed value this is. ASCII.
    pub kind: String,
    /// The rendering (from `stored` or `stored_b64`).
    pub text: RawText,
    /// The raw bytes of a scalar `String` or `FixedString` value (from
    /// `value_b64`); `None` otherwise.
    pub value: Option<RawText>,
}

/// One cell of a stored row after the engine's insert-time merge.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct EngineCell {
    /// The column's name (from `name` or `name_b64`).
    pub column: RawText,
    /// ClickHouse's own rendering of the value (from `stored` or `stored_b64`).
    pub text: RawText,
    /// Whether the value is NULL.
    pub null: bool,
    /// The raw bytes of a scalar `String` or `FixedString` value (from
    /// `value_b64`); `None` otherwise.
    pub value: Option<RawText>,
}

/// One thing an `OPTIMIZE TABLE ... FINAL` of the part the `INSERT` writes would
/// do to one of its rows, at the call's clock instant: an entry of the batch's
/// `at_merge` list (ABI v2). [`BatchResult::engine_rows`] stays exactly what the
/// `INSERT` writer produces, so the two never contradict each other.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct AtMergeEntry {
    /// Indexes [`BatchResult::engine_rows`]: the part's row, not the input
    /// body's (`part_row`).
    pub part_row: u64,
    /// A `merge_reason` value. One the description does not list is
    /// [`MergeReason::Unknown`] (rule r3).
    pub reason: MergeReason,
    /// The column a `ttl_column_reset` resets (from `column` or `column_b64`);
    /// `None` when the entry names none.
    pub column: Option<RawText>,
    /// The column's value after the reset (from `stored` or `stored_b64`);
    /// `None` when the document carries none, which it omits when the column's
    /// DEFAULT reads the clock or a generator and the value is decided at the
    /// merge.
    pub stored: Option<RawText>,
    /// The input rows, each by its index in the body, that formed the part's
    /// row; `None` when the document carries none.
    pub input_rows: Option<Vec<u64>>,
}

/// A row document, from `chs_preview_row`, and each entry of a batch's `rows`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct RowResult {
    /// The outcome, already final: the library applies every promotion.
    pub outcome: Outcome,
    /// ClickHouse's error code for this row (`code`).
    pub err_code: i32,
    /// ClickHouse's message for this row (`err`).
    pub err_msg: RawText,
    /// The catalog id of a declined row (`reason`), present exactly where
    /// [`RowResult::err_code`] is `CHS_CODE_DECLINED` (-2). ASCII.
    pub reason: Option<String>,
    /// Where a single-row result's refusal sits (`refused_at`). One the
    /// description does not list is [`RefusalSite::Unknown`] (rule r3). The
    /// rows of a batch carry neither this nor `refused_row`.
    pub refused_at: Option<RefusalSite>,
    /// The row a refusal sits at (`refused_row`), present exactly when
    /// `refused_at` is [`RefusalSite::Row`].
    pub refused_row: Option<u64>,
    /// Every entry of `cols`, in document order.
    pub columns: Vec<Value>,
    /// The entries of `cols` whose [`Value::is_stored`] is true, in order.
    pub values: Vec<Value>,
    /// The transformations, as the library computed them.
    pub transformed: Vec<Transform>,
    /// Input fields that name no column (`unknown_fields`), as bytes.
    pub unknown_fields: Vec<RawText>,
    /// MATERIALIZED values (`computed`).
    pub computed: Vec<Computed>,
    /// The attached filter's verdict, present only with an attached filter.
    pub verdict: Option<Verdict>,
    /// The filter's error code for this row.
    pub verdict_code: i32,
    /// The catalog id of a declined verdict (`verdict_reason`), present
    /// exactly where [`RowResult::verdict_code`] is `CHS_CODE_DECLINED`
    /// (-2). ASCII.
    pub verdict_reason: Option<String>,
    /// The filter's message for this row.
    pub verdict_err: RawText,
    /// The row's partition id, when the schema has a partition key.
    pub partition_id: Option<RawText>,
    /// The bytes of the input the reader consumed for this record.
    pub input_span: Option<Span>,
}

/// What a batch's header line said, when the reader exposes it.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct Header {
    /// Whether the header line was consumed.
    pub consumed: bool,
    /// How many lines it took.
    pub lines: u64,
    /// The names it carried, each from a `name` or `name_b64` entry.
    pub names: Vec<RawText>,
}

/// What the reader decided about the body's framing. `None` is **unknown**
/// (the document wrote JSON `null`), never false and never empty.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct Framing {
    /// Whether a leading byte-order mark was skipped; `None` when the vendored
    /// reader does not expose it.
    pub bom_skipped: Option<bool>,
    /// `array`, `stream`, or none. ASCII.
    pub container: Option<String>,
    /// The header; `None` when the vendored reader does not expose it.
    pub header: Option<Header>,
}

/// A batch document and its export buffer, from `chs_preview_batch`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct BatchResult {
    /// The outcome, final.
    pub outcome: Outcome,
    /// ClickHouse's error code (`code`).
    pub err_code: i32,
    /// ClickHouse's message (`err`).
    pub err_msg: RawText,
    /// The catalog id of a declined batch (`reason`), present exactly where
    /// [`BatchResult::err_code`] is `CHS_CODE_DECLINED` (-2). ASCII.
    pub reason: Option<String>,
    /// Where a refusal or decline sits (`refused_at`), present whenever the
    /// outcome is not accepted. One the description does not list is
    /// [`RefusalSite::Unknown`] (rule r3).
    pub refused_at: Option<RefusalSite>,
    /// The row a refusal sits at (`refused_row`), for [`RefusalSite::Row`];
    /// below [`BatchResult::rows_read`].
    pub refused_row: Option<u64>,
    /// Each row, decoded as a [`RowResult`].
    pub rows: Vec<RowResult>,
    /// Rows the reader read.
    pub rows_read: u64,
    /// Rows the reader skipped under error recovery.
    pub rows_skipped: u64,
    /// Every transformation in the batch with its `row`, storage transforms
    /// (TTL) included, as the library lists them.
    pub transformed: Vec<Transform>,
    /// The call's own settings the library declined, from the batch's
    /// top-level `unsupported_settings` (name objects), as bytes (ABI v2).
    /// Empty when it names none.
    pub unsupported_settings: Vec<RawText>,
    /// Each stored row after the engine's insert-time merge: a list of cells.
    pub engine_rows: Option<Vec<Vec<EngineCell>>>,
    /// What an `OPTIMIZE TABLE ... FINAL` of the part would do to its rows, at
    /// least: a later background merge can remove more as more rows expire, and
    /// a row both removed and reset lists only `ttl_delete` (ABI v2). Empty
    /// when the document carries none.
    pub at_merge: Vec<AtMergeEntry>,
    /// The export bytes: present only for an export that ran (possibly empty);
    /// `None` when none was asked for or it was declined ([`BatchResult::export_declined`]).
    pub payload: Option<Vec<u8>>,
    /// Each exported row's place in [`BatchResult::payload`] (`row_spans`):
    /// one entry per [`BatchResult::rows`] entry, index-aligned, `None` for a
    /// row that was not exported.
    pub spans: Option<Vec<Option<Span>>>,
    /// The export's one column list (`export_columns`, name objects); `None`
    /// when the document carries none.
    pub export_columns: Option<Vec<RawText>>,
    /// Why an export was declined; empty when it was not.
    pub export_declined: RawText,
    /// The catalog id of a declined export (`export_declined_reason`). ASCII.
    pub export_declined_reason: Option<String>,
    /// Rows an attached filter passed.
    pub rows_passed: u64,
    /// Rows an attached filter cut.
    pub rows_cut: u64,
    /// How many distinct partitions the batch touched.
    pub partition_count: Option<u64>,
    /// The byte ranges the reader's error recovery skipped. It does not account
    /// for every record: a skipped row's `input_span` can cover more than one
    /// input record, so verdicts can be fewer than records while this is empty.
    /// An independent record count can be fooled too. A caller that needs every
    /// record accounted for declines a body with any skipped row or any
    /// `unconsumed` range (`docs/guides/batches.md`).
    pub unconsumed: Vec<Span>,
    /// What the reader decided about the body's framing.
    pub framing: Option<Framing>,
}

/// An `insert_result` document and its output buffer, from
/// `chs_preview_insert`: the whole body's outcome, its counts and the output's
/// column list, and nothing per row. Every member has the meaning the member of
/// the same name has in [`BatchResult`] (`spec/abi-v2/docs.md`, the projection
/// rule).
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct InsertResult {
    /// The outcome of the whole body. One the description does not list is
    /// [`Outcome::Unknown`] (rule r3).
    pub outcome: Outcome,
    /// ClickHouse's error code (`code`).
    pub err_code: i32,
    /// ClickHouse's message, verbatim (`err`): a reader refusal carries its
    /// `(at row N)`. Empty when none.
    pub err_msg: RawText,
    /// The catalog id of a declined call (`reason`), present exactly where
    /// [`InsertResult::err_code`] is `CHS_CODE_DECLINED` (-2). ASCII.
    pub reason: Option<String>,
    /// Where a refusal or decline sits (`refused_at`), present whenever the
    /// outcome is not accepted. The document has no `refused_row`. An `e` row,
    /// one the INSERT's WHERE threw on, fails the call at
    /// [`RefusalSite::Where`], a site no other result carries: the code alone
    /// cannot tell it from a parse error.
    pub refused_at: Option<RefusalSite>,
    /// Rows the reader read.
    pub rows_read: u64,
    /// Rows the reader skipped under error recovery.
    pub rows_skipped: u64,
    /// Rows an attached filter passed (the `t` rows, which are the output's
    /// rows); `None` with no filter attached.
    pub rows_passed: Option<u64>,
    /// Rows withheld (the `f` rows and the `d` rows); `None` with no filter
    /// attached.
    pub rows_cut: Option<u64>,
    /// The `d` rows, those the library declined to evaluate the WHERE for
    /// (counted inside [`InsertResult::rows_cut`], and by reason in
    /// [`InsertResult::rows_undecided_reasons`]); `None` with no filter
    /// attached.
    pub rows_undecided: Option<u64>,
    /// The [`InsertResult::rows_undecided`] rows counted by the catalog id of
    /// each row's reason (the id the batch writes as the row's
    /// `verdict_reason`): each count at least 1, the counts summing to
    /// `rows_undecided`. `None` with no filter attached; `Some` of an empty map
    /// when a filter is attached and no row is undecided, and for every outcome
    /// but accepted. It lets a caller of this call alone tell why rows were
    /// withheld.
    pub rows_undecided_reasons: Option<BTreeMap<String, u64>>,
    /// The call's own settings the library declined (name objects), as bytes.
    /// Empty when it names none.
    pub unsupported_settings: Vec<RawText>,
    /// What the reader decided about the body's framing.
    pub framing: Option<Framing>,
    /// How many distinct partitions the body touched.
    pub partition_count: Option<u64>,
    /// The output's one column list (`export_columns`, name objects); `None`
    /// when the document carries none.
    pub export_columns: Option<Vec<RawText>>,
    /// The output rows, exactly the buffer the call returned: present (possibly
    /// empty) only when the outcome is [`Outcome::Accepted`] and an output
    /// format was asked for; `None` in every other case. A declined output is
    /// the whole call's decline (outcome `Unsupported`, code -2, refused at
    /// `body_step`), so it has no output and no `export_columns`.
    pub output: Option<Vec<u8>>,
}

/// One row's filter error.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct FilterRowError {
    /// The row's index in the body.
    pub row: u64,
    /// ClickHouse's error code for the row.
    pub code: i32,
    /// The catalog id of a declined row (`reason`), present exactly where
    /// [`FilterRowError::code`] is `CHS_CODE_DECLINED` (-2). ASCII.
    pub reason: Option<String>,
    /// ClickHouse's message for the row (from `err`).
    pub msg: RawText,
}

/// A filter evaluation, from `chs_filter_eval_body` and `chs_filter_eval_block`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct FilterResult {
    /// The outcome.
    pub outcome: FilterOutcome,
    /// ClickHouse's error code (`code`).
    pub err_code: i32,
    /// ClickHouse's message (`err`).
    pub err_msg: RawText,
    /// The catalog id of a declined evaluation (`reason`), present exactly
    /// where [`FilterResult::err_code`] is `CHS_CODE_DECLINED` (-2). ASCII.
    pub reason: Option<String>,
    /// Where a refusal or decline sits (`refused_at`), as the batch's.
    pub refused_at: Option<RefusalSite>,
    /// The row a refusal sits at (`refused_row`), as the batch's.
    pub refused_row: Option<u64>,
    /// Rows the evaluation read.
    pub rows_read: u64,
    /// Settings this build does not support (name objects), as bytes.
    pub unsupported_settings: Vec<RawText>,
    /// One verdict per row. A verdict counts only when the outcome is `Ok`;
    /// otherwise treat every verdict as `Decline`, whatever the verdict string
    /// holds. Under `Ok`, `Error` and `Decline` are never answers; a caller
    /// enforcing visibility fails closed on both ([`Verdict::answered`]).
    pub verdicts: Vec<Verdict>,
    /// Each error or declined row, itemized.
    pub errors: Vec<FilterRowError>,
}

/// One column of a compiled schema.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Column {
    /// The column's name (rule 5: `name` or `name_b64`).
    pub name: RawText,
    /// The canonical type. It can differ between ClickHouse lines, so a
    /// cross-line schema hash is taken over the caller's own statement, never
    /// over this.
    pub r#type: RawText,
    /// What the column's DEFAULT clause is.
    pub default_kind: DefaultKind,
    /// The DEFAULT expression; empty when there is none.
    pub default_expr: RawText,
    /// What a build does with the column's DEFAULT (`default_support`).
    /// Reserved: `None` while the library does not write it.
    pub default_support: Option<DefaultSupport>,
    /// The catalog id behind [`Column::default_support`]
    /// (`default_support_reason`). ASCII. Reserved.
    pub default_support_reason: Option<String>,
    /// The columns the DEFAULT expression reads (`reads`, name objects).
    /// Reserved: `None` while the library does not write it.
    pub reads: Option<Vec<RawText>>,
}

/// A schema's columns, from `chs_schema_describe`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct SchemaDescription {
    /// The columns, in declared order.
    pub columns: Vec<Column>,
    /// How the statement was compiled (`posture`): present only for
    /// [`Posture::Load`]; `None` is create (ABI v2).
    pub posture: Option<Posture>,
    /// The settings the schema compiles under that this build's filters do
    /// not honor in a WHERE, over every layer known at schema compile (the
    /// defaults `setup` set, the server profile and the schema's own
    /// settings), from `filter_declined_settings`; empty when it lists none.
    /// One entry per name, at the highest layer that sets it, ordered by layer
    /// and then by name bytes, as the library wrote it. A schema that lists
    /// any is one [`crate::Schema::compile_filter`] declines
    /// ([`crate::Error::Unsupported`]), and a consumer that streams rows
    /// refuses such a tenant (`spec/abi-v2/where-settings/README.md`).
    pub filter_declined_settings: Vec<DeclinedSetting>,
    /// The server the schema was compiled on, from `server`: `None` when the
    /// document carries none.
    pub server: Option<SchemaServer>,
    /// The ZooKeeper path and replica name of a Replicated engine on a server,
    /// from `replicated`: `None` when the document carries none.
    pub replicated: Option<SchemaReplicated>,
}

/// The server a schema was compiled on, as the library holds it. Its strings
/// are the caller's own profile values given back, so they are plain text, not
/// data-derived.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct SchemaServer {
    /// The zone the schema's types bind: the profile's, or else the image zone
    /// (`setup`'s), exactly as `chs_initialize` spelled it.
    pub timezone: String,
    /// The server's settings as the profile gave them; empty when it gave none.
    /// A value is bytes: one that is not valid UTF-8 comes back from its
    /// `{"b64": ...}` form as exactly those bytes.
    pub settings: BTreeMap<String, RawText>,
    /// The server's macro set: `None` exactly when the profile carried no
    /// macros (unknown), and `Some`, even of an empty map, when it did (the
    /// complete set).
    pub macros: Option<BTreeMap<String, String>>,
}

/// One setting the schema compiles under that this build's filters do not
/// honor in a WHERE: an entry of the schema description's
/// `filter_declined_settings` (ABI v2).
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct DeclinedSetting {
    /// The setting's name (from `name` or `name_b64`).
    pub name: RawText,
    /// The tier this build line's WHERE-settings list gives it. One the
    /// description does not list is [`DeclinedTier::Unknown`] (rule r3).
    pub tier: DeclinedTier,
    /// The settings layer it comes from, the highest one that sets the name.
    /// One the description does not list is [`DeclinedLayer::Unknown`] (rule
    /// r3).
    pub layer: DeclinedLayer,
}

/// What ClickHouse's own `TableZnodeInfo` resolved for a Replicated engine,
/// fully expanded, to compare with the server's own `system.replicas`. Both
/// expand DDL bytes, so both are byte strings.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct SchemaReplicated {
    /// The ZooKeeper path.
    pub zookeeper_path: RawText,
    /// The replica name.
    pub replica_name: RawText,
}

/// One column read from a server's `system.columns` row.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct DiscoveredColumn {
    /// The column's name (rule 5).
    pub name: RawText,
    /// The column declaration as ClickHouse's own formatter writes it.
    pub declaration: RawText,
}

/// The columns of a table, from `chs_discover_columns`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct Discovery {
    /// The columns, in `system.columns` position order.
    pub columns: Vec<DiscoveredColumn>,
    /// The declarations joined for a `CREATE TABLE` (`columns_sql`).
    pub columns_sql: RawText,
}

/// What a build supports, from `build_info`'s `capabilities`. Every list is
/// ASCII text.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
#[non_exhaustive]
pub struct Capabilities {
    /// ClickHouse format names this build reads.
    pub input_formats: Vec<String>,
    /// ClickHouse format names this build writes.
    pub export_formats: Vec<String>,
    /// The document groups this build emits.
    pub doc_flags: Vec<String>,
    /// Build-level features; open (an unknown entry is not an error).
    pub features: Vec<String>,
}

/// What a library is, from `chs_build_info`.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct BuildInfo {
    /// The `build_info` schema number.
    pub schema: i64,
    /// The ABI generation.
    pub abi: i64,
    /// The ABI fingerprint.
    pub abi_fingerprint: String,
    /// Four parts, no channel.
    pub clickhouse_version: String,
    /// The release channel.
    pub channel: String,
    /// The minor line.
    pub clickhouse_minor: String,
    /// The upstream commit.
    pub clickhouse_commit: String,
    /// The core commit.
    pub core_commit: String,
    /// The build id.
    pub build: String,
    /// The inputs digest.
    pub inputs_sha256: String,
    /// The operating system.
    pub os: String,
    /// The architecture.
    pub arch: String,
    /// The parsed toolchain object, uninterpreted.
    pub toolchain: serde_json::Value,
    /// What the build supports.
    pub capabilities: Capabilities,
    /// The exact bytes the library returned.
    pub raw: Vec<u8>,
}

/// One entry of the error-code table.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ErrorCodeEntry {
    /// ClickHouse's numeric code.
    pub code: i32,
    /// ClickHouse's name for it.
    pub name: String,
}

/// This build's error-code table: every code of the vendored table, read from
/// the library's own document. An unknown code or name is absent, never
/// synthesized; names match exactly.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ErrorCodeTable {
    entries: Vec<ErrorCodeEntry>,
    by_code: BTreeMap<i32, usize>,
    by_name: BTreeMap<String, usize>,
}

impl ErrorCodeTable {
    pub(crate) fn from_entries(entries: Vec<ErrorCodeEntry>) -> ErrorCodeTable {
        let mut by_code = BTreeMap::new();
        let mut by_name = BTreeMap::new();
        for (i, e) in entries.iter().enumerate() {
            by_code.entry(e.code).or_insert(i);
            by_name.entry(e.name.clone()).or_insert(i);
        }
        ErrorCodeTable {
            entries,
            by_code,
            by_name,
        }
    }

    /// The name of a code, or `None` if the table has none.
    pub fn name(&self, code: i32) -> Option<&str> {
        self.by_code
            .get(&code)
            .map(|&i| self.entries[i].name.as_str())
    }

    /// The code of a name (an exact match), or `None`.
    pub fn code(&self, name: &str) -> Option<i32> {
        self.by_name.get(name).map(|&i| self.entries[i].code)
    }

    /// Every entry, in the library's order (ascending code).
    pub fn iter(&self) -> std::slice::Iter<'_, ErrorCodeEntry> {
        self.entries.iter()
    }

    /// How many entries the table holds.
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Whether the table holds no entry.
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

impl<'a> IntoIterator for &'a ErrorCodeTable {
    type Item = &'a ErrorCodeEntry;
    type IntoIter = std::slice::Iter<'a, ErrorCodeEntry>;

    fn into_iter(self) -> Self::IntoIter {
        self.iter()
    }
}
