# Rust API reference

```toml
[dependencies]
chtypes = "1"
```

Unix only: the loader is `dlopen`. Minimum supported Rust version 1.87. `cargo doc --no-deps --open` is the full reference: every public item is documented (`#![deny(missing_docs)]`). The language-neutral contract, with the C entry point under every operation, is [`bindings-v1.md`](bindings-v1.md); this page is the Rust spelling of it.

## How to read this

**The verdict is in the `Ok` value.** A row a server would reject is `Ok` with `Outcome::Rejected`. The `Err` arm is for the machinery (loading, marshaling) and for the library's own refusals.

**Four call classes, peers of each other.** `Error::Schema` (ClickHouse itself would refuse), `Error::Unsupported` (this build declines; a server might accept), `Error::Usage` (misuse) and `Error::Internal` (a library bug) each carry a `CallError`: `status`, `ch_code`, `ch_name`, `message` and `column`, verbatim from the library. A decline is neither an acceptance nor a rejection: fall back to the server. `Error::call_error()` reads the five fields from any of the four.

**One family with the artifact errors.** `Error::ArtifactIncompatible` and `Error::ArtifactCorrupt` carry a `Refusal` (`reason`, `path`, `want`, `got`: a one-sided refusal's finding is in `got`, and the fetch layer's own corruption has an empty `reason`); the fetch layer's codes are one variant each (`ArtifactMissing`, `ArtifactUntrusted`, `ArtifactPinned`, `ArtifactUnpublished`, `SourceUnreachable`, `SourceUnauthorized`, `SourceForbidden`, `SourceIncompatible`, `CacheUnusable`, `SourceRetired`), and `Error::code()` names the `CHTYPES_*` code, one of the `chtypes::code` constants generated from `spec/fetch-v1/constants.json`.

**Bytes are bytes.** A column name, a statement, a message and a rendered value come back as `RawText`: `as_bytes()` is authoritative, `as_str()` is `None` for bytes that are not UTF-8, and `Display` prints text as it is. When the bytes are not all valid UTF-8, it prints each byte that is not as `\xNN` and a backslash as two. Compare the bytes, not the printed text. `to_lossy()` is the one form that replaces a byte. Inputs are `impl AsRef<[u8]>`, so `&str`, `&[u8]` and `Vec<u8>` all work. An export is a `Vec<u8>`.

## The operations

| Operation                       | Rust                                                                                                                                                    |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| set the image zone and defaults | `chtypes::setup(SetupOptions { timezone, defaults })`, once per process, before the first open                                                          |
| construct a registry            | `Registry::new(RegistryOptions { fetch, autofetch, preload })`; it opens nothing                                                                        |
| open a version                  | `registry.for_version("26.8") -> Result<Arc<Library>>`                                                                                                  |
| what is installed, what is open | `registry.installed()`, `registry.libraries()`                                                                                                          |
| fetch without opening           | `registry.fetch("26.8") -> Result<Resolved>`: installs the build, loads nothing, needs no `setup`; one fetch with a concurrent open (#492)              |
| open a local build              | `Library::open_unverified(path, allow)`; also needs `CHTYPES_ALLOW_UNVERIFIED_LIBRARY=1`                                                                |
| what the library is             | `lib.build_info()`, `lib.version()`, `lib.minor()`, `lib.path()`, `lib.resolved()`                                                                      |
| helpers                         | `validate_type`, `quote_identifier`, `quote_identifier_if_needed`, `quote_literal`, `error_codes`, `discover_query`, `discover_columns`, `live_handles` |
| compile a table                 | `lib.compile_table(create_table, &CompileOptions)`: exactly one `CREATE TABLE` statement                                                                |
| use a schema                    | `schema.describe()`, `row`, `rows`, `compile_filter`, `parse_block`                                                                                     |
| use a filter                    | `filter.rows(format, body, &EvalOptions)`, `filter.eval(&block)`                                                                                        |

The setup's `defaults` also set the evaluation budgets for the whole process: `chtypes_default_eval_memory_bytes` and `chtypes_default_eval_cpu_nanos`. Past one, a schema or a filter isn't created: the compile fails as unsupported ([settings](../guides/settings.md)).

`schema.rows` answers for a synchronous INSERT, also when the settings name `async_insert = 1`. `schema.insert(format, body, out_format, &InsertOptions)` (`chs_preview_insert`) models one INSERT of a whole body, synchronous or, from 2.0's library on, through the async insert queue, as the call's `async_insert` says, and outputs the rows to insert. With `async_insert = 1` the two can then differ: if your server queues the INSERT, ask `schema.insert` ([batches](../guides/batches.md)).

`filter.eval` over a parsed block: each row's evaluation has its own time and memory limit, the call has no limit on its total time and can't be canceled, so a caller that needs a bound passes fewer rows per block.

## The fetch options

`RegistryOptions::fetch` is a `FetchOptions` carrying everything [`fetch-v1.md`](../guides/fetch-v1.md) configures, each field defaulting to the fetch layer's own default (the environment, then the built-in value): `bases`, `cache_dir`, `system_dirs`, `offline`, `frozen`, `lock_path`, `lock_write`, `update`, `allow_unsigned`, `trusted_keys` and `token`. No field names a platform: a registry opens libraries for this host, and `chtypes fetch --platform` names another.

`trusted_keys: Option<Vec<String>>` is the trust list: raw 32-byte ed25519 public keys, each as 64 hex digits. A non-empty list REPLACES the default trust (the release key); `None` reads `CHTYPES_TRUSTED_KEYS` (comma-separated), and the release key is used when neither names a key. A list never appends to the default, so trusting the SDK's fixture key means naming it (and the release key too, if both should verify). A key that is not 64 hex digits is `Error::Usage`.

`chtypes::cache_root(&FetchOptions) -> Result<PathBuf>` and `chtypes::search_dirs(&FetchOptions) -> Result<Vec<PathBuf>>` return the resolved cache root and the ordered directories searched (the root, then each system directory). They are the fetch layer's own resolution, read-only, and create nothing (public issue #530).

## The `chtypes` command

The crate ships a `chtypes` binary over the fetch layer (`cargo install chtypes`). Progress and warnings go to stderr and results to stdout. Exit statuses come from the fetch layer's error table ([`fetch-v1.md`](../guides/fetch-v1.md) section 8); a usage error exits 2.

| command                                                                                   | what it does                                                                                                                                 |
| ----------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `chtypes fetch <spelling>... [--platform K] [--lock F] [--frozen] [--offline] [--update]` | resolve, verify and install each version spelling; prints each installed directory                                                           |
| `chtypes fetch --all [...]`                                                               | the same for every line (two-part tag) the registry publishes, or with `--offline` every installed one                                       |
| `chtypes verify`                                                                          | re-hash every installed library against its verified record                                                                                  |
| `chtypes list [--offline]`                                                                | the installed builds, then, unless `--offline`, the lines the registry publishes (`tags/list`, kept to two-part tags, in numeric order)      |
| `chtypes where [--all]`                                                                   | the v1 cache root; `--all` prints every directory searched, the root first, one per line                                                     |
| `chtypes resolve <spelling> [--json] [--offline]`                                         | what the spelling resolves to on every platform the registry offers, each verified, nothing installed; `--json` prints one JSON array (#493) |
| `chtypes prune [--line L] [--keep N] [--dry-run]`                                         | remove each line's superseded builds, keeping the newest `N` (default 1) and any build a running process holds (#494)                        |

`--lock F` writes the lock after a fetch, `--frozen` fetches exactly what the lock pins (default file `chtypes.lock`) with no discovery, `--offline` reads the cache only, and `--update` re-resolves and rewrites the lock. The environment variables are `CHTYPES_ARTIFACTS_URL`, `CHTYPES_CACHE`, `CHTYPES_DOWNLOAD_TOKEN`, `CHTYPES_TRUSTED_KEYS` and `CHTYPES_ALLOW_UNSIGNED`.

`chtypes --help` and `-h` print the usage to stdout and exit 0 wherever they appear; a usage error prints to stderr and exits 2. `chtypes --version` prints `chtypes <version>` and a newline (`0.0.0-dev` for an untagged build). `list` prints one flat line per entry, with no header: first `installed <version> <platform> <dir>` for each installed build, then, unless `--offline`, `published <line> support unknown` for each published line (a two-part tag of the registry's `tags/list`, in numeric order). `--platform` belongs to `fetch` alone; on `verify`, `list` or `where` it is a usage error. `scripts/check-cli-parity.sh` holds all four bindings' commands to these rules.

## Objects and threads

`Schema`, `Filter` and `Block` are `Clone + Send + Sync + 'static`: a clone shares one handle, and the handle is freed when the last clone drops. `&self` methods run concurrently with no lock. A filter and a block hold a counted reference to their schema inside the library, so dropping the schema first is fine and the filter keeps working. `Registry` and `Library` (shared as `Arc<Library>`) are `Send + Sync`. A library is never unloaded.

## Options

Every option struct has public fields and `Default`, and is built as `RowOptions { session_timezone: Some(z), ..Default::default() }`. Settings and query parameters are `Vec<(String, RawText)>`: a value is any bytes and is never rewritten. `setting(name, value)` and `param(name, value)` add one, and take text (`&str`, `String`, `&String`) or bytes (`&[u8]`, `&[u8; N]`, `Vec<u8>`) as they are (`FilterOptions::default().param("p", "1")`); in a literal, `vec![("p".into(), "1".into())]`. `SetupOptions::default_setting` and `ServerProfile::setting` do the same. A name given twice is `Error::Usage` at the call that takes the options. The per-call zone is the `session_timezone` key of the settings; passing the option and a settings key of the same name is `Error::Usage`.

A filter's zone is its own, fixed when it is compiled (`FilterOptions::session_timezone`); an evaluation's settings (`EvalOptions`, or a block's `RowOptions`) are the body's INSERT settings: they govern its parse and the expressions the INSERT evaluates, never the WHERE.

## Cancellation

Set `cancel: Some(token)` on `RowOptions`, `RowsOptions`, `EvalOptions`, `InsertOptions` or `CompileOptions`, with a `CancelToken` (`CancelToken::new()`, `Clone` shares one token); `token.cancel()` from any thread makes every call holding it return `Error::Canceled`, with no result. A call that has already passed the library's last check point returns its complete answer, `Ok`. A token is one-shot. `Filter::eval` over a block is not cancelable. The shape and the rules are in [`bindings-v1.md`](bindings-v1.md#cancellation-and-the-typescript-async-calls).

## Generated defaults

A column whose DEFAULT calls a random or UUID generator the build admits reports `Value::source == Source::DefaultGenerated`. It is stored only if the caller inserts the library's own output: ask `rows` for an export (`RowsOptions::export`) in the format you will insert, and insert `BatchResult::payload`. Never insert the original body.
