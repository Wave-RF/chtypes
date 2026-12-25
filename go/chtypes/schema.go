package chtypes

// schema.go — Schema, Filter and Block (bindings-v1.md sections 2 and 3). Each
// is safe for concurrent use: any number of goroutines may call one handle at
// once, and Close waits for the calls already inside that object (handle.go:
// calls hold the object's handle shared, Close takes it alone). The library
// makes every call on a compiled handle safe to run concurrently, so there is
// no lock around a call beyond this guard. Close is idempotent and any order
// is safe: a filter or a block holds a counted reference to its schema inside
// the library.

import (
	"context"
	"sync"

	"github.com/wave-rf/chtypes/go/v2/internal/abi2"
)

// Schema is a compiled table. Close releases it; a finalizer frees what the
// caller abandons. Pass it by pointer: a value copy is the same table, closed
// with the original, and go vet reports it.
type Schema struct {
	_   noCopy
	lib *Library
	*live[*abi2.Schema]
}

func newSchema(l *Library, h *abi2.Schema) *Schema {
	return &Schema{lib: l, live: &live[*abi2.Schema]{h: h}}
}

func (s *Schema) object() (string, bool, *live[*abi2.Schema]) {
	if s == nil {
		return "the schema", true, nil
	}
	return "the schema", false, s.live
}

// Close releases the schema, after the calls already inside it have returned.
// It is idempotent. A later call is a *UsageError, and so is closing a value this
// package did not make.
func (s *Schema) Close() error { return shut(s) }

// Describe returns the schema's columns (chs_schema_describe).
func (s *Schema) Describe() (SchemaDescription, error) {
	sl, err := hold(s)
	if err != nil {
		return SchemaDescription{}, err
	}
	defer sl.leave()
	raw, err := s.lib.document(func() (*abi2.Buf, *abi2.CallError) { return s.lib.tbl.SchemaDescribe(sl.native()) })
	if err != nil {
		return SchemaDescription{}, err
	}
	return decodeSchemaDescription(raw)
}

// Row previews one row (chs_preview_row).
func (s *Schema) Row(format Format, body []byte, opts ...RowOption) (RowResult, error) {
	return s.RowContext(context.Background(), format, body, opts...)
}

// RowContext is Row, canceled by ctx: when ctx is done before the call
// returns its answer, the call returns a *CanceledError whose Cause is
// context.Cause(ctx), and no result. A ctx that can never be done
// (context.Background) makes it exactly Row. See the package documentation,
// "Cancellation".
func (s *Schema) RowContext(ctx context.Context, format Format, body []byte, opts ...RowOption) (RowResult, error) {
	c := rowConfig(opts)
	sl, err := hold(s)
	if err != nil {
		return RowResult{}, err
	}
	defer sl.leave()
	arm, err := armCancel(ctx, s.lib.tbl, &c.insertOpts)
	if err != nil {
		return RowResult{}, err
	}
	settings, columns, options, err := callInputs(c)
	if err != nil {
		return RowResult{}, arm.finish(err)
	}
	raw, err := s.lib.document(func() (*abi2.Buf, *abi2.CallError) {
		return s.lib.tbl.PreviewRow(sl.native(), int32(format), body, settings, columns, options)
	})
	if err = arm.finish(err); err != nil {
		return RowResult{}, err
	}
	return decodeRow(raw)
}

// Rows previews a whole body (chs_preview_batch), optionally with a filter
// attached and an export of the accepted rows.
func (s *Schema) Rows(format Format, body []byte, opts ...RowsOption) (BatchResult, error) {
	return s.RowsContext(context.Background(), format, body, opts...)
}

// RowsContext is Rows, canceled by ctx, as RowContext is Row.
func (s *Schema) RowsContext(ctx context.Context, format Format, body []byte, opts ...RowsOption) (BatchResult, error) {
	c := rowsConfig(opts)
	sl, err := hold(s)
	if err != nil {
		return BatchResult{}, err
	}
	defer sl.leave()
	fl, err := holdOption(c.filter)
	if err != nil {
		return BatchResult{}, err
	}
	defer fl.leave()
	arm, err := armCancel(ctx, s.lib.tbl, &c.insertOpts)
	if err != nil {
		return BatchResult{}, err
	}
	settings, columns, options, err := callInputs(c)
	if err != nil {
		return BatchResult{}, arm.finish(err)
	}
	docBuf, exportBuf, cerr := s.lib.tbl.PreviewBatch(sl.native(), int32(format), body, settings, columns, fl.native(), int32(c.export), uint32(c.docFlags), options)
	if err := arm.finish(callError(cerr)); err != nil {
		return BatchResult{}, err
	}
	// The document is read once, here, and nothing the result holds points
	// into it (decodeBatch copies every value out), so its copy lives in a
	// pooled buffer. The export payload is returned to the caller, so it is a
	// copy of its own.
	bp, _ := docBufs.Get().(*[]byte)
	if bp == nil {
		bp = new([]byte)
	}
	raw := s.lib.tbl.TakeInto(docBuf, *bp)
	payload := s.lib.tbl.Take(exportBuf)
	res, counted, err := readBatch(raw, payload)
	if raw != nil && cap(raw) <= docBufMax {
		*bp = raw[:0]
	}
	docBufs.Put(bp)
	if err == nil && fl.given() {
		err = checkBatchVerdicts(&res, counted)
	}
	if err != nil {
		return BatchResult{}, err
	}
	return res, nil
}

// Insert models one synchronous INSERT of a whole body (chs_preview_insert) and
// returns its insert_result: the outcome, the counts and, when outFormat is
// not ExportNone and the outcome is Accepted, the output rows in that format.
// With WithRowFilter the filter judges each row as the INSERT computes it, with
// its DEFAULT and MATERIALIZED values: only the t rows are output, and an e row fails
// the whole call (a Rejected result). A refusal or decline is a result, never an error; only misuse and internal errors are.
// Nothing of a refused body is ever output.
func (s *Schema) Insert(format Format, body []byte, outFormat Format, opts ...InsertCallOption) (InsertResult, error) {
	return s.InsertContext(context.Background(), format, body, outFormat, opts...)
}

// InsertContext is Insert, canceled by ctx, as RowContext is Row. A canceled
// call outputs nothing.
func (s *Schema) InsertContext(ctx context.Context, format Format, body []byte, outFormat Format, opts ...InsertCallOption) (InsertResult, error) {
	raw, rows, err := s.insertRaw(ctx, format, body, outFormat, opts...)
	if err != nil {
		return InsertResult{}, err
	}
	res, err := decodeInsertResult(raw, rows)
	if err == nil && insertConfig(opts).filter != nil {
		err = checkInsertVerdicts(&res)
	}
	if err != nil {
		return InsertResult{}, err
	}
	return res, nil
}

// insertRaw makes the chs_preview_insert call and returns the insert_result
// document and the out_rows buffer exactly as the library handed them back,
// before the outcome decides whether the output is public.
func (s *Schema) insertRaw(ctx context.Context, format Format, body []byte, outFormat Format, opts ...InsertCallOption) (doc, rows []byte, err error) {
	c := insertConfig(opts)
	sl, err := hold(s)
	if err != nil {
		return nil, nil, err
	}
	defer sl.leave()
	fl, err := holdOption(c.filter)
	if err != nil {
		return nil, nil, err
	}
	defer fl.leave()
	arm, err := armCancel(ctx, s.lib.tbl, &c.insertOpts)
	if err != nil {
		return nil, nil, err
	}
	settings, columns, options, err := callInputs(c)
	if err != nil {
		return nil, nil, arm.finish(err)
	}
	docBuf, rowsBuf, cerr := s.lib.tbl.PreviewInsert(sl.native(), int32(format), body, settings, columns, fl.native(), int32(outFormat), options)
	if err := arm.finish(callError(cerr)); err != nil {
		return nil, nil, err
	}
	return s.lib.tbl.Take(docBuf), s.lib.tbl.Take(rowsBuf), nil
}

// docBufs holds the document buffers of Rows between calls; one larger than
// docBufMax is left to the collector rather than kept.
var docBufs sync.Pool

const docBufMax = 1 << 20

// CompileFilter compiles a boolean expression over the schema (chs_filter_create).
// The filter's zone is its own, fixed here: the session timezone option, or a
// session_timezone settings key, else the schema's profile, the setup defaults
// and the image zone, in that order. Every evaluation of the filter runs its
// WHERE under that zone.
func (s *Schema) CompileFilter(expr string, opts ...FilterOption) (*Filter, error) {
	c := filterConfig(opts)
	settings, err := callSettings(c.settings, c.timezone)
	if err != nil {
		return nil, err
	}
	params, err := stringMapJSON("query parameters", c.params)
	if err != nil {
		return nil, err
	}
	options, err := c.filterOpts.json("filter options")
	if err != nil {
		return nil, err
	}
	sl, err := hold(s)
	if err != nil {
		return nil, err
	}
	defer sl.leave()
	h, cerr := s.lib.tbl.FilterCreate(sl.native(), []byte(expr), params, settings, options)
	if cerr != nil {
		return nil, callError(cerr)
	}
	return newFilter(s.lib, h), nil
}

// ParseBlock parses a body once (chs_block_create), so many filters can be
// evaluated over it with no re-parse.
func (s *Schema) ParseBlock(format Format, body []byte, opts ...BlockOption) (*Block, error) {
	return s.ParseBlockContext(context.Background(), format, body, opts...)
}

// ParseBlockContext is ParseBlock, canceled by ctx, as RowContext is Row. A
// canceled call returns no block.
func (s *Schema) ParseBlockContext(ctx context.Context, format Format, body []byte, opts ...BlockOption) (*Block, error) {
	c := blockConfig(opts)
	sl, err := hold(s)
	if err != nil {
		return nil, err
	}
	defer sl.leave()
	arm, err := armCancel(ctx, s.lib.tbl, &c.insertOpts)
	if err != nil {
		return nil, err
	}
	settings, columns, options, err := callInputs(c)
	if err != nil {
		return nil, arm.finish(err)
	}
	h, cerr := s.lib.tbl.BlockCreate(sl.native(), int32(format), body, settings, columns, options)
	if err := arm.finish(callError(cerr)); err != nil {
		_ = h.Close()
		return nil, err
	}
	return newBlock(s.lib, h), nil
}

// callInputs serializes the settings (the per-call zone written into them), the
// column list and the insert options document of a call that models an INSERT.
func callInputs(c *callConfig) (settings, columns, options []byte, err error) {
	if settings, err = callSettings(c.settings, c.timezone); err != nil {
		return nil, nil, nil, err
	}
	if columns, err = columnsJSON(c.columns, c.haveColumns); err != nil {
		return nil, nil, nil, err
	}
	if options, err = c.insertOpts.json("insert options"); err != nil {
		return nil, nil, nil, err
	}
	return settings, columns, options, nil
}

// Filter is a compiled filter. It holds its schema inside the library. Pass it
// by pointer: a value copy is the same filter, closed with the original, and go
// vet reports it. A filter that is nil, closed or not made by
// Schema.CompileFilter is a *UsageError wherever one is given.
type Filter struct {
	_   noCopy
	lib *Library
	*live[*abi2.Filter]
}

func newFilter(l *Library, h *abi2.Filter) *Filter {
	return &Filter{lib: l, live: &live[*abi2.Filter]{h: h}}
}

func (f *Filter) object() (string, bool, *live[*abi2.Filter]) {
	if f == nil {
		return "the filter", true, nil
	}
	return "the filter", false, f.live
}

// Close releases the filter, after the calls already inside it have returned.
// It is idempotent. A later call is a *UsageError, and so is closing a value this
// package did not make.
func (f *Filter) Close() error { return shut(f) }

// Rows evaluates the filter over a body (chs_filter_eval_body). The settings
// are the body's INSERT settings: they govern its parse and the expressions the
// INSERT evaluates, never the WHERE, which runs in the filter's own zone.
// WithColumns and the insert options model the same INSERT as on Schema.Rows.
func (f *Filter) Rows(format Format, body []byte, opts ...EvalOption) (FilterResult, error) {
	return f.RowsContext(context.Background(), format, body, opts...)
}

// RowsContext is Rows, canceled by ctx, as Schema.RowContext is Schema.Row.
// Eval, over a parsed block, has no context variant: chs_filter_eval_block is
// not cancelable.
func (f *Filter) RowsContext(ctx context.Context, format Format, body []byte, opts ...EvalOption) (FilterResult, error) {
	c := evalConfig(opts)
	fl, err := hold(f)
	if err != nil {
		return FilterResult{}, err
	}
	defer fl.leave()
	arm, err := armCancel(ctx, f.lib.tbl, &c.insertOpts)
	if err != nil {
		return FilterResult{}, err
	}
	settings, columns, options, err := callInputs(c)
	if err != nil {
		return FilterResult{}, arm.finish(err)
	}
	raw, err := f.lib.document(func() (*abi2.Buf, *abi2.CallError) {
		return f.lib.tbl.FilterEvalBody(fl.native(), int32(format), body, settings, columns, options)
	})
	if err = arm.finish(err); err != nil {
		return FilterResult{}, err
	}
	res, err := decodeFilterResult(raw)
	if err == nil {
		err = checkFilterVerdicts(&res)
	}
	if err != nil {
		return FilterResult{}, err
	}
	return res, nil
}

// Eval evaluates the filter over a parsed block (chs_filter_eval_block). It
// takes no settings: the filter brings its zone, and the block brought its
// parse zone when it was parsed.
func (f *Filter) Eval(b *Block) (FilterResult, error) {
	fl, err := hold(f)
	if err != nil {
		return FilterResult{}, err
	}
	defer fl.leave()
	bl, err := hold(b)
	if err != nil {
		return FilterResult{}, err
	}
	defer bl.leave()
	raw, err := f.lib.document(func() (*abi2.Buf, *abi2.CallError) { return f.lib.tbl.FilterEvalBlock(fl.native(), bl.native()) })
	if err != nil {
		return FilterResult{}, err
	}
	res, err := decodeFilterResult(raw)
	if err == nil {
		err = checkFilterVerdicts(&res)
	}
	if err != nil {
		return FilterResult{}, err
	}
	return res, nil
}

// Block is a body parsed once. It holds its schema inside the library.
type Block struct {
	_   noCopy
	lib *Library
	*live[*abi2.Block]
}

func newBlock(l *Library, h *abi2.Block) *Block {
	return &Block{lib: l, live: &live[*abi2.Block]{h: h}}
}

func (b *Block) object() (string, bool, *live[*abi2.Block]) {
	if b == nil {
		return "the block", true, nil
	}
	return "the block", false, b.live
}

// Close releases the block, after the calls already inside it have returned.
// It is idempotent. A later call is a *UsageError, and so is closing a value this
// package did not make.
func (b *Block) Close() error { return shut(b) }
