#!/usr/bin/env python3
"""run-workarounds.py — run every way round a limit that docs/limitations.md
prints (and those another page prints, which a case names in `page`), against
this library AND a real ClickHouse server, and compare.

The cases are docs/workarounds.json. Each names a place on the page, the table,
rows and statement, the answers expected from each side, and in `same` the pairs
of answers that must be equal: the claim the page makes. A form the page gives
NO way round for is a case too, with the two answers recorded, so that a library
change that starts answering it turns the case red and the page gets updated.

    uv run --project python scripts/run-workarounds.py \\
        --server 26.3=http://127.0.0.1:8123 --server 26.8=... --server 26.10=...
    scripts/run-workarounds.py --selftest     prove the runner's own rules

The library comes from the artifact cache (`chtypes fetch <line>` first). The
runner creates and drops the table `t` in the database `chtypes_ways` of each
server, and refuses a server whose version is not the line it was given as; a
server that does not answer fails its line.
--zoneinfo DIR is the server image's /usr/share/zoneinfo, for the cases that
need it. A line with no server or no library, and a case with no zoneinfo, is
SKIPPED aloud and fails the run, unless --partial says a part is what was asked
for; a run in which no case ran at all fails either way.

Public CI has no server and runs no case. Run every case again, on all the
lines, for each new library build.
"""

import argparse
import base64
import http.client
import http.server
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "workarounds.json"
DB = "chtypes_ways"


class Skip(Exception):
    pass


class WrongServer(Exception):
    """A server this run cannot use: another line's, or one that does not answer."""


def must_serve(line, version):
    """`version` is what the server at this line's URL says it is."""
    if not str(version).startswith(line + "."):
        raise WrongServer(f"the server given for {line} says it is {version}")


class Env:
    """One line's server and library."""

    def __init__(self, line, url, zoneinfo=None):
        import chtypes

        self.chtypes, self.line, self.url, self.zoneinfo = chtypes, line, url, zoneinfo
        try:
            self.library = chtypes.Registry(autofetch=False).for_version(line)
        except chtypes.ArtifactMissingError as e:
            raise Skip(f"no library for {line}: {e}") from None
        self.connect()

    def connect(self):
        """The server is of this line and holds the run's database. A fresh server
        has no database of ours, so both statements run in `default`."""
        try:
            version = self._post("SELECT version()", b"", {}, database="default")
            must_serve(self.line, version.decode().strip())
            self._post(f"CREATE DATABASE IF NOT EXISTS {DB}", b"", {}, database="default")
        except (OSError, http.client.HTTPException) as e:
            raise WrongServer(f"the server given for {self.line} did not answer: {e}") from None

    def _post(self, sql, data, settings, database=DB):
        query = {"query": sql, "database": database, "async_insert": "0", **settings}
        url = f"{self.url}/?{urllib.parse.urlencode(query)}"
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=60) as r:
            return r.read()

    def sql(self, sql, data=b"", settings=None, raw=False):
        """The server's answer: its bytes or text, or its error code as an int."""
        try:
            out = self._post(sql, data, settings or {})
        except urllib.error.HTTPError as e:
            return int(e.headers.get("X-ClickHouse-Exception-Code", -1))
        return out if raw else out.decode().strip()

    def create(self, case):
        self.sql("DROP TABLE IF EXISTS t SYNC")
        out = self.sql(case["table"], settings=case.get("create_settings"))
        if out != "":
            raise AssertionError(f"the server refused the table: {out}")

    def schema(self, case, **kw):
        if "posture" in case:
            kw["posture"] = case["posture"]
        return self.library.compile_table(case["table"], settings=case.get("create_settings"), **kw)

    def refusal(self, e):
        if isinstance(e, self.chtypes.UnsupportedError):
            return f"unsupported {e.reason}"
        return f"refused {e.ch_code}"


def rows_of(case):
    """The body's rows as bytes; `rows_b64` holds what JSON cannot."""
    if "rows_b64" in case:
        return [base64.b64decode(r) for r in case["rows_b64"]]
    return [r.encode() for r in case["rows"]]


def body_of(case):
    if "body_b64" in case:
        return base64.b64decode(case["body_b64"])
    return b"".join(r + b"\n" for r in rows_of(case))


def full(env):
    """Ask for the per-value documents; a preview asked for nothing carries none."""
    return {"doc_flags": env.chtypes.DocFlags.ALL}


def verdicts(rows):
    """A preview's verdicts, an `e` with its error code."""
    return "".join(f"e{r.verdict_code}" if r.verdict == "e" else str(r.verdict) for r in rows)


def fmt(env, name):
    """The library's format for a server's format name."""
    f = env.chtypes.Format
    return {
        "JSONEachRow": f.JSON_EACH_ROW,
        "JSONCompactEachRow": f.JSON_COMPACT_EACH_ROW,
        "CSV": f.CSV,
        "CSVWithNames": f.CSV_WITH_NAMES,
        "TSV": f.TSV,
        "TSVWithNames": f.TSV_WITH_NAMES,
        "Values": f.VALUES,
        "Native": f.NATIVE,
        "RowBinaryWithDefaults": f.ROW_BINARY_WITH_DEFAULTS,
        "RowBinaryWithNamesAndTypesAndDefaults": f.ROW_BINARY_WITH_NAMES_AND_TYPES_AND_DEFAULTS,
    }[name]


def outcome(env, result):
    """A batch or insert outcome that is not `accepted`."""
    if result.outcome == "unsupported":
        return f"unsupported {result.reason}"
    return result.err_code


def where_server(env, case, expr, params):
    env.create(case)
    settings = {f"param_{k}": v for k, v in (params or {}).items()}
    settings.update(case.get("filter_settings", {}))
    loading = {**case.get("create_settings", {}), **case.get("call_settings", {})}
    answer = ""
    for row in rows_of(case):
        env.sql("TRUNCATE TABLE t")
        out = env.sql("INSERT INTO t FORMAT JSONEachRow", row, loading)
        if out != "":
            raise AssertionError(f"the server refused a row: {out}")
        # the rows a query returns, not count(): a server may count another way
        n = env.sql(f"SELECT 1 FROM t WHERE {expr}", settings=settings)
        if isinstance(n, int):
            return n
        answer += "t" if n == "1" else "f"
    return answer


def where_library(env, case, expr, params):
    """A filter's verdicts over the body, or (`call`: block) over its parsed block."""
    try:
        schema = env.schema(case)
        f = schema.compile_filter(expr, params=params, settings=case.get("filter_settings"))
    except env.chtypes.ChtypesError as e:
        return env.refusal(e)
    form, body, settings = env.chtypes.Format.JSON_EACH_ROW, body_of(case), case.get("call_settings")
    if case.get("call") == "block":
        r = f.eval(schema.parse_block(form, body, settings=settings))
    else:
        r = f.rows(form, body, settings=settings)
    if r.outcome != "ok":
        return f"{r.outcome} {r.err_code}"
    return "".join(str(v) for v in r.verdicts)


def kind_where(env, case):
    """A filter over the rows of a table: a server's WHERE and the library."""
    args = case["filter"], case.get("params")
    seen = {"server": where_server(env, case, *args), "library": where_library(env, case, *args)}
    if "rewrite" in case:
        args = case["rewrite"], case.get("rewrite_params")
        seen["rewrite_server"] = where_server(env, case, *args)
        seen["rewrite_library"] = where_library(env, case, *args)
    return seen


def filtered_insert(env, case, rows, settings):
    data = b"".join(r + b"\n" for r in rows)
    sql = f"INSERT INTO t SELECT * FROM input('{case['input']}') WHERE {case['filter']} FORMAT JSONEachRow"
    params = {f"param_{k}": v for k, v in case.get("params", {}).items()}
    return env.sql(sql, data, {"input_format_parallel_parsing": "0", **settings, **params})


def kind_insert(env, case):
    """A filtered INSERT: the server's, and `rows` and `insert` with the filter.
    With `server_stored`, the rows the server's INSERT left in the table too.
    With `server_reads_table` the server stores the rows first and answers the
    filter over them: a column the body omits then holds the server's DEFAULT."""
    env.create(case)
    server_settings = case.get("server_settings", {})
    if case.get("server_reads_table"):
        stored = where_server(env, case, case["filter"], case.get("params"))
        whole = None
        seen = {"server": stored, "server_insert": f"passed {stored.count('t')}"}
    else:
        whole = filtered_insert(env, case, rows_of(case), server_settings)
    stored = {"server_stored": server_rows(env)} if case.get("server_stored") else {}
    if whole == "":
        kept = ""
        for row in rows_of(case):
            env.sql("TRUNCATE TABLE t")
            filtered_insert(env, case, [row], server_settings)
            kept += "t" if env.sql("SELECT count() FROM t") == "1" else "f"
        seen = {"server": kept, "server_insert": f"passed {kept.count('t')}"}
    elif whole is not None:
        seen = {"server": whole, "server_insert": whole}
    seen.update(stored)
    each_row, settings = env.chtypes.Format.JSON_EACH_ROW, case.get("call_settings")
    try:
        schema = env.schema(case)
        f = schema.compile_filter(case["filter"], settings=case.get("filter_settings"), params=case.get("params"))
    except env.chtypes.ChtypesError as e:
        return {**seen, "library_rows": env.refusal(e), "library_insert": env.refusal(e)}
    r = schema.rows(each_row, body_of(case), settings=settings, row_filter=f)
    seen["library_rows"] = verdicts(r.rows) if r.outcome == "accepted" else outcome(env, r)
    r = schema.insert(each_row, body_of(case), None, settings=settings, row_filter=f)
    seen["library_insert"] = f"passed {r.rows_passed}" if r.outcome == "accepted" else outcome(env, r)
    return seen


def server_rows(env, where=None):
    """The table's rows, or those a `WHERE` of `where` finds."""
    out = env.sql(
        f"SELECT * FROM t{f' WHERE {where}' if where else ''} ORDER BY all FORMAT JSONCompactEachRow",
        settings={"output_format_json_quote_denormals": "1", "output_format_json_quote_64bit_integers": "0"},
    )
    if isinstance(out, int):
        return out
    return sorted((json.loads(line) for line in out.splitlines()), key=json.dumps)


def library_rows(env, result):
    """What a batch preview says the table holds."""
    if result.outcome != "accepted":
        return outcome(env, result)
    if result.engine_rows is not None:
        rows = [[json.loads(c.text) for c in row] for row in result.engine_rows]
    else:
        rows = [[json.loads(v.text) for v in row.values] for row in result.rows if row.outcome == "accepted"]
    return sorted(rows, key=json.dumps)


def stored_server(env, case, body, settings):
    env.create(case)
    named = f" ({', '.join(case['columns'])})" if "columns" in case else ""
    out = env.sql(f"INSERT INTO t{named} FORMAT {case.get('format', 'JSONEachRow')}", body, settings)
    return out if out != "" else server_rows(env, case.get("filter"))


def stored_library(env, case, body, settings):
    """What the library says: a batch preview's rows, or one row's (`call`: row),
    or of `chs_preview_insert` only the outcome (`call`: insert) or the rows it
    outputs (`call`: insert-rows), through the case's row `filter` if it has one."""
    form = fmt(env, case.get("format", "JSONEachRow"))
    try:
        kw = {}
        if "profile_settings" in case:
            kw["server"] = env.library.new_server(env.chtypes.ServerProfile(settings=case["profile_settings"]))
        schema = env.schema(case, **kw)
    except env.chtypes.ChtypesError as e:
        return env.refusal(e)
    named = {"columns": case["columns"]} if "columns" in case else {}
    if case.get("call") == "row":
        r = schema.row(form, body, settings=settings, **named)
        return [[json.loads(v.text) for v in r.values]] if r.outcome == "accepted" else outcome(env, r)
    if case.get("call") == "insert":
        r = schema.insert(form, body, None, settings=settings, **named)
        return "accepted" if r.outcome == "accepted" else outcome(env, r)
    if case.get("call") == "insert-rows":
        out = env.chtypes.Format.JSON_COMPACT_EACH_ROW
        if "filter" in case:
            named["row_filter"] = schema.compile_filter(case["filter"])
        r = schema.insert(form, body, out, settings=settings, **named)
        if r.outcome != "accepted":
            return outcome(env, r)
        return sorted((json.loads(line) for line in r.output.splitlines()), key=json.dumps)
    return library_rows(env, schema.rows(form, body, settings=settings, **named, **full(env)))


def kind_stored(env, case):
    """A body: what a server stores, and what the preview says it stores."""
    body, settings = body_of(case), case.get("settings", {})
    on_server = {**case, "table": case.get("server_table", case["table"])}
    seen = {
        "server": stored_server(env, on_server, body, {**settings, **case.get("profile_settings", {})}),
        "library": stored_library(env, case, body, settings),
    }
    if "rewrite" in case:
        r = case["rewrite"]
        new = {**case, **r}
        body, settings = body_of(new), new.get("settings", {})
        seen["rewrite_library"] = stored_library(env, new, body, settings)
    return seen


def kind_second_preview(env, case):
    """A second preview of the rows a filtered preview exported."""
    env.create(case)
    settings = case.get("settings", {})
    out = filtered_insert(env, case, rows_of(case), settings)
    if out != "":
        raise AssertionError(f"the server refused the insert: {out}")
    server, partitions = server_rows(env), int(env.sql("SELECT uniqExact(_partition_id) FROM t"))
    schema = env.schema(case)
    f = schema.compile_filter(case["filter"])
    export = fmt(env, case.get("export", "Native"))
    first = schema.rows(
        env.chtypes.Format.JSON_EACH_ROW, body_of(case), settings=settings, row_filter=f, export=export
    )
    second = schema.rows(export, first.payload, settings=settings)
    return {
        "server": server,
        "server_partitions": partitions,
        "first": library_rows(env, first) if first.engine_rows is not None else None,
        "second": library_rows(env, second),
        "second_partitions": second.partition_count,
    }


def library_values(env, case, body, settings=None, **compile_kw):
    """column -> (value text, raw value) of a batch preview's first row, the
    values it computed included."""
    schema = env.schema(case, **compile_kw)
    r = schema.rows(env.chtypes.Format.JSON_EACH_ROW, body, settings=settings, **full(env))
    row = r.rows[0]
    return {v.column.decode(): (v.text, v.value) for v in [*row.computed, *row.values]}


def kind_ephemeral(env, case):
    """The library names an EPHEMERAL column's default kind, as the server does."""
    env.create(case)
    server = env.sql("SELECT default_kind FROM system.columns WHERE database = currentDatabase() AND table = 't' AND name = 'e'")
    library = {c.name.decode(): str(c.default_kind) for c in env.schema(case).describe().columns}["e"]
    return {"server": server, "library": library}


def kind_clock(env, case):
    """The years a batch preview reports for a clock-reading MATERIALIZED column."""
    env.create(case)
    schema = env.schema(case)
    r = schema.rows(env.chtypes.Format.JSON_EACH_ROW, body_of(case), settings=case.get("settings"), **full(env))
    years = sorted({c.text.decode().strip('"')[:4] for row in r.rows for c in row.computed})
    out = env.sql("INSERT INTO t FORMAT JSONEachRow", body_of(case))
    server = env.sql("SELECT DISTINCT toYear(m) = toYear(now()) FROM t") if out == "" else out
    return {"server_stores_this_year": server, "library_years": "1970" if years == ["1970"] else ("has 1970" if "1970" in years else "real")}


def kind_discovery(env, case):
    """A Memory table, read with SHOW CREATE and with the discovery calls."""
    env.create(case)
    ddl = env.sql("SHOW CREATE TABLE t FORMAT TSVRaw")
    try:
        env.library.compile_table(ddl)
        show_create = "compiled"
    except env.chtypes.ChtypesError as e:
        show_create = env.refusal(e)
    rows = env.sql(env.library.discover_query().decode(), settings={"param_database": DB, "param_table": "t"}, raw=True)
    found = env.library.discover_columns(rows)
    server = env.sql("SELECT name FROM system.columns WHERE database = currentDatabase() AND table = 't' ORDER BY position FORMAT TSV")
    return {
        "show_create": show_create,
        "server": server.splitlines(),
        "library": [c.name.decode() for c in found.columns],
    }


def kind_context(env, case):
    """The version and the changed settings read from the server and passed in."""
    session = case["session"]
    version = env.sql("SELECT version()")
    changed = env.sql("SELECT name, value FROM system.settings WHERE changed AND name IN {names:Array(String)} FORMAT JSONCompactEachRow",
                      settings={**session, "param_names": "[" + ",".join(f"'{n}'" for n in session) + "]"})
    passed = dict(json.loads(line) for line in changed.splitlines())
    same_line = str(env.library.version).startswith(".".join(version.split(".")[:2]) + ".")
    body = body_of(case)
    return {
        "same_line": same_line,
        "server": stored_server(env, case, body, session),
        "library": stored_library(env, case, body, passed),
    }


def kind_load(env, case):
    """A table a server holds, compiled from its SHOW CREATE at each posture."""
    env.create(case)
    ddl = env.sql("SHOW CREATE TABLE t FORMAT TSVRaw")
    server = env.sql("SELECT name FROM system.columns WHERE database = currentDatabase() AND table = 't' ORDER BY position FORMAT TSV")
    seen = {"server": server.splitlines()}
    for posture in ("create", "load"):
        try:
            schema = env.library.compile_table(ddl, posture=posture)
            seen[f"library_{posture}"] = [c.name.decode() for c in schema.describe().columns]
        except env.chtypes.ChtypesError as e:
            seen[f"library_{posture}"] = env.refusal(e)
    return seen


def kind_create(env, case):
    """A CREATE statement: what each side says to it."""
    env.sql("DROP TABLE IF EXISTS t SYNC")
    server = env.sql(case["table"])
    try:
        env.schema(case)
        library = "compiled"
    except env.chtypes.InternalError:
        library = "internal error"
    except env.chtypes.ChtypesError as e:
        library = env.refusal(e)
    return {"server": "created" if server == "" else server, "library": library}


def kind_nested_bytes(env, case):
    """The rendering and the raw bytes of a nested String, and of a scalar."""
    env.create(case)
    body = body_of(case)
    values = library_values(env, case, body)
    env.sql("INSERT INTO t FORMAT JSONEachRow", body)
    server = json.loads(env.sql("SELECT a, hex(a1) FROM t FORMAT JSONCompactEachRow"))
    return {
        "server_rendering": server[0],
        "library_rendering": json.loads(values["a"][0]),
        "library_nested_bytes": None if values["a"][1] is None else values["a"][1].hex().upper(),
        "server_scalar_bytes": server[1],
        "library_scalar_bytes": None if values["a1"][1] is None else values["a1"][1].hex().upper(),
    }


def kind_zone_table(env, case):
    """Every name of the server's `system.time_zones`, asked of the library in
    a process of its own whose zoneinfo directory is empty."""
    names = env.sql("SELECT time_zone FROM system.time_zones ORDER BY time_zone FORMAT TSVRaw").split("\n")
    child = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import chtypes\n"
        "chtypes.setup(timezone='UTC')\n"
        "lib = chtypes.Registry(autofetch=False).for_version(sys.argv[2])\n"
        "schema = lib.compile_table(sys.argv[3])\n"
        "bad = []\n"
        "for name in json.load(sys.stdin):\n"
        "    try:\n"
        "        r = schema.compile_filter(f\"toHour(at, '{name}') >= 0\").rows(chtypes.Format.JSON_EACH_ROW, sys.argv[4].encode())\n"
        "        if ''.join(str(v) for v in r.verdicts) != 't':\n"
        "            bad.append(name)\n"
        "    except chtypes.ChtypesError:\n"
        "        bad.append(name)\n"
        "print(json.dumps(bad))\n"
    )
    with tempfile.TemporaryDirectory() as empty:
        done = subprocess.run(
            [sys.executable, "-c", child, str(ROOT / "python" / "src"), env.line, case["table"], case["rows"][0]],
            input=json.dumps(names), capture_output=True, text=True, check=True,
            env={**os.environ, "TZ": "UTC", "TZDIR": empty},
        )
    return {"server": len(names), "library_refused": json.loads(done.stdout)}


def kind_given_value(env, case):
    """A filter over a column the body leaves out, whose DEFAULT the server works
    out itself: `d` until the call is given the value (`column_defaults`). The
    server is sent the same value in the body; then the bytes `rows` and `insert`
    export as Native, which must store that value and no other."""
    J, native = env.chtypes.Format.JSON_EACH_ROW, env.chtypes.Format.NATIVE
    name, value = case["given"]["name"], case["given"]["value"]
    sent = [json.dumps({**json.loads(r), name: json.loads(value)}) for r in rows_of(case)]
    seen = {"server": where_server(env, {**case, "rows": sent}, case["filter"], None)}
    schema = env.schema(case)
    f = schema.compile_filter(case["filter"])
    in_body = b"".join(r.encode() + b"\n" for r in sent)
    seen["library_in_body"] = "".join(str(v) for v in f.rows(J, in_body).verdicts)
    given = [env.chtypes.ColumnDefault(name, value)]
    body = body_of(case)
    seen["library_without"] = "".join(str(v) for v in f.rows(J, body).verdicts)
    seen["library"] = "".join(str(v) for v in f.rows(J, body, column_defaults=given).verdicts)
    for call, out in (
        ("rows", schema.rows(J, body, export=native, row_filter=f, column_defaults=given).payload),
        ("insert", schema.insert(J, body, native, row_filter=f, column_defaults=given).output),
    ):
        env.sql("TRUNCATE TABLE t")
        refused = env.sql("INSERT INTO t FORMAT Native", out) if out else ""
        seen[f"stored_{call}"] = refused if refused != "" else server_rows(env)
    return seen


def kind_reinserted(env, case):
    """The rows `insert` outputs through a filter, sent to the server some seconds
    later: how many it stores, and how many of those the filter still keeps.
    `{soon}` in the filter is a time just after the call and before that INSERT."""
    env.create(case)
    soon = int(env.sql("SELECT toUnixTimestamp(now())")) + 3
    expr, out = case["filter"].replace("{soon}", str(soon)), env.chtypes.Format.JSON_COMPACT_EACH_ROW
    schema = env.schema(case)
    f = schema.compile_filter(expr)
    batch = schema.rows(env.chtypes.Format.JSON_EACH_ROW, body_of(case), row_filter=f)
    r = schema.insert(env.chtypes.Format.JSON_EACH_ROW, body_of(case), out, row_filter=f)
    seen = {"library_rows": verdicts(batch.rows) if batch.outcome == "accepted" else outcome(env, batch)}
    if r.outcome != "accepted":
        return {**seen, "library_insert": outcome(env, r)}
    columns = [c.decode() for c in r.export_columns]
    while int(env.sql("SELECT toUnixTimestamp(now())")) <= soon:
        time.sleep(0.2)
    refused = env.sql(f"INSERT INTO t ({', '.join(columns)}) FORMAT JSONCompactEachRow", r.output)
    stored = refused or env.sql(f"SELECT count(), countIf({expr}) FROM t")
    return {**seen, "library_insert": f"passed {r.rows_passed}", "output_columns": columns, "server_stored_and_kept": stored}


KINDS = {
    "reinserted": kind_reinserted,
    "given-value": kind_given_value,
    "zone-table": kind_zone_table,
    "ephemeral": kind_ephemeral,
    "clock": kind_clock,
    "discovery": kind_discovery,
    "context": kind_context,
    "load": kind_load,
    "create": kind_create,
    "nested-bytes": kind_nested_bytes,
    "where": kind_where,
    "insert": kind_insert,
    "stored": kind_stored,
    "second-preview": kind_second_preview,
}


def check(case, line, seen):
    """What is wrong with one observation, as a list of sentences."""
    expect = {**case["expect"], **case.get("expect_on", {}).get(line, {})}
    bad = [
        f"{key}: expected {json.dumps(expect.get(key))}, got {json.dumps(seen.get(key))}"
        for key in sorted({*expect, *seen})
        if key not in expect or key not in seen or expect[key] != seen[key]
    ]
    for a, b in case.get("same", []):
        if a not in seen or b not in seen or seen[a] != seen[b]:
            bad.append(f"the page says {a} equals {b}: {json.dumps(seen.get(a))} != {json.dumps(seen.get(b))}")
    return bad


def run(cases, lines, open_env, kinds, say=print, partial=False):
    """Run every case on every line. Returns the process exit status."""
    ran = failed = skipped = 0
    for line in lines:
        mine = [c for c in cases if line in c.get("lines", lines)]
        try:
            env = open_env(line)
        except Skip as why:
            say(f"SKIP: {line}: {why} — {len(mine)} case(s) NOT run")
            skipped += len(mine)
            continue
        except WrongServer as why:
            say(f"FAIL: {line}: {why} — {len(mine)} case(s) NOT run")
            failed += len(mine)
            continue
        for case in mine:
            if case.get("needs") == "zoneinfo" and not env.zoneinfo:
                say(f"SKIP: {line}: {case['id']}: needs --zoneinfo DIR")
                skipped += 1
                continue
            try:
                bad = check(case, line, kinds[case["kind"]](env, case))
            except Skip as why:
                say(f"SKIP: {line}: {case['id']}: {why}")
                skipped += 1
                continue
            except Exception as e:  # a case that cannot run is a failure, not a skip
                bad = [f"did not run: {type(e).__name__}: {e}"]
            ran += 1
            if bad:
                failed += 1
                say(f"FAIL: {line}: {case['id']}")
                for sentence in bad:
                    say(f"      {sentence}")
    say(f"workarounds: {ran} ran, {failed} failed, {skipped} skipped")
    if failed:
        return 1
    if not ran:
        say("workarounds: no case ran, and a zero run is a failure")
        return 3
    if skipped and not partial:
        say("workarounds: part of the cases did not run; --partial asks for that")
        return 4
    return 0


def selftest():
    def kind(env, case):
        return dict(case["seen"])

    good = {"id": "a", "kind": "k", "seen": {"server": "t", "library": "t"},
            "expect": {"server": "t", "library": "t"}, "same": [["server", "library"]]}
    def only_26_3(line):
        if line != "26.3":
            raise Skip("no server given")

    def other_version(line):
        must_serve(line, "26.8.1.1")

    def its_version(line):
        must_serve(line, line + ".60.2")

    one, two = ["26.3"], ["26.3", "26.8"]
    plants = [
        ("a right case passes", [good], its_version, one, False, 0),
        ("a wrong expected answer is caught", [{**good, "expect": {"server": "f", "library": "t"}}], its_version, one, False, 1),
        ("a broken claim is caught", [{**good, "seen": {"server": "t", "library": "f"},
                                       "expect": {"server": "t", "library": "f"}}], its_version, one, False, 1),
        ("an unrecorded answer is caught", [{**good, "seen": {**good["seen"], "extra": 1}}], its_version, one, False, 1),
        ("a missing answer is caught", [{**good, "seen": {"server": "t"}}], its_version, one, False, 1),
        ("a server of another version is refused", [good], other_version, one, False, 1),
        ("and refused in a partial run too", [good], other_version, one, True, 1),
        ("a partial run nobody asked for fails", [good], only_26_3, two, False, 4),
        ("a partial run asked for passes", [good], only_26_3, two, True, 0),
        ("no server is a skip and a zero run", [good], _no_server, one, False, 3),
        ("a zero run fails though a part was asked for", [good], _no_server, one, True, 3),
        ("no case is a zero run", [], its_version, one, False, 3),
    ]
    wrong = 0
    for name, cases, open_env, lines, partial, want in plants:
        said = []
        got = run(cases, lines, open_env, {"k": kind}, say=said.append, partial=partial)
        ok = got == want and (want not in (3, 4) or not cases or any(s.startswith("SKIP:") for s in said))
        wrong += not ok
        print(f"{'ok' if ok else 'FAILED'}: {name} (exit {got}, wanted {want})")
    servers = connect_plants(good)
    for name, got, want in servers:
        wrong += got != want
        print(f"{'ok' if got == want else 'FAILED'}: {name} (got {got}, wanted {want})")
    print(f"selftest: {len(plants) + len(servers)} plants, {wrong} wrong")
    return 1 if wrong else 0


class _FreshServer(http.server.BaseHTTPRequestHandler):
    """A new ClickHouse server, as far as `Env` asks: it has `default` only, and
    a request that names a database it does not have is error 81."""

    def do_POST(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        sql, database = query["query"][0], query["database"][0]
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        known = database in self.server.databases
        body = b""
        if known and sql.startswith("CREATE DATABASE IF NOT EXISTS "):
            self.server.databases.add(sql.split()[-1])
        elif known:
            body = b"26.3.60.2\n" if sql == "SELECT version()" else b"1\n"
        self.send_response(200 if known else 404)
        if not known:
            self.send_header("X-ClickHouse-Exception-Code", "81")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def connect_plants(good):
    """`Env`'s own requests against a fresh server, and against a port nothing
    listens on. Each plant is (name, what happened, what should)."""

    def env_at(url):
        def open_env(line):
            env = Env.__new__(Env)  # no library: only what `Env` asks a server
            env.line, env.url, env.zoneinfo = line, url, None
            env.connect()
            return env

        return open_env

    def asks(env, case):
        return {"server": env.sql("SELECT 1"), "library": "1"}

    case = {**good, "expect": {"server": "1", "library": "1"}}

    def outcome_of(line, url):
        said = []
        try:
            status = run([case], [line], env_at(url), {"k": asks}, say=said.append)
        except Exception as e:
            return f"raised {type(e).__name__}"
        return f"exit {status}" + (", a FAIL line" if any(s.startswith("FAIL:") for s in said) else "")

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    seen = []
    for name, line, want in (
        ("a fresh server is used", "26.3", "exit 0"),
        ("a fresh server of another line is refused", "26.8", "exit 1, a FAIL line"),
    ):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FreshServer)
        server.databases = {"default"}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            seen.append((name, outcome_of(line, f"http://127.0.0.1:{server.server_port}"), want))
        finally:
            server.shutdown()
            server.server_close()
    seen.append(("a server nobody can reach fails its line",
                 outcome_of("26.3", f"http://127.0.0.1:{closed}"), "exit 1, a FAIL line"))
    return seen


def _no_server(line):
    raise Skip("no server given")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--server", action="append", default=[], metavar="LINE=URL")
    ap.add_argument("--zoneinfo", metavar="DIR")
    ap.add_argument("--only", metavar="SUBSTRING")
    ap.add_argument("--partial", action="store_true", help="a run that skips some cases may still pass")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    servers = dict(s.split("=", 1) for s in args.server)
    if args.zoneinfo:
        os.environ["TZDIR"] = args.zoneinfo
    data = json.loads(DATA.read_text())
    cases = [c for c in data["cases"] if not args.only or args.only in c["id"]]

    def open_env(line):
        if line not in servers:
            raise Skip("no server given (--server LINE=URL)")
        sys.path.insert(0, str(ROOT / "python" / "src"))
        import chtypes

        if not getattr(open_env, "setup", False):
            chtypes.setup(timezone="UTC")
            open_env.setup = True
        return Env(line, servers[line], args.zoneinfo)

    return run(cases, data["lines"], open_env, KINDS, partial=args.partial)


if __name__ == "__main__":
    sys.exit(main())
