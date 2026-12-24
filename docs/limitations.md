# Known limitations

Every item here is a deliberate decline or a stated boundary, not a bug queue. The rule underneath all of them is the same one: **chtypes refuses to guess.** An answer it is not certain of is worth less than an honest `unsupported`, because a wrong answer about types is the failure the product exists to prevent.

When you get one, fall back to the server: validate cautiously, forward the row unpreviewed, and never tell a user they are wrong on the strength of a decline.

<a id="macos-is-a-development-floor-not-an-oracle"></a>

## macOS artifacts match ClickHouse on macOS; on 26.3, match the server's platform

**Requirement: run the library on the same operating system and CPU architecture as your ClickHouse server.** That is the caller's responsibility; the library does not detect or decline a mismatch. Its answers, filter verdicts included, are guaranteed relative to a ClickHouse server on the same platform.

Where there is a macOS build, it gives exactly the answers ClickHouse itself gives on macOS, on every supported line, with one exception on 26.3 (deep nesting, below). The artifact producer measured this against official macOS ClickHouse binaries.

**On 26.7 and later,** ClickHouse agrees on every platform (macOS, Linux amd64, Linux arm64), float text included. On these lines, a mismatch of platform changes nothing.

**On 26.3,** ClickHouse's own parse of Float values from text input formats differs across platforms (macOS, Linux amd64, Linux arm64; mostly 1 ULP), and none is correctly rounded. So stored Float values, and comparisons involving them, can differ across architectures, and a verdict computed on another platform can differ from the server's.

**On 26.3, deep nesting** also differs on macOS: the macOS 26.3 server refuses deeply nested expressions and types that the library answers, because its threads have a smaller stack. That is a documented platform limitation of that one pair; the measured band is under [Not covered: `26.3` on `darwin-arm64`](#filters-are-enforcement-grade-against-a-same-platform-server-per-lifted-line-platform).

(An earlier version of this page said every macOS float parse diverged from a server. That was measured on 25.8 and no longer holds on any supported line.)

## An EPHEMERAL column needs the column list

A server reads an `EPHEMERAL` column only when the INSERT's column list names it. A body does not say whether your INSERT has such a list, so pass the same list to the call: `WithColumns` in Go, `columns=` in Python, `columns` in TypeScript, and the `columns` field of the call's options in Rust (`RowOptions`, `RowsOptions` or `InsertOptions`). Without it, the preview answers for an INSERT with no column list: the `EPHEMERAL` value in the body is not used, and a `DEFAULT` that reads it gets the `EPHEMERAL` column's own default. <!-- way-round: ephemeral -->

To find out whether a table has one:

<!-- way-round: ephemeral -->

|            |                                                                                         |
| ---------- | --------------------------------------------------------------------------------------- |
| Go         | `d, err := schema.Describe()`, then `d.Columns[i].DefaultKind == chtypes.KindEphemeral` |
| Python     | `schema.describe().columns`, `DefaultKind.EPHEMERAL`                                    |
| TypeScript | `schema.describe().columns`, `defaultKind === 'EPHEMERAL'`                              |
| Rust       | `schema.describe()?.columns`, `DefaultKind::Ephemeral`                                  |

## A preview checks only the table it is given

This is a known limitation of chtypes 2.0. A preview evaluates an insert against one table: the one whose `CREATE TABLE` statement you compiled. It does not evaluate anything else the insert would set off on a server. A materialized view that reads from that table is not evaluated, and neither are the view's query, the view's target table, or any views chained after it. On a server, an INSERT runs each of those too, and any of them can refuse it.

So an accepted preview says nothing about whether those views and their target tables would accept the insert. A filter you compile yourself, such as a copy of a view's `WHERE`, is evaluated as that filter only. It does not stand in for the view.

If you need to know whether the whole insert would succeed, views included, insert through the server.

## A result describes what the INSERT writes, not what a later merge does

A batch result describes the part the `INSERT` writes. A later merge can merge that part with others under the engine's rules, and can delete rows or reset columns by the table's TTL, in the background or by `OPTIMIZE TABLE ... FINAL`, and the library does not report that: no member names the rows or the columns such a merge would change. A row whose TTL has already expired comes back exactly as the server's `INSERT` writes it, or with a named decline, never missing.

**Workaround:** ask the server after the merge. This is not planned for 2.x. <!-- no-way-round: only the server knows its later merges -->

## A server's own resource limits are not modeled

A verdict assumes that the server has the resources to run the INSERT. ClickHouse's limits on memory, disk space, time and concurrent queries are not modeled: a call or a server profile may carry the settings for them, and no answer says that a limit was reached. So a server can refuse an INSERT that chtypes accepts. An INSERT that goes over `max_memory_usage`, for example, gets error **241** (`MEMORY_LIMIT_EXCEEDED`), one that finds less free disk space than `min_free_disk_bytes_to_perform_insert` or `min_free_disk_ratio_to_perform_insert` asks for gets **243** (`NOT_ENOUGH_SPACE`), and one that takes longer than `max_execution_time` gets **159** (`TIMEOUT_EXCEEDED`). <!-- cases: resource-limits -->

Such a limit is not exact. A server does not count small allocations right away (`max_untracked_memory`), so a small INSERT can succeed under a `max_memory_usage` that is far too low for it; to see the refusal with a single row, set `max_untracked_memory` to 0 as well. With `timeout_overflow_mode = 'break'`, a server that runs out of time reports no error and can store fewer rows than you sent, or none. <!-- cases: resource-limits -->

If you depend on such a limit, handle the server's refusal in your program: a preview cannot tell you about it. With `timeout_overflow_mode = 'break'` there is no refusal to handle, so compare the number of stored rows with the number you sent. The memory limit of a chtypes call (`WithMemoryLimit` in Go, `memory_limit_bytes` in Python and Rust, `memoryLimitBytes` in TypeScript) limits the library's own memory only.

<!-- TODO(2.0.0): check on a published build, then add here: "The library uses the cryptography that ClickHouse compiles in and reads no OpenSSL configuration. A server whose own OpenSSL configuration restricts algorithms (FIPS, for example) can refuse with 454 what the library accepts." -->

## Declined by design

Each of these is `unsupported` — an `UnsupportedError`, `Error::Unsupported`, or the `unsupported` outcome. None of them is a rejection, and none is a defect.

- **Engines and sorting keys** beyond the modeled MergeTree family.
- **TTL forms** that are not a plain rows TTL: `WHERE` and `GROUP BY` TTLs, `TO DISK` and `TO VOLUME` moves, `RECOMPRESS`, and any clock-reading TTL expression.
- **MergeTree settings declared at a non-default value.** An unknown _name_ is the server's own 115, a rejection; a known name at a value this build does not model is a decline, never a silent ignore.
- **Server- and session-property DEFAULTs** — `hostName()`, `currentUser()` and the rest. Their value is a property of the server, and there is no server here.
- **DEFAULT expressions past the admission budgets** — 256 MiB and one second by default, both adjustable through the process-wide settings in [`guides/settings.md`](guides/settings.md). This is what bounds a blocking DEFAULT: `sleep` and `sleepEachRow` are not declined by name, so `DEFAULT sleep(0)` is admitted, while `DEFAULT sleep(1.5)` exceeds the one-second budget and is declined when the schema compiles.
- **Functions that need a server, in a column expression.** A `DEFAULT`, `MATERIALIZED`, `ALIAS` or `EPHEMERAL` expression that calls a function whose resolver cannot be built outside a running server declines the whole schema at create (`unsupported`; `CHS_DECLINED` at `chs_schema_create`). The message names the expression kind, the column and the function, and says the function "cannot be resolved without a server". Whether a server accepts such a `CREATE` depends on its own settings, resources and environment, so chtypes does not judge it. On build `20261012.142240` (v2-dev.13) the functions are, by line:

  - **all four lines (26.3, 26.7, 26.8, 26.9):** `fuzzQuery`; `neighbor`; `runningAccumulate`, `runningDifference`, `runningDifferenceStartingWithFirstValue`; `showCertificate`; `transactionLatestSnapshot`, `transactionOldestSnapshot`; the ten `region*` functions (`regionHierarchy`, `regionIn`, `regionToArea`, `regionToCity`, `regionToContinent`, `regionToCountry`, `regionToDistrict`, `regionToName`, `regionToPopulation`, `regionToTopContinent`); `serverUUID`; and the `timeSeries*` functions `timeSeriesCopyTag`, `timeSeriesCopyTags`, `timeSeriesExtractTag`, `timeSeriesGroupToTags`, `timeSeriesIdToGroup`, `timeSeriesIdToTags`, `timeSeriesIdToTagsGroup`, `timeSeriesJoinTags`, `timeSeriesRemoveAllTagsExcept`, `timeSeriesRemoveTag`, `timeSeriesRemoveTags`, `timeSeriesReplaceTag`, `timeSeriesStoreTags`, `timeSeriesTagsGroupToTags`, `timeSeriesTagsToGroup`, `timeSeriesThrowDuplicateSeriesIf` (16 names);
  - **26.7, 26.8 and 26.9 also:** `timeSeriesGroupToSamplingKey` (17 `timeSeries*` names in all);
  - **26.7 also:** `AIClassify`, `AIExtract`, `AIGenerate`, `AITranslate`, `aiClassify`, `aiEmbed`, `aiExtract`, `aiGenerate`, `aiTranslate`.

  That is 35 names on 26.3, 45 on 26.7, and 36 on 26.8 and 26.9.

  **On 26.8 and 26.9 the `AI*` and `ai*` functions are not in this group.** A schema that calls one compiles there: a row that needs its value in a `DEFAULT` or `MATERIALIZED` column is declined, and with an `ALIAS` or `EPHEMERAL` column rows are accepted. What a stock 26.8 or 26.9 server does with such a `CREATE` is not measured, so do not treat a successful compile there as proof that a server accepts it. <!-- no-way-round: a caution, with nothing to run -->

  **Two groups are declined that a stock server's `CREATE` accepts** (over-declines, deliberate, fail-closed): `serverUUID` on every line, and the `timeSeries*` functions: 13 names on 26.3 (a stock 26.3 server refuses the three `timeSeriesIdTo*` functions with error 36) and all 17 on 26.7, 26.8 and 26.9. A schema that uses one is declined here even though the server creates the table: fall back to the server for it, and do not treat the decline as a rejection. The rest are functions whose `CREATE` a stock server refuses at default settings: `fuzzQuery` and, on 26.7, the `AI*` and `ai*` functions (344), `neighbor`, `runningAccumulate` and `runningDifference*` (721), the `region*` functions (156), `showCertificate` (1000), and `transactionLatestSnapshot` and `transactionOldestSnapshot` (48). <!-- no-way-round: a caution, with nothing to run -->

  `getClientHTTPHeader` is not in this group. At default settings a server refuses it in a column expression with error 446, and so does this library (a rejection, as for the server). A `CHECK` constraint that calls it, for example `CHECK isNotNull(getClientHTTPHeader('X-A'))`, is declined at create: a stock server's `CREATE` accepts that constraint and refuses only at INSERT.

  Builds `20261009.145808` and `20261010.180314` compiled schemas calling the functions above that a stock server refuses, and accepted rows for their `ALIAS` and `EPHEMERAL` forms (measured by the artifact producer).

  **Measured**: the server half by the artifact producer, against stock servers of 26.3, 26.7, 26.8 and 26.9 on linux-amd64 and of 26.9 on linux-arm64, on a pre-release build of this change: for the functions listed above and the `getClientHTTPHeader` control, in the four column expressions and a `CHECK`, with constant and non-constant arguments (1805 cells), every cell agreed or declined, with zero over-accepts and zero over-rejects. The library half on build `20261012.142240` by this repository, through the Python SDK on darwin-arm64, on all four lines: every function listed above declines the schema in all four column expressions on each line it is listed for, and `getClientHTTPHeader` is refused with 446 in all four and declined in a `CHECK`.

- **A body the server may read either serially or in parallel, when the error budget is non-zero.** A server's INSERT reads a CSV, TSV (and their `WithNames` forms), JSONEachRow or JSONCompactEachRow body in parallel segments when `max_parsing_threads` is above 1 and `input_format_parallel_parsing` is on. Each segment's reader starts its error count at zero, so `input_format_allow_errors_num` holds **per segment**, while the ratio (`input_format_allow_errors_ratio`) runs over the whole body. A single reader over the whole body stops at a different row. The library reads such a body in segments as the server does, each with the vendored reader, and declines it (`unsupported`, `CHS_DECLINED`, with a message naming both answers) when both of these hold:

  - the body would be cut into more than one segment, which with default settings needs about 10 MiB or a million rows, or a lowered `max_insert_block_size` or `min_chunk_bytes_for_parallel_parsing`; and
  - `max_parsing_threads` is not named, per call or in the server profile (it defaults to `auto`, the server's CPU count, which the library cannot see; a one-CPU server reads serially), and one reader and the segments would answer the body differently. Where both readings agree, the body is answered either way.

  With `input_format_connection_handling` on, such a body is declined even when `max_parsing_threads` is named. A body is also declined when its segments after the first fail with different codes: the server's code then depends on which segment's parser throws first (the artifact producer measured one such body answering 38 on a 26.3 server and 27 on a 26.9 server).

  **To get an exact answer, name the threads:** set `max_parsing_threads` in the server profile or per call (`1` reads serially, as does `input_format_parallel_parsing=0`; a number above 1 reads in segments). The answer is then the way that server reads the body. With default settings and a body under about 10 MiB and a million rows, there is one segment and nothing changes. <!-- way-round: threads -->

  Treat the decline as no answer, never as a rejection. <!-- no-way-round: how to read a decline -->

  **Measured** on build `20261012.142240` (v2-dev.13) by this repository, through the Python SDK on darwin-arm64, on all four lines: `k UInt32, x Date`, one good row, four bad, one good, under `input_format_allow_errors_num=2` and `max_insert_block_size=2`, in CSV, TSV, JSONEachRow and JSONCompactEachRow, is declined with the threads not named, refused with 38 under `max_parsing_threads=1` or `input_format_parallel_parsing=0`, and accepted with the two good rows stored under `max_parsing_threads=4` (per call, and for CSV also in the server profile). The artifact producer measured servers of all four lines storing the two good rows of that body.

- **A read-back expression with a masked secret** (`expression-masked-secret`). A definition read back from a server carries the server's masking: a secret argument appears as `'[HIDDEN]'`. Wherever such an expression would be evaluated (a row that needs the column's DEFAULT or MATERIALIZED value, or a filter that reads it), the call declines with `expression-masked-secret`, because the true argument is unknown. A row that supplies the column is answered as usual. To have such a DEFAULT computed, compile the definition with its real argument. <!-- way-round: masked-secret -->

- **A `Native` body with bytes after an empty block** (`native-data-after-end-block`). ClickHouse's Native reader ends the stream at a block of zero columns, so anything after it, whether one trailing byte or whole further blocks, is never read. A server's INSERT stores the blocks before the empty one and silently drops the rest, with no error. The library will not answer as if those bytes were not there, so both `chs_preview_batch` and `chs_preview_insert` decline the body: the outcome is `unsupported` (`CHS_DECLINED`, reason `native-data-after-end-block`), the message gives the offset and length of the bytes left unread, and there is no export or output. The batch document's `unconsumed` still reports that span. Treat the decline as no answer, never as a rejection. To get an answer, send only the bytes up to and including the empty block, or no empty block at all. <!-- way-round: native-empty-block -->

  **Measured** by the artifact producer against stock servers of all four lines: a body whose bytes continue after an empty block is stored up to that block, and the rest is dropped without an error.

## A date written without a year depends on the clock

ClickHouse's `best_effort` date parser accepts a date with no year, such as `28 Dec 10:00:00`. It then takes the year from the clock of the machine it runs on: this year if that date is today or earlier, else last year. "Today" is the date in the column's time zone, or in the session's if the column names none. A time with no date, such as `10:00:00`, is read as 1 January of this year. chtypes runs the same parser, so **its answer depends on the day you ask, and on the clock of the machine the library runs on.** On 24 December 2026, `20 Dec 10:00:00` is read as 2026 and `28 Dec 10:00:00` as 2025. Ask again on 28 December, and the second one is read as 2026.

- **In a body.** A preview and the real INSERT can store different years when the date changes between them, or when the two machines disagree about the date. `date_time_input_format` is `best_effort` by default on `26.8` and `26.10`. On `26.3` the default refuses such a value (error 27 or 41, depending on the text), and `best_effort` has to be asked for. From 2.0.0 the result marks such a value: its source is `input_substituted`, and a filter that reads it gives `d`, with the reason `drawn-value`.
- **In an expression.** The same holds for `parseDateTimeBestEffort('28 Dec')` in a `DEFAULT` or in a filter, and on `26.8` and `26.10` for `toDateTime('28 Dec 10:00:00')` and a `CAST` to `DateTime` too. It holds as well when the function reads the text from a column. A filter that calls `now()` or `today()` is declined. A filter that converts a date with no year in one of these ways is **not** declined, so its verdict can change from one day to the next.
- **A pinned clock does not help.** `chtypes_now_epoch_nanos` pins `now()` and the other clock functions. It does not change the year chosen here.

**What to do:** write the year. Refuse or rewrite a value or a filter constant that has none before you pass it in, and do not filter on a text column whose dates may have none. <!-- way-round: date-year -->

**Measured** on build `20261109.134249` by this repository, through the Python SDK on linux-arm64, against stock servers of `26.3`, `26.8` and `26.10` with the same date and time zone: the library and the server chose the same year in every case.

## Constants are not payloads

Everything on the row path is **insert-side** coercion. Never reuse it to fold a `WHERE`-clause constant.

The rules genuinely differ: `256` into a `UInt8` column stores `0`, while `x = 256` over that column promotes and is false for every row. Refuse an operand outside the column type's domain instead — or use [`guides/filters.md`](guides/filters.md), which is the surface that answers comparison questions with ClickHouse's own comparison functions. <!-- way-round: constants -->

## A filter does not see the settings named only on the call

A filter's `WHERE` runs under the settings the filter was created with, on top of the schema's, the server profile's and the process defaults. The settings you pass to a call that uses the filter (`rows`, `insert`, or the filter's own evaluation) are the INSERT's: they decide how the body is parsed and how the table's own expressions run. **They do not reach the `WHERE`, and nothing in the result says so** (a time zone is the exception, below).

On a server, one `INSERT … SELECT … WHERE` runs under one set of settings, so the same statement can answer differently there. Two examples, each with the setting passed to the call only:

<!-- cases: call-settings -->

| filter                                                                          | setting                               | this library          | a real server, with the setting |
| ------------------------------------------------------------------------------- | ------------------------------------- | --------------------- | ------------------------------- |
| `x IN (NULL)`, over a row whose `x` is `NULL`                                   | `transform_null_in = 1`               | does not keep the row | keeps the row                   |
| `toDateTime(d, 'UTC') > '1980-01-01 00:00:00'`, over a `Date32` of `2150-01-01` | `date_time_overflow_behavior = throw` | accepts the body      | refuses with error **321**      |

**What to do: if the `WHERE` should see a setting, pass it when you create the filter.** Pass it to the call as well if the INSERT needs it. With the setting given at creation, the first filter keeps the row, as the server does. The second throws on the row, and `insert` refuses the body with error **321**, as the server does. But `rows` still answers `accepted`: it gives that row the verdict `e` with code 321, and exports the other rows. **Treat one `e` verdict as the server refusing the whole statement**, and check for it before you use the export. A setting on [the published lists](../spec/abi-v2/where-settings/README.md) that this build's filters cannot honor is declined by name, when the filter is created or when it is evaluated. The exceptions known today are under [Some query-plan settings](#some-query-plan-settings-in-the-calls-or-the-filters-settings-are-not-applied-to-the-filters-plan). A filter also keeps the time zone it was created in ([`guides/filters.md`](guides/filters.md#a-filter-answers-in-the-zone-it-was-created-in)). Give the same `session_timezone` to the filter and to the call: `rows` and `insert` decline a call whose zone differs from its filter's ([details](#a-batch-preview-with-a-filter-in-a-different-zone-than-the-batch-is-declined)). <!-- way-round: call-settings -->

**Measured** on build `20261109.134249` by this repository, through the Python SDK on linux-arm64, against stock servers of `26.3`, `26.8` and `26.10`.

## Filters are enforcement-grade against a same-platform server, per lifted (line, platform)

**A filter verdict is enforcement-grade relative to a ClickHouse server of the same line, on the same operating system and CPU architecture, for the builds that passed the artifact producer's gate.** Artifact build `20261009.074908` (served on the v2-dev channel to SDK `2.0.0-dev.4`) is the first such build. A `t` verdict is a security claim; anything but a definite `t` is a no. That includes v2's `unknown(n)` verdict member, so a caller that maps an unknown verdict to a pass is wrong by contract. A closed filter is never passed to the library as NULL (which would mean "no filter"): the bindings refuse it.

**The criterion.** The artifact producer runs a standing filter differential against real servers of the same platform on each published build, before the push and after it. A build is enforcement-grade for a pair when that differential reports zero over-accepts and zero over-rejects for it. It reads `12/12` on that build as published.

**The gate lifts per `(ClickHouse line, platform)`, never all at once.** Eleven pairs are lifted, from artifact build `20261010.180314` (the build served on the v2-dev channel to SDK `2.0.0-dev.8`). The history, in plain words:

- Build `20261009.074908` first lifted the same eleven pairs.
- A known divergence then put every one of them back under the gate: a date-time column compared with a `String` constant or a `{p:String}` parameter, in text the server converts differently.
- Build `20261010.180314` declines those shapes, and the producer's differential passed every pair on it as published, so the eleven are lifted again from that build.

| line   | `linux-amd64`                 | `linux-arm64`                 | `darwin-arm64`                              |
| ------ | ----------------------------- | ----------------------------- | ------------------------------------------- |
| `26.3` | lifted from `20261010.180314` | lifted from `20261010.180314` | not covered: documented platform limitation |
| `26.7` | lifted from `20261010.180314` | lifted from `20261010.180314` | lifted from `20261010.180314`               |
| `26.8` | lifted from `20261010.180314` | lifted from `20261010.180314` | lifted from `20261010.180314`               |
| `26.9` | lifted from `20261010.180314` | lifted from `20261010.180314` | lifted from `20261010.180314`               |

The `darwin-arm64` lifts are measured: the producer's differential ran those pairs on that build and reported zero over-accepts, zero body over-accepts and zero over-rejects.

**Not covered: `26.3` on `darwin-arm64`, a documented platform limitation.** The macOS 26.3 server runs queries on 512 KiB threads, so it refuses deeply nested expressions and types with 306 (TOO_DEEP_RECURSION) at depths where the library answers or accepts them. Measured on the official 26.3.38.2 macOS server, it refuses:

- nested lambdas from 27 levels (`arrayFilter` and `arrayMap` shapes), 35 (mixed) or 53 (`arrayExists` and `arrayAll` shapes);
- nested `if`, `multiIf` and `CASE`, and `NOT` and nested-`OR` expression chains, from 54;
- `DEFAULT` expression chains from 52;
- partition-key expressions from 76;
- nested `Array(Array(…))` column types from 368.

26.7 and later, and every Linux line, agree with the server. This is a documented platform difference, not a filter over-accept under the same-platform guarantee's terms. The pair is not lifted and has no CHANGELOG lift entry: run it beside your existing enforcement and compare, do not replace, or refuse inputs nested that deep yourself. The committed list is [`spec/abi-v2/documented-platform/documented-platform.tsv`](../spec/abi-v2/documented-platform/documented-platform.tsv). See also [macOS artifacts match ClickHouse on macOS; on 26.3, match the server's platform](#macos-artifacts-match-clickhouse-on-macos-on-263-match-the-servers-platform).

**The date-time/String divergence is declined, not answered, from build `20261010.180314`.** A `Date`- or `DateTime`-family column compared with a `String` constant or a `{p:String}` parameter, in text the server reads differently from the library's comparison, is now refused when the filter is created: the library's `CHS_DECLINED` (each binding's unsupported error) names the reason, `string-reading`, or `equals-fold` for an `AND` of two equals comparisons of one expression with different constants that the comparison matches with one value. Builds before it, `20261009.145808` and earlier, still answer those shapes divergently (see [the Known divergences entry](#a-date-time-column-compared-with-a-string-constant-or-a-pstring-parameter-in-text-the-server-converts-differently)), so the lift applies from `20261010.180314` only. The forms that answer are a typed `{p:DateTime}` parameter and canonical `YYYY-MM-DD hh:mm:ss` text. Treat a declined filter as no filter, never as a pass. <!-- no-way-round: the forms that answer are in the entry below -->

**Each lift is announced in the CHANGELOG, by `(line, platform)`, as its own entry** — the fixed shape is in [`CONTRIBUTING.md`](../CONTRIBUTING.md#changelog-entries). A pair stays gated until its own CHANGELOG entry says otherwise.

**A pair that diverges again gets the gate back.** A lift is a state, not a one-way promotion: a divergence against a same-platform server (see [Known divergences](#known-divergences) below) puts that pair back under the gate with a fresh entry, and lifting one pair says nothing about any other.

**What the guarantee does not cover.**

- **A setting value under which the server refuses every filter query.** With `max_expanded_ast_elements=1` a server refuses every SELECT that has a `WHERE` with code 36, and so does `page=1` on 26.8 and 26.10. The library does not answer under these two values when one is set on the filter, on the schema, in the server profile or in the process defaults: the table does not compile, or the filter is not created. The values it declines this way are in the committed list, [`spec/abi-v2/where-settings/documented-pathological.tsv`](../spec/abi-v2/where-settings/documented-pathological.tsv), explained in the README section [Settings the server may refuse outright](../spec/abi-v2/where-settings/README.md#settings-the-server-may-refuse-outright). The list grows only by sign-off. A call's own settings belong to the INSERT and never reach the filter, so the library answers under these two values there. If your SELECT runs with one of them, refuse it yourself. <!-- no-way-round: a refusal of your own, with nothing to run -->
- **The 26.3 float platform requirement.** On 26.3, ClickHouse's own float text parse depends on the platform, so run the library on the server's operating system and architecture. See [macOS artifacts match ClickHouse on macOS; on 26.3, match the server's platform](#macos-artifacts-match-clickhouse-on-macos-on-263-match-the-servers-platform), which this page states as a requirement.

The parse-once block twin sits under the same guarantee. For the rule a filter's own result type must follow, see [`guides/filters.md` → Writing a filter's result type](guides/filters.md#writing-a-filters-result-type).

## Some formats depend on the artifact, not the binding

Which input formats a library reads is a property of the **loaded artifact**, not of your binding's version: every 1.0 build lists them in its `build_info`. Probe that rather than assuming from the package version. A format the loaded library does not read is refused with 73 or 117, exactly as its own server would refuse it.

## The error model is normative

`unsupported` (`CODE_UNSUPPORTED`, the wire sentinel `-2`) is neither an acceptance nor a rejection, and treating it as either is the most expensive mistake available here.

Over-accepts and over-rejects have **no budget** in the differential proof the artifacts are built from: a row accepted here and rejected by the server ships before the insert fails, and a row rejected here and accepted by the server is silent data loss. Neither is acceptable, so neither gets an allowance. A decline is how the system stays honest about the cases it cannot reach that bar on.

**No budget is a rule about process, not a claim about state.** A non-zero count, in either direction, on any binding against any ClickHouse line, is refused unless a person has named that case and recorded why, with a tracking reference attached. Nothing non-zero passes quietly, and no threshold waves anything through.

**So it does not mean there are none.** The cases known today, in either direction, are listed under [Known divergences](#known-divergences) below, each with the build it was measured on and the workaround until it is fixed. The three that were registered for 0.x (a DEFAULT over `demangle`, a CHECK constraint, and a filter whose result is not a boolean-context type) are fixed in every 1.0 build: this repository measured the `demangle` refusal (446) through the published Go binding on all four supported lines, and the artifact producer measured the filter and CHECK cases on production. Nothing in that list is a promise about tomorrow: the differential proof keeps finding cases, and each one is listed as soon as its server half is measured. <!-- no-way-round: a pointer to the list -->

⚠️ **Zero in both directions is a statement about the verdict, not about the value or the error.** There are two other ways to disagree: both sides accept a row and **store different values**, or both refuse it and **report different codes**. Neither is an accept-or-reject disagreement, so the no-budget rule above does not cover them.

They are measured all the same, by the same differential proof, not by this repository. Any that a caller can reach is listed under [Known divergences](#known-divergences), the same as a verdict divergence. Getting there meant investigating the cases one at a time. Some were fixed in the library. Others turned out not to be something a caller can reach, because the disagreement was a property of how the comparison itself was run. Any that a caller **can** reach are listed under [Known divergences](#known-divergences) below.

In Python specifically, `UnsupportedError` is a **peer** of `SchemaError` rather than a subclass, so `except SchemaError` never catches a decline. Handle the two arms explicitly, or catch `ChtypesError` for both. The subtype was retired precisely because catching one and getting the other is a silent misclassification.

The ABI header is the full contract.

## A syntax error's message can quote credentials

A syntax error's message (ClickHouse code 62, for example when `chs_schema_create` refuses a `CREATE` statement) quotes the statement from the error onward, exactly as the server's own message does, credentials included. Do not log refusal messages for statements that can carry credentials unredacted. Every other message masks secrets as the server does.

## An out-of-domain Enum DEFAULT is refused at compile

This is by design, because the server does too: on every supported line, compiling such a schema refuses it (`691`, or `70`). The rule and the codes are in [`transformations.md`](guides/transformations.md#an-out-of-domain-enum-default-follows-the-server).

## Known divergences

Each entry here is a case where this library and a real ClickHouse server give different answers, and a caller can reach it. Every entry names the direction, the input, both answers, and **which half of the comparison was measured where** — there is no ClickHouse server in this repository, so the server half always comes from the differential proof the artifacts are built from.

An entry disappears when an artifact stops diverging, or when the disagreement turns out to have been a property of how it was measured rather than of the library. Pin nothing to this list.

⚠️ **"A real server" means a real table engine** — a MergeTree table, the kind a tenant writes to. A `CREATE TEMPORARY TABLE` is `ENGINE=Memory`, has no parts, and accepts values that every ordinary table refuses at part-write time. If you reproduce an entry against a temporary table you will not get the answer recorded here, and the temporary table is the one that is wrong about your production write. <!-- no-way-round: which server the list means -->

Every entry here has a machine-checkable twin in [`docs/divergences.json`](divergences.json). The v0 job that drove each one against loaded artifacts is retired with the v0 registry layout, so nothing checks these entries until a v1 replacement lands; treat each as a claim about the build named, and re-measure before relying on it. <!-- no-way-round: a caution, with nothing to run -->

**What gets an entry here, and when.** A divergence that changes the verdict or the stored value at default settings (an over-accept, an over-reject, or a row both sides accept but store differently) is listed as soon as the server's answer has been measured on each line it affects, and not before, because a wrong entry is worse than a late one. A divergence that is only a different error code, or that needs a non-default setting to reach, is listed if a published build still shows it seven days after it was found. Until then it's tracked with the artifact producer, whose comparison against real servers keeps finding such cases, and it's usually fixed in the next relink. Every entry is removed on the relink that fixes it. <!-- no-way-round: what the list holds -->

### The row preview skips the engine's insert-time merge step on Collapsing and Replacing-with-`is_deleted` tables

**Not reproduced on build `20261109.134249`.** On that build the row preview refuses both rows below with **117**, as the server and the batch preview do. Measured by this repository through the Python SDK on linux-arm64, against stock servers 26.3.60.2, 26.8.34.13 and 26.10.2.103. The rest of this entry describes the build it was first measured on.

**Over-accept, on every supported line, through the row preview only.** `chs_preview_row` (the row preview) does not run the table engine's insert-time merge step. A real server's single-row INSERT runs it, and it refuses a row whose `sign` or `is_deleted` is out of range. For example, a one-row preview is accepted for each of:

- `CollapsingMergeTree(sign)` with `sign = 7`;
- `ReplacingMergeTree(ver, is_deleted)` with `is_deleted = 2`.

|                           |                                                          |
| ------------------------- | -------------------------------------------------------- |
| this library, row preview | accepts the row                                          |
| a real server             | refuses the INSERT with error **117** (`INCORRECT_DATA`) |

The batch preview (`chs_preview_batch`) of the same row answers correctly, with 117, so it agrees with the server.

**Measured**: by the artifact producer, against the production library build `20261004.052404` on the four lines supported at the time (`26.3`, `26.7`, `26.8`, `26.9`), on linux-amd64 and linux-arm64; the server half against the server's single-row INSERT. This entry has no machine check (see its register twin), so it retires on the artifact producer's measured re-run against the production library build that ships the fix, never on a CI result.

On a build with this defect, use the batch preview, even for one row, on `CollapsingMergeTree`, `VersionedCollapsingMergeTree` and `ReplacingMergeTree` with an `is_deleted` column. <!-- way-round: batch-not-row -->

### Creating a schema accepts MergeTree-family CREATE statements that a real server refuses

**Over-accept, on every supported line, at schema creation.** `chs_schema_create` (the schema-create call) accepts some MergeTree-family `CREATE TABLE` statements that a real server refuses at the CREATE. The cases measured:

- wrong engine arguments: `SummingMergeTree(a, b)`, `AggregatingMergeTree(x)`, `MergeTree(k)`;
- a `String` version column, or a `UInt8` sign column;
- a missing sign, version or columns-to-sum column;
- `ReplacingMergeTree(ver)` with no `ORDER BY`;
- the deprecated engine syntax;
- `ReplacingMergeTree` with a projection (the server refuses with error **344**);
- from 26.7, an `AggregatingMergeTree` dimension outside the keys (the server refuses with error **36**).

For every other case in the list, the server refuses the CREATE.

**Measured**: by the artifact producer, against the production library build `20261004.052404` on the four lines supported at the time (`26.3`, `26.7`, `26.8`, `26.9`), on linux-amd64 and linux-arm64. A library fix is in progress. This entry has no machine check (see its register twin), so it retires on the artifact producer's measured re-run against the production library build that ships the fix, never on a CI result.

Until then, do not treat a successful schema creation on these engines as proof that the server will accept the CREATE. <!-- no-way-round: a caution, with nothing to run -->

### A DEFAULT that throws on a row which supplies the column can fail the server's INSERT while this library accepts it

**Over-accept, on every supported line, with `input_format_defaults_for_omitted_fields=1` (the server's default).** A server evaluates a column's `DEFAULT` expression over the whole INSERT block, including the rows that supply the column, whenever some other row of the block omits it. This library accepts every row. For example, with `b Int32 DEFAULT intDiv(10, a)`, a batch in which some rows omit `b` and one row is `{"a":0,"b":5}`:

|               |                                                                             |
| ------------- | --------------------------------------------------------------------------- |
| this library  | accepts every row                                                           |
| a real server | refuses the INSERT, with error **153**, **395** or **70** by the expression |

A batch in which every row supplies the column, and a single row, agree with the server. With `input_format_defaults_for_omitted_fields=0` the server also accepts a mixed batch, so there is no divergence.

The reverse is an over-reject, and needs a non-default setting, so it is a line here and not an entry of its own. With `b Int32 DEFAULT intDiv(10, a)` and a column `m … MATERIALIZED b + 1`, in `JSONEachRow` with `input_format_defaults_for_omitted_fields=0`, a row that omits `b` with `a = 0` is accepted by a server (`b` takes its type's default) and refused by this library with error 153.

**Measured**: by the artifact producer, against the production library build `20261004.052404` and its successor `20261006.170903`, on the four lines supported at the time (`26.3`, `26.7`, `26.8`, `26.9`), on linux-amd64 only, with identical results. A library fix is in progress. This entry has no machine check (see its register twin), so it retires on the artifact producer's measured re-run against the production library build that ships the fix, never on a CI result.

Until then, do not trust an accepted batch that mixes rows omitting and rows supplying a DEFAULT column whose expression can throw. <!-- no-way-round: a caution, with nothing to run -->

### A Nullable sorting key is accepted

**Over-accept, on every supported line, at schema creation, linux-amd64 only.** `ORDER BY k` (also `ORDER BY (k, v)`, or `PRIMARY KEY k`) over a `Nullable` column, without `allow_nullable_key`, is accepted by `chs_schema_create`. A real server refuses the CREATE with error **44**.

`allow_nullable_key = 1`, and `ifNull` or `assumeNotNull` keys, are declined (`unsupported`) rather than accepted: an over-decline, not an entry here.

**Measured**: by the artifact producer, against the production library build `20261004.052404` and its successor `20261006.170903`, on the four lines supported at the time (`26.3`, `26.7`, `26.8`, `26.9`), on linux-amd64 only. A library fix is in progress. This entry has no machine check (see its register twin), so it retires on the artifact producer's measured re-run against the production library build that ships the fix, never on a CI result.

Until then, do not treat a successful schema creation with a Nullable sorting key as proof that the server will accept the CREATE. <!-- no-way-round: a caution, with nothing to run -->

### A clock-reading MATERIALIZED expression reports 1970 in a batch preview when no row omits a Volatile DEFAULT column

**Not reproduced on build `20261109.134249`.** On that build the batch preview reports the current time in `computed` for `now()`, `now64()` and `today()`, whether or not a row omits the column with the Volatile DEFAULT, and with a pinned clock and an offset the `MATERIALIZED` values carry the offset. Measured by this repository through the Python SDK on linux-arm64, against stock servers 26.3.60.2, 26.8.34.13 and 26.10.2.103. The rest of this entry describes the builds it was first measured on.

**Value divergence, on every supported line, through the batch preview only.** In a batch preview with no pinned clock, where no row omits a Volatile DEFAULT column, a clock-reading `MATERIALIZED` expression (`now()`, `now64()`, `today()`) reports `1970-01-01` in the batch document's `computed` values. A real server stores the current time. In a mixed batch, the rows that supply the defaulted column get 1970, and the rows that omit it get the current time.

With a pinned clock (`chtypes_now_epoch_nanos`) plus `chtypes_clock_offset_nanos`, an omitted DEFAULT applies the offset, but a `MATERIALIZED` expression ignores it. The row preview is not yet measured.

**Measured**: by the artifact producer, against the production library build `20261004.052404` and its successor `20261006.170903`, on the four lines supported at the time (`26.3`, `26.7`, `26.8`, `26.9`), on linux-amd64 only, with identical results. This entry has no machine check (see its register twin), so it retires on the artifact producer's measured re-run against the production library build that ships the fix, never on a CI result.

On a build with this defect, do not trust `computed` clock values from a batch preview unless at least one row omits a Volatile DEFAULT column, or the clock is pinned with no offset. <!-- way-round: clock -->

### A projection with no ORDER BY is accepted at schema creation; a real server refuses the CREATE

**Over-accept, on every supported line, at schema creation, linux-amd64 only.** A table whose `PROJECTION` has no `ORDER BY` is accepted by `chs_schema_create`, and a preview then accepts rows for it. A real server refuses the CREATE with error **36** (`ORDER BY cannot be empty`).

**Measured**: by the artifact producer, against the production library build `20261006.170903` and its predecessor `20261004.052404`, on the four lines supported at the time (`26.3`, `26.7`, `26.8`, `26.9`), on linux-amd64 only. A library fix is in progress. This entry has no machine check (see its register twin), so it retires on the artifact producer's measured re-run against the production library build that ships the fix, never on a CI result.

Until then, do not treat a successful schema creation as proof that the server will accept a CREATE whose projections have no `ORDER BY`. <!-- no-way-round: a caution, with nothing to run -->

### A date-time column compared with a string constant or a `{p:String}` parameter, in text the server converts differently

**Declined from build `20261010.180314`; over-accept in earlier builds.** A filter that compares a `Date`- or `DateTime`-family column with a `String` constant, or with a `{p:String}` query parameter, reads the text with a conversion that differs from the server's default for some spellings. Builds `20261009.145808` and earlier answer `t` where the server's `SELECT … WHERE` answers `f`: for example `dt = '20240601120000'`, or `dt >= {p:String}` with that value. From build `20261010.180314` the shapes the decline catalog describes are declined at `chs_filter_create` with `CHS_DECLINED` (each binding's unsupported error), naming the reason, rather than answered.

The decline catalog (`spec/abi-v2/declines/declines.json`) gives two reasons, and this entry claims nothing beyond their entries:

- **`string-reading`** (`26.3`, `26.8`, `26.9`, `26.10`): a comparison of a non-String expression with a `String` constant or `{p:String}` parameter whose text the server's own index or analyzer reading reads differently from the comparison. A comparison reads a `String` constant once, with `cast_string_to_date_time_mode`; the server reads the same text again with the default text format in its index analysis, `IN` sets and analyzer, and drops rows the comparison keeps or refuses a query over a key column. The create is declined, naming the column and both readings. Typed parameters and canonical text are answered.
- **`equals-fold`** (`26.3` only; retires when `26.3` leaves the supported set): an `AND` of two equals comparisons of one expression with different constants that the comparison matches with one value, such as `dt = '2024-06-01 12:00:00' AND dt = '1717243200'`. On the lines whose analyzer folds an `AND` of two equals over different constants to false whatever the comparison reads, the server returns no row where the comparison keeps one; the create is declined. Constants the server's own constant test calls equal are answered.

**Measured** by the artifact producer: direct server `SELECT`s against the library at artifact build `20261009.074908` for the divergence, and the producer's differential on build `20261010.180314` as published for the decline (zero over-accepts, zero over-rejects on every pair). **Safe forms**, which answer on every line: a typed `{p:DateTime}` parameter, and canonical `YYYY-MM-DD hh:mm:ss` text. On a build before `20261010.180314`, RFC 3339 spellings (`…T00:00:00Z`, or with an offset), compact forms and unix timestamps are not safe. The filter enforcement gate for the eleven covered pairs is lifted from build `20261010.180314`; on earlier builds the gate stays on. <!-- way-round: datetime-forms -->

### `chs_preview_insert` can output a row whose filter reads a value the library computed itself

**Over-accept, in build `20261109.134249`, through `chs_preview_insert` only.** When the body omits a column with `DEFAULT now()`, `now64()`, `today()`, `rand()` or `generateUUIDv4()`, the library computes a value, and the server computes another one when the row is inserted. A row whose filter reads that value is undecided: `d` (`drawn-value`), never output. In this build, `chs_preview_insert` judges the row by the library's own value and can output it. Other defaults the library computes itself were not checked; treat them the same way. <!-- no-way-round: the ways round are below -->

A column with `MATERIALIZED now()` or `now64()` is affected too. Its value is not in the output, so a stored row can fail the filter. <!-- cases: drawn-value -->

|                                    | a filter that reads an omitted, server-filled column                                   |
| ---------------------------------- | -------------------------------------------------------------------------------------- |
| this library, `chs_preview_insert` | outputs the row                                                                        |
| this library, `chs_preview_batch`  | answers the row `d` (`drawn-value`)                                                    |
| a real server                      | evaluates the filter on its own value for that column, in a `SELECT` on the stored row |

The `WHERE` of an `INSERT INTO t SELECT * FROM input(…)` answers differently again: `input()` does not compute the `DEFAULT`, so that `WHERE` reads the type's default. <!-- cases: drawn-value -->

**Measured**: by the artifact producer, against the library build `20261109.134249` on all four lines of this build (`26.3`, `26.8`, `26.9`, `26.10`), linux-amd64, through `chs_preview_insert` and `chs_preview_batch`, against the line's server. Fixed in the code the next build is made from; that build's notes will say so.

Until then: <!-- way-round: drawn-value -->

- preview such bodies with `chs_preview_batch`, which answers those rows `d`; <!-- way-round: drawn-value -->
- or treat every row `chs_preview_insert` outputs for such a body as undecided: don't rely on its verdict when the filter reads a column the body omits and the server fills itself;
- or supply the column's value in the body: a row that carries the value gets a verdict on that value. A `MATERIALIZED` column can't be given one.

### `chs_preview_insert` can accept a body whose `Nested` arrays differ in size

**Over-accept, in build `20261109.134249`, through `chs_preview_insert` only.** In a table with a `Nested` column, every array of one row's nested structure must have the same length. A real server refuses an `INSERT` that breaks this. In this build, `chs_preview_insert` accepts such a body.

|                                    |                                                                      |
| ---------------------------------- | -------------------------------------------------------------------- |
| this library, `chs_preview_insert` | accepts the body                                                     |
| this library, `chs_preview_batch`  | refuses with error **190** (`SIZES_OF_ARRAYS_DONT_MATCH`)            |
| a real server                      | refuses the INSERT with error **190** (`SIZES_OF_ARRAYS_DONT_MATCH`) |

**Measured**: by the artifact producer, against the library build `20261109.134249` on all four lines of this build (`26.3`, `26.8`, `26.9`, `26.10`), linux-amd64, in `CSV`, `CSVWithNames`, `JSONCompactEachRow`, `JSONEachRow`, `TSV` and `TSVWithNames`, through `chs_preview_insert` and `chs_preview_batch`, against the line's server. Fixed in the code the next build is made from; that build's notes will say so.

Until then, preview such bodies with `chs_preview_batch`, which refuses them as the server does. <!-- way-round: nested-sizes -->

### A filter the server refuses before any row is accepted over a body with no rows

**Over-accept, in build `20261109.134249` and in the current code, through `chs_preview_batch` and `chs_preview_insert`.** A real server checks a filter while it plans the `INSERT`, before it reads any row. A filter that fails that check is refused even when the body has no rows: for example a parameter value the column's type cannot read (`'abc'` for a `Float32`, `Decimal`, `Date` or `UUID` column), a constant division by zero, or a comparison between types that cannot be compared. The library evaluates the filter only on rows. When no row reaches the filter (a body with no rows: an empty body, only blank lines, an empty JSON array, or a body holding only its header row, as in `CSVWithNames` or `TSVWithNames`, or `CSV` and `TSV` when the header is detected), it answers accepted with no rows. With one or more rows it answers with the server's own error.

|               | a body with no rows                                                               | a body with one row            |
| ------------- | --------------------------------------------------------------------------------- | ------------------------------ |
| this library  | accepted, no rows                                                                 | the server's error on that row |
| a real server | refuses the INSERT before any row (for example error **72**, or **53** on `26.3`) | refuses the INSERT             |

**Measured**: by the artifact producer, on linux-amd64, through `chs_preview_batch` and `chs_preview_insert`, at `async_insert` 0 and 1, with the filter written as `` `col` = {p:String} `` and `` `col` > {p:String} ``. It was measured against the library build `20261109.134249` on all four lines of this build (`26.3`, `26.8`, `26.9`, `26.10`), and against the current code on all four lines. The division-by-zero and type-mismatch examples were checked on `26.8`. Not yet fixed; a later build will say so.

Until then, don't take an accepted answer over a body with no rows as proof that the filter is valid. When the filter's validity matters, preview at least one row. <!-- way-round: empty-body -->

### Some query-plan settings in the call's or the filter's settings are not applied to the filter's plan

**Over-accept, in build `20261109.134249` and in the current code, through `chs_preview_batch`, `chs_filter_eval_body` and `chs_filter_eval_block`.** A real server applies these settings while it plans the filtered `INSERT`, and refuses a statement that exceeds them. This library does not apply them to the filter's plan when they come in the call's settings or the filter's settings, so it can accept a body the server refuses.

| setting                                                 | a real server                                                                                 | this library                                 |
| ------------------------------------------------------- | --------------------------------------------------------------------------------------------- | -------------------------------------------- |
| `max_columns_to_read`                                   | refuses with error **161**                                                                    | accepts                                      |
| `max_temporary_columns`                                 | refuses with error **165**                                                                    | accepts                                      |
| `max_temporary_non_const_columns`                       | refuses with error **166** (on `26.3`, while planning, so a body with no rows is refused too) | accepts                                      |
| `max_query_size`                                        | refuses with error **62**                                                                     | accepts                                      |
| `max_ast_elements`                                      | refuses with error **168**                                                                    | accepts                                      |
| `run_query_in_background` (does not exist on `26.3`)    | refuses a body with no rows with error **36**; with rows, answers success but stores none     | accepts, and reports the rows it would store |
| `limit` / `offset` in the call's settings (`26.3` only) | stores only the rows the limit keeps                                                          | keeps every row                              |

**Measured**: by the artifact producer, against the library build `20261109.134249` on all four lines of this build (`26.3`, `26.8`, `26.9`, `26.10`) and against the current code on the same four, linux-amd64, through `chs_preview_batch`, `chs_filter_eval_body` and `chs_filter_eval_block`, against the line's server. `run_query_in_background` does not exist on `26.3` and was measured on `26.8`, `26.9` and `26.10` only. The `limit` / `offset` row is measured on `26.3` only: the `26.8`, `26.9` and `26.10` servers keep every row there, as this library does. Not yet fixed; a later build will say so.

Until then, when a filter or call carries one of these settings, check the statement against your server before relying on an accepted preview. <!-- no-way-round: a caution, with nothing to run -->

### Known wrong refusals in this build

**Over-reject or a different error code, in build `20261109.134249`.** These are every wrong refusal measured in this build: a body a real server stores, which this library refuses, and a body both refuse, but with different error codes. Some are fixed in the code the next build is made from; the rest are not fixed yet. Each row's scope is what was measured; a line not named was not measured for that row.

Fixed in the code the next build is made from:

| what the body or filter does                                                       | this library                        | a real server   | measured on                     |
| ---------------------------------------------------------------------------------- | ----------------------------------- | --------------- | ------------------------------- |
| a row supplies a value for a column whose `DEFAULT` expression the library refuses | refuses with error **10** or **47** | stores the row  | `26.3`, `26.8`, `26.9`, `26.10` |
| a row a `CHECK` constraint would refuse, but the filter's `WHERE` removes first    | refuses with error **469**          | stores the rest | `26.3`, `26.8`, `26.9`, `26.10` |
| a filter over an `Enum` key compared with `OR`                                     | refuses                             | stores the rows | `26.3`, `26.8`, `26.9`, `26.10` |

Not yet fixed:

<!-- cases: insert-checks, table-name, lambda, matcher, alias, guarded-default -->

| what the body or filter does                                                                                                                                                                                                                                                                                                                  | this library                                                                  | a real server                                         | measured on                                                                                        |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- | ----------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| a `Nested` column's arrays differ in size in a row the filter removes                                                                                                                                                                                                                                                                         | refuses with error **190**                                                    | stores the rows the filter keeps                      | `26.3`, `26.8`, `26.9`, `26.10`                                                                    |
| a filter that names a flattened `Nested` structure by its base name, with `flatten_nested=1` (ClickHouse's default)                                                                                                                                                                                                                           | refuses the filter with error **47**                                          | stores the rows the filter keeps                      | `26.3`, `26.8`, `26.9`, `26.10`                                                                    |
| a filter whose lambda reads a tuple element of its argument by name: `arrayExists(x -> x.a = 1, n)`, over `n Nested(a UInt8)` on a table created with `flatten_nested=0`, or over `n Array(Tuple(a UInt8))` with either value of it                                                                                                           | refuses the filter with error **47**                                          | answers the filter                                    | `26.3`, `26.8`, `26.10`                                                                            |
| a filter that names a column with its table: `n.w = 'p'` over the table `n`                                                                                                                                                                                                                                                                   | refuses the filter with error **47**                                          | answers the filter                                    | `26.3`, `26.8`, `26.10`                                                                            |
| a filter that names an `ALIAS` column, or a subcolumn of one: `z = 2` with `z UInt64 ALIAS k + 1`                                                                                                                                                                                                                                             | refuses the filter with error **47**                                          | answers the filter                                    | `26.3`, `26.8`, `26.10`                                                                            |
| `toString(tu.*) = w` or `toString(tu.COLUMNS('b')) = w`, over `tu Tuple(b String), w String`                                                                                                                                                                                                                                                  | refuses the filter with error **47**                                          | keeps the rows where `tu.b` is `w`                    | `26.3`, `26.8`, `26.10`                                                                            |
| `concat(tu.*) = w`, over `tu Tuple(b String, c String), w String`                                                                                                                                                                                                                                                                             | refuses the filter with error **47**                                          | keeps the rows where `tu.b` followed by `tu.c` is `w` | `26.3`, `26.8`, `26.10`                                                                            |
| `toString((tu).*) = 'p'`, over the one column `tu Tuple(b String)`                                                                                                                                                                                                                                                                            | refuses the filter with error **47**                                          | answers: keeps no row                                 | `26.3`, `26.8`, `26.10`                                                                            |
| `toString(tuple('p').*) = w`, over the one column `w String`                                                                                                                                                                                                                                                                                  | refuses the filter with error **47**                                          | answers: keeps every row                              | `26.3`, `26.8`, `26.10`                                                                            |
| `toString(CAST(tuple('q'), 'Tuple(a String)').COLUMNS('w')) = w`, over `id UInt32, w String`                                                                                                                                                                                                                                                  | refuses the filter with error **47**                                          | answers: keeps every row                              | `26.3`, `26.8`, `26.10`                                                                            |
| `toString(COLUMNS('^v$')) = w` or `toString(untuple(tuple(v))) = w`, over `v UInt64, w String`                                                                                                                                                                                                                                                | refuses the filter with error **47**                                          | keeps the rows where `v` is `w`                       | `26.3`, `26.8`, `26.10`                                                                            |
| a filter that is always false for every row (for example a comparison with `NULL`) over a body whose rows cannot be parsed                                                                                                                                                                                                                    | refuses with error **27** or **26**                                           | reads no row and stores nothing                       | `26.8`, `26.9`, `26.10`; on `26.3` in fewer cases, because that server does not fold `x IN (NULL)` |
| a filter removes a row that the table itself would refuse: a row that fails a `CHECK`, makes a `MATERIALIZED` column, partition key, sorting key, table TTL or skip index throw, has a `CollapsingMergeTree` sign other than `1` and `-1` or an `is_deleted` other than `0` and `1`, or takes the body past `max_partitions_per_insert_block` | refuses with that check's error, such as **469**, **153**, **117** or **252** | stores the rows the filter keeps                      | `26.3`, `26.8`, `26.10`                                                                            |
| `max_temporary_columns` or `max_temporary_non_const_columns` in the table's own settings                                                                                                                                                                                                                                                      | refuses with error **165** or **166**                                         | stores the rows                                       | `26.3`, `26.8`, `26.9`, `26.10`                                                                    |
| a filter that calls `formatRow` or `formatRowNoNewline`                                                                                                                                                                                                                                                                                       | refuses with error **399** or **73**                                          | stores the rows                                       | `26.3`, `26.8`, `26.9`, `26.10`                                                                    |
| a row leaves out a column whose `DEFAULT` guards an operation that can fail, and the row's values make it skip that operation: `x UInt8 DEFAULT if(k = 0, 0, intDiv(1, k))` with `{"k":0}`                                                                                                                                                    | refuses with error **153**, **395** or **6**, by the operation                | stores the row                                        | `26.3`, `26.8`, `26.10`                                                                            |

Refused, but with a different error code than the server's (not yet fixed):

<!-- cases: refused-differently, matcher -->

| what the body or filter does                                                                               | this library                         | a real server                                 | measured on                     |
| ---------------------------------------------------------------------------------------------------------- | ------------------------------------ | --------------------------------------------- | ------------------------------- |
| a body whose two rows each fail with a different code                                                      | refuses with error **6**             | refuses with error **153**                    | `26.3`, `26.8`, `26.9`, `26.10` |
| `max_temporary_non_const_columns` in the call's or the filter's settings, over a row that cannot be parsed | refuses with error **27**            | refuses with error **166**, while planning    | `26.3` only                     |
| a filter that names an `EPHEMERAL` column                                                                  | refuses the filter with error **47** | refuses with error **16** once it reads a row | `26.3`, `26.8`, `26.10`         |
| `toString(tuple('q').*) = w`, over `id UInt32, w String`                                                   | refuses the filter with error **47** | refuses with error **42**                     | `26.3`, `26.8`, `26.10`         |
| `toString((tu).COLUMNS('b')) = 'p'`, over the one column `tu Tuple(b String)`                              | refuses the filter with error **47** | refuses with error **42**                     | `26.3`, `26.8`, `26.10`         |

Through which calls: a row that says "refuses the filter" fails when the filter is created, before any call. The row about arrays that differ in size applies to `chs_preview_batch`, `chs_filter_eval_body` and `chs_filter_eval_block`. The row about the table's own insert checks applies to those three and to `chs_preview_insert`. The row about a `DEFAULT` that guards an operation applies to those three, to `chs_preview_row` and, for some tables and body formats named below, to `chs_preview_insert`. The others apply to `chs_preview_batch` and the two evaluation calls.

The lambda, `ALIAS`, `EPHEMERAL`, matcher, `untuple`, insert-check, table-name and guarded-`DEFAULT` rows were measured on build `20261109.134249` by this repository, through the Python SDK on linux-arm64, against stock servers of `26.3`, `26.8` and `26.10`.

For the lambda row, write the element's position or `tupleElement` instead of its name: `arrayExists(x -> x.1 = 1, n)` and `arrayExists(x -> tupleElement(x, 'a') = 1, n)` are answered as the server answers them. So are filters that read the column with no lambda, such as `length(n) = 1` and `n[1].a = 1`. All were measured on the same lines. <!-- way-round: lambda -->

**Over an unflattened `Nested` column** (`flatten_nested = 0`), use the same two forms: `arrayExists(x -> x.1 = 1, n)` or `arrayExists(x -> tupleElement(x, 'a') = 1, n)` for `arrayExists(x -> x.a = 1, n)`. `n.a[1] = 1` is answered too, but it is not the same condition: it reads only the first element, and on a row with no element it reads the type's default. <!-- way-round: nested-unflattened -->

For a column named with its table, write the bare column name. <!-- way-round: table-name -->

**For a matcher, one way round is measured, for one form only:** a tuple column's bare name directly before `.*` or `.COLUMNS(…)`. Write `tupleElement` for each element the matcher selects, in the tuple's own order: `toString(tupleElement(tu, 'b')) = w` for `toString(tu.*) = w` or `toString(tu.COLUMNS('b')) = w`, and `concat(tupleElement(tu, 'b'), tupleElement(tu, 'c')) = w` for `concat(tu.*) = w`. Each gave the server's answer to the filter it replaces, on the same lines. <!-- way-round: matcher -->

**For every other form there is no rewrite we vouch for:** a matcher behind parentheses, after a tuple built in the filter or any other expression, or on its own, and `untuple`. The server does not always read these as they look: over the one column `tu Tuple(b String)`, `toString(tu.*) = 'p'` keeps the row `p` and `toString((tu).*) = 'p'` keeps none. Name the columns yourself and check the filter against your server. <!-- way-round: matcher -->

**For an `ALIAS` column, one way round is measured:** where the column is declared as an integer type and its expression is one integer column, alone or with `+`, `-` or `*` and whole numbers, write the expression with a cast to the declared type: `CAST(k + 1 AS UInt8) = 0` for `z = 0` with `z UInt8 ALIAS k + 1`. Neither column may be `Nullable` or `Bool`, and a whole number is written in digits only and is below 2^64: `3`, not `3.0`, `1.5` or `1e3`. Without the cast the answer can differ: at `k = 255` the server's `z` is `0`, and `k + 1` is `256`. For any other `ALIAS` column there is no rewrite we vouch for: check what you write against your server. That includes every expression that passes through a float, such as `k * 1.5`: converting a value the integer type cannot hold has no defined result. With `z UInt8 ALIAS k * 1.5` and `k = 200`, a stock 26.3 server on linux-arm64 counted the row for `z = 44` on every run, but for `CAST(k * 1.5 AS UInt8) = 44` on the first three runs only. <!-- way-round: alias -->

**For a `DEFAULT` that guards a failing operation,** two ways round are measured. Write the column's value in each such row, so there is nothing to compute; a server stores what you wrote instead of the `DEFAULT`, so write the value the expression gives. In a column that is not `Nullable`, a `null` is not a value: the `DEFAULT` is computed for it. Or use `chs_preview_insert`, for a `MergeTree`, `ReplacingMergeTree`, `SummingMergeTree`, `AggregatingMergeTree`, `CollapsingMergeTree` or `VersionedCollapsingMergeTree` table and a `JSONEachRow`, `JSONCompactEachRow`, `CSV`, `CSVWithNames`, `TSV` or `TSVWithNames` body: it accepts the row and outputs it with the column's value computed. What it outputs are the rows to insert, as they are before the server's insert-time merge. `SummingMergeTree`, `ReplacingMergeTree`, `AggregatingMergeTree`, `CollapsingMergeTree` and `VersionedCollapsingMergeTree` tables can merge the rows of one INSERT that share a sorting key, and then a server stores fewer rows than are output, or other sums. Rows with distinct keys agree, except that a `SummingMergeTree` table stores no row whose summed columns are all zero, even a single one. With `optimize_on_insert=0`, a server stores every row as it is output. A row filter reads the computed value, and it judges the rows before the merge: it passes the rows that a `SELECT` with that `WHERE` finds in a plain `MergeTree` table. In a table that merges them, a later `SELECT` can find fewer rows, or other ones. The `WHERE` of an `INSERT INTO t SELECT * FROM input(…)` is not the same: `input()` does not compute the `DEFAULT`, so that `WHERE` reads the type's default, and the server stores that default. For a `Memory`, `Log`, `TinyLog` or `StripeLog` table, and for a `Values`, `Native`, `RowBinaryWithDefaults` or (on 26.8 and 26.10) `RowBinaryWithNamesAndTypesAndDefaults` body, `chs_preview_insert` refuses the row as the batch call does, so write the value. One such row is enough to refuse a whole batch. This was measured for `if(k = 0, 0, intDiv(1, k))`, `multiIf(k = 0, 0, intDiv(1, k))`, `k != 0 AND intDiv(1, k) > 0`, `k = 0 OR intDiv(1, k) > 0`, `if(k = 0, 0, throwIf(k = 0))` and `if(k = 'none', 0, toUInt64(k))`. In a `MATERIALIZED` column, a server refuses each of these on the same row too, with the same code, so there the two agree. They agree too when the INSERT's column list, passed to the call, leaves the column out: the server refuses the row with the same code. <!-- way-round: guarded-default -->

Until a row is fixed, an `unsupported` or refused answer for such a body or filter is not proof that the server would refuse it.

### `chs_preview_insert` with `async_insert=1` can accept a short body that the server's queued insert refuses

**Over-accept, in build `20261109.134249` and in the current code, through `chs_preview_insert` with `async_insert=1`.** The server's queued insert (`async_insert=1`, ClickHouse's default) can refuse some malformed floating-point values that the synchronous insert stores: for example, a value written with a doubled sign, such as `--0.0`, refused with error **72**, in these measurements when fewer than 316 bytes of the body follow the value. In this build, `chs_preview_insert` with `async_insert=1` answers such a body as the synchronous insert does: it accepts it. `chs_preview_batch` and `chs_preview_row` answer these bodies as the synchronous insert does, whatever `async_insert` says.

|                                                      | a short body holding `--0.0` in a `Float64` column |
| ---------------------------------------------------- | -------------------------------------------------- |
| this library, `chs_preview_insert`, `async_insert=1` | accepted                                           |
| a real server, `async_insert=1`                      | refuses the `INSERT` with error **72**             |
| a real server, `async_insert=0`                      | stores the row                                     |

**Measured**: by the artifact producer, against the library build `20261109.134249` and against the current code, on `26.8`, `26.9` and `26.10`, linux-amd64, with `JSONEachRow` and `JSONCompactEachRow` bodies and `Float32`, `Float64`, `Nullable(Float64)` and `Array(Float64)` columns. Not yet fixed; a later build will say so.

Until then, when your server queues inserts (`async_insert=1`), don't take an accepted preview of a short body as proof that the queued insert will store it if a floating-point value in it is malformed. <!-- no-way-round: a caution, with nothing to run -->

### Some inserts that exceed the server's partition limit, or hit a check that depends on how rows are grouped into blocks, are accepted

**Over-accept, in build `20261109.134249`, and in the current code where a row says "not yet fixed".** A real server forms the rows of an `INSERT` into blocks before it writes them, and some of its checks depend on those blocks: `max_partitions_per_insert_block` (error **252**) counts the partitions in one block, and some functions check every row of a block together. This library does not always form the blocks the server forms, so it can accept a body the server refuses. `max_partitions_per_insert_block` defaults to 100 on a real server, so these rows apply to partitioned tables on default settings.

The batch call, with a header row:

| what the body does                                                                                                                            | this library                | a real server              | measured on                     | status        |
| --------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------- | -------------------------- | ------------------------------- | ------------- |
| a `CSVWithNames` or `TSVWithNames` body, long enough to span more than one parsing chunk, whose rows fall into more partitions than the limit | `chs_preview_batch` accepts | refuses with error **252** | `26.3`, `26.8`, `26.9`, `26.10` | not yet fixed |

Past the partition limit:

| what the body does                                                                                                                                                                                                                       | this library                                                              | a real server              | measured on                     | status                                        |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | -------------------------- | ------------------------------- | --------------------------------------------- |
| a `Values` or `RowBinary` body (with or without defaults) with more partitions than the limit, inserted with `async_insert=1` (ClickHouse's default)                                                                                     | `chs_preview_insert` accepts                                              | refuses with error **252** | `26.8`, `26.9`, `26.10`         | fixed in the code the next build is made from |
| a body with more partitions than the limit under small block settings (`max_insert_block_size`, `min_insert_block_size_bytes`), in `CSV`, `TSV`, `Values` or `JSONCompactEachRow`, with or without a filter or a `LowCardinality` column | both calls accept                                                         | refuses with error **252** | `26.3`, `26.8`, `26.9`, `26.10` | not yet fixed                                 |
| the same with `async_insert=1`, a column list that omits a column, an `EPHEMERAL` column, a `Native` body, very large rows, or `use_strict_insert_block_limits=1` (`26.8` and later)                                                     | `chs_preview_insert` accepts, and with very large rows the batch call too | refuses with error **252** | `26.3`, `26.8`, `26.9`, `26.10` | fixed in the code the next build is made from |

A check that depends on the block:

| what the table does                                                                                          | this library | a real server             | measured on                                                      | status                                        |
| ------------------------------------------------------------------------------------------------------------ | ------------ | ------------------------- | ---------------------------------------------------------------- | --------------------------------------------- |
| a `CHECK`, `MATERIALIZED` or `DEFAULT` expression using `arrayNormalizedGini` over arrays of different sizes | accepts      | refuses with error **44** | `26.3`, `26.8` (the `26.9` and `26.10` servers store these rows) | fixed in the code the next build is made from |
| a skip index using `arrayNormalizedGini` over arrays of different sizes                                      | accepts      | refuses with error **44** | `26.3`, `26.8`                                                   | not yet fixed                                 |
| a `CHECK` using `range` past `function_range_max_elements_in_block`                                          | accepts      | refuses with error **69** | `26.3`, `26.8`, `26.9`, `26.10`                                  | fixed in the code the next build is made from |
| a skip index using `range`, which exceeds its default per-block budget; no setting is needed                 | accepts      | refuses with error **69** | `26.3`, `26.8`, `26.9`, `26.10`                                  | fixed in the code the next build is made from |

**Measured**: by the artifact producer, against the library build `20261109.134249` and against the current code, linux-amd64, through `chs_preview_batch` and `chs_preview_insert`, at `async_insert` 0 and 1, against the line's server; the lines are named in each row. A line not named for a row was not measured for it.

Until a row is fixed, don't take an accepted preview of a body that spans many partitions, or of a table whose checks or skip indexes use these functions, as proof that the server will store it.

### Under a filter, `engine_rows` and `partition_count` include rows the filter cut

**Wrong counts and wrong stored rows in the result, in build `20261109.134249` and in the current code, when a call has a filter attached.** In the cases below the verdicts and the exported rows are right. But `engine_rows` (from `chs_preview_batch`) and `partition_count` (from `chs_preview_batch` and `chs_preview_insert`) are computed over every accepted row, and not only over the rows the filter keeps. A merge in `engine_rows` can then have used a cut row. The interface of 2.0 says that both speak of the kept rows only.

With `(g UInt32, v UInt32) … PARTITION BY g ORDER BY g`, the rows `(1, 5)`, `(1, 70)` and `(2, 80)`, and the filter `v < 60`:

| engine                  | what a real server stores | `engine_rows`        | partitions on a real server | `partition_count` |
| ----------------------- | ------------------------- | -------------------- | --------------------------- | ----------------- |
| `SummingMergeTree`      | `(1, 5)`                  | `(1, 75)`, `(2, 80)` | 1                           | 2                 |
| `ReplacingMergeTree(v)` | `(1, 5)`                  | `(1, 70)`, `(2, 80)` | 1                           | 2                 |

**Measured** on build `20261109.134249` by this repository, through the Python SDK on linux-arm64, against stock servers of `26.3`, `26.8` and `26.10`; and by the artifact producer for `chs_preview_batch` in the current code, on the same lines. Not yet fixed; a later build will say so.

Until then, when a filter is attached, do not read these two fields. If you need them, export the kept rows from the filtered call as `Native`, and preview that payload as a `Native` body, with the same call settings and no filter: its `engine_rows` and `partition_count` are the server's in the cases above. Do not use `JSONCompactEachRow` for this. It writes an infinite or `NaN` float as `null`, and the second preview reads that as `0`, or as `NULL` in a `Nullable` column. <!-- way-round: cut-rows -->

Cut rows can also make the library refuse the whole body where a server stores the kept rows: see the row about the table's own insert checks under [Known wrong refusals](#known-wrong-refusals-in-this-build).

### On 26.3, a `-0.0` read by a CHECK, DEFAULT or MATERIALIZED expression can be stored as `+0.0` before the expression runs

**On `26.3`: an over-accept, or a row both sides accept but store differently, in build 2.0.0-dev.15 and in the current code.** A row's non-Nullable `Float32` or `Float64` column holds `-0.0`, a `CHECK` constraint or a `DEFAULT` or `MATERIALIZED` expression reads that column, and the target is a MergeTree-family table whose existing data parts store that column in ClickHouse's sparse form (for example, when earlier rows held `0` in it). A `26.3` server can then store the value as `+0.0` before it computes those expressions, for row-format bodies (`TSV`, `TSVWithNames`, `CSV`, `JSONEachRow`, `JSONCompactEachRow`, `RowBinary`). This library computes them with `-0.0`.

|                                                         | `CHECK divide(1, x) < 0`, with `x = -0.0` | `m Float64 MATERIALIZED divide(a, x)`, with `a = 5`, `x = -0.0` |
| ------------------------------------------------------- | ----------------------------------------- | --------------------------------------------------------------- |
| this library                                            | accepts the row                           | reports `-inf`                                                  |
| a `26.3` server, a table whose parts store `x` sparsely | refuses the `INSERT`                      | stores `inf`                                                    |

The same holds for a `DEFAULT` expression. An empty table, a table whose parts do not store the column sparsely, `Values` and `Native` bodies, and every other supported line (`26.8` and `26.10`) compute these expressions with `-0.0`, as this library does. The value a `26.3` server stores for the `-0.0` column itself is the entry "On 26.3, a `-0.0` in a non-Nullable float column can be stored as `+0.0`" below.

**Measured**: by the artifact producer, against the published 2.0.0-dev.15 build and against the current code, on `26.3`, `26.8`, `26.9` and `26.10`.

**Fix**: the 2.0.0 library declines such a row when the answer depends on the zero's sign.

### On 26.3, a filtered batch preview declines a row whose float column holds `-0.0` when the filter reads that column

**On `26.3`: a row the server stores is declined, in build 2.0.0-dev.15, through `chs_preview_batch` with a filter and through `chs_filter_eval_block`.** A row whose non-Nullable `Float32` or `Float64` column holds `-0.0` is declined by a batch preview whose filter reads that column, even a filter that every value passes, such as `v >= -1e300`: the preview returns every row, and that row's verdict is `d`, a decline with the reason `float-negative-zero-sparse-default`, instead of an answer. A filtered export leaves the row out and counts it in `rows_cut`. `chs_filter_eval_block` over a parsed block declines it too. A `26.3` server running `INSERT INTO t SELECT * FROM input(…) WHERE <filter>` keeps the row, and so does `chs_preview_insert`. <!-- no-way-round: describes a decline -->

The table is `(id UInt32, v Float64, f Float32) ENGINE = MergeTree ORDER BY id`, at `async_insert=0`, with a `JSONEachRow` body of three rows: `{"id":0,"v":-0.0,"f":-0.0}`, `{"id":1,"v":0.0,"f":0.0}` and `{"id":2,"v":1.5,"f":-1.5}`.

| filter            | ids a `26.3` server stores | `chs_preview_batch`    | ids `chs_preview_insert` keeps |
| ----------------- | -------------------------- | ---------------------- | ------------------------------ |
| `v >= -1e300`     | 0, 1, 2                    | keeps 1, 2; declines 0 | 0, 1, 2                        |
| `f >= -1e30`      | 0, 1, 2                    | keeps 1, 2; declines 0 | 0, 1, 2                        |
| `v = 0`, `v <= 0` | 0, 1                       | keeps 1; declines 0    | 0, 1                           |
| `id >= 0`         | 0, 1, 2                    | keeps 0, 1, 2          | 0, 1, 2                        |

A filter that does not read the float column, and a `Nullable(Float64)` column, are answered as the server answers. On `26.8`, `26.9` and `26.10`, in these cells, both calls keep the row as the server does. Other types (`BFloat16`, elements of a `Tuple` or an `Array`), other body formats, and `async_insert=1` have not been measured.

**Measured**: by the artifact producer, against the published 2.0.0-dev.15 packages fetched as a consumer fetches them, on `26.3`, `26.8`, `26.9` and `26.10`; and on darwin-arm64 through the Go binding, against the same packages, on `26.3` and `26.8`.

**Fix**: the 2.0.0 library answers such a row as the server does.

### A filter that the server refuses only when it reads the body in parallel segments is accepted

**Over-accept, in build 2.0.0-dev.15, through `chs_preview_batch` and `chs_preview_insert` with a filter, on `26.3`, `26.8` and `26.9`.** A server reads a CSV, TSV, JSONEachRow or JSONCompactEachRow body in parallel segments when `max_parsing_threads` is above 1 (its default, `auto`, is the server's CPU count), and runs the `INSERT`'s `WHERE` on each segment's rows. Some filters throw only on some groupings of rows, so a server with many CPUs refuses such an `INSERT` while a server with one CPU stores it. The library accepts the body.

The `parseDateTime` cells use `INSERT INTO t SELECT … FROM input('id UInt32, s Nullable(String)') WHERE toYear(parseDateTime(s)) > 1990 FORMAT JSONEachRow` and a body of 2,000 rows in which `s` is `NULL` in runs of 100 rows, alternating with runs holding `'2020-01-01 00:00:00'`. The `Enum` cells use `INSERT INTO t SELECT * FROM input('id UInt32, e Nullable(Enum8(''a'' = 1, ''b'' = 2))') WHERE NOT (e LIKE 'zz%') FORMAT JSONEachRow` into `t (id UInt32, e Nullable(Enum8('a' = 1, 'b' = 2)))` and a body of 2,000 rows in which `e` is `NULL` in runs of 100 rows, alternating with runs holding `'a'`. Every cell runs at `async_insert=0`, with `max_insert_block_size=100` and `min_chunk_bytes_for_parallel_parsing=1500`, so that the body is cut into segments (with default settings that needs about 10 MiB or a million rows).

| line   | filter                            | a server with many CPUs | a server with one CPU | 2.0.0-dev.15, both calls |
| ------ | --------------------------------- | ----------------------- | --------------------- | ------------------------ |
| `26.3` | `toYear(parseDateTime(s)) > 1990` | refuses with **243**    | stores                | accepts                  |
| `26.3` | `NOT (e LIKE 'zz%')`              | refuses with **691**    | stores                | accepts                  |
| `26.8` | `toYear(parseDateTime(s)) > 1990` | refuses with **41**     | stores                | accepts                  |
| `26.8` | `NOT (e LIKE 'zz%')`              | refuses with **691**    | stores                | accepts                  |
| `26.9` | `toYear(parseDateTime(s)) > 1990` | refuses with **41**     | stores                | accepts                  |

In these cases, both server configurations store the body for the `Enum` filter on `26.9` and for both filters on `26.10`, so the preview's accept agrees.

**Measured**: by the artifact producer, against the published 2.0.0-dev.15 packages, with a server of each line run with many CPUs and with one CPU, on `26.3`, `26.8`, `26.9` and `26.10`.

**Fix**: the 2.0.0 library declines such a body through both calls.

### On 26.3, a `-0.0` in a non-Nullable float column can be stored as `+0.0`

**On `26.3`: a row both sides accept but store differently, in build 2.0.0-dev.15 and in the current code, through `chs_preview_batch` and `chs_preview_insert`.** A `26.3` server stores a non-Nullable `Float32` or `Float64` column's `-0.0` as `+0.0` when the part stores that column in ClickHouse's sparse form. A single `-0.0` row in an empty table is already stored that way, at the server's default `ratio_of_defaults_for_sparse_serialization`. This library reports `-0.0`.

| column      | body value | this library | a `26.3` server stores | a `26.8`, `26.9` or `26.10` server stores |
| ----------- | ---------- | ------------ | ---------------------- | ----------------------------------------- |
| `v Float64` | `-0.0`     | `-0.0`       | `+0.0`                 | `-0.0`                                    |
| `f Float32` | `-0.0`     | `-0.0`       | `+0.0`                 | `-0.0`                                    |

A `26.3` server stores `+0.0` for `Values`, `TSV`, `JSONEachRow` and `Native` bodies alike. This library's answer was measured with `JSONEachRow` bodies. A `Nullable(Float64)` column keeps the sign on every line. A `26.3` server also stores `+0.0` for a `Float64` element of a `Tuple`, and for a `MATERIALIZED` column whose expression computes `-0.0`; this library's answer for those has not been measured.

**Measured**: by the artifact producer. The server half is on `26.3`, `26.8`, `26.9` and `26.10`, with the stored bits read back. The library half is against the published 2.0.0-dev.15 packages and the current code on `26.3`, and against 2.0.0-dev.15 on `26.8`, `26.9` and `26.10`.

## Known gaps in 1.0

Each item is a place where 1.0 does less than you might expect, or answers differently from a server. None of them returns a wrong answer without saying so, and every one is planned. Each entry says what happens, what to do today, and that a fix is planned. <!-- no-way-round: introduces the section -->

### Nested String values carry no raw bytes

A `String` value nested inside `Array(String)`, `Map` or `Tuple` carries no raw `value` bytes, only ClickHouse's rendering of it. A scalar `String` or `FixedString` value always carries its raw bytes, including inside `Nullable` and `LowCardinality`.

**Workaround:** read the rendering for a nested value, or select the nested element as its own scalar column when you need the bytes. **Planned.** <!-- way-round: nested-bytes -->

### Setting and parameter names must be UTF-8

**Fixed for values in 2.0; still present in 1.0.** In 1.0 the values of `settings` and `query_params` must be UTF-8. **Workaround on 1.0:** inline the value as `unhex('<hex>')`, built from hex digits only. In 2.0 a value can be any bytes. <!-- way-round: binary-parameter -->

A name must be UTF-8: 2.0 refuses another before the call. **Workaround:** give a query parameter an ASCII name. ClickHouse's own setting names are ASCII. <!-- no-way-round: a choice of name, with nothing to run -->

### Zone names outside ClickHouse's embedded table follow the host

<!-- Recheck with the 2.0 library: this section and its cases. -->

Every zone in ClickHouse's own embedded table, the 598 names of `system.time_zones` on 26.3, 26.7, 26.8, 26.9 and 26.10, is compiled into the library. It answers the same on every host, with no zoneinfo installed. <!-- cases: zoneinfo -->

**On 26.10 the host's files play no part.** The server and the library both refuse `posix/<zone>`, `posixrules` and `localtime` with error 36, even where the files exist. Measured on build `20261109.134249` by this repository, through the Python SDK on linux-arm64, against a stock server of 26.10. <!-- cases: zoneinfo -->

**On 26.3, 26.7, 26.8 and 26.9** a name outside that table is looked up the way a ClickHouse server of that line looks it up: in the host's zoneinfo directory, `$TZDIR` if set, else `/usr/share/zoneinfo`. Three kinds of name depend on it:

- `posix/<zone>` loads only where the host has a `posix/` tree. The `clickhouse/clickhouse-server` images (Ubuntu 22.04) and Debian 12 have one. Ubuntu 24.04 has none, even with `tzdata-legacy`.
- `posixrules` loads only where the host has that file. Ubuntu's and Debian's `tzdata` install it.
- `localtime` loads only where `<zoneinfo>/localtime` resolves. On Debian and Ubuntu it is a symlink to `/etc/localtime`, so that file must exist too.

Where the host lacks the file, the library refuses the name with ClickHouse's error 36, as a server whose image lacks it does. `right/*` names are refused on every host, even where the files exist, because ClickHouse's loader rejects leap-second data. When both accept a name, the library and the server render values identically. The library needs glibc. On darwin, the host lookup folds case. <!-- cases: zoneinfo -->

**Workaround on those four lines:** to answer as the official server image does, give the library host that image's zoneinfo. Copy its `/usr/share/zoneinfo`, or point `TZDIR` at a copy, and copy its `/etc/localtime` for `localtime`. With both in place, the library agreed with the server image on every name tested. On 26.10 there is nothing to copy: use a name from `system.time_zones`. <!-- way-round: zoneinfo -->

### `SHOW CREATE` of a Memory table is declined

**Not reproduced on build `20261109.134249`.** On that build the `SHOW CREATE TABLE` text of a `Memory`, `Log`, `TinyLog` or `StripeLog` table compiles. Measured by this repository through the Python SDK on linux-arm64, against stock servers 26.3.60.2, 26.8.34.13 and 26.10.2.103.

`SHOW CREATE TABLE` text from live 26.3, 26.7, 26.8 and 26.9 servers compiles with the schema call for every MergeTree-family shape measured, which is 28 of the 32 shapes. The 4 `ENGINE = Memory` tables are declined, not mis-compiled.

**Workaround on a build that declines them:** use the discovery calls for those tables. <!-- way-round: memory-discovery -->

### A batch preview with a filter in a different zone than the batch is declined

When the filter evaluates in a different time zone than the batch it runs over, the preview is declined. It never answers wrongly. <!-- cases: zone -->

**Workaround:** use one zone for both, or evaluate the filter on its own, with its `rows` call, which takes the two zones as they are. The row preview takes no filter. **Planned.** <!-- way-round: zone -->

### Per-call settings values are not validated the way a server's `SET` validates them

**Fixed in the artifacts, build `20261004.021416` and later** (no SDK change). The artifact producer reports that an invalid value for a per-call setting is now refused with the server's own error code, as a server's `SET` refuses it, and that a filter created with an invalid `session_timezone` is refused at create (code 36). Every tag and line resolves to that build by default.

On the first 1.0 build, `20261003.231921`, which stays fetchable by digest and through a lock that pins it, some invalid values are still accepted. **Workaround on that build:** validate settings values in the caller, or against a server, before relying on a refusal here, or move to the current build: `chtypes fetch <line>` resolves it, and a locked project re-resolves with `chtypes fetch --lock <file> --update`. <!-- no-way-round: a 1.0 library only, which the runner cannot drive -->

### `lossy` on a String holding a raw NUL in TSV

**Fixed on build `20261012.142240` (v2-dev.13); still present in the 1.0 libraries.** For a TSV `String` that contains a raw NUL byte, the third detector reported `value_changed` with `lossy: true` although the bytes are preserved. On build `20261012.142240` it reports no change for a raw NUL in a `String`, an `Array(String)` or an exact-length `FixedString`, nor for a TSV `\x41` escape, and it still reports real changes: a `[NULL]` into `Array(String)` and a `DateTime` reformat (`value_changed`), and a `FixedString` pad (`fixedstring_pad`). On the 1.0 production build `20261007.162307`, a raw NUL in a TSV `String` still reports `value_changed` with `lossy: true`. Both measured by this repository through the Python SDK on darwin-arm64, on all four lines.

On a 1.0 library, **workaround:** compare `value`, the raw bytes, with your input; the bindings never second-guess `lossy`. <!-- no-way-round: a 1.0 library only, which the runner cannot drive -->

### No call for a server's version or settings

1.0 has no call that queries a server's version or its changed settings, and no settings reader. The caller supplies both.

**Workaround:** read the version and settings from your own connection and pass them in. **Planned.** <!-- way-round: server-context -->

On ABI v2, a table a server already holds was created under that CREATE's own settings, which its `create_table_query` does not carry, so compile such a statement at `posture: load`, as the caller's obligation in [`spec/abi-v2/docs.md`](../spec/abi-v2/docs.md) (`input:schema_options`) requires: compiled at `create` instead, a table created under `flatten_nested = 0` has its `Nested` column read as flattened arrays. <!-- way-round: server-context -->

### A time-dependent TTL in a CREATE comes back as an internal error

**Not reproduced on build `20261109.134249`.** On that build the library refuses `TTL now() + INTERVAL 1 DAY` with error **36**, as the server does. Measured by this repository through the Python SDK on linux-arm64, against stock servers 26.3.60.2, 26.8.34.13 and 26.10.2.103.

On the 26.9.8.3 library of the 1.0 line, `TTL now() + INTERVAL 1 DAY` in a `CREATE TABLE` returned an `InternalError` (`CHS_INTERNAL`) where a server refuses the statement with its own error (`measured`).

**Workaround on a library with this defect:** treat an internal error from a CREATE whose TTL does not reference a column as that refusal. <!-- way-round: ttl-internal -->

## Pre-1.0

How a library and the SDK opening it are matched before 1.0 is in [`support-v1.md`](support-v1.md#pre-10).

Anything else may still move before 1.0. Each binding's own CHANGELOG carries its list.
