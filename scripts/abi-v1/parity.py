#!/usr/bin/env python3
"""parity.py: the v1-abi-parity merge gate — every ENROLLED binding passes
every case in its major's cases.json, on every leg of the v1-abi-conformance
matrix, with no leg missing, no leg stale against the current cases.json, no
case failed, no extra case a report claims that the current cases.json does
not describe, and the v1-abi-conformance job's own result `success`.

    scripts/abi-v1/parity.py --reports-dir DIR --job-result v1-abi-conformance=RESULT
                                                    check the downloaded v1-abi-conformance reports and
                                                    that job's own result
    scripts/abi-v1/parity.py --selftest              prove each refusal fires, on a fabricated tree

LEGS. The expected legs are the v1-abi-conformance matrix of
.github/workflows/v1-abi.yml, read from that file, never the legs that
reported: a leg that never started has no report, and is MISSING. The matrix
is read as text (standard library only), in one form: `matrix:` holds
`include:` and nothing else, one `- {binding: ..., toolchain: ..., os: ...,
runner: ...}` per line. Any other line is refused, never skipped, and so is a
matrix with no leg, a leg named twice, or a `continue-on-error` anywhere in
that job, which would let a leg that failed count as `success`.

ENROLLMENT. spec/abi-v<N>/enrolled/<binding> (go, python, ts or rust) marks
that binding's lane as landed, as JSON
`{"required_legs": [{"toolchain": "...", "os": "..."}, ...]}`. Such a file
that is not JSON, or has no `required_legs` list of objects with a `toolchain`
and an `os`, is refused by its path. Its legs must be exactly the matrix's
legs of that binding: a leg only one of the two names is refused
(LEGS-DIFFER), and so is a binding the matrix runs that is not enrolled.
Nothing enrolled is refused for the same reason.

REPORTS. --reports-dir points at a directory of per-leg JSON files matching
spec/abi-v1/schema/report.schema.json (one per v1-abi-conformance matrix
leg, downloaded as CI artifacts in the real workflow). Without it, this
treats zero reports as present, so every leg is MISSING.

JOB RESULT. --job-result v1-abi-conformance=RESULT hands in the job's own
`needs.v1-abi-conformance.result`, one value for the whole matrix. A report
says what its rows were; the job result says whether everything each leg ran
passed: the stub census, the rest of that binding's stub-backed suite, and
every step before and after them. Both are required. Anything but `success`
(failure, canceled, skipped, an empty value, or no option at all) is refused
by the job's name, and that is said before a file is read. An unknown name, a
repeated one, or an argument that is not NAME=RESULT is a usage error (exit 2)
before anything is judged. The meaning is the one scripts/fetch-v1/parity.py
gives the same option.

A report file that is not JSON, is not a JSON object, or has a `binding` that
is no string is refused by its file's name (UNREADABLE); so is one whose
`binding` is missing or is not one of go, python, ts and rust
(UNKNOWN-BINDING).

MAJORS. spec/binding-majors.json (scripts/abi-v1/majors.py) says which ABI
major each binding speaks. A binding is held to ITS major's cases
(tests/fixtures/abi-v<N>/cases.json) and enrolled under ITS major's directory
(spec/abi-v<N>/enrolled/<binding>), and its reports are read against that
major's report schema. A binding enrolled under a major the map does not give
it is refused (ENROLLED-ELSEWHERE): on the `v2` branch, go's enrollment moved
to spec/abi-v2/enrolled/go with its conversion, and a stale one under abi-v1
would require reports no leg produces any more.

PER-OS CASES. A case may carry `os` ("linux" or "darwin"). Each leg is expected
to report exactly the cases whose `os` is absent or whose report `os`
(linux-amd64, linux-arm64, darwin-arm64) starts with that value plus "-".

THE FOUR WAYS A REPORT IS REFUSED (the exact words --selftest proves each
fires for), matching the acceptance criterion verbatim:
  * MISSING  — a leg of the matrix has no matching report.
  * FAILED   — a report exists for a leg of the matrix, but at least one of its
               results has "pass": false.
  * EXTRA    — a report's results name a case id the current cases.json does
               not contain, or one whose `os` does not match this leg (runners
               OMIT those; see CASE_OS_TO_REPORT_PREFIX) (the report was built against a superset, or a
               since-renamed case).
  * STALE    — a report's cases_sha256 does not match the current
               tests/fixtures/abi-v1/cases.json (compute_cases_hash): it was
               generated against a different case set, so its results prove
               nothing about THIS one, whether they happen to be all `pass:
               true` or not. A stale report that is also missing a case id
               the current set added is reported as stale, not as a second,
               redundant "failed" for the same underlying cause.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))

import model as abimodel  # noqa: E402

import majors as bmajors  # noqa: E402

CASES_PATH = "tests/fixtures/abi-v1/cases.json"
CASES_SCHEMA = "spec/abi-v1/schema/cases.schema.json"
REPORT_SCHEMA = "spec/abi-v1/schema/report.schema.json"
ENROLLED_DIR = "spec/abi-v1/enrolled"


def cases_path(major: int) -> str:
    return f"tests/fixtures/abi-v{major}/cases.json"


def cases_schema(major: int) -> str:
    return f"spec/abi-v{major}/schema/cases.schema.json"


def report_schema(major: int) -> str:
    return f"spec/abi-v{major}/schema/report.schema.json"


def enrolled_dir(major: int) -> str:
    return f"spec/abi-v{major}/enrolled"
# cases.json's per-case `os` vocabulary ("linux", "darwin") onto a report's
# `os` ("<os>-<arch>": linux-amd64, linux-arm64, darwin-arm64): a case with
# os X applies to every report whose os starts with "X-". A case with no `os`
# applies on every leg. Runners OMIT a case whose os does not match their leg.
CASE_OS_TO_REPORT_PREFIX = {"linux": "linux-", "darwin": "darwin-"}
BINDINGS = ("go", "python", "ts", "rust")

# The job whose legs write the reports, by its v1-abi.yml job id.
CONFORMANCE_JOB = "v1-abi-conformance"
REQUIRED_JOBS = (CONFORMANCE_JOB,)
WORKFLOW = ".github/workflows/v1-abi.yml"

# A matrix leg's value: a plain word, or anything in double quotes. A bare
# number is refused, because YAML would read 3.10 as 3.1.
_VALUE = r'(?:"[^"\s]+"|[A-Za-z][A-Za-z0-9._-]*)'
LEG_RE = re.compile(
    rf"- \{{binding: ({_VALUE}), toolchain: ({_VALUE}), os: ({_VALUE}), runner: {_VALUE}\}}(?:\s+#.*)?"
)


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_schema_file(root: Path, schema_rel: str) -> dict:
    """Load a schema and refuse, loudly, if it uses a keyword
    model.py's validator does not implement — the same "a derivation checked
    against itself proves nothing" rule gen.py's selftest already applies to
    abi.json's own schemas, applied here to this script's two."""
    schema = _read_json(root / schema_rel)
    problems = abimodel.schema_keyword_problems(schema)
    if problems:
        raise SystemExit("\n".join(f"{schema_rel}: {p}" for p in problems))
    return schema


def compute_cases_hash(cases_doc: dict) -> str:
    """sha256 of the sorted, compact JSON of cases.json's own "cases" array —
    deliberately excluding "_generated" (a banner/fingerprint change alone
    must not make every report stale) and "schema" (a format bump without a
    case change is not a behavior change either)."""
    return hashlib.sha256(
        json.dumps(cases_doc["cases"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def load_cases(root: Path, major: int = 1) -> tuple[dict, set[str], str]:
    path = cases_path(major)
    schema = _validate_schema_file(root, cases_schema(major))
    doc = _read_json(root / path)
    errs = abimodel.validate(doc, schema)
    if errs:
        raise SystemExit("\n".join(f"{path}: {e}" for e in errs))
    ids = {c["id"] for c in doc["cases"]}
    if len(ids) != len(doc["cases"]):
        raise SystemExit(f"{path}: duplicate case ids")
    return doc, ids, compute_cases_hash(doc)


def case_os_map(doc: dict) -> dict[str, str]:
    """case id -> its `os` ("linux" or "darwin"), for the cases that carry one."""
    return {c["id"]: c["os"] for c in doc["cases"] if "os" in c}


def expected_for_leg(cases_ids: set[str], case_os: dict[str, str], report_os: str) -> set[str]:
    """The case ids a leg on `report_os` must report: those with no `os`, or
    whose `os` maps (CASE_OS_TO_REPORT_PREFIX) onto this report's os."""
    out = set()
    for cid in cases_ids:
        o = case_os.get(cid)
        if o is None or report_os.startswith(CASE_OS_TO_REPORT_PREFIX[o]):
            out.add(cid)
    return out


def matrix_legs(root: Path) -> list[tuple[str, str, str]]:
    """Every (binding, toolchain, os) leg of the v1-abi-conformance matrix,
    from the workflow's own text. Raises ValueError on any form it does not
    read (LEGS in this file's header)."""
    lines = (root / WORKFLOW).read_text(encoding="utf-8").splitlines()
    here = f"{WORKFLOW}: job {CONFORMANCE_JOB}"
    starts = [i for i, line in enumerate(lines) if line.rstrip() == f"  {CONFORMANCE_JOB}:"]
    if len(starts) != 1:
        raise ValueError(f"{here}: found {len(starts)} times, not once")
    job: list[tuple[int, str]] = []  # (indent, text) of each line that is not blank and not a comment
    for line in lines[starts[0] + 1:]:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= 2:
            break
        job.append((indent, text))
    if any("continue-on-error" in text for _, text in job):
        raise ValueError(f"{here}: names continue-on-error, which lets a leg that failed count as success")
    at = [i for i, item in enumerate(job) if item == (6, "matrix:")]
    if len(at) != 1:
        raise ValueError(f"{here}: `matrix:` found {len(at)} times under strategy, not once")
    block = []
    for indent, text in job[at[0] + 1:]:
        if indent <= 6:
            break
        block.append((indent, text))
    if not block or block[0] != (8, "include:"):
        raise ValueError(f"{here}: the matrix does not start with `include:`")
    legs: list[tuple[str, str, str]] = []
    for _, text in block[1:]:
        m = LEG_RE.fullmatch(text)
        if m is None:
            raise ValueError(f"{here}: a matrix line this gate does not read: {text!r}")
        leg = (m[1].strip('"'), m[2].strip('"'), m[3].strip('"'))
        if leg[0] not in BINDINGS:
            raise ValueError(f"{here}: a leg of {leg[0]!r}, not one of {list(BINDINGS)}")
        if leg in legs:
            raise ValueError(f"{here}: leg {' '.join(leg)} is there twice")
        legs.append(leg)
    if not legs:
        raise ValueError(f"{here}: the matrix has no leg")
    return legs


def leg_differences(matrix: list[tuple[str, str, str]], enrolled: dict[str, tuple[str, dict]]) -> list[str]:
    """One problem per leg only one side names. `enrolled` maps a binding to
    its enrollment file's path and content."""
    problems: list[str] = []
    for b in BINDINGS:
        ran = {leg for leg in matrix if leg[0] == b}
        if b not in enrolled:
            if ran:
                problems.append(f"LEGS-DIFFER: {b}: the matrix of {WORKFLOW} runs {len(ran)} leg(s), but {b} is not enrolled")
            continue
        path, meta = enrolled[b]
        declared = {(b, leg["toolchain"], leg["os"]) for leg in meta["required_legs"]}
        if not ran:
            problems.append(f"LEGS-DIFFER: {b}: {path} enrolls it, but the matrix of {WORKFLOW} runs no leg of it")
        for leg in sorted(ran - declared):
            problems.append(f"LEGS-DIFFER: {' '.join(leg)}: in the matrix of {WORKFLOW}, not in {path}")
        for leg in sorted(declared - ran):
            problems.append(f"LEGS-DIFFER: {' '.join(leg)}: in {path}, not in the matrix of {WORKFLOW}")
    return problems


def load_enrolled(root: Path, major: int = 1) -> dict[str, dict]:
    """Each enrolled binding's file, by name. Raises ValueError, naming the
    file, on one that is not JSON or has no `required_legs` list."""
    out: dict[str, dict] = {}
    d = root / enrolled_dir(major)
    for name in BINDINGS:
        p = d / name
        if not p.is_file():
            continue
        rel = f"{enrolled_dir(major)}/{name}"
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, RecursionError) as e:
            raise ValueError(f"{rel}: not JSON: {e}") from None
        legs = doc.get("required_legs") if isinstance(doc, dict) else None
        if not isinstance(legs, list) or not all(
            isinstance(leg, dict) and isinstance(leg.get("toolchain"), str) and isinstance(leg.get("os"), str)
            for leg in legs
        ):
            raise ValueError(f"{rel}: no `required_legs` list of objects with a `toolchain` and an `os`")
        out[name] = doc
    return out


def load_reports(reports_dir: Path | None, report_schema: dict) -> list[dict]:
    if reports_dir is None or not reports_dir.is_dir():
        return []
    reports = []
    for p in sorted(reports_dir.glob("*.json")):
        doc = _read_json(p)
        errs = abimodel.validate(doc, report_schema)
        if errs:
            raise SystemExit("\n".join(f"{p}: {e}" for e in errs))
        reports.append(doc)
    return reports


def _leg_key(binding: str, toolchain: str, os_: str) -> tuple[str, str, str]:
    return (binding, toolchain, os_)


def check(
    enrolled: dict[str, dict],
    cases_ids: set[str],
    cases_hash: str,
    reports: list[dict],
    case_os: dict[str, str] | None = None,
    cases_label: str = CASES_PATH,
) -> tuple[list[str], int]:
    """Return (problems, enrolled_count). Each binding's `required_legs` are
    the legs a report is expected for; run() puts the matrix's there."""
    if not enrolled:
        return [], 0
    case_os = case_os or {}

    by_binding: dict[str, list[dict]] = {b: [] for b in enrolled}
    for r in reports:
        if r["binding"] in by_binding:
            by_binding[r["binding"]].append(r)

    problems: list[str] = []
    for binding, meta in sorted(enrolled.items()):
        candidates = []
        for leg in meta["required_legs"]:
            matches = [
                r
                for r in by_binding[binding]
                if r["toolchain"] == leg["toolchain"] and r["os"] == leg["os"]
            ]
            if not matches:
                problems.append(
                    f"MISSING: {binding} {leg['toolchain']} {leg['os']}: no report found for a required leg"
                )
                continue
            candidates += matches

        for r in candidates:
            leg = f"{r['binding']} {r['toolchain']} {r['os']}"
            if r["cases_sha256"] != cases_hash:
                problems.append(
                    f"STALE: {leg}: report cases_sha256 {r['cases_sha256']} != current {cases_hash} "
                    f"({cases_label} changed since this report was generated)"
                )
                continue
            result_ids = {res["id"] for res in r["results"]}
            expected = expected_for_leg(cases_ids, case_os, r["os"])
            extra = result_ids - expected
            if extra:
                problems.append(
                    f"EXTRA: {leg}: report names case(s) not expected on this leg (absent from {cases_label} "
                    f"or for another os): {sorted(extra)}"
                )
            missing_cases = expected - result_ids
            if missing_cases:
                problems.append(f"MISSING: {leg}: report has no result for case(s): {sorted(missing_cases)}")
            failed = sorted(res["id"] for res in r["results"] if not res["pass"])
            if failed:
                problems.append(f"FAILED: {leg}: case(s) did not pass: {failed}")
    return problems, len(enrolled)


def parse_job_results(items: list[str], jobs: tuple[str, ...] = REQUIRED_JOBS) -> dict[str, str]:
    """--job-result's NAME=RESULT values, by name. Raises ValueError on one
    that is not NAME=RESULT, names none of `jobs`, or repeats a name.
    scripts/verdict-job-result.py judges its results with this and
    check_job_results."""
    out: dict[str, str] = {}
    for item in items:
        name, sep, result = item.partition("=")
        if not sep or not name:
            raise ValueError(f"--job-result {item!r} is not NAME=RESULT")
        if name not in jobs:
            raise ValueError(f"--job-result names {name!r}, not one of {list(jobs)}")
        if name in out:
            raise ValueError(f"--job-result {name!r} is given twice; a later one must not replace the first")
        out[name] = result
    return out


def check_job_results(job_results: dict[str, str], jobs: tuple[str, ...] = REQUIRED_JOBS) -> list[str]:
    """One problem per required job whose own result is not `success`."""
    problems = []
    for name in jobs:
        result = job_results.get(name)
        if result != "success":
            shown = "(not given)" if result is None else result or "(empty)"
            problems.append(f"{name}: job result is {shown}, not success (a leg failed, was canceled or did not run)")
    return problems


def _say(problems: list[str]) -> None:
    for p in problems:
        print(f"v1-abi-parity: {p}", file=sys.stderr, flush=True)


def read_reports(reports_dir: Path | None) -> tuple[list[tuple[Path, dict]], list[str]]:
    """(every report file that holds an object whose `binding` is one of
    BINDINGS, one problem per file that does not)."""
    reports: list[tuple[Path, dict]] = []
    problems: list[str] = []
    if reports_dir is None or not reports_dir.is_dir():
        return reports, problems
    for p in sorted(reports_dir.glob("*.json")):
        try:
            doc = _read_json(p)
        except (OSError, ValueError, RecursionError) as e:
            problems.append(f"UNREADABLE: {p.name}: {type(e).__name__}: {e}")
            continue
        if not isinstance(doc, dict):
            problems.append(f"UNREADABLE: {p.name}: not a JSON object")
        elif not isinstance(doc.get("binding", ""), str):
            problems.append(f"UNREADABLE: {p.name}: `binding` is not a string")
        elif doc.get("binding") not in BINDINGS:
            shown = repr(doc["binding"]) if "binding" in doc else "missing"
            problems.append(f"UNKNOWN-BINDING: {p.name}: `binding` is {shown}, not one of {list(BINDINGS)}")
        else:
            reports.append((p, doc))
    return reports, problems


def run(root: Path, reports_dir: Path | None, job_results: dict[str, str]) -> int:
    # The job result first, and said at once: nothing a workflow file, an
    # enrollment or a report holds can keep it from being said.
    problems = check_job_results(job_results)
    _say(problems)
    said = len(problems)
    try:
        m = bmajors.load(root)
        matrix = matrix_legs(root)
    except (bmajors.MajorsError, ValueError, OSError) as e:
        print(f"v1-abi-parity: {e}", file=sys.stderr)
        return 1
    enrollment: dict[str, tuple[str, dict]] = {}
    total = 0
    summary: list[str] = []
    raw, unreadable = read_reports(reports_dir)
    problems += unreadable
    _say(unreadable)
    said += len(unreadable)
    for major in abimodel.MAJORS:
        if not (root / enrolled_dir(major)).is_dir() and major not in m.spoken():
            continue
        try:
            enrolled = load_enrolled(root, major)
        except (OSError, ValueError) as e:
            print(f"v1-abi-parity: {e}", file=sys.stderr)
            return 1
        for b in sorted(enrolled):
            if m[b] != major:
                problems.append(
                    f"ENROLLED-ELSEWHERE: {b} is enrolled under {enrolled_dir(major)}/ but {bmajors.MAP} says "
                    f"{b} speaks ABI v{m[b]}: move its enrollment to {enrolled_dir(m[b])}/"
                )
        enrolled = {b: v for b, v in enrolled.items() if m[b] == major}
        if not enrolled:
            continue
        # Compared with the matrix below; the reports are judged on the matrix's legs.
        enrollment.update({b: (f"{enrolled_dir(major)}/{b}", v) for b, v in enrolled.items()})
        enrolled = {
            b: {"required_legs": [{"toolchain": t, "os": o} for mb, t, o in matrix if mb == b]} for b in enrolled
        }
        cases_doc, cases_ids, cases_hash = load_cases(root, major)
        schema = _validate_schema_file(root, report_schema(major))
        reports = []
        for p, doc in raw:
            if doc.get("binding") not in enrolled:
                continue
            errs = abimodel.validate(doc, schema)
            if errs:
                raise SystemExit("\n".join(f"{p}: {e}" for e in errs))
            reports.append(doc)
        found, n = check(enrolled, cases_ids, cases_hash, reports, case_os_map(cases_doc), cases_path(major))
        problems += [f"ABI v{major}: {x}" for x in found]
        total += n
        summary.append(f"ABI v{major}: {', '.join(sorted(enrolled))} against {len(cases_ids)} cases")
    problems += leg_differences(matrix, enrollment)
    _say(problems[said:])
    if problems:
        print(f"v1-abi-parity: {len(problems)} problem(s) across {total} enrolled binding(s)", file=sys.stderr)
        return 1
    print(f"v1-abi-parity: ok: {total} enrolled binding(s), all {len(matrix)} legs of the matrix pass ({'; '.join(summary)}); "
          f"job result success: {', '.join(REQUIRED_JOBS)}")
    return 0


# ------------------------------------------------------------------ selftest


def _write(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj), encoding="utf-8")


def _fake_cases() -> dict:
    return {
        "_generated": "GENERATED by scripts/abi-v1/gen.py from spec/abi-v1/abi.json (CHS_ABI_FINGERPRINT sha256:"
        + "0" * 64
        + ") — DO NOT EDIT",
        "schema": 1,
        "cases": [
            {"id": "a.echo", "kind": "echo", "fn": "chs_a", "args": [], "expect": {"status": "CHS_OK"}},
            {"id": "b.echo", "kind": "echo", "fn": "chs_b", "args": [], "expect": {"status": "CHS_OK"}},
        ],
    }


def _good_report(cases_hash: str, binding: str = "go", toolchain: str = "go.mod", os_: str = "linux-amd64") -> dict:
    return {
        "schema": 1,
        "binding": binding,
        "toolchain": toolchain,
        "os": os_,
        "cases_sha256": cases_hash,
        "results": [{"id": "a.echo", "pass": True}, {"id": "b.echo", "pass": True}],
    }


def selftest() -> int:
    fails: list[str] = []
    with tempfile.TemporaryDirectory(prefix="abi-v1-parity-selftest-") as tmp:
        root = Path(tmp)
        for rel in (
            "spec/abi-v1",
            "spec/abi-v2",
            "scripts/abi-v1",
            "scripts/policy-merge-check.py",
        ):
            src = ROOT / rel
            dst = root / rel
            if src.is_dir():
                import shutil

                shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                import shutil

                shutil.copy2(src, dst)

        # Start from an EMPTY enrolled/ directory, independent of whatever is
        # actually enrolled in the live tree. The copytree above just carried
        # over spec/abi-v1/enrolled/ as it exists for real right now (only
        # .gitkeep today) — but once any binding lane lands for real, this
        # fixture would silently start including its genuine enrollment file
        # too, and "exactly one enrolled" / "clean report must pass" below
        # would begin failing or passing for the wrong reason the day a real
        # lane merges, not because of anything this selftest actually tests.
        # Every case below enrolls (or doesn't) exactly what IT needs via
        # enroll(), never the live tree's own state.
        import shutil

        for major in abimodel.MAJORS:
            d = root / enrolled_dir(major)
            if d.is_dir():
                shutil.rmtree(d)
            d.mkdir(parents=True)
        # Every binding at ABI v1 for the v1 cases below; the map is planted
        # per case from here on, never read from the live tree.
        _write(root / bmajors.MAP, {"go": 1, "python": 1, "ts": 1, "rust": 1})

        cases = _fake_cases()
        _write(root / CASES_PATH, cases)
        cases_hash = compute_cases_hash(cases)

        def enroll(required_legs=()) -> None:
            (root / ENROLLED_DIR).mkdir(parents=True, exist_ok=True)
            _write(root / ENROLLED_DIR / "go", {"required_legs": list(required_legs)})

        def reports_dir_with(*docs) -> Path:
            d = root / "reports"
            if d.is_dir():
                import shutil

                shutil.rmtree(d)
            d.mkdir()
            for i, doc in enumerate(docs):
                _write(d / f"r{i}.json", doc)
            return d

        # 1. check() alone, on the enrollment's own legs; run() below puts the
        #    matrix's there. 2. A clean report: must pass.
        enroll([{"toolchain": "go.mod", "os": "linux-amd64"}])
        enrolled = load_enrolled(root)
        problems, n = check(enrolled, {"a.echo", "b.echo"}, cases_hash, [_good_report(cases_hash)])
        if problems or n != 1:
            fails.append(f"a clean, matching report was refused: {problems}")

        # 3. MISSING: the required leg has no report at all.
        problems, _ = check(enrolled, {"a.echo", "b.echo"}, cases_hash, [])
        if not any(p.startswith("MISSING") for p in problems):
            fails.append(f"a missing required leg was not caught: {problems}")

        # 4. FAILED: a report exists but one case did not pass.
        bad = _good_report(cases_hash)
        bad["results"][0]["pass"] = False
        problems, _ = check(enrolled, {"a.echo", "b.echo"}, cases_hash, [bad])
        if not any(p.startswith("FAILED") for p in problems):
            fails.append(f"a failed case was not caught: {problems}")

        # 5. EXTRA: a report names a case the current cases.json does not have.
        extra = _good_report(cases_hash)
        extra["results"].append({"id": "c.echo.gone", "pass": True})
        problems, _ = check(enrolled, {"a.echo", "b.echo"}, cases_hash, [extra])
        if not any(p.startswith("EXTRA") for p in problems):
            fails.append(f"an extra case id was not caught: {problems}")

        # 6. STALE: cases_sha256 does not match the current cases.json.
        stale = _good_report(cases_hash)
        stale["cases_sha256"] = "1" * 64
        problems, _ = check(enrolled, {"a.echo", "b.echo"}, cases_hash, [stale])
        if not any(p.startswith("STALE") for p in problems):
            fails.append(f"a stale cases_sha256 was not caught: {problems}")

        # 7. Per-OS cases: a leg reports only the cases whose os is absent or
        #    matches. Fake set: a.echo (all), l.only (linux), d.only (darwin).
        osids = {"a.echo", "l.only", "d.only"}
        osmap = {"l.only": "linux", "d.only": "darwin"}

        def os_report(os_, ids):
            r = _good_report(cases_hash, os_=os_)
            r["results"] = [{"id": i, "pass": True} for i in ids]
            return r

        for os_, want in (("linux-amd64", ["a.echo", "l.only"]), ("linux-arm64", ["a.echo", "l.only"]),
                          ("darwin-arm64", ["a.echo", "d.only"])):
            enroll([{"toolchain": "go.mod", "os": os_}])
            en = load_enrolled(root)
            problems, _ = check(en, osids, cases_hash, [os_report(os_, want)], osmap)
            if problems:
                fails.append(f"{os_}: a report with exactly its matching cases was refused: {problems}")
        enroll([{"toolchain": "go.mod", "os": "darwin-arm64"}])
        en = load_enrolled(root)
        problems, _ = check(en, osids, cases_hash, [os_report("darwin-arm64", ["a.echo", "d.only", "l.only"])], osmap)
        if not any(p.startswith("EXTRA") and "l.only" in p for p in problems):
            fails.append(f"a mismatched-os case present in a report was not EXTRA: {problems}")
        problems, _ = check(en, osids, cases_hash, [os_report("darwin-arm64", ["a.echo"])], osmap)
        if not any(p.startswith("MISSING") and "d.only" in p for p in problems):
            fails.append(f"a matching-os case absent from a report was not MISSING: {problems}")

        # From here on, the real command line on the fabricated tree: the
        # arguments the v1-abi-parity job passes, each case with the exact
        # refusal it must draw, and (rc 1) how many problems in all.
        def workflow(*legs: str, job: str = "", matrix: str = "",
                     step: str = "") -> None:
            """A v1-abi.yml whose v1-abi-conformance matrix holds these lines."""
            p = root / WORKFLOW
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                "jobs:\n  v1-abi-stubs:\n    strategy:\n      matrix:\n        include:\n"
                "          - platform: linux-amd64\n"
                f"  {CONFORMANCE_JOB}:\n    needs: v1-abi-stubs\n{job}    strategy:\n      fail-fast: false\n"
                f"      matrix:\n{matrix}        include:\n          # a comment\n"
                + "".join(f"          {leg}\n" for leg in legs)
                + "    runs-on: ${{ matrix.runner }}\n    steps:\n      - run: echo\n" + step +
                f"  {CONFORMANCE_JOB}-other:\n    runs-on: ubuntu-latest\n",
                encoding="utf-8",
            )

        def cli(*job_args: str, reports: Path | None) -> tuple[int, str]:
            out = io.StringIO()
            argv = [] if reports is None else ["--reports-dir", str(reports)]
            for a in job_args:
                argv += ["--job-result", a]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    rc = main(argv, root=root)
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
                    print(e.code)
                except Exception as e:  # noqa: BLE001 — a crash is a failed expectation, not a dead selftest
                    rc = 70
                    print(f"crashed: {e!r}")
            return rc, out.getvalue()

        def expect(what: str, got: tuple[int, str], rc: int, *texts: str, problems: int | None = None) -> None:
            want = [*texts] + ([] if problems is None else [f"v1-abi-parity: {problems} problem(s) across"])
            if got[0] != rc or any(t not in got[1] for t in want):
                fails.append(f"{what}: want exit {rc} and {want}, got exit {got[0]}: {got[1]!r}")

        job = CONFORMANCE_JOB
        ok = f"{job}=success"
        go_linux = "- {binding: go, toolchain: go.mod, os: linux-amd64, runner: ubuntu-latest}"
        go_darwin = "- {binding: go, toolchain: go.mod, os: darwin-arm64, runner: macos-latest}  # a note"
        py_linux = '- {binding: python, toolchain: "3.11", os: linux-amd64, runner: ubuntu-latest}'
        linux, darwin = {"toolchain": "go.mod", "os": "linux-amd64"}, {"toolchain": "go.mod", "os": "darwin-arm64"}
        rep, rep_darwin = _good_report(cases_hash), _good_report(cases_hash, os_="darwin-arm64")

        enroll([linux, darwin])
        workflow(go_linux, go_darwin)
        expect("every leg reported and succeeded", cli(ok, reports=reports_dir_with(rep, rep_darwin)), 0,
               "v1-abi-parity: ok: 1 enrolled binding(s), all 2 legs of the matrix pass")

        # JOB RESULT: every report passes, and only the job's result differs.
        # The workflow's own value for a canceled job, spelled as GitHub does.
        gh_canceled = "cancel" + "led"
        clean = reports_dir_with(rep, rep_darwin)
        for value, shown in (("failure", "failure"), (gh_canceled, gh_canceled), ("skipped", "skipped"),
                             ("", "(empty)"), ("Success", "Success"), ("successful", "successful")):
            expect(f"every report passes, job result {value!r}", cli(f"{job}={value}", reports=clean), 1,
                   f"v1-abi-parity: {job}: job result is {shown}, not success", problems=1)
        expect("every report passes, no job result", cli(reports=clean), 1,
               f"v1-abi-parity: {job}: job result is (not given), not success", problems=1)
        expect("an unknown job", cli(ok, "v1-abi-other=success", reports=clean), 2, "not one of")
        expect("a repeated job", cli(f"{job}=failure", ok, reports=clean), 2, "is given twice")
        expect("no NAME=RESULT", cli(job, reports=clean), 2, "is not NAME=RESULT")

        # A report nothing can be read from is refused by its file's name, and
        # the job result is said first, whatever a report holds.
        said = f"v1-abi-parity: {job}: job result is failure, not success"
        for what, body, text in (
            ("malformed", '{"binding": "go", ', "UNREADABLE: bad.json"),
            ("a list", "[1, 2]", "UNREADABLE: bad.json: not a JSON object"),
            ("a binding that is no string", '{"binding": ["go"]}', "UNREADABLE: bad.json: `binding` is not a string"),
            ("off its schema", '{"binding": "go"}', "bad.json: "),
            ("nested too deeply to read", "[" * 200000, "UNREADABLE: bad.json: RecursionError"),
        ):
            d = reports_dir_with(rep, rep_darwin)
            (d / "bad.json").write_text(body, encoding="utf-8")
            expect(f"a report {what} beside a failed job", cli(f"{job}=failure", reports=d), 1, said, text)
            got = cli(f"{job}=failure", reports=d)
            if not got[1].startswith(said):
                fails.append(f"a report {what}: the job result is not the first thing said: {got[1]!r}")
            expect(f"a report {what}, the job a success", cli(ok, reports=d), 1, text)
        # An extra report nobody can be held to, beside every report the legs
        # owe: refused by its file's name, and it is the only problem.
        for what, extra_report, text in (
            ("no binding", {k: v for k, v in rep.items() if k != "binding"}, "`binding` is missing"),
            ("an unknown binding", {**rep, "binding": "perl"}, "`binding` is 'perl'"),
        ):
            expect(f"an extra report with {what}", cli(ok, reports=reports_dir_with(rep, rep_darwin, extra_report)), 1,
                   f"UNKNOWN-BINDING: r2.json: {text}, not one of", problems=1)
        workflow("- binding: python")
        expect("a matrix this gate cannot read, beside a failed job", cli(f"{job}=failure", reports=clean), 1, said,
               "does not read")
        workflow(go_linux, go_darwin)

        # An enrollment file the gate cannot read is refused by its name, after
        # the job result.
        for what, body in (
            ("not JSON", '{"required_legs": ['),
            ("empty", ""),
            ("a list", "[]"),
            ("without required_legs", "{}"),
            ("with required_legs that is no list", '{"required_legs": {}}'),
            ("with a leg that has no os", '{"required_legs": [{"toolchain": "go.mod"}]}'),
            ("with a leg that is no object", '{"required_legs": ["go.mod"]}'),
            ("with a good leg and one that is no object",
             '{"required_legs": [{"toolchain": "go.mod", "os": "linux-amd64"}, "go.mod"]}'),
            ("nested too deeply to read", "[" * 200000),
        ):
            (root / ENROLLED_DIR / "go").write_text(body, encoding="utf-8")
            got = cli(f"{job}=failure", reports=clean)
            expect(f"an enrollment file {what}", got, 1, said, "v1-abi-parity: spec/abi-v1/enrolled/go: ")
            if "crashed" in got[1] or "Traceback" in got[1]:
                fails.append(f"an enrollment file {what}: a traceback, not a refusal: {got[1]!r}")
        enroll([linux, darwin])

        # A successful job never stands in for a report: a leg of the matrix
        # that wrote none, no report at all, and a report with a failed case.
        gone = "MISSING: go go.mod darwin-arm64: no report found for a required leg"
        expect("a leg with no report", cli(ok, reports=reports_dir_with(rep)), 1, gone, problems=1)
        expect("no reports directory", cli(ok, reports=None), 1, gone, problems=2)
        failed = _good_report(cases_hash)
        failed["results"][0]["pass"] = False
        expect("a failed case", cli(ok, reports=reports_dir_with(failed, rep_darwin)), 1,
               "FAILED: go go.mod linux-amd64", problems=1)

        # THE MATRIX against the enrollment. The matrix decides which legs are
        # expected, so a leg the enrollment does not name is MISSING as well.
        enroll([linux])
        expect("a matrix leg the enrollment does not name", cli(ok, reports=reports_dir_with(rep, rep_darwin)), 1,
               "LEGS-DIFFER: go go.mod darwin-arm64: in the matrix", problems=1)
        expect("the same leg, with no report either", cli(ok, reports=reports_dir_with(rep)), 1,
               "LEGS-DIFFER: go go.mod darwin-arm64: in the matrix", gone, problems=2)
        workflow(go_linux)
        enroll([linux, darwin])
        expect("an enrolled leg the matrix does not run", cli(ok, reports=reports_dir_with(rep, rep_darwin)), 1,
               "LEGS-DIFFER: go go.mod darwin-arm64: in spec/abi-v1/enrolled/go, not in the matrix", problems=1)
        enroll([linux])
        workflow(go_linux, py_linux)
        expect("a binding the matrix runs, not enrolled", cli(ok, reports=reports_dir_with(rep)), 1,
               "LEGS-DIFFER: python: the matrix", "runs 1 leg(s), but python is not enrolled", problems=1)
        workflow(py_linux)
        expect("an enrolled binding the matrix does not run", cli(ok, reports=reports_dir_with(rep)), 1,
               "LEGS-DIFFER: go: spec/abi-v1/enrolled/go enrolls it, but the matrix")
        # ts and rust are compared both ways, as go and python are.
        for b, toolchain in (("ts", "node-24"), ("rust", "stable")):
            line = f"- {{binding: {b}, toolchain: {toolchain}, os: linux-amd64, runner: ubuntu-latest}}"
            enroll([linux])
            workflow(go_linux, line)
            expect(f"a {b} leg the matrix runs, {b} not enrolled", cli(ok, reports=reports_dir_with(rep)), 1,
                   f"LEGS-DIFFER: {b}: the matrix", f"but {b} is not enrolled", problems=1)
            _write(root / ENROLLED_DIR / b, {"required_legs": [{"toolchain": toolchain, "os": "linux-amd64"}]})
            workflow(go_linux)
            expect(f"{b} enrolled, no leg of it in the matrix", cli(ok, reports=reports_dir_with(rep)), 1,
                   f"LEGS-DIFFER: {b}: spec/abi-v1/enrolled/{b} enrolls it, but the matrix")
            (root / ENROLLED_DIR / b).unlink()
        # Two reports of one leg are both judged.
        enroll([linux])
        workflow(go_linux)
        second = _good_report(cases_hash)
        second["results"][0]["pass"] = False
        expect("two reports of one leg, the second one red", cli(ok, reports=reports_dir_with(rep, second)), 1,
               "FAILED: go go.mod linux-amd64", problems=1)

        workflow(go_linux)
        (root / ENROLLED_DIR / "go").unlink()
        expect("nothing enrolled", cli(ok, reports=reports_dir_with()), 1,
               "LEGS-DIFFER: go: the matrix", "but go is not enrolled", problems=1)
        enroll([linux])

        # Every form of the matrix this gate does not read is refused.
        one = reports_dir_with(rep)
        for what, plant, text in (
            ("no leg", lambda: workflow(), "the matrix has no leg"),
            ("a leg twice", lambda: workflow(go_linux, go_linux), "is there twice"),
            ("an unknown binding", lambda: workflow(go_linux, go_linux.replace("go,", "perl,", 1)), "a leg of 'perl'"),
            ("a bare number", lambda: workflow(go_linux, py_linux.replace('"', "")), "does not read"),
            ("a block-style leg", lambda: workflow(go_linux, "- binding: python"), "does not read"),
            ("an exclude", lambda: workflow(go_linux, "exclude: []"), "does not read"),
            ("text after a leg", lambda: workflow(go_linux + " and more"), "does not read"),
            ("a second brace after a leg", lambda: workflow(go_linux + "}"), "does not read"),
            ("a second matrix", lambda: workflow(
                go_linux, go_darwin, matrix=f"        include:\n          {go_linux}\n      matrix:\n"),
             "`matrix:` found 2 times"),
            ("continue-on-error in a step", lambda: workflow(go_linux, step="        continue-on-error: true\n"),
             "names continue-on-error"),
            ("another matrix key", lambda: workflow(go_linux, matrix="        os: [linux-amd64]\n"),
             "does not start with `include:`"),
            ("continue-on-error", lambda: workflow(go_linux, job="    continue-on-error: true\n"), "names continue-on-error"),
            ("no such job", lambda: (root / WORKFLOW).write_text("jobs:\n"), "found 0 times, not once"),
            ("no workflow file", lambda: (root / WORKFLOW).unlink(), "No such file"),
        ):
            plant()
            expect(f"the matrix: {what}", cli(ok, reports=one), 1, text)
        workflow(go_linux)
        expect("the matrix, readable again", cli(ok, reports=one), 0, "all 1 legs of the matrix pass")

        # MAJORS. go speaks ABI v2: its enrollment, cases and reports are v2's.
        v2_cases = _fake_cases()
        v2_cases["cases"].append({"id": "c.v2", "kind": "echo", "fn": "chs_c", "args": [], "expect": {"status": "CHS_OK"}})
        _write(root / cases_path(2), v2_cases)
        v2_hash = compute_cases_hash(v2_cases)
        _write(root / bmajors.MAP, {"go": 2, "python": 1, "ts": 1, "rust": 1})
        # go still enrolled under abi-v1 while the map says 2: refused.
        expect("go enrolled under spec/abi-v1/enrolled with the map at go:2", cli(ok, reports=reports_dir_with(rep)), 1,
               "ENROLLED-ELSEWHERE: go")
        (root / ENROLLED_DIR / "go").unlink()
        _write(root / enrolled_dir(2) / "go", {"required_legs": [linux]})
        v2_report = _good_report(v2_hash)
        v2_report["results"].append({"id": "c.v2", "pass": True})
        expect("a clean go report against the ABI v2 cases, go at ABI v2", cli(ok, reports=reports_dir_with(v2_report)), 0,
               "ABI v2: go against 3 cases")
        # A go report run against ABI v1's cases (a job that tested v1 after
        # go converted) is STALE against v2's.
        expect("a go report against ABI v1's cases, go at ABI v2", cli(ok, reports=reports_dir_with(rep)), 1,
               "STALE: go go.mod linux-amd64", problems=1)
        _write(root / bmajors.MAP, {"go": 2, "python": 1, "ts": 1})
        expect("a map missing a binding", cli(ok, reports=reports_dir_with(v2_report)), 1, "missing binding 'rust'")

    for f in fails:
        print(f"parity.py --selftest: FAIL {f}", file=sys.stderr)
    if fails:
        return 1
    print(
        "parity.py --selftest: ok: a clean report passes, and MISSING/FAILED/EXTRA/"
        "STALE each refuse, and per-os cases are expected only on their own leg (omitted = ok, absent match = MISSING, present mismatch = EXTRA); "
        "reports that all pass are refused on a v1-abi-conformance job result of failure, canceled, skipped, empty or not given, "
        "and an unknown, repeated or malformed --job-result is a usage error; "
        "the expected legs are the workflow's matrix, a leg only the matrix or only the enrollment names is refused, "
        "and so are a binding that is not enrolled and a matrix this gate cannot read; "
        "and per major: go at ABI v2 is held to v2's cases and enrollment, a v1 report or a stale v1 enrollment is refused, and a map missing a binding is refused"
    )
    return 0


def main(argv: list[str], root: Path = ROOT) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reports-dir", type=Path, default=None, help="directory of per-leg report JSON files")
    ap.add_argument("--job-result", action="append", default=[], metavar="NAME=RESULT",
                    help="a job's own result (needs.<job>.result); required for v1-abi-conformance")
    ap.add_argument("--selftest", action="store_true", help="prove each refusal fires, on a fabricated tree")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    try:
        job_results = parse_job_results(args.job_result)
    except ValueError as e:
        print(f"parity.py: {e}", file=sys.stderr)
        return 2
    return run(root, args.reports_dir, job_results)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
