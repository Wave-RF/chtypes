//! The document decoders (`docs/reference/bindings-v1.md` §5): one to one,
//! with `serde_json` as the only parser.
//!
//! * **Stock JSON only.** Every document is read by `serde_json`; the library
//!   guarantees RFC 8259 documents (no bare `inf`/`nan`, integers beyond 2^53
//!   as strings, names that are not UTF-8 in their `_b64` form).
//! * **Absent is the default; unknown keys are ignored** at every object level
//!   (ABI v2 rule r2), so the library can add a field without breaking this
//!   crate.
//! * **An unlisted vocabulary value is its `Unknown`** (rule r3): kept for that
//!   field alone, it never fails the document, the row or the batch.
//! * **A duplicate key, or a value of the wrong JSON type, is an
//!   [`Error::Internal`]** naming the document and the key.
//! * **Nothing is computed.** A vocabulary fact is read from the generated
//!   tables, keyed by the value the document carries.
//! * **Names are bytes.** A name-carrying key is `<key>` (valid UTF-8) or
//!   `<key>_b64` (standard base64 of the raw bytes), exactly one of the two;
//!   either surfaces as [`RawText`]. The same two spellings are read for every
//!   data-derived string field (`stored`, `input`, `err`, ...), where neither
//!   present means empty.

use std::collections::BTreeMap;

use base64::Engine as _;
use serde::de::{Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value as Json};

use crate::abi2::vocab_gen::{
    BYTES_SUFFIX, DeclinedLayer, DeclinedTier, DefaultKind, DefaultSupport, FilterOutcome, Outcome,
    Posture, Reason, RefusalSite, Source, VALUE_BYTES, Verdict,
};
use crate::error::{Error, Result};
use crate::raw::RawText;
use crate::result::{
    BatchResult, BuildInfo, Capabilities, Column, Computed, DeclinedSetting, DiscoveredColumn,
    Discovery, EngineCell, ErrorCodeEntry, ErrorCodeTable, FilterResult, FilterRowError, Framing,
    Header, InsertResult, RowResult, SchemaDescription, SchemaReplicated, SchemaServer, Span,
    Transform, Value,
};

// -------------------------------------------------------------- strict parse

/// A JSON value parsed with an explicit duplicate-key check at every depth:
/// `serde_json`'s own `Value` deserialization lets a later key silently win.
struct Strict(Json);

impl<'de> Deserialize<'de> for Strict {
    fn deserialize<D: Deserializer<'de>>(d: D) -> std::result::Result<Strict, D::Error> {
        struct V;
        impl<'de> Visitor<'de> for V {
            type Value = Strict;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a JSON value with no duplicate object key")
            }

            fn visit_bool<E>(self, v: bool) -> std::result::Result<Strict, E> {
                Ok(Strict(Json::Bool(v)))
            }

            fn visit_i64<E>(self, v: i64) -> std::result::Result<Strict, E> {
                Ok(Strict(Json::from(v)))
            }

            fn visit_u64<E>(self, v: u64) -> std::result::Result<Strict, E> {
                Ok(Strict(Json::from(v)))
            }

            fn visit_f64<E: serde::de::Error>(self, v: f64) -> std::result::Result<Strict, E> {
                serde_json::Number::from_f64(v)
                    .map(|n| Strict(Json::Number(n)))
                    .ok_or_else(|| E::custom("a number that is not finite"))
            }

            fn visit_str<E>(self, v: &str) -> std::result::Result<Strict, E> {
                Ok(Strict(Json::String(v.to_string())))
            }

            fn visit_string<E>(self, v: String) -> std::result::Result<Strict, E> {
                Ok(Strict(Json::String(v)))
            }

            fn visit_unit<E>(self) -> std::result::Result<Strict, E> {
                Ok(Strict(Json::Null))
            }

            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut seq: A,
            ) -> std::result::Result<Strict, A::Error> {
                let mut out = Vec::new();
                while let Some(Strict(v)) = seq.next_element()? {
                    out.push(v);
                }
                Ok(Strict(Json::Array(out)))
            }

            fn visit_map<A: MapAccess<'de>>(
                self,
                mut map: A,
            ) -> std::result::Result<Strict, A::Error> {
                let mut out = Map::new();
                while let Some(key) = map.next_key::<String>()? {
                    if out.contains_key(&key) {
                        return Err(serde::de::Error::custom(format!(
                            "duplicate object key {key:?}"
                        )));
                    }
                    let Strict(v) = map.next_value()?;
                    out.insert(key, v);
                }
                Ok(Strict(Json::Object(out)))
            }
        }
        d.deserialize_any(V)
    }
}

/// Parse one document, strictly. A document that does not parse, or repeats a
/// key, is a library bug: [`Error::Internal`].
pub(crate) fn parse(doc: &'static str, bytes: &[u8]) -> Result<Json> {
    serde_json::from_slice::<Strict>(bytes)
        .map(|s| s.0)
        .map_err(|e| Error::internal(format!("the {doc} document does not decode: {e}")))
}

// -------------------------------------------------------------------- reader

/// A JSON object being read: the document it belongs to and where in it, so
/// every refusal names both.
struct Obj<'a> {
    doc: &'static str,
    at: String,
    map: &'a Map<String, Json>,
}

impl<'a> Obj<'a> {
    fn of(doc: &'static str, at: impl Into<String>, v: &'a Json) -> Result<Obj<'a>> {
        let at = at.into();
        match v.as_object() {
            Some(map) => Ok(Obj { doc, at, map }),
            None => Err(Error::internal(format!(
                "the {doc} document: {at} is not a JSON object"
            ))),
        }
    }

    fn fail(&self, key: &str, want: &str) -> Error {
        Error::internal(format!(
            "the {} document: {}{key} is not {want}",
            self.doc,
            if self.at.is_empty() {
                String::new()
            } else {
                format!("{}.", self.at)
            }
        ))
    }

    fn child(&self, key: &str) -> String {
        if self.at.is_empty() {
            key.to_string()
        } else {
            format!("{}.{key}", self.at)
        }
    }

    /// A key that is present and not JSON `null`.
    fn get(&self, key: &str) -> Option<&'a Json> {
        self.map.get(key).filter(|v| !v.is_null())
    }

    fn string(&self, key: &str) -> Result<String> {
        match self.get(key) {
            None => Ok(String::new()),
            Some(Json::String(s)) => Ok(s.clone()),
            Some(_) => Err(self.fail(key, "a string")),
        }
    }

    fn opt_string(&self, key: &str) -> Result<Option<String>> {
        match self.get(key) {
            None => Ok(None),
            Some(Json::String(s)) => Ok(Some(s.clone())),
            Some(_) => Err(self.fail(key, "a string")),
        }
    }

    fn boolean(&self, key: &str) -> Result<bool> {
        match self.get(key) {
            None => Ok(false),
            Some(Json::Bool(b)) => Ok(*b),
            Some(_) => Err(self.fail(key, "a boolean")),
        }
    }

    /// Refuse an object without a member the description says is always there:
    /// an absent one must not read as a value the library never gave.
    fn need(&self, keys: &[&str]) -> Result<()> {
        match keys.iter().find(|k| self.get(k).is_none()) {
            Some(k) => Err(self.fail(k, "present")),
            None => Ok(()),
        }
    }

    fn int32(&self, key: &str) -> Result<i32> {
        match self.get(key) {
            None => Ok(0),
            Some(v) => v
                .as_i64()
                .and_then(|n| i32::try_from(n).ok())
                .ok_or_else(|| self.fail(key, "a 32-bit integer")),
        }
    }

    /// An unsigned 64-bit integer: a JSON number, or the decimal string the
    /// document uses beyond 2^53.
    fn uint64_of(&self, key: &str, v: &Json) -> Result<u64> {
        match v {
            Json::Number(n) => n.as_u64(),
            Json::String(s) => s.parse::<u64>().ok(),
            _ => None,
        }
        .ok_or_else(|| self.fail(key, "an unsigned 64-bit integer"))
    }

    fn uint64(&self, key: &str) -> Result<u64> {
        match self.get(key) {
            None => Ok(0),
            Some(v) => self.uint64_of(key, v),
        }
    }

    fn opt_uint64(&self, key: &str) -> Result<Option<u64>> {
        match self.get(key) {
            None => Ok(None),
            Some(v) => self.uint64_of(key, v).map(Some),
        }
    }

    /// An array's elements; absent or `null` is empty.
    fn array(&self, key: &str) -> Result<&'a [Json]> {
        match self.get(key) {
            None => Ok(&[]),
            Some(Json::Array(a)) => Ok(a),
            Some(_) => Err(self.fail(key, "an array")),
        }
    }

    fn opt_array(&self, key: &str) -> Result<Option<&'a [Json]>> {
        match self.get(key) {
            None => Ok(None),
            Some(Json::Array(a)) => Ok(Some(a)),
            Some(_) => Err(self.fail(key, "an array")),
        }
    }

    fn object(&self, key: &str) -> Result<Option<Obj<'a>>> {
        match self.get(key) {
            None => Ok(None),
            Some(v) => Obj::of(self.doc, self.child(key), v).map(Some),
        }
    }

    /// An object of counts keyed by decline catalog id, each value an integer
    /// of at least 1: `None` when absent, `Some`, even of an empty map, when
    /// present, so absent and `{}` stay apart. Keys are kept verbatim; like
    /// every other id member they are not checked against the catalog pattern
    /// here.
    fn reason_counts(&self, key: &str) -> Result<Option<BTreeMap<String, u64>>> {
        let Some(o) = self.object(key)? else {
            return Ok(None);
        };
        let mut out = BTreeMap::new();
        for (k, v) in o.map {
            let n = o.uint64_of(k, v)?;
            if n < 1 {
                return Err(o.fail(k, "an integer of at least 1"));
            }
            out.insert(k.clone(), n);
        }
        Ok(Some(out))
    }

    /// An object whose values are byte values (`json_object_byte_values`): a
    /// JSON string, or the object `{"b64": "<standard base64>"}` for bytes that
    /// are not valid UTF-8. `None` when absent, `Some`, even of an empty map,
    /// when present.
    fn byte_value_map(&self, key: &str) -> Result<Option<BTreeMap<String, RawText>>> {
        let Some(o) = self.object(key)? else {
            return Ok(None);
        };
        let mut out = BTreeMap::new();
        for (k, v) in o.map {
            let bytes = match v {
                Json::String(s) => s.clone().into_bytes(),
                Json::Object(m) => match (m.len(), m.get("b64")) {
                    (1, Some(Json::String(b))) => base64::engine::general_purpose::STANDARD
                        .decode(b)
                        .map_err(|_| {
                            Error::internal(format!(
                                "the {} document: {}.{k}.b64 is not standard base64",
                                o.doc, o.at
                            ))
                        })?,
                    _ => {
                        return Err(Error::internal(format!(
                            "the {} document: {}.{k} is not a string or a {{\"b64\": ...}} object",
                            o.doc, o.at
                        )));
                    }
                },
                _ => {
                    return Err(Error::internal(format!(
                        "the {} document: {}.{k} is not a string or a {{\"b64\": ...}} object",
                        o.doc, o.at
                    )));
                }
            };
            out.insert(k.clone(), RawText::from(bytes));
        }
        Ok(Some(out))
    }

    fn strings(&self, key: &str) -> Result<Vec<String>> {
        self.array(key)?
            .iter()
            .map(|v| {
                v.as_str()
                    .map(str::to_string)
                    .ok_or_else(|| self.fail(key, "an array of strings"))
            })
            .collect()
    }

    /// The bytes under `key` or `key_b64`: `None` when neither is present, and
    /// an error when both are.
    fn bytes_opt(&self, key: &str) -> Result<Option<Vec<u8>>> {
        let b64_key = format!("{key}{BYTES_SUFFIX}");
        match (self.get(key), self.get(&b64_key)) {
            (None, None) => Ok(None),
            (Some(_), Some(_)) => Err(Error::internal(format!(
                "the {} document: {} carries both {key} and {b64_key}",
                self.doc,
                if self.at.is_empty() {
                    "the document"
                } else {
                    &self.at
                }
            ))),
            (Some(Json::String(s)), None) => Ok(Some(s.clone().into_bytes())),
            (Some(_), None) => Err(self.fail(key, "a string")),
            (None, Some(Json::String(s))) => base64::engine::general_purpose::STANDARD
                .decode(s)
                .map(Some)
                .map_err(|_| self.fail(&b64_key, "standard base64")),
            (None, Some(_)) => Err(self.fail(&b64_key, "a string")),
        }
    }

    /// A data-derived string: empty when absent.
    fn bytes(&self, key: &str) -> Result<RawText> {
        Ok(RawText::from(self.bytes_opt(key)?.unwrap_or_default()))
    }

    /// A name: exactly one of `key` and `key_b64` must be present.
    fn name(&self, key: &str) -> Result<RawText> {
        self.bytes_opt(key)?.map(RawText::from).ok_or_else(|| {
            Error::internal(format!(
                "the {} document: {} carries neither {key} nor {key}{BYTES_SUFFIX}",
                self.doc,
                if self.at.is_empty() {
                    "the document"
                } else {
                    &self.at
                }
            ))
        })
    }

    /// The raw bytes of a scalar `String` or `FixedString` value, from
    /// `value_b64` alone: absent when the entry carries none.
    fn value(&self) -> Result<Option<RawText>> {
        match self.get(VALUE_BYTES) {
            None => Ok(None),
            Some(Json::String(s)) => base64::engine::general_purpose::STANDARD
                .decode(s)
                .map(|b| Some(RawText::from(b)))
                .map_err(|_| self.fail(VALUE_BYTES, "standard base64")),
            Some(_) => Err(self.fail(VALUE_BYTES, "a string")),
        }
    }

    /// An array of name objects (`{"name"}` or `{"name_b64"}`), as bytes.
    fn name_objects(&self, array_key: &str) -> Result<Vec<RawText>> {
        self.names(array_key, "name")
    }

    /// Each element of an array is an object carrying a name under `key`.
    fn names(&self, array_key: &str, key: &str) -> Result<Vec<RawText>> {
        self.array(array_key)?
            .iter()
            .enumerate()
            .map(|(i, v)| {
                Obj::of(self.doc, format!("{}[{i}]", self.child(array_key)), v)?.name(key)
            })
            .collect()
    }
}

fn span_of(s: &Obj<'_>) -> Result<Span> {
    s.need(&["off", "len"])?;
    Ok(Span {
        off: s.uint64("off")?,
        len: s.uint64("len")?,
    })
}

fn span(o: &Obj<'_>, key: &str) -> Result<Option<Span>> {
    o.object(key)?.map(|s| span_of(&s)).transpose()
}

/// `row_spans`: one entry per row, `null` for a row that was not exported.
fn nullable_spans(o: &Obj<'_>, key: &str) -> Result<Vec<Option<Span>>> {
    o.array(key)?
        .iter()
        .enumerate()
        .map(|(i, v)| {
            if v.is_null() {
                return Ok(None);
            }
            span_of(&Obj::of(o.doc, format!("{}[{i}]", o.child(key)), v)?).map(Some)
        })
        .collect()
}

fn spans(o: &Obj<'_>, key: &str) -> Result<Vec<Span>> {
    o.array(key)?
        .iter()
        .enumerate()
        .map(|(i, v)| span_of(&Obj::of(o.doc, format!("{}[{i}]", o.child(key)), v)?))
        .collect()
}

// --------------------------------------------------------------------- rows

fn value_of(o: &Obj<'_>) -> Result<Value> {
    // An unlisted src is its `Unknown` (rule r3): kept, never a failure, and not
    // stored until the description says otherwise. Every entry carries src and
    // null: one without either is malformed, and an absent null is never "not
    // NULL".
    o.need(&["src", "null"])?;
    let source = Source::from_wire(&o.string("src")?);
    let is_stored = source.is_stored();
    let (mut text, mut null, mut value) = (o.bytes("stored")?, o.boolean("null")?, o.value()?);
    if !is_stored && source.is_known() {
        // A source listed as not stored has no value and is not NULL, whatever
        // the document carries there: an earlier library writes "null".
        (text, null, value) = (RawText::default(), false, None);
    }
    Ok(Value {
        column: o.name("name")?,
        text,
        null,
        source,
        is_stored,
        value,
        null_input: o.boolean("null_input")?,
        poison: o.boolean("poison")?,
        dup_dropped: o.boolean("dup_dropped")?,
    })
}

fn transform_of(o: &Obj<'_>) -> Result<Transform> {
    // An unlisted reason is its `Unknown` (rule r3), and reports the fallback's
    // `lossy` fact.
    let reason = Reason::from_wire(&o.string("reason")?);
    Ok(Transform {
        column: o.name("column")?,
        input: o.bytes("input")?,
        stored: o.bytes("stored")?,
        lossy: reason.lossy(),
        reason,
        row: o.uint64("row")?,
    })
}

fn transforms(o: &Obj<'_>, key: &str) -> Result<Vec<Transform>> {
    o.array(key)?
        .iter()
        .enumerate()
        .map(|(i, v)| transform_of(&Obj::of(o.doc, format!("{}[{i}]", o.child(key)), v)?))
        .collect()
}

fn row_of(o: &Obj<'_>) -> Result<RowResult> {
    let mut columns = Vec::new();
    for (i, v) in o.array("cols")?.iter().enumerate() {
        columns.push(value_of(&Obj::of(
            o.doc,
            format!("{}[{i}]", o.child("cols")),
            v,
        )?)?);
    }
    let values = columns.iter().filter(|c| c.is_stored).cloned().collect();
    let mut computed = Vec::new();
    for (i, v) in o.array("computed")?.iter().enumerate() {
        let c = Obj::of(o.doc, format!("{}[{i}]", o.child("computed")), v)?;
        computed.push(Computed {
            column: c.name("name")?,
            kind: c.string("kind")?,
            text: c.bytes("stored")?,
            value: c.value()?,
        });
    }
    Ok(RowResult {
        outcome: Outcome::from_wire(&o.string("outcome")?),
        err_code: o.int32("code")?,
        err_msg: o.bytes("err")?,
        reason: o.opt_string("reason")?,
        refused_at: o
            .opt_string("refused_at")?
            .map(|v| RefusalSite::from_wire(&v)),
        refused_row: o.opt_uint64("refused_row")?,
        columns,
        values,
        transformed: transforms(o, "transformed")?,
        unknown_fields: o.name_objects("unknown_fields")?,
        computed,
        verdict: o.opt_string("verdict")?.map(|v| Verdict::from_wire(&v)),
        verdict_code: o.int32("verdict_code")?,
        verdict_reason: o.opt_string("verdict_reason")?,
        verdict_err: o.bytes("verdict_err")?,
        partition_id: o.bytes_opt("partition_id")?.map(RawText::from),
        input_span: span(o, "input_span")?,
    })
}

/// Decode one `row` document.
pub(crate) fn row(bytes: &[u8]) -> Result<RowResult> {
    let json = parse("row", bytes)?;
    row_of(&Obj::of("row", "", &json)?)
}

// ------------------------------------------------------------------- batches

/// Decode one `batch` document and the export buffer the call returned.
pub(crate) fn batch(bytes: &[u8], payload: Option<Vec<u8>>) -> Result<BatchResult> {
    let json = parse("batch", bytes)?;
    let o = Obj::of("batch", "", &json)?;
    let mut rows = Vec::new();
    for (i, v) in o.array("rows")?.iter().enumerate() {
        rows.push(row_of(&Obj::of("batch", format!("rows[{i}]"), v)?)?);
    }
    let engine_rows = match o.opt_array("engine_rows")? {
        None => None,
        Some(rows) => {
            let mut out = Vec::new();
            for (i, row) in rows.iter().enumerate() {
                let Json::Array(cells) = row else {
                    return Err(o.fail("engine_rows", "a list of rows, each a list of cells"));
                };
                let mut cells_out = Vec::new();
                for (j, cell) in cells.iter().enumerate() {
                    let c = Obj::of("batch", format!("engine_rows[{i}][{j}]"), cell)?;
                    c.need(&["null"])?;
                    cells_out.push(EngineCell {
                        column: c.name("name")?,
                        text: c.bytes("stored")?,
                        null: c.boolean("null")?,
                        value: c.value()?,
                    });
                }
                out.push(cells_out);
            }
            Some(out)
        }
    };
    let row_spans = match o.opt_array("row_spans")? {
        None => None,
        Some(_) => Some(nullable_spans(&o, "row_spans")?),
    };
    let row_positions = o
        .opt_array("row_positions")?
        .map(|list| {
            list.iter()
                .map(|n| match n {
                    Json::Null => Ok(None),
                    n => o.uint64_of("row_positions", n).map(Some),
                })
                .collect::<Result<Vec<_>>>()
        })
        .transpose()?;
    let export_columns = match o.opt_array("export_columns")? {
        None => None,
        Some(_) => Some(o.name_objects("export_columns")?),
    };
    let framing = match o.object("framing")? {
        None => None,
        Some(f) => Some(framing_of(&f)?),
    };
    let export_declined = o.bytes("export_declined")?;
    // A declined export has no payload, no row map and no columns, whatever the
    // call returned: the library returns a NULL out_export for it (builds up to
    // 20261011.105019 returned a zero-length buffer), and the document's
    // export_declined decides, never the buffer.
    let (payload, row_spans, row_positions, export_columns) =
        if export_declined.as_bytes().is_empty() {
            (payload, row_spans, row_positions, export_columns)
        } else {
            (None, None, None, None)
        };
    Ok(BatchResult {
        outcome: Outcome::from_wire(&o.string("outcome")?),
        err_code: o.int32("code")?,
        err_msg: o.bytes("err")?,
        reason: o.opt_string("reason")?,
        refused_at: o
            .opt_string("refused_at")?
            .map(|v| RefusalSite::from_wire(&v)),
        refused_row: o.opt_uint64("refused_row")?,
        rows,
        rows_read: o.uint64("rows_read")?,
        rows_skipped: o.uint64("rows_skipped")?,
        transformed: transforms(&o, "transformed")?,
        unsupported_settings: o.name_objects("unsupported_settings")?,
        engine_rows,
        payload,
        spans: row_spans,
        row_positions,
        export_columns,
        export_declined,
        export_declined_reason: o.opt_string("export_declined_reason")?,
        rows_passed: o.uint64("rows_passed")?,
        rows_cut: o.uint64("rows_cut")?,
        partition_count: o.opt_uint64("partition_count")?,
        unconsumed: spans(&o, "unconsumed")?,
        framing,
    })
}

/// Decode one `insert_result` document and the output buffer the call returned.
/// The members it shares with `batch` are read the way `batch` reads them.
pub(crate) fn insert_result(bytes: &[u8], output: Option<Vec<u8>>) -> Result<InsertResult> {
    let json = parse("insert_result", bytes)?;
    let o = Obj::of("insert_result", "", &json)?;
    let export_columns = match o.opt_array("export_columns")? {
        None => None,
        Some(_) => Some(o.name_objects("export_columns")?),
    };
    let framing = match o.object("framing")? {
        None => None,
        Some(f) => Some(framing_of(&f)?),
    };
    let outcome = Outcome::from_wire(&o.string("outcome")?);
    // An output exists exactly when the outcome is accepted and an output
    // format was asked for (the library returns NULL otherwise, and no
    // `export_columns` either). Both are keyed on the outcome, never on what
    // came back: a buffer or a column list for any other outcome is dropped.
    let (output, export_columns) = if outcome == Outcome::Accepted {
        (output, export_columns)
    } else {
        (None, None)
    };
    Ok(InsertResult {
        outcome,
        err_code: o.int32("code")?,
        err_msg: o.bytes("err")?,
        reason: o.opt_string("reason")?,
        refused_at: o
            .opt_string("refused_at")?
            .map(|v| RefusalSite::from_wire(&v)),
        refused_row: o.opt_uint64("refused_row")?,
        rows_read: o.uint64("rows_read")?,
        rows_skipped: o.uint64("rows_skipped")?,
        rows_passed: o.opt_uint64("rows_passed")?,
        rows_cut: o.opt_uint64("rows_cut")?,
        rows_undecided: o.opt_uint64("rows_undecided")?,
        rows_undecided_reasons: o.reason_counts("rows_undecided_reasons")?,
        unsupported_settings: o.name_objects("unsupported_settings")?,
        framing,
        partition_count: o.opt_uint64("partition_count")?,
        export_columns,
        output,
    })
}

fn framing_of(f: &Obj<'_>) -> Result<Framing> {
    let bom_skipped = match f.get("bom_skipped") {
        None => None,
        Some(Json::Bool(b)) => Some(*b),
        Some(_) => return Err(f.fail("bom_skipped", "a boolean or null")),
    };
    let header = match f.object("header")? {
        None => None,
        Some(h) => Some(Header {
            consumed: h.boolean("consumed")?,
            lines: h.uint64("lines")?,
            names: h.names("names", "name")?,
        }),
    };
    Ok(Framing {
        bom_skipped,
        container: f.opt_string("container")?,
        header,
    })
}

// ------------------------------------------------------------------- filters

/// Decode one `filter_result` document.
pub(crate) fn filter_result(bytes: &[u8]) -> Result<FilterResult> {
    let json = parse("filter_result", bytes)?;
    let o = Obj::of("filter_result", "", &json)?;
    let verdicts = o
        .string("verdicts")?
        .chars()
        .map(|c| Verdict::from_wire(c.encode_utf8(&mut [0u8; 4])))
        .collect();
    let mut errors = Vec::new();
    for (i, v) in o.array("errors")?.iter().enumerate() {
        let e = Obj::of("filter_result", format!("errors[{i}]"), v)?;
        errors.push(FilterRowError {
            row: e.uint64("row")?,
            code: e.int32("code")?,
            reason: e.opt_string("reason")?,
            msg: e.bytes("err")?,
        });
    }
    Ok(FilterResult {
        outcome: FilterOutcome::from_wire(&o.string("outcome")?),
        err_code: o.int32("code")?,
        err_msg: o.bytes("err")?,
        reason: o.opt_string("reason")?,
        refused_at: o
            .opt_string("refused_at")?
            .map(|v| RefusalSite::from_wire(&v)),
        refused_row: o.opt_uint64("refused_row")?,
        rows_read: o.uint64("rows_read")?,
        unsupported_settings: o.name_objects("unsupported_settings")?,
        verdicts,
        errors,
    })
}

// ---------------------------------------------------- schema, discovery, ...

/// A schema description's `filter_declined_settings`: absent is empty. An
/// unlisted tier or layer is its `Unknown` (rule r3): kept, never a failure.
fn declined_settings(o: &Obj<'_>) -> Result<Vec<DeclinedSetting>> {
    let key = "filter_declined_settings";
    let mut out = Vec::new();
    for (i, v) in o.array(key)?.iter().enumerate() {
        let e = Obj::of(o.doc, format!("{}[{i}]", o.child(key)), v)?;
        out.push(DeclinedSetting {
            name: e.name("name")?,
            tier: DeclinedTier::from_wire(&e.string("tier")?),
            layer: DeclinedLayer::from_wire(&e.string("layer")?),
        });
    }
    Ok(out)
}

/// Decode one `schema_description` document.
pub(crate) fn schema_description(bytes: &[u8]) -> Result<SchemaDescription> {
    let json = parse("schema_description", bytes)?;
    let o = Obj::of("schema_description", "", &json)?;
    let mut columns = Vec::new();
    for (i, v) in o.array("columns")?.iter().enumerate() {
        let c = Obj::of("schema_description", format!("columns[{i}]"), v)?;
        // An unlisted default_kind is its `Unknown` (rule r3): kept, never a failure.
        let default_kind = DefaultKind::from_wire(&c.string("default_kind")?);
        columns.push(Column {
            name: c.name("name")?,
            r#type: c.bytes("type")?,
            default_kind,
            default_expr: c.bytes("default_expression")?,
            default_support: c
                .opt_string("default_support")?
                .map(|v| DefaultSupport::from_wire(&v)),
            default_support_reason: c.opt_string("default_support_reason")?,
        });
    }
    // Both are absent on a schema compiled without a server, so that document
    // decodes exactly as it did before servers existed.
    let server = match o.object("server")? {
        None => None,
        Some(sm) => Some(SchemaServer {
            timezone: sm.string("timezone")?,
            settings: sm.byte_value_map("settings")?.unwrap_or_default(),
        }),
    };
    let replicated = match o.object("replicated")? {
        None => None,
        Some(rm) => Some(SchemaReplicated {
            zookeeper_path: rm.bytes("zookeeper_path")?,
            replica_name: rm.bytes("replica_name")?,
        }),
    };
    Ok(SchemaDescription {
        columns,
        // Present only for `load`; absent is create.
        posture: o.opt_string("posture")?.map(|v| Posture::from_wire(&v)),
        // Over every layer known at schema compile, with or without a server.
        filter_declined_settings: declined_settings(&o)?,
        server,
        replicated,
    })
}

/// Decode one `discovery` document.
pub(crate) fn discovery(bytes: &[u8]) -> Result<Discovery> {
    let json = parse("discovery", bytes)?;
    let o = Obj::of("discovery", "", &json)?;
    let mut columns = Vec::new();
    for (i, v) in o.array("columns")?.iter().enumerate() {
        let c = Obj::of("discovery", format!("columns[{i}]"), v)?;
        columns.push(DiscoveredColumn {
            name: c.name("name")?,
            declaration: c.bytes("declaration")?,
        });
    }
    Ok(Discovery {
        columns,
        columns_sql: o.bytes("columns_sql")?,
    })
}

/// Decode one `error_code_table` document: a JSON array of `{code, name}`.
pub(crate) fn error_code_table(bytes: &[u8]) -> Result<ErrorCodeTable> {
    let json = parse("error_code_table", bytes)?;
    let Json::Array(items) = &json else {
        return Err(Error::internal(
            "the error_code_table document is not a JSON array",
        ));
    };
    let mut entries = Vec::with_capacity(items.len());
    for (i, v) in items.iter().enumerate() {
        let e = Obj::of("error_code_table", format!("[{i}]"), v)?;
        e.need(&["code", "name"])?;
        entries.push(ErrorCodeEntry {
            code: e.int32("code")?,
            name: e.string("name")?,
        });
    }
    Ok(ErrorCodeTable::from_entries(entries))
}

/// Decode one `live_handles` document: handle kind to live count.
pub(crate) fn live_handles(bytes: &[u8]) -> Result<BTreeMap<String, u64>> {
    let json = parse("live_handles", bytes)?;
    let o = Obj::of("live_handles", "", &json)?;
    o.map
        .keys()
        .map(|k| Ok((k.clone(), o.uint64(k)?)))
        .collect()
}

// ---------------------------------------------------------------- build_info

/// Decode `build_info`, already strictly parsed by the loader, into its public
/// form. A field of the wrong type is a malformed `build_info`, which the
/// caller maps to the artifact-corrupt class.
pub(crate) fn build_info(
    map: &Map<String, Json>,
    raw: &[u8],
) -> std::result::Result<BuildInfo, String> {
    let o = Obj {
        doc: "build_info",
        at: String::new(),
        map,
    };
    let text = |k: &str| o.string(k).map_err(|e| e.to_string());
    let int = |k: &str| {
        o.get(k)
            .and_then(Json::as_i64)
            .ok_or_else(|| format!("{k} is not an integer"))
    };
    let caps = match o.object("capabilities").map_err(|e| e.to_string())? {
        None => return Err("capabilities is missing".to_string()),
        Some(c) => {
            c.need(&["input_formats", "export_formats", "doc_flags", "features"])
                .map_err(|e| e.to_string())?;
            Capabilities {
                input_formats: c.strings("input_formats").map_err(|e| e.to_string())?,
                export_formats: c.strings("export_formats").map_err(|e| e.to_string())?,
                doc_flags: c.strings("doc_flags").map_err(|e| e.to_string())?,
                features: c.strings("features").map_err(|e| e.to_string())?,
            }
        }
    };
    o.need(&[
        "abi_fingerprint",
        "clickhouse_version",
        "channel",
        "clickhouse_minor",
        "clickhouse_commit",
        "core_commit",
        "build",
        "inputs_sha256",
        "os",
        "arch",
        "toolchain",
    ])
    .map_err(|e| e.to_string())?;
    // Read as an object, so a value of another type is refused.
    o.object("toolchain").map_err(|e| e.to_string())?;
    Ok(BuildInfo {
        schema: int("schema")?,
        abi: int("abi")?,
        abi_fingerprint: text("abi_fingerprint")?,
        clickhouse_version: text("clickhouse_version")?,
        channel: text("channel")?,
        clickhouse_minor: text("clickhouse_minor")?,
        clickhouse_commit: text("clickhouse_commit")?,
        core_commit: text("core_commit")?,
        build: text("build")?,
        inputs_sha256: text("inputs_sha256")?,
        os: text("os")?,
        arch: text("arch")?,
        toolchain: map.get("toolchain").cloned().unwrap_or(Json::Null),
        capabilities: caps,
        raw: raw.to_vec(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::abi2::vocab_gen::{DefaultKind, FilterOutcome, Outcome, Reason, Source, Verdict};

    fn internal(e: Error) -> String {
        match e {
            Error::Internal(c) => c.message.to_lossy().into_owned(),
            other => panic!("want an internal error, got {other:?}"),
        }
    }

    #[test]
    fn a_duplicate_key_is_internal_at_any_depth() {
        let msg = internal(row(br#"{"outcome":"accepted","cols":[{"name":"a","null":false,"src":"input","null":true}]}"#).unwrap_err());
        assert!(msg.contains("duplicate"), "{msg}");
        let msg = internal(row(br#"{"outcome":"accepted","outcome":"rejected"}"#).unwrap_err());
        assert!(msg.contains("duplicate") && msg.contains("row"), "{msg}");
    }

    #[test]
    fn a_wrong_json_type_names_the_document_and_the_key() {
        let msg = internal(row(br#"{"outcome":"accepted","cols":"x"}"#).unwrap_err());
        assert!(msg.contains("row") && msg.contains("cols"), "{msg}");
        let msg = internal(
            row(br#"{"outcome":"accepted","cols":[{"name":"a","src":"input","null":"no"}]}"#)
                .unwrap_err(),
        );
        assert!(msg.contains("null"), "{msg}");
    }

    #[test]
    fn a_name_arrives_as_bytes_whether_plain_or_base64() {
        // "AP8=" is the two bytes 00 FF: not valid UTF-8.
        let r = row(br#"{"outcome":"accepted","cols":[
                {"name":"plain\u0000nul","null":false,"src":"input","stored":"1"},
                {"name_b64":"AP8=","null":false,"src":"input","stored":"2"}]}"#)
        .unwrap();
        assert_eq!(r.columns[0].column.as_bytes(), b"plain\0nul");
        assert_eq!(r.columns[1].column.as_bytes(), &[0x00, 0xff]);
        assert!(!r.columns[1].column.is_utf8());
    }

    #[test]
    fn a_name_with_both_spellings_or_neither_is_internal() {
        let both = row(
            br#"{"outcome":"accepted","cols":[{"name":"a","name_b64":"YQ==","null":false,"src":"input"}]}"#,
        )
        .unwrap_err();
        assert!(internal(both).contains("both"));
        let neither =
            row(br#"{"outcome":"accepted","cols":[{"null":false,"src":"input"}]}"#).unwrap_err();
        assert!(internal(neither).contains("neither"));
    }

    #[test]
    fn a_data_derived_string_surfaces_either_spelling_as_bytes() {
        let r = row(
            br#"{"outcome":"rejected","code":27,"err_b64":"/w==","cols":[
                {"name":"a","null":false,"src":"input","stored_b64":"/gA=","value_b64":"/gA="}]}"#,
        )
        .unwrap();
        assert_eq!(r.err_msg.as_bytes(), &[0xff]);
        assert_eq!(r.columns[0].text.as_bytes(), &[0xfe, 0x00]);
        assert_eq!(
            r.columns[0].value.as_ref().map(RawText::as_bytes),
            Some(&[0xfe, 0x00][..])
        );
        // Both spellings of one field is a document that breaks its own schema.
        let msg =
            internal(row(br#"{"outcome":"accepted","err":"x","err_b64":"eA=="}"#).unwrap_err());
        assert!(msg.contains("both"), "{msg}");
    }

    #[test]
    fn values_is_the_subset_whose_source_is_stored() {
        let r = row(br#"{"outcome":"accepted","cols":[
                {"name":"a","null":false,"src":"input","stored":"1"},
                {"name":"b","null":false,"src":"ephemeral_input"},
                {"name":"c","null":false,"src":"default_generated","stored":"9"},
                {"name":"d","null":false,"src":"skipped"}]}"#)
        .unwrap();
        assert_eq!(r.columns.len(), 4);
        let stored: Vec<&[u8]> = r.values.iter().map(|v| v.column.as_bytes()).collect();
        assert_eq!(stored, vec![&b"a"[..], &b"c"[..]]);
        assert!(r.columns[2].is_stored && !r.columns[1].is_stored);
    }

    /// A batch and an insert with an undecided row carry no `partition_count`,
    /// no `engine_rows` and no `partition_id`: each is `None`, never 0 or empty,
    /// and a count of 0 is 0.
    #[test]
    fn an_absent_count_stays_absent() {
        let b = batch(
            br#"{"outcome":"accepted","code":0,"rows_read":1,"rows_skipped":0,
                "rows":[{"outcome":"accepted","code":0,"verdict":"d","verdict_code":-2}]}"#,
            None,
        )
        .unwrap();
        assert_eq!(b.partition_count, None);
        assert!(b.engine_rows.is_none() && b.rows[0].partition_id.is_none());
        let ins = |outcome: &str, count: &str| {
            let doc = format!(
                r#"{{"outcome":"{outcome}","code":0,"rows_read":1,"rows_skipped":0,"rows_undecided":1{count}}}"#
            );
            insert_result(doc.as_bytes(), None).unwrap().partition_count
        };
        assert_eq!(ins("accepted", ""), None);
        assert_eq!(ins("rejected", r#","partition_count":0"#), Some(0));
    }

    /// Both shapes a library writes for a source that is not stored show no
    /// value, no NULL and no `Computed` entry; `is_stored` in the document is
    /// the fact of its `src`.
    #[test]
    fn an_entry_that_is_not_stored_shows_no_value() {
        for (src, stored) in [
            ("input", true),
            ("default", true),
            ("default_substituted", true),
            ("input_substituted", true),
            ("default_generated", true),
            ("absent", true),
            ("materialized_input", true),
            ("default_override", true),
            ("skipped", false),
            ("ephemeral_input", false),
            ("default_expr_unsupported", false),
            ("default_volatile_unresolved", false),
            ("default_pending", false),
            ("default_deferred", false),
            ("materialized_deferred", false),
        ] {
            for (null, members) in [
                (false, r#""null":false"#),
                (
                    true,
                    r#""stored":"null","value_b64":"bnVsbA==","null":true"#,
                ),
            ] {
                let doc = format!(
                    r#"{{"outcome":"accepted","computed":[],"cols":[{{"name":"id","src":"{src}","is_stored":{stored},{members}}}]}}"#
                );
                let r = row(doc.as_bytes()).unwrap();
                let v = &r.columns[0];
                assert!(v.source.is_known(), "{src}");
                assert_eq!(v.is_stored, stored, "{src}");
                assert_eq!(r.values.len(), usize::from(stored), "{src}");
                if stored {
                    assert_eq!(v.null, null, "{src}");
                } else {
                    assert!(v.text.as_bytes().is_empty(), "{src}: {v:?}");
                    assert!(v.value.is_none() && !v.null, "{src}: {v:?}");
                    assert!(r.computed.is_empty(), "{src}");
                }
            }
        }
    }

    #[test]
    fn default_override_is_a_stored_source_and_default_deferred_is_not() {
        let r = row(br#"{"outcome":"accepted","cols":[
                {"name":"a","null":false,"src":"default_override","stored":"5"},
                {"name":"b","null":false,"src":"default_deferred","stored":""}]}"#)
        .unwrap();
        assert_eq!(r.columns[0].source, Source::DefaultOverride);
        assert!(r.columns[0].is_stored && !r.columns[1].is_stored);
        assert_eq!(r.columns[0].text.as_bytes(), b"5");
        assert_eq!(r.values.len(), 1);
        assert_eq!(r.values[0].column.as_bytes(), b"a");
    }

    /// Rule r3: an unlisted source is its `Unknown`, for that column alone, not
    /// stored, and the row decodes on; an absent one is still malformed.
    #[test]
    fn an_unlisted_source_is_its_unknown_and_the_row_decodes_on() {
        let r = row(br#"{"outcome":"accepted","cols":[
                {"name":"a","null":false,"src":"from_the_future","stored":"1"},
                {"name":"b","null":false,"src":"input","stored":"2"}]}"#)
        .unwrap();
        assert_eq!(
            r.columns[0].source,
            Source::Unknown("from_the_future".into())
        );
        assert!(!r.columns[0].source.is_known() && !r.columns[0].is_stored);
        assert_eq!(r.columns[0].text.as_bytes(), b"1");
        assert_eq!(r.columns[1].source, Source::Input);
        assert_eq!(r.values.len(), 1);
        let msg = internal(
            row(br#"{"outcome":"accepted","cols":[{"name":"a","null":false}]}"#).unwrap_err(),
        );
        assert!(msg.contains("src"), "{msg}");
    }

    /// Rules r2 and r3: an unknown member is ignored, and an unlisted outcome or
    /// verdict is its `Unknown`, never accepted and never an answer.
    #[test]
    fn an_unknown_outcome_is_its_unknown_and_unknown_keys_are_ignored() {
        let r =
            row(br#"{"outcome":"verdict_from_the_future","brand_new_key":{"x":[1,2]}}"#).unwrap();
        assert_eq!(
            r.outcome,
            Outcome::Unknown("verdict_from_the_future".into())
        );
        assert!(!r.outcome.is_known() && r.outcome != Outcome::Accepted);
        let f = filter_result(br#"{"outcome":"nope","verdicts":"tfedz"}"#).unwrap();
        assert_eq!(f.outcome, FilterOutcome::Unknown("nope".into()));
        assert_eq!(
            f.verdicts,
            vec![
                Verdict::True,
                Verdict::False,
                Verdict::Error,
                Verdict::Decline,
                Verdict::Unknown("z".into())
            ]
        );
        assert!(f.verdicts[2..].iter().all(|v| !v.answered()));
        assert_eq!(f.verdicts[4].as_char(), 'z');
    }

    #[test]
    fn a_transform_reads_its_lossy_fact_from_the_vocabulary() {
        let r = row(br#"{"outcome":"accepted","transformed":[
                {"column":"x","input":"256","stored":"0","reason":"overflow_wrap","row":3},
                {"column":"y","input":"a","stored":"b","reason":"reformat"},
                {"column":"z","input":"a","stored":"b","reason":"some_new_reason"}]}"#)
        .unwrap();
        assert!(r.transformed[0].lossy);
        assert_eq!(r.transformed[0].row, 3);
        assert!(!r.transformed[1].lossy);
        // A reason the description does not list is its `Unknown`, keeps its
        // spelling and takes the fallback's fact (value_changed: lossy).
        assert_eq!(r.transformed[0].reason, Reason::OverflowWrap);
        assert_eq!(
            r.transformed[2].reason,
            Reason::Unknown("some_new_reason".into())
        );
        assert_eq!(r.transformed[2].reason.as_str(), "some_new_reason");
        assert!(r.transformed[2].lossy);
    }

    #[test]
    fn framing_keeps_unknown_as_none_never_false_or_empty() {
        let b = batch(
            br#"{"outcome":"accepted","rows":[],"unconsumed":[{"off":4,"len":2}],
                "framing":{"bom_skipped":null,"container":null,"header":null}}"#,
            None,
        )
        .unwrap();
        let f = b.framing.expect("framing is present");
        assert_eq!(f.bom_skipped, None);
        assert_eq!(f.header, None);
        assert_eq!(f.container, None);
        assert_eq!(b.unconsumed, vec![Span { off: 4, len: 2 }]);

        let b = batch(
            br#"{"outcome":"accepted","rows":[],"unconsumed":[],
                "framing":{"bom_skipped":false,"container":"array",
                           "header":{"consumed":true,"lines":1,"names":[{"name":"a"},{"name_b64":"AP8="}]}}}"#,
            None,
        )
        .unwrap();
        let f = b.framing.unwrap();
        assert_eq!(f.bom_skipped, Some(false));
        assert_eq!(f.container.as_deref(), Some("array"));
        let h = f.header.unwrap();
        assert!(h.consumed);
        assert_eq!(h.names[1].as_bytes(), &[0x00, 0xff]);
    }

    #[test]
    fn a_declined_exports_payload_is_absent_whatever_the_buffer() {
        // The library returns a NULL out_export for a declined export (builds up
        // to 20261011.105019 returned a non-NULL, zero-length buffer): the
        // document's export_declined decides, never the buffer.
        for doc in [
            &br#"{"outcome":"rejected","row_spans":[{"off":0,"len":1}],"export_declined":"only accepted batches export"}"#[..],
            &br#"{"outcome":"rejected","row_spans":[{"off":0,"len":1}],"export_declined_b64":"/w=="}"#[..],
        ] {
            for buffer in [Vec::new(), b"x".to_vec()] {
                let b = batch(doc, Some(buffer)).unwrap();
                assert_eq!(b.payload, None);
                assert_eq!(b.spans, None);
                assert!(!b.export_declined.as_bytes().is_empty());
            }
        }
        // An accepted zero-row export is present and empty.
        let b = batch(
            br#"{"outcome":"accepted","row_spans":[],"export_declined":""}"#,
            Some(Vec::new()),
        )
        .unwrap();
        assert_eq!(b.payload, Some(Vec::new()));
        assert_eq!(b.spans, Some(Vec::new()));
        // No export asked for.
        assert_eq!(
            batch(br#"{"outcome":"accepted"}"#, None).unwrap().payload,
            None
        );
    }

    /// The cases all four bindings read: one entry per row, counted from 0.
    #[test]
    fn row_positions_are_decoded() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../tests/fixtures/abi-v2/row-positions.json"
        );
        let Ok(raw) = std::fs::read(path) else {
            eprintln!("SKIP: no shared fixtures here (a copy of rust/ alone)");
            return;
        };
        let data: Json = serde_json::from_slice(&raw).unwrap();
        let cases = data["cases"].as_array().unwrap();
        assert!(cases.len() >= 10);
        for c in cases {
            let b = batch(c["document"].to_string().as_bytes(), None).unwrap();
            let want: Option<Vec<Option<u64>>> =
                serde_json::from_value(c["row_positions"].clone()).unwrap();
            assert_eq!(b.row_positions, want, "{}", c["id"]);
            assert_eq!(b.spans, None, "{}", c["id"]);
            assert!(want.is_none_or(|w| w.len() == b.rows.len()), "{}", c["id"]);
        }
        let declined =
            br#"{"outcome":"rejected","code":27,"row_positions":[0],"export_declined":"refused"}"#;
        assert_eq!(batch(declined, None).unwrap().row_positions, None);
        let span =
            br#"{"outcome":"accepted","code":0,"row_positions":[{"off":0,"len":1}],"rows":[]}"#;
        assert!(matches!(batch(span, None), Err(Error::Internal(_))));
    }

    #[test]
    fn a_batch_carries_its_payload_spans_and_counts() {
        let b = batch(
            br#"{"outcome":"accepted","rows_read":"9007199254740993","rows_skipped":1,
                "rows_passed":2,"rows_cut":1,"partition_count":null,
                "engine_rows":[[{"name":"a","stored":"1","null":false,"value_b64":"MQ=="}]],"row_spans":[{"off":0,"len":5}],
                "rows":[{"outcome":"accepted","partition_id":"202601","input_span":{"off":0,"len":3}}],
                "unconsumed":[],"framing":{"bom_skipped":null,"container":null,"header":null}}"#,
            Some(b"{\"a\":1}\n".to_vec()),
        )
        .unwrap();
        // Beyond 2^53 it travels as a string and is read without a float.
        assert_eq!(b.rows_read, 9_007_199_254_740_993);
        assert_eq!(b.partition_count, None);
        assert_eq!(b.payload.as_deref(), Some(&b"{\"a\":1}\n"[..]));
        assert_eq!(b.spans, Some(vec![Some(Span { off: 0, len: 5 })]));
        assert_eq!(
            b.rows[0].partition_id.as_ref().map(RawText::as_bytes),
            Some(&b"202601"[..])
        );
        assert_eq!(b.rows[0].input_span, Some(Span { off: 0, len: 3 }));
        let cell = &b.engine_rows.as_ref().expect("engine rows")[0][0];
        assert_eq!(cell.column.as_bytes(), b"a");
        assert_eq!(cell.text.as_bytes(), b"1");
        assert!(!cell.null);
        assert_eq!(cell.value.as_ref().map(RawText::as_bytes), Some(&b"1"[..]));
    }

    #[test]
    fn a_schema_description_reads_the_default_kind_vocabulary() {
        let d = schema_description(
            br#"{"columns":[
                {"name":"a","type":"UInt8","default_kind":"","default_expression":""},
                {"name":"b","type":"DateTime","default_kind":"MATERIALIZED","default_expression":"now()"},
                {"name_b64":"AP8=","type":"String","default_kind":"EPHEMERAL","default_expression":""}]}"#,
        )
        .unwrap();
        assert_eq!(d.columns[0].default_kind, DefaultKind::None);
        assert_eq!(d.columns[1].default_kind, DefaultKind::Materialized);
        assert_eq!(d.columns[1].default_expr.as_bytes(), b"now()");
        assert_eq!(d.columns[2].name.as_bytes(), &[0x00, 0xff]);
        // Rule r3: an unlisted kind is its `Unknown`, and the column decodes on.
        let d = schema_description(
            br#"{"columns":[{"name":"a","type":"X","default_kind":"MAYBE"},{"name":"b","type":"Y"}]}"#,
        )
        .unwrap();
        assert_eq!(
            d.columns[0].default_kind,
            DefaultKind::Unknown("MAYBE".into())
        );
        assert!(!d.columns[0].default_kind.is_known());
        assert_eq!(d.columns[0].r#type.as_bytes(), b"X");
        assert_eq!(d.columns[1].default_kind, DefaultKind::None);
    }

    #[test]
    fn a_schema_description_reads_the_server_and_replicated_members() {
        const COLS: &str =
            r#""columns":[{"name":"k","type":"UInt8","default_kind":"","default_expression":""}]"#;
        let doc = |extra: &str| schema_description(format!("{{{COLS}{extra}}}").as_bytes());

        // Absent: the document is the one from before servers existed.
        let d = doc("").unwrap();
        assert!(d.server.is_none() && d.replicated.is_none() && d.columns.len() == 1);

        // A server described by {}: the image zone, settings {}.
        let d = doc(r#","server":{"timezone":"UTC","settings":{}}"#).unwrap();
        let s = d.server.expect("server");
        assert_eq!(s.timezone, "UTC");
        assert!(s.settings.is_empty());

        // A setting.
        let d =
            doc(r#","server":{"timezone":"Asia/Tokyo","settings":{"max_threads":"8"}}"#).unwrap();
        let s = d.server.expect("server");
        assert_eq!(s.timezone, "Asia/Tokyo");
        assert_eq!(
            s.settings.get("max_threads").map(RawText::as_bytes),
            Some(&b"8"[..])
        );
        assert_eq!(s.settings.len(), 1);

        // A Replicated engine's resolved path, a name in its _b64
        // form, and members no description names (rule r2), all ignored.
        let d = doc(
            r#","server":{"timezone":"UTC","settings":{},"x_future":1},
            "replicated":{"zookeeper_path":"/clickhouse/tables/01/db/t","replica_name_b64":"/3Ix","x_future":{"a":[1]}},
            "x_future_top":[1]"#,
        )
        .unwrap();
        assert_eq!(d.server.expect("server").timezone, "UTC");
        let r = d.replicated.expect("replicated");
        assert_eq!(r.zookeeper_path.as_bytes(), b"/clickhouse/tables/01/db/t");
        assert_eq!(r.replica_name.as_bytes(), b"\xffr1");

        // Refusals: each an Error::Internal naming the document.
        for (name, extra) in [
            ("server not an object", r#","server":"UTC""#),
            (
                "a setting that is not a string",
                r#","server":{"timezone":"UTC","settings":{"max_threads":8}}"#,
            ),
            (
                "timezone not a string",
                r#","server":{"timezone":1,"settings":{}}"#,
            ),
            (
                "a path in both forms",
                r#","replicated":{"zookeeper_path":"/a","zookeeper_path_b64":"L2E=","replica_name":"r"}"#,
            ),
            (
                "a replica name not base64",
                r#","replicated":{"zookeeper_path":"/a","replica_name_b64":"*"}"#,
            ),
        ] {
            let err = doc(extra).unwrap_err();
            assert!(
                matches!(err, Error::Internal(_)) && err.to_string().contains("schema_description"),
                "{name}: {err:?}"
            );
        }
    }

    #[test]
    fn an_insert_result_reads_rows_undecided_reasons_one_to_one() {
        let doc = |extra: &str| {
            insert_result(
                format!(r#"{{"outcome":"accepted","rows_read":3{extra}}}"#).as_bytes(),
                None,
            )
        };
        // Two reasons, keys verbatim.
        let r = doc(
            r#","rows_undecided":3,"rows_undecided_reasons":{"admission-memory-budget":1,"drawn-value":2}"#,
        )
        .unwrap();
        let want: BTreeMap<String, u64> = [("admission-memory-budget", 1), ("drawn-value", 2)]
            .into_iter()
            .map(|(k, v)| (k.to_string(), v))
            .collect();
        assert_eq!(r.rows_undecided_reasons, Some(want));
        // `{}` (a filter and nothing undecided) is not absent.
        let r = doc(r#","rows_undecided":0,"rows_undecided_reasons":{}"#).unwrap();
        assert_eq!(r.rows_undecided_reasons, Some(BTreeMap::new()));
        // Absent (no filter).
        assert_eq!(doc("").unwrap().rows_undecided_reasons, None);
        // A wrong type, a wrong value type and a count below 1 are decode errors.
        for (name, extra) in [
            ("not an object", r#","rows_undecided_reasons":[1]"#),
            (
                "a string count",
                r#","rows_undecided_reasons":{"drawn-value":"x"}"#,
            ),
            (
                "a float count",
                r#","rows_undecided_reasons":{"drawn-value":1.5}"#,
            ),
            ("zero", r#","rows_undecided_reasons":{"drawn-value":0}"#),
            (
                "negative",
                r#","rows_undecided_reasons":{"drawn-value":-1}"#,
            ),
        ] {
            let err = doc(extra).unwrap_err();
            assert!(
                matches!(err, Error::Internal(_)) && err.to_string().contains("insert_result"),
                "{name}: {err:?}"
            );
        }
    }

    #[test]
    fn the_error_code_table_looks_up_by_code_and_exact_name() {
        let t = error_code_table(
            br#"[{"code":0,"name":"OK"},{"code":27,"name":"CANNOT_PARSE_INPUT_ASSERTION_FAILED"}]"#,
        )
        .unwrap();
        assert_eq!(t.name(27), Some("CANNOT_PARSE_INPUT_ASSERTION_FAILED"));
        assert_eq!(t.code("OK"), Some(0));
        assert_eq!(t.name(5), None);
        assert_eq!(t.code("ok"), None);
        assert_eq!(t.iter().count(), 2);
        assert!(error_code_table(br#"{"not":"an array"}"#).is_err());
    }

    #[test]
    fn live_handles_decodes_into_a_map() {
        let m = live_handles(br#"{"chs_schema":2,"chs_filter":0}"#).unwrap();
        assert_eq!(m.get("chs_schema"), Some(&2));
        assert_eq!(m.get("chs_filter"), Some(&0));
    }

    /// The batch's own `unsupported_settings` (ABI v2, public issue #544).
    #[test]
    fn a_batch_carries_its_own_unsupported_settings() {
        let b = batch(
            br#"{"outcome":"accepted","unsupported_settings":[{"name":"session_timezone"},{"name_b64":"/w=="}]}"#,
            None,
        )
        .unwrap();
        let names: Vec<&[u8]> = b
            .unsupported_settings
            .iter()
            .map(RawText::as_bytes)
            .collect();
        assert_eq!(names, vec![&b"session_timezone"[..], &[0xff][..]]);
        let docs: [&[u8]; 3] = [
            br#"{"outcome":"accepted"}"#,
            br#"{"outcome":"accepted","unsupported_settings":null}"#,
            br#"{"outcome":"accepted","unsupported_settings":[]}"#,
        ];
        for doc in docs {
            let b = batch(doc, None).unwrap();
            assert!(b.unsupported_settings.is_empty(), "{b:?}");
        }
        internal(batch(br#"{"unsupported_settings":["session_timezone"]}"#, None).unwrap_err());
    }

    #[test]
    fn unsupported_settings_are_name_objects_and_surface_as_bytes() {
        // The row-level member is REMOVED (ABI v2 batch 2): a row document that
        // still carries one decodes on, as an unknown member (rule r2).
        let r = row(
            br#"{"outcome":"accepted","unsupported_settings":[{"name":"a_setting"},{"name_b64":"AP8="}]}"#,
        )
        .unwrap();
        assert_eq!(r.outcome, Outcome::Accepted);
        let f = filter_result(
            br#"{"outcome":"ok","verdicts":"t","unsupported_settings":[{"name":"x"}]}"#,
        )
        .unwrap();
        assert_eq!(f.unsupported_settings[0].as_bytes(), b"x");
        // A bare string is not a name object.
        assert!(filter_result(br#"{"outcome":"ok","unsupported_settings":["x"]}"#).is_err());
    }

    /// ABI v2 batch 2: the refusal members, the decline `reason`s, and the
    /// export's column list and decline reason, each read off the document.
    #[test]
    fn a_refusal_carries_its_site_row_and_reason() {
        let r = row(
            br#"{"outcome":"unsupported","code":-2,"reason":"a-catalog-id","refused_at":"body_read",
                "verdict":"d","verdict_code":-2,"verdict_reason":"another-id"}"#,
        )
        .unwrap();
        assert_eq!(r.err_code, -2);
        assert_eq!(r.reason.as_deref(), Some("a-catalog-id"));
        assert_eq!(r.refused_at, Some(RefusalSite::BodyRead));
        assert_eq!(r.refused_row, None);
        assert_eq!(r.verdict_code, -2);
        assert_eq!(r.verdict_reason.as_deref(), Some("another-id"));
        // Absent is None, never an empty string or a default site.
        let r = row(br#"{"outcome":"accepted","code":0}"#).unwrap();
        assert_eq!(
            (r.reason, r.refused_at, r.refused_row, r.verdict_reason),
            (None, None, None, None)
        );

        let b = batch(
            br#"{"outcome":"rejected","code":27,"refused_at":"row","refused_row":3,"rows_read":4,
                "export_columns":[{"name":"a"},{"name_b64":"AP8="}],
                "export_declined":"","export_declined_reason":null,
                "row_spans":[{"off":0,"len":2},null,{"off":2,"len":2}]}"#,
            Some(b"xxxx".to_vec()),
        )
        .unwrap();
        assert_eq!(b.refused_at, Some(RefusalSite::Row));
        assert_eq!(b.refused_row, Some(3));
        assert_eq!(b.reason, None);
        let cols: Vec<&[u8]> = b
            .export_columns
            .as_ref()
            .unwrap()
            .iter()
            .map(RawText::as_bytes)
            .collect();
        assert_eq!(cols, vec![&b"a"[..], &[0x00, 0xff][..]]);
        // One entry per row, `null` for a row that was not exported.
        assert_eq!(
            b.spans,
            Some(vec![
                Some(Span { off: 0, len: 2 }),
                None,
                Some(Span { off: 2, len: 2 })
            ])
        );

        let b = batch(
            br#"{"outcome":"unsupported","code":-2,"reason":"r-id","refused_at":"call",
                "export_declined":"nope","export_declined_reason":"export-id"}"#,
            None,
        )
        .unwrap();
        assert_eq!(b.reason.as_deref(), Some("r-id"));
        assert_eq!(b.refused_at, Some(RefusalSite::Call));
        assert_eq!(b.export_declined_reason.as_deref(), Some("export-id"));
        assert_eq!(b.export_columns, None);

        let f = filter_result(
            br#"{"outcome":"unsupported","code":-2,"reason":"f-id","refused_at":"body_step",
                "verdicts":"d","errors":[{"row":0,"code":-2,"reason":"e-id","err":"m"}]}"#,
        )
        .unwrap();
        assert_eq!(f.reason.as_deref(), Some("f-id"));
        assert_eq!(f.refused_at, Some(RefusalSite::BodyStep));
        assert_eq!(f.errors[0].reason.as_deref(), Some("e-id"));
        // A site the description does not list is its Unknown (rule r3).
        let f = filter_result(br#"{"outcome":"rejected","refused_at":"somewhere_new"}"#).unwrap();
        assert_eq!(
            f.refused_at,
            Some(RefusalSite::Unknown("somewhere_new".into()))
        );
    }

    /// An `e` row, one the filter threw on, fails the call at `where`:
    /// a listed site, never `row`; a site nobody lists yet is still `Unknown`.
    #[test]
    fn an_insert_whose_where_threw_is_refused_at_where() {
        let doc = |site: &str| {
            format!(
                r#"{{"outcome":"rejected","code":72,"err":"Cannot parse number","refused_at":"{site}",
                "rows_read":3,"rows_skipped":0,"rows_passed":0,"rows_cut":0,"rows_undecided":0,
                "unsupported_settings":[],"framing":{{"bom_skipped":false,"container":null,"header":null}}}}"#
            )
        };
        let ins = insert_result(doc("where").as_bytes(), None).unwrap();
        assert_eq!(ins.refused_at, Some(RefusalSite::Where));
        assert_ne!(ins.refused_at, Some(RefusalSite::Row));
        assert!(ins.refused_at.as_ref().is_some_and(RefusalSite::is_known));
        assert_eq!(ins.outcome, Outcome::Rejected);
        assert_eq!(ins.err_code, 72);
        assert_eq!(ins.err_msg.as_bytes(), b"Cannot parse number");
        assert_eq!(ins.output, None);
        let future = insert_result(doc("a_site_nobody_listed").as_bytes(), None).unwrap();
        assert_eq!(
            future.refused_at,
            Some(RefusalSite::Unknown("a_site_nobody_listed".into()))
        );
    }

    #[test]
    fn a_schema_description_carries_posture_support_and_b64_server_settings() {
        let d = schema_description(
            br#"{"posture":"load",
                "columns":[
                  {"name":"a","type":"UInt8","default_kind":"","default_expression":""},
                  {"name":"b","type":"UInt8","default_kind":"DEFAULT","default_expression":"a",
                   "default_support":"deferred","default_support_reason":"why-id"}],
                "server":{"timezone":"UTC","settings":{"s":"v","raw":{"b64":"AP8="}}}}"#,
        )
        .unwrap();
        assert_eq!(d.posture, Some(Posture::Load));
        assert_eq!(d.columns[0].default_support, None);
        assert_eq!(d.columns[1].default_support, Some(DefaultSupport::Deferred));
        assert_eq!(
            d.columns[1].default_support_reason.as_deref(),
            Some("why-id")
        );
        let s = d.server.unwrap().settings;
        assert_eq!(s["s"].as_bytes(), b"v");
        assert_eq!(s["raw"].as_bytes(), &[0x00, 0xff]);
        // Absent posture is create, as None.
        let d = schema_description(br#"{"columns":[]}"#).unwrap();
        assert_eq!(d.posture, None);
        // An object that is not the b64 form breaks the document's schema.
        for bad in [
            br#"{"columns":[],"server":{"settings":{"x":{"b64":"!!"}}}}"#.as_slice(),
            br#"{"columns":[],"server":{"settings":{"x":{"other":"AP8="}}}}"#.as_slice(),
            br#"{"columns":[],"server":{"settings":{"x":7}}}"#.as_slice(),
        ] {
            internal(schema_description(bad).unwrap_err());
        }
    }

    #[test]
    fn the_raw_value_comes_from_value_b64_alone() {
        let r = row(br#"{"outcome":"accepted","cols":[
                {"name":"s","null":false,"src":"input","stored":"\"a\"","value_b64":"YQ=="},
                {"name":"t","null":false,"src":"input","stored":"1"}],
              "computed":[{"name":"m","kind":"MATERIALIZED","stored":"2","value_b64":"Mg=="}]}"#)
        .unwrap();
        assert_eq!(
            r.columns[0].value.as_ref().map(RawText::as_bytes),
            Some(&b"a"[..])
        );
        assert_eq!(r.columns[1].value, None);
        assert_eq!(
            r.computed[0].value.as_ref().map(RawText::as_bytes),
            Some(&b"2"[..])
        );
        // Base64 outside the standard alphabet is a document that breaks its own schema.
        let msg = internal(
            row(br#"{"outcome":"accepted","cols":[{"name":"s","null":false,"src":"input","value_b64":"!!"}]}"#)
                .unwrap_err(),
        );
        assert!(msg.contains("value_b64"), "{msg}");
    }

    #[test]
    fn a_discovery_document_carries_its_columns_and_the_joined_sql() {
        let d = discovery(
            br#"{"columns":[{"name":"a","declaration":"`a` UInt8","type":"UInt8"},
                           {"name_b64":"AP8=","declaration_b64":"/g=="}],
                 "columns_sql":"`a` UInt8"}"#,
        )
        .unwrap();
        assert_eq!(d.columns[0].name.as_bytes(), b"a");
        assert_eq!(d.columns[0].declaration.as_bytes(), b"`a` UInt8");
        assert_eq!(d.columns[1].name.as_bytes(), &[0x00, 0xff]);
        assert_eq!(d.columns[1].declaration.as_bytes(), &[0xfe]);
        assert_eq!(d.columns_sql.as_bytes(), b"`a` UInt8");
    }

    #[test]
    fn a_document_that_is_not_json_is_internal() {
        assert!(internal(row(b"{not json").unwrap_err()).contains("does not decode"));
        assert!(row(br#"{"outcome":"accepted","x":inf}"#).is_err());
    }

    /// A schema_description, on a server, whose top-level
    /// filter_declined_settings is `list`.
    fn declined(list: &str) -> Result<SchemaDescription> {
        let doc = format!(
            r#"{{"columns":[{{"name":"k","type":"UInt8","default_kind":"","default_expression":""}}],"filter_declined_settings":{list},"server":{{"timezone":"UTC","settings":{{"final":"1"}}}}}}"#
        );
        schema_description(doc.as_bytes())
    }

    #[test]
    fn filter_declined_settings_empty_and_absent_are_empty() {
        let d = declined("[]").unwrap();
        assert!(d.filter_declined_settings.is_empty());
        let absent =
            schema_description(br#"{"columns":[],"server":{"timezone":"UTC","settings":{}}}"#)
                .unwrap();
        assert!(absent.filter_declined_settings.is_empty());
    }

    #[test]
    fn filter_declined_settings_keep_the_document_order_bytes_and_unknown_values() {
        let d = declined(
            r#"[{"name":"aggregate_functions_null_for_empty","tier":"predicate","layer":"defaults","x_future":1},
                {"name":"final","tier":"result-content","layer":"server"},
                {"name":"additional_result_filter","tier":"result-content","layer":"schema"},
                {"name_b64":"eP95","tier":"predicate-unflipped","layer":"schema"},
                {"name":"x_future_setting","tier":"x_future_tier","layer":"x_future_layer","x_future_obj":{"a":[1]}}]"#,
        )
        .unwrap();
        let got = d.filter_declined_settings;
        // The document's own order, never re-sorted (here not name order).
        let names: Vec<&[u8]> = got.iter().map(|e| e.name.as_bytes()).collect();
        assert_eq!(
            names,
            vec![
                &b"aggregate_functions_null_for_empty"[..],
                &b"final"[..],
                &b"additional_result_filter"[..],
                &b"x\xffy"[..],
                &b"x_future_setting"[..],
            ]
        );
        let tiers: Vec<DeclinedTier> = got.iter().map(|e| e.tier.clone()).collect();
        assert_eq!(
            tiers,
            vec![
                DeclinedTier::Predicate,
                DeclinedTier::ResultContent,
                DeclinedTier::ResultContent,
                DeclinedTier::PredicateUnflipped,
                DeclinedTier::Unknown("x_future_tier".into()),
            ]
        );
        let layers: Vec<DeclinedLayer> = got.iter().map(|e| e.layer.clone()).collect();
        assert_eq!(
            layers,
            vec![
                DeclinedLayer::Defaults,
                DeclinedLayer::Server,
                DeclinedLayer::Schema,
                DeclinedLayer::Schema,
                DeclinedLayer::Unknown("x_future_layer".into()),
            ]
        );
        assert_eq!(got[4].tier.as_str(), "x_future_tier");
        assert_eq!(got[4].layer.as_str(), "x_future_layer");
        assert!(!got[4].tier.is_known() && got[0].tier.is_known());
        assert!(!got[4].layer.is_known() && got[0].layer.is_known());
    }

    #[test]
    fn filter_declined_settings_without_a_server_and_the_removed_server_list() {
        // A schema with no server lists its own layers all the same.
        let own = schema_description(
            br#"{"columns":[],"filter_declined_settings":[{"name":"final","tier":"result-content","layer":"schema"}]}"#,
        )
        .unwrap();
        assert!(own.server.is_none());
        assert_eq!(own.filter_declined_settings.len(), 1);
        assert_eq!(
            own.filter_declined_settings[0].name.as_bytes(),
            &b"final"[..]
        );
        assert_eq!(own.filter_declined_settings[0].layer, DeclinedLayer::Schema);
        // The removed server-level list is an unknown member now (rule r2):
        // the top-level list is the one decoded.
        let old = schema_description(
            br#"{"columns":[],"filter_declined_settings":[],"server":{"timezone":"UTC","settings":{},"filter_declined_settings":[{"name":"final","tier":"result-content"}]}}"#,
        )
        .unwrap();
        assert!(old.filter_declined_settings.is_empty());
        assert_eq!(old.server.unwrap().timezone, "UTC");
    }

    #[test]
    fn a_malformed_filter_declined_settings_is_internal() {
        for list in [
            r#"{"name":"final","tier":"predicate","layer":"server"}"#,
            r#"["final"]"#,
            r#"[{"name":"final","name_b64":"ZmluYWw=","tier":"predicate","layer":"server"}]"#,
            r#"[{"tier":"predicate","layer":"server"}]"#,
            r#"[{"name_b64":"*","tier":"predicate","layer":"server"}]"#,
            r#"[{"name":"final","tier":1,"layer":"server"}]"#,
            r#"[{"name":"final","tier":"predicate","layer":2}]"#,
        ] {
            let msg = internal(declined(list).unwrap_err());
            assert!(msg.contains("schema_description"), "{list}: {msg}");
        }
    }
}
