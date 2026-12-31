# chtypes — Rust SDK

> **A development version, `2.0.0-dev.N`, is UNSTABLE, staging only, not for production.** This is the ABI v2 binding (public issue #511). A development version speaks ABI v2's unstable description, pins its dev fingerprint and refuses a library with any other ("update your dev SDK"). It fetches only from the staging dev channel (`https://registry-staging.wavehouse.dev/chtypes/v2-dev`) and trusts only the staging key; every variable, flag and `FetchOptions` field that names another registry or another key, or that allows an unsigned artifact, is ignored, with one warning; `--lock`, `--frozen` and `--update` (and their `FetchOptions` fields) are refused, because a dev build is replaceable and a superseded one expires after 14 days. Its cache is `${XDG_CACHE_HOME:-~/.cache}/chtypes/v2-dev`, or `<CHTYPES_CACHE>/v2-dev` under an explicit cache, which no 1.x SDK reads. A dev SDK prefers the newest build of its own fingerprint: it resolves `<tag>--fp-<its fingerprint>` first and the tag only when no such build exists, and its cache lookups ignore another dev SDK's builds in a shared cache, so a newer dev fingerprint never strands it (§3 of [`docs/guides/fetch-v1.md`](../docs/guides/fetch-v1.md)). Every vocabulary has an explicit `Unknown` member, so a value the description does not list never fails a document. The rules are r1 to r6 of [`docs/reference/abi-v2.md`](../docs/reference/abi-v2.md). A released version speaks the production channel (`https://registry.wavehouse.dev/chtypes/v2`), which has overrides and pins, and its cache directory is `v2` in place of `v2-dev`. Until 2.0.0 is released, the 1.x crate is the one for production.
>
> An explicit cache directory gets that subroot (`v2-dev`, or `v2` in a released version) whether it comes from `CHTYPES_CACHE` or from the `cache_dir` field of `FetchOptions`: the layout is under `<cache_dir>/v2-dev` or `<cache_dir>/v2`, never in the directory itself, so code that inspects or pre-populates a cache looks there; `chtypes::cache_root` and `chtypes::search_dirs` return the resolved paths. `CHTYPES_OFFLINE=1` is the environment twin of `FetchOptions::offline` and `--offline`: the cache only, no request.
>
> <!-- remove-at-v2-lock -->v2-dev builds before the one that carries this contract (its release notice names it) can answer `ok` with `t` verdicts after a refused row. On those builds, when a body or block holds more than one row, treat every verdict as `d` if `errors` is non-empty.<!-- /remove-at-v2-lock -->

**If this row were inserted into this table on this ClickHouse version, what would happen?** chtypes answers with ClickHouse's own code: the real C++ type machinery, vendored per release into a native library behind the frozen `chs_*` C ABI and reached here through `libloading`. Nothing semantic is reimplemented, so _"what does ClickHouse do with `256` into a `UInt8`?"_ is answered by ClickHouse rather than by a model of it. One peer binding among `{go, python, ts, rust}` — no language is privileged, and all four give one answer.

Unix only — the loader is `dlopen`.

## Install

Two things: this crate, and at least one **artifact**, the per-version native library it `dlopen`s at runtime. The registry fetches, verifies and caches artifacts through the v1 fetch layer (an OCI registry, a signed statement per build), and `CHTYPES_AUTOFETCH=1` lets it fetch a version nothing installed answers.

```sh
cargo add chtypes                               # the newest release, a 1.x until 2.0.0 is released
cargo add chtypes@=2.0.0-dev.N                  # a development version: cargo never selects one on its own
cargo install chtypes --version =2.0.0-dev.N    # the `chtypes` command: fetch, verify, list, where, resolve, prune
chtypes fetch <line>                            # a line that version's channel publishes (`chtypes list` names them)
```

Pin the exact development version you want, because each one speaks one dev fingerprint.

Building the crate compiles AWS-LC, the crypto library its HTTPS client uses, which gives the client hybrid post-quantum key exchange. It needs a C/C++ compiler; on Windows x86 and x86-64 it also needs NASM, or on x86-64 `AWS_LC_SYS_PREBUILT_NASM=1` to use prebuilt objects. CMake is not needed.

## Quickstart

```rust
use chtypes::{CompileOptions, DocFlags, Format, Registry, RegistryOptions, RowsOptions};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    // Optional, and first: the image zone and default settings are fixed once per process.
    chtypes::setup(chtypes::SetupOptions::default())?;

    let registry = Registry::new(RegistryOptions::default())?;
    let lib = registry.for_version("26.8")?;       // a line or an exact patch; never a nearest match
    let schema = lib.compile_table(
        "CREATE TABLE t (x UInt8) ENGINE = MergeTree ORDER BY x",
        &CompileOptions::default(),
    )?;

    let all = RowsOptions { doc_flags: Some(DocFlags::ALL), ..Default::default() };
    let batch = schema.rows(Format::JsonEachRow, br#"{"x":256}"#, &all)?;
    let row = &batch.rows[0];
    println!("{}", batch.outcome);                // accepted
    println!("{}", row.values[0].text);           // 0             what would actually be stored
    println!("{}", row.transformed[0].reason);    // overflow_wrap which is the product
    Ok(())
}
```

The row is **accepted** and `256` is silently stored as `0`. That report, `transformed`, is the reason the product exists, and it is computed by the library, never by this crate.

## Four call classes, and conflating any two is a bug

**The verdict is in the `Ok` value.** A row a server would reject is `Ok` with `Outcome::Rejected`, carrying ClickHouse's own code and message. The `Err` arm is for the machinery and for the library's own refusals.

- `Error::Schema`: the server itself would refuse this. `ch_code` is a real ClickHouse code.
- `Error::Unsupported`: this build declines to guess, and a real server might well have accepted. **Fall back to the server**; a decline is neither an acceptance nor a rejection.
- `Error::Usage` is misuse (a closed or refused input); `Error::Internal` is a library bug.

`Error::Canceled` is a fifth, and not a verdict: the call's `CancelToken` was canceled and the call stopped with no output.

## Documentation

`cargo doc --no-deps --open` is the full reference — every public item is documented (`#![deny(missing_docs)]`), including which `Error` variant each call can produce.

- [`docs/reference/bindings-v1.md`](https://github.com/wave-rf/chtypes/blob/v1/docs/reference/bindings-v1.md): the contract, every operation with its C entry point.
- [`docs/reference/rust.md`](https://github.com/wave-rf/chtypes/blob/v1/docs/reference/rust.md): the Rust spelling of it.
- [`docs/guides/fetch-v1.md`](https://github.com/wave-rf/chtypes/blob/v1/docs/guides/fetch-v1.md): getting an artifact, and what is verified.

Where this crate and the normative spec disagree, **the spec wins**.

## Four things specific to this binding

**Handles are cheap to clone and free themselves.** `Schema`, `Filter` and `Block` are `Clone + Send + Sync + 'static`: a clone shares one native handle, freed when the last clone drops, and any number of threads may call one handle at once. `Library` and `Registry` are `Send + Sync`. A library is never unloaded.

**Bytes out are `RawText`.** The bytes are authoritative and the UTF-8 view is fallible, so a column name or a stored value is never silently repaired.

**Option structs, not builders.** Every call takes an options struct with public fields and `Default` (`RowOptions { session_timezone: Some(z), ..Default::default() }`), and settings are `Vec<(String, RawText)>`: a value is any bytes, given as a `&str`, a `String` or bytes (`CompileOptions::default().setting("flatten_nested", "0")`), and is never rewritten.

**Cancellation is a `CancelToken` in the options, not an async API.** `row`, `rows`, `insert`, `parse_block`, `Filter::rows` and `compile_table` take `cancel: Option<CancelToken>` in their options struct. The token is `Clone + Send + Sync`; `token.cancel()` from any thread stops every call given it (or a clone of it) at the call's next check point with `Error::Canceled`, and a call made with an already-canceled token is canceled at entry, reading no byte of the body. A call that passed its last check point returns its complete answer. `Filter::eval` over a block is not cancelable. With no token nothing changes, and no extra ABI call is made.

```rust,ignore
let token = chtypes::CancelToken::new();
let opts = chtypes::RowsOptions { cancel: Some(token.clone()), ..Default::default() };
let worker = std::thread::spawn(move || schema.rows(chtypes::Format::JsonEachRow, &body, &opts));
token.cancel(); // from this thread, or any other
match worker.join().unwrap() {
    Err(chtypes::Error::Canceled(_)) => { /* stopped, no output */ }
    other => { /* the complete answer, or another error */ }
}
```

## Tests

`cargo test`. The suite that needs the stub libraries (`CHTYPES_ABI1_STUBS`), the fetch fixtures (`CHTYPES_V1_CONFORMANCE`) and the goldens runner (`CHTYPES_GOLDENS_REGISTRY_BASE`) each skips loudly without its inputs; `scripts/abi-v1/build-stubs.sh --out DIR` builds the stubs.

`cargo run --example demo` is the product in one screen.

## License

Apache 2.0. The artifacts this crate loads are **Elastic License 2.0** — a separate license, shipped inside each artifact release.
