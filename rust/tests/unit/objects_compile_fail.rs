//! What a caller can't write with a [`Filter`](crate::Filter), a
//! [`Block`](crate::Block), a [`Server`](crate::Server) or a
//! [`Schema`](crate::Schema): use one that was dropped or given away, or make
//! one that has no handle. There is no closed object in this binding, so no
//! call has to refuse one.
//!
//! Each `compile_fail` case stands next to the same program with the one line
//! put right, which compiles: a case can't pass because of an unrelated error.

/// A filter that was dropped can't be used.
///
/// ```no_run
/// use chtypes::{EvalOptions, Filter, Format};
/// fn call(filter: Filter) -> chtypes::Result<()> {
///     filter.rows(Format::Csv, b"1\n", &EvalOptions::default())?;
///     drop(filter);
///     Ok(())
/// }
/// ```
///
/// ```compile_fail,E0382
/// use chtypes::{EvalOptions, Filter, Format};
/// fn call(filter: Filter) -> chtypes::Result<()> {
///     drop(filter);
///     filter.rows(Format::Csv, b"1\n", &EvalOptions::default())?;
///     Ok(())
/// }
/// ```
struct DroppedFilter;

/// The options of `rows` own the filter they are given: the caller keeps
/// using a clone, which shares the handle, and never the one given away.
///
/// ```no_run
/// use chtypes::{Filter, RowsOptions};
/// fn give(filter: Filter) -> (RowsOptions, Filter) {
///     let options = RowsOptions { filter: Some(filter.clone()), ..Default::default() };
///     (options, filter)
/// }
/// ```
///
/// ```compile_fail,E0382
/// use chtypes::{Filter, RowsOptions};
/// fn give(filter: Filter) -> (RowsOptions, Filter) {
///     let options = RowsOptions { filter: Some(filter), ..Default::default() };
///     (options, filter)
/// }
/// ```
struct FilterGivenToRows;

/// The options of `insert`, the same.
///
/// ```no_run
/// use chtypes::{Filter, InsertOptions};
/// fn give(filter: Filter) -> (InsertOptions, Filter) {
///     let options = InsertOptions { filter: Some(filter.clone()), ..Default::default() };
///     (options, filter)
/// }
/// ```
///
/// ```compile_fail,E0382
/// use chtypes::{Filter, InsertOptions};
/// fn give(filter: Filter) -> (InsertOptions, Filter) {
///     let options = InsertOptions { filter: Some(filter), ..Default::default() };
///     (options, filter)
/// }
/// ```
struct FilterGivenToInsert;

/// The options of `compile_table` and their server, the same.
///
/// ```no_run
/// use chtypes::{CompileOptions, Server};
/// fn give(server: Server) -> (CompileOptions, Server) {
///     let options = CompileOptions { server: Some(server.clone()), ..Default::default() };
///     (options, server)
/// }
/// ```
///
/// ```compile_fail,E0382
/// use chtypes::{CompileOptions, Server};
/// fn give(server: Server) -> (CompileOptions, Server) {
///     let options = CompileOptions { server: Some(server), ..Default::default() };
///     (options, server)
/// }
/// ```
struct ServerGivenToCompileTable;

/// A dropped block can't be evaluated.
///
/// ```no_run
/// use chtypes::{Block, Filter};
/// fn call(filter: &Filter, block: Block) -> chtypes::Result<()> {
///     filter.eval(&block)?;
///     drop(block);
///     Ok(())
/// }
/// ```
///
/// ```compile_fail,E0382
/// use chtypes::{Block, Filter};
/// fn call(filter: &Filter, block: Block) -> chtypes::Result<()> {
///     drop(block);
///     filter.eval(&block)?;
///     Ok(())
/// }
/// ```
struct DroppedBlock;

/// No object can be made without a handle: none has a default. The options
/// that carry one do, and there it is `None`.
///
/// ```no_run
/// fn made<T: Default>() -> T { T::default() }
/// let _: chtypes::RowsOptions = made();
/// ```
///
/// ```compile_fail,E0277
/// fn made<T: Default>() -> T { T::default() }
/// let _: chtypes::Filter = made();
/// ```
///
/// ```compile_fail,E0277
/// fn made<T: Default>() -> T { T::default() }
/// let _: chtypes::Server = made();
/// ```
///
/// ```compile_fail,E0277
/// fn made<T: Default>() -> T { T::default() }
/// let _: chtypes::Block = made();
/// ```
///
/// ```compile_fail,E0277
/// fn made<T: Default>() -> T { T::default() }
/// let _: chtypes::Schema = made();
/// ```
struct NoneWithoutAHandle;
