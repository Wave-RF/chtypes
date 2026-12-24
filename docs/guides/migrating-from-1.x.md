# Moving from 1.x to 2.0

2.0 is a new major version of all four bindings and of the library under them. This page lists the changes that can break a 1.1.0 program, with the code before and after. Each binding's CHANGELOG has the longer list.

**2.0.0 is not released yet.** This page describes 2.0.0. Where the text says "from 2.0.0", the development versions (`2.0.0-dev`) behave differently.

The shape of the API is the same: open a registry, ask it for a line, compile a table, preview rows, compile filters. Most programs need a new dependency, a new fetch, and one or two of the sections below.

| change                                                                                                                          | Go  | Python | TypeScript | Rust | how you notice                                                                                       |
| ------------------------------------------------------------------------------------------------------------------------------- | --- | ------ | ---------- | ---- | ---------------------------------------------------------------------------------------------------- |
| [A filter that reads a generated value needs the value](#a-filter-that-reads-a-generated-value-needs-the-value)                 | yes | yes    | yes        | yes  | **silent**: `d` where there was `t`, and the row is cut                                              |
| [`rows` returns no per-value documents unless you ask](#rows-returns-no-per-value-documents-unless-you-ask)                     | yes | yes    | yes        | yes  | **silent**: empty lists                                                                              |
| [A table's settings no longer reach the INSERT's expressions](#a-tables-settings-no-longer-reach-the-inserts-expressions)       | yes | yes    | yes        | yes  | **silent**: a different answer                                                                       |
| [A filter gives no verdict over a body the server would refuse](#a-filter-gives-no-verdict-over-a-body-the-server-would-refuse) | yes | yes    | yes        | yes  | **silent**: `d` where there was `t`                                                                  |
| [Opening an installed build asks the registry](#opening-an-installed-build-asks-the-registry)                                   | yes | yes    | yes        | yes  | **silent**: a slower open, or a warning                                                              |
| [More is declined on a call](#more-is-declined-on-a-call)                                                                       | yes | yes    | yes        | yes  | **silent**: `unsupported` where there was an answer, and the code -2                                 |
| [Results describe what the INSERT writes](#results-describe-what-the-insert-writes)                                             | yes | yes    | yes        | yes  | **silent**: a missing entry, another source, or other counts; a missing name for the two TTL reasons |
| [A row that was not exported has no span](#a-row-that-was-not-exported-has-no-span)                                             | yes | yes    | yes        | yes  | a compile error, or a run-time error                                                                 |
| [A one-row preview takes exactly one row](#a-one-row-preview-takes-exactly-one-row)                                             | yes | yes    | yes        | yes  | a usage error, or `rejected`                                                                         |
| [The package, the library and the lock](#the-package-the-library-and-the-lock)                                                  | yes | yes    | yes        | yes  | a missing artifact, a refused lock                                                                   |
| [More is declined when you compile](#more-is-declined-when-you-compile)                                                         | yes | yes    | yes        | yes  | an unsupported error at compile                                                                      |
| [A row result has no list of unsupported settings](#a-row-result-has-no-list-of-unsupported-settings)                           | yes | yes    | yes        | yes  | a compile error, or a missing field                                                                  |
| [The DEFAULT time budget has a new name](#the-default-time-budget-has-a-new-name)                                               | yes | yes    | yes        | yes  | a usage error                                                                                        |
| [Fetch errors have two new codes](#fetch-errors-have-two-new-codes)                                                             | yes | yes    | yes        | yes  | a new error class                                                                                    |
| [Names that changed or went away](#names-that-changed-or-went-away)                                                             | yes | yes    | yes        | yes  | a compile error, or a missing name                                                                   |

Start with the ones marked **silent**, and with the spans in Go and Python: no compiler finds them.

In each sample, the lines under `1.x` are the 1.1.0 code and the lines under `2.0` do the same job on 2.0. `lib` is an open library, `reg` a registry, `schema` a compiled table, `body` the bytes of an INSERT.

## A filter that reads a generated value needs the value

When a row leaves out a column whose `DEFAULT` is `now()`, `today()`, `rand()` or `generateUUIDv4()`, the library makes up a value, and it is not the one the server will store. 1.x compared that value and answered `t` or `f`. 2.0 answers `d`, "not decided", with the reason `drawn-value` on the row. **If the filter is a row filter, the row is cut**, so it is missing from the export. The new `insert` call does this from 2.0.0: with build `20261109.134249` it can still output such a row ([`limitations.md`](../limitations.md#chs_preview_insert-can-output-a-row-whose-filter-reads-a-value-the-library-computed-itself)). A filter that does not read the column is not affected.

There are two ways to get a verdict:

<!-- way-round: generated-default -->

- **Send the value in the body.** Then nothing is made up. For `rand()` and `generateUUIDv4()`, where each row needs a value of its own, this is the only way.
- **Give the call one value for the column** with `column_defaults`. Every row that leaves the column out gets it. This fits `now()` and `today()`, where you usually want one time for the whole INSERT. (A server works the time out once when the INSERT names its columns and leaves this one out. With no column list it works it out again for each block it reads, so one long INSERT can store more than one.)

Write the value as the body's format writes the field, so a JSON string has its quotes. In this example `recent` is the filter `ts > '2020-01-01 00:00:00'`, and `ts` is a `DateTime DEFAULT now()` that the body leaves out.

<details open><summary><b>Go</b></summary>

```go
// 1.x
res, err := recent.Rows(chtypes.JSONEachRow, body)
if err != nil {
	return err
}
fmt.Println(res.Verdicts) // decided on a time the library made up
// 2.0
res, err := recent.Rows(chtypes.JSONEachRow, body, chtypes.WithColumnDefaults(
	[]chtypes.ColumnDefault{{Name: "ts", Value: `"2026-12-24 10:00:00"`}}))
if err != nil {
	return err
}
fmt.Println(res.Verdicts) // decided on the time you gave
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
res = recent.rows(Format.JSON_EACH_ROW, body)
print(res.verdicts)  # decided on a time the library made up
# 2.0
received = ColumnDefault("ts", '"2026-12-24 10:00:00"')
res = recent.rows(Format.JSON_EACH_ROW, body, column_defaults=[received])
print(res.verdicts)  # decided on the time you gave
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
const res = recent.rows(Format.JSONEachRow, body);
console.log(res.verdicts); // decided on a time the library made up
// 2.0
const res = recent.rows(Format.JSONEachRow, body, {
  columnDefaults: [{ name: 'ts', value: '"2026-12-24 10:00:00"' }],
});
console.log(res.verdicts); // decided on the time you gave
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
let res = recent.rows(Format::JsonEachRow, body, &EvalOptions::default())?;
println!("{:?}", res.verdicts); // decided on a time the library made up
// 2.0
let received = ColumnDefault { name: b"ts".to_vec(), value: br#""2026-12-24 10:00:00""#.to_vec() };
let res = recent.rows(
    Format::JsonEachRow,
    body,
    &EvalOptions { column_defaults: Some(vec![received]), ..Default::default() },
)?;
println!("{:?}", res.verdicts); // decided on the time you gave
```

</details>

<!-- way-round: generated-default -->

**The server must store the same value.** If you send it the original body, it works out its own `now()`, and the verdict was about another value. Give `rows` or `insert` the same `column_defaults`, export as `Native`, and send the exported bytes with `FORMAT Native`: they carry the value. Not every format can be exported, and `JSONEachRow` and `CSV` cannot.

A `MATERIALIZED` column cannot be given a value, in the body or on the call. For a filter that reads one made from `now()`, ask the server.

## The package, the library and the lock

A 2.0 binding loads only libraries built for 2.0, and a 1.x binding only libraries built for 1.x. A library you fetched for 1.x is refused, never used by mistake.

**Go has a new module path**, because Go puts the major version in it. Change every import:

```sh
go get github.com/wave-rf/chtypes/go/v2
```

```go
// 1.x
import "github.com/wave-rf/chtypes/go/chtypes"
```

```go
// 2.0
import "github.com/wave-rf/chtypes/go/v2/chtypes"
```

The command moves with it: `github.com/wave-rf/chtypes/go/v2/cmd/chtypes`. Python, TypeScript and Rust keep their package names (`chtypes`, `@wavehouse/chtypes`, `chtypes`): from 2.0.0, raise the version. Until then, name a development version in full.

Then, for every binding:

- **Fetch again.** From 2.0.0, `chtypes fetch 26.8` installs the 2.0 build of that line. A development version installs a development build, from a registry of its own.
  <!-- TODO(2.0.0): true once the production registry holds the 2.0 builds; run it then. -->
- **The cache is separate.** 1.x and 2.0 can run side by side on one machine: 2.0 keeps its builds in a directory of its own, under `CHTYPES_CACHE` too. `chtypes where` prints it. A cache or a system directory you filled for 1.x has to be filled again.
- **Write the lock again, from 2.0.0.** Development versions refuse `--lock`, `--frozen` and `--update`, because a development build can be replaced. A lock names the generation of the library it pins, so a 1.x `chtypes.lock` does not pin a 2.0 build. Run `chtypes fetch 26.3 26.8 --lock chtypes.lock` once, with every line your old lock pins, and commit the result. It replaces the whole 1.x lock and says what the old one pinned. `chtypes fetch --update --lock chtypes.lock` does not: it refuses a 1.x lock and names the command to run.
  <!-- TODO(2.0.0): this describes `fetch --lock` over an older lock as it will be; it waits for that change to merge, and is not true of the code before it. -->
  <!-- TODO(2.0.0): when the same change merges, add: "**A lock is read only with `--frozen`.** A lock path alone, without `--frozen`, `--lock` or `--update`, is a configuration error, and so is `--offline` with `--lock`. With `--frozen`, opening a library answers only with the build the lock pins." -->
- **From 2.0.0, `--frozen` needs the network, for one request, even when the build is installed**: it asks whether the pinned build has been revoked. On a machine with no network, add `--offline`.
- **An installed build is checked against your keys.** From 2.0.0, one that was installed without a signature opens only when the call allows unsigned builds, with the fetch option or `--allow-unsigned` on the command line. One signed by a key that is not in your trust list is not used. Development versions trust one key of their own, and ignore these options with a warning.
- **Two environment variables no longer change what is trusted.** `CHTYPES_ALLOW_UNSIGNED` and `CHTYPES_TRUSTED_KEYS` are ignored, with a warning. From 2.0.0, to allow unsigned builds, use the fetch option or `--allow-unsigned`. To trust other keys, use the fetch option or `--trusted-keys <file>`.
  <!-- TODO(2.0.0): both items wait for the production channel (`CHTYPES_ALLOW_UNSIGNED` and `--allow-unsigned`) and for the hybrid signature (`CHTYPES_TRUSTED_KEYS`, `--trusted-keys <file>` and the form of a key). Run them then. -->
- **Check your line.** From 2.0.0, chtypes serves 26.3, 26.8 and 26.10. [`support-v2.md`](../support-v2.md) says when a new line is supported.
- **On a Mac, use a Linux container at first.** 2.0.0 has builds for Linux only ([`install.md`](../install.md#on-a-mac)).
  <!-- TODO(2.0.0): true once the production registry holds the 2.0 builds of the three lines. -->
- **`chtypes list` prints lines.** In Python, TypeScript and Rust, 1.x also printed every version. `chtypes resolve 26.8` prints the version a line stands for.

<!-- TODO(2.0.0): when the redirect and credential rules merge, add: "**Check a private registry's address.** A base address with a user name or a password in it is refused. A download token is sent over plain `http` only to this machine (loopback)." -->

[`fetch-v1.md`](fetch-v1.md) is the full contract.

## Opening an installed build asks the registry

The first time a process opens a build, 2.0 asks the registry whether the build has been revoked. It does this for a build that is already installed, and with autofetch off. This is new in 2.0.

If the registry cannot be reached, the build still opens, with a warning on standard error. The open can take several seconds longer, because the request has to run into its time limit first. On a machine with no network, set `CHTYPES_OFFLINE=1`, or the fetch option `offline` (`Offline` in Go): then there is no request, no wait and no warning.

## `rows` returns no per-value documents unless you ask

In 1.x a batch preview with no document flags returned everything: each row's stored values, its transformations and its columns. In 2.0 it returns only the verdicts, which is much less work for a large body. The lists are there and they are **empty**, so a loop over `transformed` finds nothing and reports no change. Ask for the documents you read.

A one-row preview (`Row`, `row`) still returns them always.

<details open><summary><b>Go</b></summary>

```go
// 1.x
batch, err := schema.Rows(chtypes.JSONEachRow, body)
// 2.0
batch, err := schema.Rows(chtypes.JSONEachRow, body, chtypes.WithDocFlags(chtypes.DocAll))
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
batch = schema.rows(Format.JSON_EACH_ROW, body)
# 2.0
batch = schema.rows(Format.JSON_EACH_ROW, body, doc_flags=DocFlags.ALL)
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
const batch = schema.rows(Format.JSONEachRow, body);
// 2.0
const batch = schema.rows(Format.JSONEachRow, body, { docFlags: DocFlags.All });
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
let batch = schema.rows(Format::JsonEachRow, body, &RowsOptions::default())?;
// 2.0
let batch = schema.rows(
    Format::JsonEachRow,
    body,
    &RowsOptions { doc_flags: Some(DocFlags::ALL), ..Default::default() },
)?;
```

</details>

If you read only one group, ask for that group: `DocValues`, `DocTransforms` or `DocDefaults` (and their spellings in the other languages).

## A one-row preview takes exactly one row

`Row` and `row` read the first row of the body in 1.x and ignored anything after it. In 2.0 a body with two rows, or with none, is a usage error, and other bytes after the row make it `rejected`. One row with a newline after it, or one row in a JSON array, is accepted as before. Use `rows` for a body that can hold more than one row, or none.

## A row that was not exported has no span

`spans` says where each row sits in the exported bytes, with one entry per row in the order of `rows`. A row that was skipped, or that a filter cut, is not in the export. In 1.x its entry was a span of offset 0 and length 0. In 2.0 there is no span: the entry is `nil`, `None` or `null`.

**In Go this compiles without a change and then panics**, because Go reads through the pointer for you. Look for every use of `Spans`.

<details open><summary><b>Go</b></summary>

```go
// 1.x
for _, sp := range batch.Spans {
	if sp.Len == 0 {
		continue // this row was not exported
	}
	fmt.Printf("%s", batch.Payload[sp.Off:sp.Off+sp.Len])
}
// 2.0
for _, sp := range batch.Spans {
	if sp == nil {
		continue // this row was not exported
	}
	fmt.Printf("%s", batch.Payload[sp.Off:sp.Off+sp.Len])
}
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
for sp in batch.spans:
    if sp.len == 0:
        continue  # this row was not exported
    print(batch.payload[sp.off : sp.off + sp.len])
# 2.0
for sp in batch.spans:
    if sp is None:
        continue  # this row was not exported
    print(batch.payload[sp.off : sp.off + sp.len])
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
for (const sp of batch.spans ?? []) {
  if (sp.len === 0) continue; // this row was not exported
  console.log(batch.payload!.subarray(sp.off, sp.off + sp.len).toString());
}
// 2.0
for (const sp of batch.spans ?? []) {
  if (sp === null) continue; // this row was not exported
  console.log(batch.payload!.subarray(sp.off, sp.off + sp.len).toString());
}
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
let payload = batch.payload.as_deref().unwrap_or_default();
for sp in batch.spans.iter().flatten() {
    if sp.len == 0 {
        continue; // this row was not exported
    }
    println!("{:?}", &payload[sp.off as usize..(sp.off + sp.len) as usize]);
}
// 2.0
let payload = batch.payload.as_deref().unwrap_or_default();
for sp in batch.spans.iter().flatten() {
    let Some(sp) = sp else {
        continue; // this row was not exported
    };
    println!("{:?}", &payload[sp.off as usize..(sp.off + sp.len) as usize]);
}
```

</details>

When the export was declined, `payload` is absent (`nil`, `None`, `undefined`) and no longer empty bytes.

## A table's settings no longer reach the INSERT's expressions

A real server's `CREATE TABLE` settings are gone by the time an `INSERT` runs. 1.x applied the settings you compiled the table with to the whole INSERT. 2.0 applies them only to how the body is read (`input_format_*` and the like). Everything else the INSERT does, such as `DEFAULT` expressions, `CHECK`, partition keys and limits like `max_partitions_per_insert_block`, takes its settings from the call, the server profile or `setup`.

So if your INSERT session carries a setting, give it to the call. In this example, the 1.x code would be answered `accepted` on 2.0.

<details open><summary><b>Go</b></summary>

```go
// 1.x
table, err := lib.CompileTable(partitioned,
	chtypes.WithSettings(map[string]string{"max_partitions_per_insert_block": "1"}))
if err != nil {
	return err
}
batch, err := table.Rows(chtypes.JSONEachRow, body)
// 2.0
table, err := lib.CompileTable(partitioned)
if err != nil {
	return err
}
batch, err := table.Rows(chtypes.JSONEachRow, body,
	chtypes.WithSettings(map[string]string{"max_partitions_per_insert_block": "1"}))
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
table = lib.compile_table(partitioned, settings={"max_partitions_per_insert_block": "1"})
batch = table.rows(Format.JSON_EACH_ROW, body)
# 2.0
table = lib.compile_table(partitioned)
batch = table.rows(Format.JSON_EACH_ROW, body, settings={"max_partitions_per_insert_block": "1"})
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
const table = lib.compileTable(partitioned, { settings: { max_partitions_per_insert_block: '1' } });
const batch = table.rows(Format.JSONEachRow, body);
// 2.0
const table = lib.compileTable(partitioned);
const batch = table.rows(Format.JSONEachRow, body, { settings: { max_partitions_per_insert_block: '1' } });
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
let table = lib.compile_table(
    partitioned,
    &CompileOptions {
        settings: vec![("max_partitions_per_insert_block".into(), "1".into())],
        ..Default::default()
    },
)?;
let batch = table.rows(Format::JsonEachRow, body, &RowsOptions::default())?;
// 2.0
let table = lib.compile_table(partitioned, &CompileOptions::default())?;
let batch = table.rows(
    Format::JsonEachRow,
    body,
    &RowsOptions {
        settings: vec![("max_partitions_per_insert_block".into(), "1".into())],
        ..Default::default()
    },
)?;
```

</details>

A server profile, new in 2.0, holds the settings every session of one server has, so you do not repeat them on each call. [`settings.md`](settings.md#the-compile-profile-at-the-insert-abi-v2) has the full rule.

## A filter gives no verdict over a body the server would refuse

When one row of a body cannot be read, a server refuses the whole INSERT. 1.x still answered `t` or `f` for the good rows and gave the result the outcome `ok`. 2.0 gives the result the server's own refusal, and every verdict is `d`, "not decided". Check the outcome before you read a verdict.

<details open><summary><b>Go</b></summary>

```go
// 1.x
res, err := filter.Rows(chtypes.JSONEachRow, badBody)
if err != nil {
	return err
}
fmt.Println(res.Outcome, res.Verdicts) // ok, and a verdict for each good row
// 2.0
res, err := filter.Rows(chtypes.JSONEachRow, badBody)
if err != nil {
	return err
}
if res.Outcome != chtypes.FilterOK {
	fmt.Println(res.Outcome, res.ErrCode) // rejected 27: no row has a verdict
} else {
	fmt.Println(res.Verdicts)
}
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
res = filter.rows(Format.JSON_EACH_ROW, bad_body)
print(res.outcome, res.verdicts)  # ok, and a verdict for each good row
# 2.0
res = filter.rows(Format.JSON_EACH_ROW, bad_body)
if res.outcome != FilterOutcome.OK:
    print(res.outcome, res.err_code)  # rejected 27: no row has a verdict
else:
    print(res.verdicts)
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
const res = filter.rows(Format.JSONEachRow, badBody);
console.log(res.outcome, res.verdicts); // ok, and a verdict for each good row
// 2.0
const res = filter.rows(Format.JSONEachRow, badBody);
if (res.outcome !== FilterOutcome.Ok) {
  console.log(res.outcome, res.errCode); // rejected 27: no row has a verdict
} else {
  console.log(res.verdicts);
}
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
let res = filter.rows(Format::JsonEachRow, bad_body, &EvalOptions::default())?;
println!("{} {:?}", res.outcome, res.verdicts); // ok, and a verdict for each good row
// 2.0
let res = filter.rows(Format::JsonEachRow, bad_body, &EvalOptions::default())?;
if res.outcome != FilterOutcome::Ok {
    println!("{} {}", res.outcome, res.err_code); // rejected 27: no row has a verdict
} else {
    println!("{:?}", res.verdicts);
}
```

</details>

## More is declined when you compile

A decline means that this build cannot give the server's answer. 2.0 finds more of these cases, and it finds them earlier:

- **A filter on a table with settings its `WHERE` could depend on.** These are many, and not only the ones that obviously change a `SELECT`: `final` and `additional_result_filter`, but also `enable_analyzer` and `compile_expressions`. For most of them the name is enough, even with its default value. If the table's settings, the server profile or the `setup` defaults carry one, compiling the filter is an unsupported error that names it. 1.x compiled the filter and ignored the setting. So do not copy a server's whole settings list into the table's settings: pass only the ones your table needs. `describe` lists the ones that stop a filter in `filter_declined_settings`.
  <!-- TODO(2.0.0): a pending change makes a filter ignore the table's own settings that a server's `SELECT` would not see; when a library with it is published, measure this item again and shorten it. -->
- **A `DEFAULT` that needs a server.** One that calls `dictGet`, `joinGet`, `file` or `getMacro`, for example, is declined when the table is compiled. 1.x compiled the table and declined each row.
- **A type that a server allows only with a setting**, such as `LowCardinality(UInt8)`. 1.x compiled the table and rejected each row. Put the setting (here `allow_suspicious_low_cardinality_types`) in the table's settings. For a table that already exists on the server, compile with the `load` posture instead.
- **An `ATTACH TABLE` statement**, unless you compile with the `load` posture.

The other way round, a filter now takes settings of its own, where 1.x declined every one except `session_timezone`. If it cannot honor one of them, every verdict is `d` and the result's list of unsupported settings names it.

Treat the error as "ask the server", never as "the filter is wrong":

<details open><summary><b>Go</b></summary>

```go
// 1.x
f, err := withFinal.CompileFilter("x = 1") // compiled; the setting was ignored
// 2.0
f, err := withFinal.CompileFilter("x = 1")
var unsupported *chtypes.UnsupportedError
if errors.As(err, &unsupported) {
	fmt.Println("ask the server:", unsupported)
	return nil
}
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
f = with_final.compile_filter("x = 1")  # compiled; the setting was ignored
# 2.0
try:
    f = with_final.compile_filter("x = 1")
except UnsupportedError as err:
    print("ask the server:", err)
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
const f = withFinal.compileFilter('x = 1'); // compiled; the setting was ignored
// 2.0
try {
  const f = withFinal.compileFilter('x = 1');
} catch (err) {
  if (!(err instanceof UnsupportedError)) throw err;
  console.log('ask the server:', err.message);
}
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
let f = with_final.compile_filter("x = 1", &FilterOptions::default())?; // compiled; the setting was ignored
// 2.0
match with_final.compile_filter("x = 1", &FilterOptions::default()) {
    Ok(_f) => {}
    Err(Error::Unsupported(declined)) => println!("ask the server: {declined}"),
    Err(e) => return Err(e.into()),
}
```

</details>

## More is declined on a call

- **Settings that change how the server parses the INSERT statement.** `dialect`, `implicit_select=1`, or a small `max_query_size` or `max_parser_depth`, given on a call, make the answer `unsupported`. 1.x ignored them. The defaults and larger limits are accepted.
- **A declined row or batch has the code -2.** In 1.x the code was 0 in many cases, for a `DEFAULT currentUser()` for example. Test the outcome and not the code: `err_code != 0` is now also true for a decline.

## Results describe what the INSERT writes

A 2.0 result speaks only of what this INSERT stores, and it says so where the library has no value:

- **A `MATERIALIZED` column that only the server can compute has no value.** One made from `now()`, for example, is no longer in `computed`. Its entry in the row's `columns` has the source `materialized_deferred`. One made from `generateUUIDv4()` or `rand()` has the same source: 1.x answered `unsupported` for the row. Where the server could refuse the row because of the column, the row is `unsupported`, with the reason `materialized-server-may-refuse`. So don't expect every `MATERIALIZED` column in `computed`.
- **A column that is not stored no longer says that it is null.** Its value is empty, and `null` is false. An `EPHEMERAL` column that the column list names had its value there, and that is empty now too. Read whether the value is stored first: `IsStored` in Go, `is_stored` in Python and Rust, `isStored` in TypeScript.
- **A value that the body alone does not decide has a source of its own**, `input_substituted`. A date written without a year is one: its year comes from the clock. The source was `input`. Insert the exported bytes and not the original body, and expect `d` from a filter that reads the value.
- **Under a filter, `engine_rows` and `partition_count` speak only of the rows the filter keeps.** They included the rows it cut. Both are absent when a row is not decided.
- **The reasons `ttl_expired` and `ttl_column_expired` are gone**, and so are their names: `ReasonTTLExpired` and `ReasonTTLColumnExpired` in Go, `TTL_EXPIRED` and `TTL_COLUMN_EXPIRED` in Python and Rust, `TtlExpired` and `TtlColumnExpired` in TypeScript. A later merge can still delete a row or reset a column by the table's TTL, and no result reports that ([`limitations.md`](../limitations.md#a-result-describes-what-the-insert-writes-not-what-a-later-merge-does)).

## A row result has no list of unsupported settings

A setting the build cannot honor makes the whole call unsupported, so the list belonged to the call and not to a row. It is gone from the row result. The row's outcome is still `unsupported`, its message names the setting, and the new `reason` is a fixed id you can match on. For the names as a list, use `rows`: its batch result has one.

<details open><summary><b>Go</b></summary>

```go
// 1.x
row, err := schema.Row(chtypes.JSONEachRow, body, chtypes.WithSettings(declined))
if err != nil {
	return err
}
fmt.Println(row.Outcome, row.UnsupportedSettings)
// 2.0
batch, err := schema.Rows(chtypes.JSONEachRow, body, chtypes.WithSettings(declined))
if err != nil {
	return err
}
fmt.Println(batch.Outcome, batch.Reason, batch.UnsupportedSettings)
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
row = schema.row(Format.JSON_EACH_ROW, body, settings=declined)
print(row.outcome, row.unsupported_settings)
# 2.0
batch = schema.rows(Format.JSON_EACH_ROW, body, settings=declined)
print(batch.outcome, batch.reason, batch.unsupported_settings)
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
const row = schema.row(Format.JSONEachRow, body, { settings: declined });
console.log(row.outcome, row.unsupportedSettings.map(String));
// 2.0
const batch = schema.rows(Format.JSONEachRow, body, { settings: declined });
console.log(batch.outcome, batch.reason, batch.unsupportedSettings.map(String));
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
let row = schema.row(
    Format::JsonEachRow,
    body,
    &RowOptions { settings: declined.clone(), ..Default::default() },
)?;
println!("{} {:?}", row.outcome, row.unsupported_settings);
// 2.0
let batch = schema.rows(
    Format::JsonEachRow,
    body,
    &RowsOptions { settings: declined.clone(), ..Default::default() },
)?;
println!("{} {:?} {:?}", batch.outcome, batch.reason, batch.unsupported_settings);
```

</details>

## The DEFAULT time budget has a new name

The budget for evaluating a `DEFAULT` expression now counts the thread's CPU time, so a busy machine no longer spends it. The setting is `chtypes_default_eval_cpu_nanos`, still in nanoseconds. The old name is refused with an error that gives the new one, not ignored. The error comes when the first library opens, not from `setup`.

<details open><summary><b>Go</b></summary>

```go
// 1.x
err := chtypes.Setup(chtypes.SetupOptions{
	Defaults: map[string]string{"chtypes_default_eval_wall_nanos": "2000000000"},
})
// 2.0
err := chtypes.Setup(chtypes.SetupOptions{
	Defaults: map[string]string{"chtypes_default_eval_cpu_nanos": "2000000000"},
})
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
chtypes.setup(defaults={"chtypes_default_eval_wall_nanos": "2000000000"})
# 2.0
chtypes.setup(defaults={"chtypes_default_eval_cpu_nanos": "2000000000"})
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
setup({ defaults: { chtypes_default_eval_wall_nanos: '2000000000' } });
// 2.0
setup({ defaults: { chtypes_default_eval_cpu_nanos: '2000000000' } });
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
chtypes::setup(SetupOptions {
    defaults: vec![("chtypes_default_eval_wall_nanos".into(), "2000000000".into())],
    ..Default::default()
})?;
// 2.0
chtypes::setup(SetupOptions {
    defaults: vec![("chtypes_default_eval_cpu_nanos".into(), "2000000000".into())],
    ..Default::default()
})?;
```

</details>

## Fetch errors have two new codes

Both are permanent, and retrying does not help. If you branch on the error class, on the code or on the command's exit status, add them:

| code                       | exit status | meaning                                                                                       | in 1.1.0                         |
| -------------------------- | ----------- | --------------------------------------------------------------------------------------------- | -------------------------------- |
| `CHTYPES_SOURCE_RETIRED`   | 10          | the registry answered `410 Gone`: this repository is retired, and the message says what to do | `CHTYPES_SOURCE_UNREACHABLE` (3) |
| `CHTYPES_ARTIFACT_REVOKED` | 11          | a signed notice withdrew this build, for a security defect for example; fetch a newer build   | no such code                     |

<details open><summary><b>Go</b></summary>

```go
// 1.x
_, err := reg.For("26.4")
if errors.Is(err, chtypes.ErrSourceUnreachable) {
	fmt.Println("try again later")
}
// 2.0
_, err := reg.For("26.4")
switch {
case errors.Is(err, chtypes.ErrArtifactRevoked), errors.Is(err, chtypes.ErrSourceRetired):
	fmt.Println("upgrade:", err)
case errors.Is(err, chtypes.ErrSourceUnreachable):
	fmt.Println("try again later")
}
```

</details>

<details><summary><b>Python</b></summary>

```python
# 1.x
try:
    reg.for_version("26.4")
except SourceUnreachableError:
    print("try again later")
except ArtifactMissingError:
    print("not installed")
# 2.0
try:
    reg.for_version("26.4")
except (ArtifactRevokedError, SourceRetiredError) as err:
    print("upgrade:", err)
except SourceUnreachableError:
    print("try again later")
except ArtifactMissingError:
    print("not installed")
```

</details>

<details><summary><b>TypeScript</b></summary>

```ts
// 1.x
try {
  await reg.for('26.4');
} catch (err) {
  if (err instanceof SourceUnreachableError) console.log('try again later');
}
// 2.0
try {
  await reg.for('26.4');
} catch (err) {
  if (err instanceof ArtifactRevokedError || err instanceof SourceRetiredError) {
    console.log('upgrade:', err.message);
  } else if (err instanceof SourceUnreachableError) {
    console.log('try again later');
  }
}
```

</details>

<details><summary><b>Rust</b></summary>

```rust
// 1.x
match reg.for_version("26.4") {
    Err(Error::SourceUnreachable(_)) => println!("try again later"),
    _ => {}
}
// 2.0
match reg.for_version("26.4") {
    Err(e @ (Error::ArtifactRevoked(_) | Error::SourceRetired(_))) => println!("upgrade: {e}"),
    Err(Error::SourceUnreachable(_)) => println!("try again later"),
    _ => {}
}
```

</details>

<!-- TODO(2.0.0): when the CPU check merges, there are three new codes. Change the heading, the links to it and this table: `CHTYPES_CPU_UNSUPPORTED`, exit status 12, "this machine's processor lacks an instruction the build needs". Say too that `CHTYPES_ALLOW_UNSUPPORTED_CPU=1` skips the check, and that 2.0.0 makes no check on macOS. Name the risk: "With the check skipped, the process can stop with an illegal instruction, when the library loads or later, in a call." -->

A call you cancel, which is new in 2.0, also has an error of its own. You get it only if you pass a context, a token or a signal.

## Names that changed or went away

These are different in each language, because 2.0 removed the names that only one binding had.

<!-- TODO(2.0.0): when it merges, add for all four: "An option name you pass that the binding sets itself is a usage error." -->

### Go

- `ArtifactError.Msg` is `err.Error()`, and `ArtifactError.Err` is `errors.Unwrap(err)`.
- `ArtifactError.Request`, `.Platform` and `.Source` are gone. The message names all three.
- `ErrorCode.ExitCode()` and `ErrorCode.Sentinel()` are gone. Test with `errors.Is` and the `Err…` values. The exit status belongs to the command.
- `FetchOptions.ConnectTimeout` and `.IdleReadTimeout` are gone. The timeouts are fixed: 30 s to connect, 60 s without data.
- `Format.CHName()` is `Format.ChName()`.
- `WithRowFilter` returns a `RowFilterOption`, which `Rows` and the new `Insert` both take. Only code that names the type `RowsOption` for it is affected.

```go
// 1.x
_, err := reg.For("26.4")
var ae *chtypes.ArtifactError
if errors.As(err, &ae) {
	fmt.Println(ae.Request, ae.Msg, ae.Err)
	if ae.Code.Sentinel() == chtypes.ErrArtifactMissing {
		fmt.Println("not installed")
	}
}
fmt.Println(chtypes.JSONEachRow.CHName())
// 2.0
_, err := reg.For("26.4")
var ae *chtypes.ArtifactError
if errors.As(err, &ae) {
	fmt.Println(ae.Error(), errors.Unwrap(ae))
	if errors.Is(err, chtypes.ErrArtifactMissing) {
		fmt.Println("not installed")
	}
}
fmt.Println(chtypes.JSONEachRow.ChName())
```

### Python

- `FetchOptions.trusted_keys` takes each key as a string of hex digits. `TrustedKey` is gone, and the key id is worked out for you. The option has an effect from 2.0.0: development versions trust one key of their own.
  <!-- TODO(2.0.0): check the form of a key, and the sample below, when the hybrid signature merges. -->
- `SourceUnreachableError.retryable` and `.retry_after` are gone. The fetch has already used its retries when it raises.
- `chtypes.errors.misuse` and `chtypes.errors.internal` are gone. They only built errors: catch `UsageError` and `InternalError`.
- The result classes have new fields, so a test that builds a `RowResult` or a `BatchResult` by hand must name every field.

<!-- TODO(2.0.0): when it merges, add: "`CHTYPES_AUTOFETCH` turns autofetch on only when it is exactly `1`. 1.x also took `true`, `yes` and `on`." -->

```python
# 1.x
options = FetchOptions(trusted_keys=[TrustedKey(key_id, bytes.fromhex(key_hex))])
# 2.0
options = FetchOptions(trusted_keys=[key_hex])
```

### TypeScript

- **`ArtifactError` now extends `ChtypesError`.** A `catch` that tests `ChtypesError` first also gets fetch errors now. To handle call errors alone, test `CallError`.
- `isChtypesError(err)` is `err instanceof ChtypesError`.
- `LoaderCorruptError` is `ArtifactCorruptError`, and the type `LoaderErrorFields` is gone. The fields `reason`, `path`, `want` and `got` are on `ArtifactError`.
- `ArtifactError.exitStatus` and `SourceUnreachableError.retryAfterRefused` are gone.
- `BatchOutcome` is `Outcome`.
- In `FetchOptions`, `trustedKeys` takes each key as a string of hex digits. It has an effect from 2.0.0: development versions trust one key of their own. `platform` is gone: a registry opens libraries for the machine it runs on. `lockAllPlatforms` is gone: a lock always pins every platform.
- A value in `Settings` can be a `Uint8Array` as well as a string. Code that reads one back must allow for both.
- `Outcome`, `Verdict`, `Format` and the other value types also allow a value this version does not know. An exhaustive `switch` needs a `default` branch.
- `sourceIsStored`, `reasonLossy` and `verdictAnswered` return `false` for an unknown value. They returned `undefined`.

<!-- TODO(2.0.0): when it merges, add: "SQL text with a lone surrogate, half of a UTF-16 pair, is a usage error." -->

<!-- TODO(2.0.0): when it merges, add: "`CHTYPES_AUTOFETCH` turns autofetch on only when it is exactly `1`. 1.x also took `true`, `yes` and `on`." -->

<!-- TODO(2.0.0): check the form of a key, and the sample below, when the hybrid signature merges. -->

```ts
// 1.x
const options: FetchOptions = { trustedKeys: [{ keyid: keyId, ed25519Hex: keyHex }] };
try {
  await reg.for('26.4');
} catch (err) {
  if (!isChtypesError(err)) throw err;
  if (err instanceof ChtypesError) console.log('a call failed');
  else console.log('a fetch failed', err.code);
}
// 2.0
const options: FetchOptions = { trustedKeys: [keyHex] };
try {
  await reg.for('26.4');
} catch (err) {
  if (!(err instanceof ChtypesError)) throw err;
  if (err instanceof ArtifactError) console.log('a fetch failed', err.code);
  else console.log('a call failed');
}
```

### Rust

- `Value::source` is a `Source` and `Transform::reason` is a `Reason`. Both were `String`. Match on the enum, or compare `.as_str()`: comparing the field itself with a string no longer compiles.
- `reason::is_lossy(r)` is `reason::lossy(r)`.
- `Refusal::detail` is gone. What it held is in `got`, and `Refusal` is `#[non_exhaustive]`.
- `FetchOptions::platform` is gone: a registry opens libraries for the machine it runs on.
- The option structs have new fields. End a literal with `..Default::default()`.
- `Outcome`, `Verdict`, `FilterOutcome` and `DefaultKind` are no longer `Copy`, because each can hold a value this version does not know. Borrow the field or call `.clone()`: `let o = row.outcome;` through a reference no longer compiles.
- `Format` is `#[non_exhaustive]`, so a `match` needs a `_` arm. `format as i32` is `format.code()`, and `Format::ch_name()` returns `Option<&'static str>`.
- `source::is_stored(s)` returns `bool`. It was `Option<bool>`, and an unknown value is now `false`.
- `Value` no longer implements `Default`.

<!-- TODO(2.0.0): when it merges, add: "Settings and query-parameter values are bytes and need not be UTF-8", with the new field type, and re-run every Rust sample that has a settings literal. Also check here that `ch_type` is gone from the results. -->

```rust
// 1.x
for c in &row.columns {
    match c.source.as_str() {
        source::DEFAULT_SUBSTITUTED => println!("send {} yourself", c.column),
        _ => {}
    }
}
for t in &row.transformed {
    let name: String = t.reason.clone();
    println!("{name} {}", reason::is_lossy(&t.reason));
}
// 2.0
for c in &row.columns {
    match &c.source {
        Source::DefaultSubstituted => println!("send {} yourself", c.column),
        _ => {}
    }
}
for t in &row.transformed {
    let name: String = t.reason.as_str().to_owned();
    println!("{name} {}", t.reason.lossy());
}
```

## What is new

None of this needs a change in your code:

- **`insert`** previews one whole INSERT as the server runs it, with no per-row documents ([`batches.md`](batches.md)).
- **A server profile** describes one server's time zone and settings, and a table is compiled on it ([`settings.md`](settings.md)).
- **Canceling a call**, and a **memory limit** for one.
- **`reason`** on every decline: a fixed id beside the message.
- **`fetch`** on a registry installs a build and opens nothing. `chtypes resolve` and `chtypes prune` are new commands ([`artifacts.md`](artifacts.md)).

Each binding's CHANGELOG has the longer list.
