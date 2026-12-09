#!/usr/bin/env python3
r"""scripts/fetch-v1/parity.py — the v1 fetch layer's merge gate (plan
§3.3, docs/guides/fetch-v1.md §10): every ENROLLED binding passes every
conformance case of both corpora (tests/fixtures/fetch-v1 and
tests/fixtures/fetch-v2), on every toolchain leg, with the registry transport
covered by the v1-network job, and every leg's runner command exited 0.
Python stdlib only.

    scripts/fetch-v1/parity.py --selftest
        proves this script's own failure modes on fabricated report and
        exit-status fixtures in a temporary directory — never files under
        tests/fixtures/ — the same discipline every other --selftest in this
        repository follows: each refusal below is planted on its own, on a
        copy of one all-green set, and must draw its own message and nothing
        else; the all-green set itself passes; and the real command line (the
        arguments the `v1-parity` job passes) is run as a subprocess on the
        green set and on a failing plant, whose last line is the verdict.

    scripts/fetch-v1/parity.py --reports-dir <dir> [--cases <path>]
                                [--v2-cases <path>] [--enrolled-dir <path>]
                                [--base-ref <ref>]
                                --job-result v1-conformance=<result>
                                --job-result v1-network=<result>
        the real check, run by the `v1-parity` job: <dir> holds every file
        the v1-conformance legs and the v1-network job uploaded (LEGS below).
        Each --job-result is the job's own `needs.<job>.result` as the
        workflow reports it; both are required, and anything but `success`
        (failure, canceled, skipped, or no option at all) is refused by the
        job's name. That is what catches a matrix leg TOOLCHAINS does not list
        that failed before it uploaded anything, and a re-run that would
        otherwise read an earlier attempt's artifacts.

    scripts/fetch-v1/parity.py --write-status <path> --job <job>
                                --binding <binding> --toolchain <toolchain>
                                --exit-code <n>
        writes one leg's exit-status record. Each leg runs it once its runner
        command has finished, with that command's real exit status.

ENROLLMENT. spec/fetch-v1/enrolled/{go,python,ts,rust} — one empty marker
file per binding, added by that binding's own lane (plan §3.3). The check
refuses unless all four are enrolled: a partial or empty set would judge less
than the whole, and an empty one would pass having judged nothing.

LEGS. A leg is one place a binding's runner command runs: each
v1-conformance matrix leg (binding, toolchain: TOOLCHAINS below mirrors
.github/workflows/v1.yml's `v1-conformance` matrix EXACTLY; no single file is
the source of truth for both, so a leg one of them names and the other does
not is refused, never skipped), and, per binding, the v1-network job's run of
that binding's runner (toolchain: the sentinel "registry"). Every leg of an
enrolled binding uploads, by these names:

    report-<binding>-<toolchain>.json     the fetch-v1 report (CHTYPES_V1_REPORT;
                                          in v1-network, its registry rows only)
    v2-report-<binding>-<toolchain>.json  the fetch-v2 report (CHTYPES_V2_REPORT;
                                          v1-conformance legs only)
    status-<binding>-<toolchain>.json     the exit-status record:
        {"schema": 1, "job": <job>, "binding": <binding>,
         "toolchain": <toolchain>, "exit": <the runner command's exit status>}

A report says what its rows were. The exit-status record says whether
everything the leg's command ran passed: both corpora, the runner's own
planted-guard tests, and any other test in that command, including the ones
that run after the report is written. Both are required.

WHAT "PASS" MEANS, for every enrolled binding:

  1. every leg of that binding (LEGS above) has an exit-status record that
     reads as JSON with exactly the keys above, names that same leg, and
     says exit 0. A leg with no record but some other file never finished
     its command; a leg with no file at all crashed, was canceled or never
     ran. Each is refused by the leg's name;
  2. a fetch-v1 report exists for EVERY toolchain leg TOOLCHAINS lists for
     that binding, and a fetch-v2 report too;
  3. every one of those reports' `cases_sha256` equals the sha256 of its
     corpus's cases.json as this run was given it (a STALE report — built
     against an older case table — never counts, even if every result in it
     says "pass");
  4. every (case, transport) pair in each corpus whose transport is "file"
     or "http" is present exactly once, with verdict "pass", in EACH of that
     binding's toolchain-leg reports for that corpus (one leg's row never
     stands in for another's), with no extras (a toolchain-leg report is
     never expected to attempt the "registry" transport, so one is never an
     "extra" relative to those reports alone — see point 5);
  5. every fetch-v1 (case, transport="registry") pair is present, with
     verdict "pass", in some report for that binding whose toolchain is
     exactly "registry" (the v1-network job's own report). The fetch-v2
     registry pairs are run by no leg (v1-network serves the fetch-v1 trees
     only); this script names how many there are, and judges none of them;
  6. no file in the reports directory is one no leg writes;
  7. a toolchain leg's report carries no "registry" row (only the v1-network
     leg's report may), in either corpus;
  8. both jobs' own results are `success` (--job-result above).

The base ref must be readable (a missing base FAILS, it is never skipped). The enrolled set may only grow between any two runs this script is told
to compare (`--base-ref`, default "origin/main"): a binding disappearing
from spec/fetch-v1/enrolled/ is refused outright, never silently treated
as "that binding opted out".

The last line of a check is its verdict: `v1-parity: pass (...)` or
`v1-parity: FAIL (...)`, and the exit status says the same. An unexpected
error prints `v1-parity: FAIL (internal error: <type>: <message>)` as that
last line and exits 1; the step summary is written before the verdict line is
printed, so a failed summary write turns the verdict into a FAIL too.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CASES = ROOT / "tests" / "fixtures" / "fetch-v1" / "cases.json"
DEFAULT_V2_CASES = ROOT / "tests" / "fixtures" / "fetch-v2" / "cases.json"
DEFAULT_ENROLLED_DIR = ROOT / "spec" / "fetch-v1" / "enrolled"
BINDINGS = ("go", "python", "ts", "rust")

# Mirrors .github/workflows/v1.yml's `v1-conformance` matrix. Keep in sync
# by hand; a leg named on one side only is refused (see LEGS above).
TOOLCHAINS: dict[str, tuple[str, ...]] = {
    "go": ("go1.27.x",),
    "python": ("3.11", "3.13", "3.14"),
    "ts": ("node22.21.0", "node24"),
    "rust": ("1.87", "stable"),  # PM's MSRV ruling (v1.yml's own comment); was 1.85
}
NETWORK_TOOLCHAIN = "registry"

# The two jobs whose legs run a runner command, by their v1.yml job ids.
CONFORMANCE_JOB = "v1-conformance"
NETWORK_JOB = "v1-network"
REQUIRED_JOBS = (CONFORMANCE_JOB, NETWORK_JOB)
STATUS_SCHEMA = 1
STATUS_KEYS = ("schema", "job", "binding", "toolchain", "exit")

V1_CORPUS = "fetch-v1"
V2_CORPUS = "fetch-v2"


@dataclass(frozen=True)
class Leg:
    """One place a binding's runner command runs, and the files it uploads."""

    job: str
    binding: str
    toolchain: str

    @property
    def name(self) -> str:
        return f"{self.job} ({self.binding} {self.toolchain})"

    @property
    def report(self) -> str:
        return f"report-{self.binding}-{self.toolchain}.json"

    @property
    def v2_report(self) -> str | None:
        # v1-network runs the fetch-v1 corpus only.
        return f"v2-report-{self.binding}-{self.toolchain}.json" if self.job == CONFORMANCE_JOB else None

    @property
    def status(self) -> str:
        return f"status-{self.binding}-{self.toolchain}.json"

    def files(self) -> tuple[str, ...]:
        return tuple(f for f in (self.report, self.v2_report, self.status) if f)


def legs_of(binding: str) -> list[Leg]:
    legs = [Leg(CONFORMANCE_JOB, binding, tc) for tc in TOOLCHAINS[binding]]
    legs.append(Leg(NETWORK_JOB, binding, NETWORK_TOOLCHAIN))
    return legs


def known_files() -> dict[str, Leg]:
    """Every file name some leg of some binding writes, and that leg."""
    out: dict[str, Leg] = {}
    for binding in BINDINGS:
        for leg in legs_of(binding):
            for f in leg.files():
                out[f] = leg
    return out


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_cases(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def enrolled_bindings(enrolled_dir: Path) -> set[str]:
    if not enrolled_dir.is_dir():
        return set()
    return {p.name for p in enrolled_dir.iterdir() if p.is_file() and p.name in BINDINGS}


def enrolled_at_ref(ref: str) -> set[str] | None:
    """Returns the enrolled set spec/fetch-v1/enrolled/ held at ref, or None
    if the REF ITSELF cannot be read (no git, no such ref, a shallow checkout
    that never fetched it). `run` treats None as a FAILURE: a gate that skips
    its own shrink check when the base is missing never ran (measured on the
    first integration pull request, where the check printed "skipped" because
    the job's checkout carried no origin/v1). A ref that exists but holds no
    enrolled directory (git does not track an empty one) is the empty set."""
    try:
        ok = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True, text=True, timeout=30,
        )
        if ok.returncode != 0:
            return None
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-tree", "--name-only", f"{ref}:spec/fetch-v1/enrolled"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return set()
    return {line.strip() for line in out.stdout.splitlines() if line.strip() in BINDINGS}


# ------------------------------------------------------------ exit statuses


def status_record(job: str, binding: str, toolchain: str, exit_code: int) -> dict[str, Any]:
    return {"schema": STATUS_SCHEMA, "job": job, "binding": binding, "toolchain": toolchain, "exit": exit_code}


def write_status(dest: Path, job: str, binding: str, toolchain: str, exit_code: int) -> None:
    """Writes one leg's exit-status record. It records; it judges nothing:
    a toolchain TOOLCHAINS does not list is still written, and the check
    refuses it by name."""
    if job not in (CONFORMANCE_JOB, NETWORK_JOB):
        raise ValueError(f"--job {job!r} is not {CONFORMANCE_JOB!r} or {NETWORK_JOB!r}")
    if binding not in BINDINGS:
        raise ValueError(f"--binding {binding!r} is not one of {list(BINDINGS)}")
    if not toolchain or "/" in toolchain:
        raise ValueError(f"--toolchain {toolchain!r} is empty or holds a '/'")
    dest.write_text(json.dumps(status_record(job, binding, toolchain, exit_code)) + "\n", encoding="utf-8")


def read_status(src: Path) -> tuple[dict[str, Any] | None, str | None]:
    """The record, or None and why it cannot be read as one."""
    try:
        raw = src.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return None, f"cannot be read ({e})"
    try:
        rec = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, f"not JSON ({e})"
    if not isinstance(rec, dict):
        return None, f"not a JSON object (a {type(rec).__name__})"
    if sorted(rec) != sorted(STATUS_KEYS):
        return None, f"keys {sorted(rec)}, want exactly {sorted(STATUS_KEYS)}"
    if rec["schema"] != STATUS_SCHEMA:
        return None, f"schema {rec['schema']!r}, want {STATUS_SCHEMA}"
    for key in ("job", "binding", "toolchain"):
        if not isinstance(rec[key], str):
            return None, f"{key} {rec[key]!r} is not a string"
    if type(rec["exit"]) is not int:  # a bool is an int to isinstance
        return None, f"exit {rec['exit']!r} is not an integer"
    return rec, None


def check_legs(enrolled: set[str], reports_dir: Path) -> tuple[list[str], list[str]]:
    """Every leg of every enrolled binding: its exit-status record, read by
    the leg's own file name. Also refuses any file no leg writes. Returns
    (lines, problems)."""
    lines: list[str] = []
    problems: list[str] = []
    present = sorted(p.name for p in reports_dir.iterdir()) if reports_dir.is_dir() else []
    present_set = set(present)
    known = known_files()

    for name in present:
        leg = known.get(name)
        if leg is None:
            problems.append(f"unexpected file {name!r}: no leg writes it (TOOLCHAINS in "
                            "scripts/fetch-v1/parity.py and v1.yml's v1-conformance matrix must name the same legs)")
        elif leg.binding not in enrolled:
            lines.append(f"{name}: {leg.binding} is not enrolled; not judged")

    for binding in sorted(enrolled):
        for leg in legs_of(binding):
            if leg.status not in present_set:
                if not any(f in present_set for f in leg.files()):
                    problems.append(f"{leg.name}: wrote nothing: no report and no exit-status record "
                                    "(the leg failed before its runner command finished, was canceled, or never ran)")
                else:
                    problems.append(f"{leg.name}: no exit-status record ({leg.status}): its runner command "
                                    "never finished, so its report cannot stand for it")
                continue
            rec, err = read_status(reports_dir / leg.status)
            if rec is None:
                problems.append(f"{leg.name}: unreadable exit-status record {leg.status}: {err}")
                continue
            if (rec["job"], rec["binding"], rec["toolchain"]) != (leg.job, leg.binding, leg.toolchain):
                problems.append(f"{leg.name}: exit-status record {leg.status} names another leg, "
                                f"{rec['job']} ({rec['binding']} {rec['toolchain']})")
                continue
            if rec["exit"] != 0:
                problems.append(f"{leg.name}: the runner command exited {rec['exit']}: something it ran failed "
                                "(a corpus, a planted-guard test or another test in that command), "
                                "whatever its report rows say")
                continue
            lines.append(f"{leg.name}: exit 0")
    return lines, problems


def check_job_results(job_results: dict[str, str] | None) -> tuple[list[str], list[str]]:
    """Each required job's own result, as the workflow reports it. Returns
    (lines, problems)."""
    lines: list[str] = []
    problems: list[str] = []
    given = job_results or {}
    for name in REQUIRED_JOBS:
        result = given.get(name)
        if result == "success":
            lines.append(f"{name}: job result success")
        else:
            problems.append(f"{name}: job result is {result if result is not None else '(not given)'}, "
                            "not success (a leg failed, was canceled or did not run)")
    return lines, problems


# ------------------------------------------------------------------ reports


def load_reports(reports_dir: Path, pattern: str) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    if not reports_dir.is_dir():
        return reports
    for p in sorted(reports_dir.glob(pattern)):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            reports.append({"_parse_error": f"{p.name}: {e}"})
            continue
        if not isinstance(doc, dict):
            reports.append({"_parse_error": f"{p.name}: not a JSON object"})
            continue
        reports.append(doc)
    return reports


def case_transport_pairs(cases_doc: dict[str, Any]) -> set[tuple[str, str]]:
    return {(c["id"], t) for c in cases_doc["cases"] for t in c["transports"]}


def check_binding(
    binding: str,
    reports: list[dict[str, Any]],
    cases_sha256: str,
    required_pairs: set[tuple[str, str]],
    corpus: str = V1_CORPUS,
) -> list[str]:
    # The fetch-v1 messages keep their original wording; the fetch-v2 ones
    # name their corpus first.
    tag = binding if corpus == V1_CORPUS else f"{corpus} {binding}"
    of_cases = "cases.json" if corpus == V1_CORPUS else f"{corpus} cases.json"
    problems: list[str] = []
    own_reports = [r for r in reports if r.get("binding") == binding and "_parse_error" not in r]

    non_registry_required = {(cid, t) for cid, t in required_pairs if t != "registry"}
    registry_required = {(cid, t) for cid, t in required_pairs if t == "registry"}

    # Each toolchain leg's report is judged on its own: one leg's row never
    # stands in for another leg's missing one.
    for toolchain in TOOLCHAINS[binding]:
        matching = [r for r in own_reports if r.get("toolchain") == toolchain]
        if not matching:
            problems.append(f"{tag}: missing report for toolchain {toolchain!r}")
            continue
        if len(matching) > 1:
            problems.append(f"{tag}/{toolchain}: {len(matching)} reports name this leg, want one")
        for r in matching:
            if r.get("cases_sha256") != cases_sha256:
                problems.append(
                    f"{tag}/{toolchain}: cases_sha256 {r.get('cases_sha256')!r} does not match the head's "
                    f"{of_cases} ({cases_sha256!r}) — stale report"
                )
            problems += _check_pairs(f"{tag}/{toolchain}", [r], non_registry_required, allow_registry=False)

    if corpus != V1_CORPUS:
        return problems  # no leg runs the fetch-v2 registry pairs (see point 5 above); a registry row is refused above

    network_reports = [r for r in own_reports if r.get("toolchain") == NETWORK_TOOLCHAIN]
    if registry_required and not network_reports:
        problems.append(f"{binding}: registry-transport cases are required but no report with toolchain "
                         f"{NETWORK_TOOLCHAIN!r} (the v1-network job) was found")
    else:
        for r in network_reports:
            if r.get("cases_sha256") != cases_sha256:
                problems.append(
                    f"{binding}/{NETWORK_TOOLCHAIN}: cases_sha256 {r.get('cases_sha256')!r} does not match the "
                    f"head's cases.json — stale report"
                )
        problems += _check_pairs(f"{binding} (registry)", network_reports, registry_required, allow_registry=True)

    return problems


def _check_pairs(label: str, reports: list[dict[str, Any]], required: set[tuple[str, str]], allow_registry: bool) -> list[str]:
    problems: list[str] = []
    seen: dict[tuple[str, str], list[str]] = {}
    for r in reports:
        for result in r.get("results", []):
            pair = (result.get("id"), result.get("transport"))
            seen.setdefault(pair, []).append(result.get("verdict", "?"))

    missing = sorted(p for p in required if p not in seen)
    for p in missing:
        problems.append(f"{label}: missing result for case {p[0]!r} transport {p[1]!r}")

    for pair, verdicts in seen.items():
        if pair not in required:
            if not allow_registry and pair[1] == "registry":
                problems.append(f"{label}: registry-transport row in a toolchain leg's report (only the "
                                f"v1-network leg's report may carry one): case {pair[0]!r}")
                continue
            problems.append(f"{label}: extra result not in cases.json: case {pair[0]!r} transport {pair[1]!r}")
            continue
        if len(reports) == 1 and len(verdicts) > 1:
            problems.append(f"{label}: duplicated result: case {pair[0]!r} transport {pair[1]!r} "
                            f"has {len(verdicts)} rows {verdicts}, want one")
        elif any(v != "pass" for v in verdicts):
            problems.append(f"{label}: case {pair[0]!r} transport {pair[1]!r} did not pass: {verdicts}")

    return problems


# -------------------------------------------------------------------- check


def evaluate(
    cases_path: Path,
    enrolled_dir: Path,
    reports_dir: Path,
    base_ref: str | None,
    v2_cases_path: Path = DEFAULT_V2_CASES,
    job_results: dict[str, str] | None = None,
) -> tuple[int, str, list[str]]:
    """(exit code, printed output, every problem found)."""
    lines: list[str] = []
    cases_doc = load_cases(cases_path)
    cases_sha256 = sha256_of(cases_path)
    required_pairs = case_transport_pairs(cases_doc)
    v2_cases_doc = load_cases(v2_cases_path)
    v2_cases_sha256 = sha256_of(v2_cases_path)
    v2_required_pairs = case_transport_pairs(v2_cases_doc)
    v2_registry_pairs = sorted(p for p in v2_required_pairs if p[1] == "registry")

    enrolled = enrolled_bindings(enrolled_dir)
    lines.append(f"cases.json ({V1_CORPUS}): {len(cases_doc['cases'])} cases, sha256 {cases_sha256}")
    lines.append(f"cases.json ({V2_CORPUS}): {len(v2_cases_doc['cases'])} cases, sha256 {v2_cases_sha256}")
    lines.append(f"enrolled: {sorted(enrolled) if enrolled else '(none)'}")

    def refused(problem: str) -> tuple[int, str, list[str]]:
        return 1, "\n".join(lines + [f"FAIL: {problem}", f"v1-parity: FAIL (1 problem(s), each named above)"]), [problem]

    if base_ref:
        base_enrolled = enrolled_at_ref(base_ref)
        if base_enrolled is None:
            return refused(f"the enrolled-shrink check could not read {base_ref}; a base it cannot "
                           "read is a failure, never a skip (the job's checkout must fetch the base ref)")
        shrunk = base_enrolled - enrolled
        if shrunk:
            return refused(f"binding(s) {sorted(shrunk)} were enrolled at {base_ref} "
                           "and are not enrolled now — a binding may never be un-enrolled silently")
        lines.append(f"enrolled-shrink check: {sorted(base_enrolled)} at {base_ref}, no shrink")

    if enrolled != set(BINDINGS):
        return refused(f"the enrolled set is {sorted(enrolled) if enrolled else '(none)'}, want every binding "
                       f"{sorted(BINDINGS)}: a partial or empty set judges less than the whole "
                       "(spec/fetch-v1/enrolled/<binding> is one marker file per binding)")

    all_problems: list[str] = []

    # 0. Each job's own result.
    lines.append("")
    lines.append("job results (the workflow's own account of each job):")
    job_lines, job_problems = check_job_results(job_results)
    lines += [f"  {line}" for line in job_lines]
    lines += [f"  FAIL: {p}" for p in job_problems]
    all_problems += job_problems

    # 1. Every leg's exit-status record.
    lines.append("")
    lines.append("exit-status records (each leg's runner command, corpus and planted-guard tests together):")
    leg_lines, leg_problems = check_legs(enrolled, reports_dir)
    lines += [f"  {line}" for line in leg_lines]
    lines += [f"  FAIL: {p}" for p in leg_problems]
    all_problems += leg_problems

    # 2. The fetch-v1 rows.
    lines.append("")
    lines.append(f"{V1_CORPUS} reports:")
    reports = load_reports(reports_dir, "report-*.json")
    for r in reports:
        if "_parse_error" in r:
            problem = f"unreadable report: {r['_parse_error']}"
            lines.append(f"FAIL: {problem}")
            all_problems.append(problem)
    per_binding_pass: dict[str, bool] = {}
    for binding in sorted(enrolled):
        problems = check_binding(binding, reports, cases_sha256, required_pairs)
        per_binding_pass[binding] = not problems
        if problems:
            lines.append(f"{binding}: FAIL")
            lines += [f"  {p}" for p in problems]
        else:
            lines.append(f"{binding}: pass ({len(TOOLCHAINS[binding])} toolchain leg(s) "
                         f"+ registry: {'yes' if any(t == 'registry' for _, t in required_pairs) else 'n/a'})")
        all_problems += problems

    # 3. The fetch-v2 rows.
    lines.append("")
    lines.append(f"{V2_CORPUS} reports ({len(v2_registry_pairs)} registry-transport pair(s) are run by no leg "
                 "and not judged: v1-network serves the fetch-v1 trees only):")
    v2_reports = load_reports(reports_dir, "v2-report-*.json")
    for r in v2_reports:
        if "_parse_error" in r:
            problem = f"unreadable {V2_CORPUS} report: {r['_parse_error']}"
            lines.append(f"FAIL: {problem}")
            all_problems.append(problem)
    for binding in sorted(enrolled):
        problems = check_binding(binding, v2_reports, v2_cases_sha256, v2_required_pairs, corpus=V2_CORPUS)
        if problems:
            lines.append(f"{V2_CORPUS} {binding}: FAIL")
            lines += [f"  {p}" for p in problems]
        else:
            lines.append(f"{V2_CORPUS} {binding}: pass ({len(TOOLCHAINS[binding])} toolchain leg(s))")
        all_problems += problems

    lines.append(_summary_table(cases_doc, enrolled, per_binding_pass))
    if all_problems:
        lines.append(f"v1-parity: FAIL ({len(all_problems)} problem(s), each named above)")
        return 1, "\n".join(lines), all_problems
    n_legs = sum(len(legs_of(b)) for b in enrolled)
    # A green check must not read as covering pairs nothing ran: name them.
    not_run = ""
    if v2_registry_pairs:
        ids = ", ".join(cid for cid, _ in v2_registry_pairs)
        not_run = (f"; {len(v2_registry_pairs)} {V2_CORPUS} registry-transport pair(s) NOT RUN "
                   f"(no leg pushes the {V2_CORPUS} trees): {ids}")
    lines.append(f"v1-parity: pass ({len(enrolled)} enrolled binding(s), {n_legs} leg(s) exited 0, "
                 f"every {V1_CORPUS} and {V2_CORPUS} pair judged here passed{not_run})")
    return 0, "\n".join(lines), []


def run(cases_path: Path, enrolled_dir: Path, reports_dir: Path, base_ref: str | None,
        v2_cases_path: Path = DEFAULT_V2_CASES, job_results: dict[str, str] | None = None) -> tuple[int, str]:
    code, out, _ = evaluate(cases_path, enrolled_dir, reports_dir, base_ref, v2_cases_path, job_results)
    return code, out


def _summary_table(cases_doc: dict[str, Any], enrolled: set[str], per_binding_pass: dict[str, bool]) -> str:
    rows = ["", f"case x binding summary ({V1_CORPUS} only; one verdict per binding, repeated down its column; "
            f"the {V2_CORPUS} rows, exit statuses and job results are judged above):", f"{'case':<42}" + "".join(f"{b:>10}" for b in BINDINGS)]
    for c in cases_doc["cases"]:
        row = f"{c['id']:<42}"
        for b in BINDINGS:
            if b not in enrolled:
                row += f"{'-':>10}"
            else:
                row += f"{'ok' if per_binding_pass.get(b) else 'FAIL':>10}"
        rows.append(row)
    return "\n".join(rows)


# ----------------------------------------------------------------- selftest


def selftest() -> None:
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        cases_path = tmp / "cases.json"
        cases_doc = {
            "schema": 1,
            "source": {"generator_commit": "0" * 40, "go_sum_sha256": "0" * 64},
            "cases": [
                {"id": "a", "transports": ["file", "http"]},
                {"id": "b", "transports": ["file", "http", "registry"]},
            ],
        }
        cases_path.write_text(json.dumps(cases_doc))
        cases_sha = sha256_of(cases_path)
        # The fetch-v2 corpus: the same two cases (without b's registry
        # transport), one only it has ("r", as its revocation cases are), and
        # two multi-letter cases with a registry pair no leg runs, which the
        # fetch-v1 corpus does not have (so computing the NOT RUN list from
        # the wrong corpus names different ids).
        v2_cases_path = tmp / "v2-cases.json"
        v2_cases_doc = {
            "schema": 1,
            "source": {"generator_commit": "1" * 40, "go_sum_sha256": "1" * 64},
            "cases": [
                {"id": "a", "transports": ["file", "http"]},
                {"id": "b", "transports": ["file", "http"]},
                {"id": "r", "transports": ["file", "http"]},
                {"id": "reg-one", "transports": ["file", "http", "registry"]},
                {"id": "reg-two", "transports": ["file", "http", "registry"]},
            ],
        }
        v2_cases_path.write_text(json.dumps(v2_cases_doc))
        v2_sha = sha256_of(v2_cases_path)
        assert v2_sha != cases_sha, "the two fabricated corpora must differ, or a swapped report reads as current"

        enrolled_dir = tmp / "enrolled"
        enrolled_dir.mkdir()
        empty_enrolled = tmp / "enrolled-none"
        empty_enrolled.mkdir()
        three_enrolled = tmp / "enrolled-three"
        three_enrolled.mkdir()
        for b in ("go", "python", "ts"):
            (three_enrolled / b).touch()
        green_jobs = {CONFORMANCE_JOB: "success", NETWORK_JOB: "success"}

        def report(binding: str, toolchain: str, results, sha: str) -> dict[str, Any]:
            return {
                "schema": 1, "binding": binding, "toolchain": toolchain, "cases_sha256": sha,
                "results": [{"id": cid, "transport": t, "verdict": v, "detail": ""} for cid, t, v in results],
            }

        def rows(doc: dict[str, Any], *, registry: bool) -> list[tuple[str, str, str]]:
            return [(c["id"], t, "pass") for c in doc["cases"] for t in c["transports"] if (t == "registry") == registry]

        def cli_write_status(dest: Path, leg: Leg, exit_code: int) -> None:
            # The workflow's own command, so the reader is proven against
            # what the writer really writes, never a hand-built record.
            done = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--write-status", str(dest), "--job", leg.job,
                 "--binding", leg.binding, "--toolchain", leg.toolchain, "--exit-code", str(exit_code)],
                capture_output=True, text=True, timeout=60,
            )
            assert done.returncode == 0, f"--write-status failed ({done.returncode}): {done.stderr}"
            assert dest.is_file(), f"--write-status exited 0 and wrote no {dest}"

        def dump(d: Path, name: str, doc: Any) -> None:
            (d / name).write_text(json.dumps(doc))

        # The one all-green set every plant below starts from: every binding
        # enrolled, every one of their legs' files.
        for b in BINDINGS:
            (enrolled_dir / b).touch()
        all_legs = [leg for b in BINDINGS for leg in legs_of(b)]
        green = tmp / "green"
        green.mkdir()
        for leg in all_legs:
            if leg.job == CONFORMANCE_JOB:
                dump(green, leg.report, report(leg.binding, leg.toolchain, rows(cases_doc, registry=False), cases_sha))
                assert leg.v2_report
                dump(green, leg.v2_report,
                     report(leg.binding, leg.toolchain, rows(v2_cases_doc, registry=False), v2_sha))
            else:
                dump(green, leg.report, report(leg.binding, leg.toolchain, rows(cases_doc, registry=True), cases_sha))
            cli_write_status(green / leg.status, leg, 0)
        py_last = legs_of("python")[-2]  # the last of python's toolchain legs
        assert py_last.job == CONFORMANCE_JOB and py_last.toolchain == TOOLCHAINS["python"][-1], py_last
        conf_leg = legs_of("go")[0]
        net_leg = legs_of("go")[-1]
        assert conf_leg.job == CONFORMANCE_JOB and net_leg.job == NETWORK_JOB

        def snapshot(d: Path) -> dict[str, bytes]:
            return {p.name: p.read_bytes() for p in sorted(d.iterdir())}

        code, out, problems = evaluate(cases_path, enrolled_dir, green, None, v2_cases_path, green_jobs)
        assert code == 0 and not problems, f"the all-green set must pass:\n{out}"
        assert out.splitlines()[-1].startswith("v1-parity: pass ("), f"the last line is not the pass verdict:\n{out}"
        assert f"{conf_leg.name}: exit 0" in out and f"{net_leg.name}: exit 0" in out, out
        assert "v1-parity: pass (4 enrolled binding(s), 12 leg(s) exited 0" in out, out
        assert "2 registry-transport pair(s) are run by no leg" in out, out
        assert f"{CONFORMANCE_JOB}: job result success" in out and f"{NETWORK_JOB}: job result success" in out, out
        last = out.splitlines()[-1]
        assert last.endswith("; 2 fetch-v2 registry-transport pair(s) NOT RUN (no leg pushes the fetch-v2 trees): "
                             "reg-one, reg-two)"), (
            f"the pass line does not name the fetch-v2 registry pairs nothing ran:\n{last}")
        v1_registry_ids = {cid for cid, t in case_transport_pairs(cases_doc) if t == "registry"}
        assert not ({"reg-one", "reg-two"} & v1_registry_ids), "the fetch-v1 corpus must not hold the fetch-v2 ids"

        planted = 0

        def plant(name: str, mutate, must: list[str], allowed: list[str] | None = None,
                  jobs: dict[str, str] | None = None, enrolled_in: Path | None = None) -> None:
            """Copies the green set, applies one change, and requires the run
            to fail with every `must` message, and with no problem outside
            `allowed` (default: `must`): each refusal draws its own message."""
            nonlocal planted
            d = tmp / f"plant-{name}"
            shutil.copytree(green, d)
            mutate(d)
            if jobs is None and enrolled_in is None:
                assert snapshot(d) != snapshot(green), f"plant {name}: the plant did not happen (the set is unchanged)"
            code, out, problems = evaluate(cases_path, enrolled_in or enrolled_dir, d, None, v2_cases_path,
                                           green_jobs if jobs is None else jobs)
            assert code != 0, f"plant {name}: NOT CAUGHT, the run passed:\n{out}"
            assert out.splitlines()[-1].startswith("v1-parity: FAIL ("), f"plant {name}: no FAIL verdict line:\n{out}"
            for m in must:
                assert any(m in p for p in problems), f"plant {name}: no problem says {m!r}:\n{out}"
            for p in problems:
                assert any(a in p for a in (allowed or must)), f"plant {name}: an unrelated problem {p!r}:\n{out}"
            planted += 1

        def remove(*names: str):
            def mutate(d: Path) -> None:
                for n in names:
                    (d / n).unlink()
            return mutate

        def edit(name: str, change):
            def mutate(d: Path) -> None:
                doc = json.loads((d / name).read_text())
                change(doc)
                (d / name).write_text(json.dumps(doc))
            return mutate

        def set_verdict(cid: str, transport: str, verdict: str):
            def change(doc: dict[str, Any]) -> None:
                hit = [r for r in doc["results"] if (r["id"], r["transport"]) == (cid, transport)]
                assert len(hit) == 1, f"no single row for {cid} {transport}"
                hit[0]["verdict"] = verdict
            return change

        # --- the fetch-v1 rows (unchanged refusals) ---
        plant("v1-missing-report", remove(conf_leg.report),
              must=["go: missing report for toolchain 'go1.27.x'"],
              allowed=["go: missing report for toolchain 'go1.27.x'", "go/go1.27.x: missing result for case"])
        plant("v1-failed-case", edit(conf_leg.report, set_verdict("a", "file", "fail")),
              must=["go/go1.27.x: case 'a' transport 'file' did not pass: ['fail']"])
        plant("v1-extra-row", edit(conf_leg.report, lambda doc: doc["results"].append(
                  {"id": "nonexistent-case", "transport": "file", "verdict": "pass", "detail": ""})),
              must=["go/go1.27.x: extra result not in cases.json: case 'nonexistent-case' transport 'file'"])
        plant("v1-stale", edit(conf_leg.report, lambda doc: doc.update(cases_sha256="f" * 64)),
              must=["go/go1.27.x: cases_sha256 'ffff", "— stale report"])
        plant("v1-registry-failed", edit(net_leg.report, set_verdict("b", "registry", "fail")),
              must=["go (registry): case 'b' transport 'registry' did not pass: ['fail']"])
        # Each leg on its own: python's other two legs hold the pair this one
        # lost, and that never makes up for it.
        plant("v1-leg-lost-a-row", edit(py_last.report, lambda doc: doc.update(
                  results=[x for x in doc["results"] if (x["id"], x["transport"]) != ("a", "http")])),
              must=["python/3.14: missing result for case 'a' transport 'http'"])
        plant("v1-leg-duplicated-row", edit(py_last.report, lambda doc: doc["results"].append(dict(doc["results"][0]))),
              must=["python/3.14: duplicated result: case 'a' transport 'file' has 2 rows ['pass', 'pass'], want one"])
        # report-python-3.11.json holding a report that names 3.14.
        plant("v1-two-reports-one-leg", lambda d: (d / legs_of("python")[0].report).write_bytes(
                  (d / py_last.report).read_bytes()),
              must=["python: missing report for toolchain '3.11'", "python/3.14: 2 reports name this leg, want one"])
        plant("v2-leg-lost-a-row", edit(legs_of("python")[1].v2_report or "", lambda doc: doc.update(
                  results=[x for x in doc["results"] if (x["id"], x["transport"]) != ("r", "file")])),
              must=["fetch-v2 python/3.13: missing result for case 'r' transport 'file'"])
        plant("v1-unreadable-report", lambda d: (d / conf_leg.report).write_text("{not json"),
              must=["unreadable report: report-go-go1.27.x.json"],
              allowed=["unreadable report: report-go-go1.27.x.json", "go: missing report for toolchain 'go1.27.x'",
                       "go/go1.27.x: missing result for case"])

        # --- the exit-status records ---
        plant("status-missing", remove(conf_leg.status),
              must=["v1-conformance (go go1.27.x): no exit-status record (status-go-go1.27.x.json): "
                    "its runner command never finished"])
        plant("status-missing-network", remove(net_leg.status),
              must=["v1-network (go registry): no exit-status record (status-go-registry.json)"])
        plant("status-nonzero", lambda d: cli_write_status(d / conf_leg.status, conf_leg, 1),
              must=["v1-conformance (go go1.27.x): the runner command exited 1: something it ran failed"])
        plant("status-nonzero-network", lambda d: cli_write_status(d / net_leg.status, net_leg, 101),
              must=["v1-network (go registry): the runner command exited 101: something it ran failed"])
        plant("status-not-json", lambda d: (d / conf_leg.status).write_text("exit=0\n"),
              must=["v1-conformance (go go1.27.x): unreadable exit-status record status-go-go1.27.x.json: "
                    "not JSON"])
        plant("status-empty", lambda d: (d / conf_leg.status).write_text(""),
              must=["v1-conformance (go go1.27.x): unreadable exit-status record status-go-go1.27.x.json: "
                    "not JSON"])
        plant("status-exit-string", edit(conf_leg.status, lambda doc: doc.update(exit="0")),
              must=["v1-conformance (go go1.27.x): unreadable exit-status record status-go-go1.27.x.json: "
                    "exit '0' is not an integer"])
        plant("status-exit-bool", edit(conf_leg.status, lambda doc: doc.update(exit=False)),
              must=["unreadable exit-status record status-go-go1.27.x.json: exit False is not an integer"])
        plant("status-no-exit", edit(conf_leg.status, lambda doc: doc.pop("exit")),
              must=["unreadable exit-status record status-go-go1.27.x.json: keys ['binding', 'job', 'schema', 'toolchain'], want exactly"])
        plant("status-not-object", lambda d: (d / conf_leg.status).write_text("[0]"),
              must=["unreadable exit-status record status-go-go1.27.x.json: not a JSON object (a list)"])
        plant("status-wrong-leg", lambda d: cli_write_status(d / conf_leg.status, net_leg, 0),
              must=["v1-conformance (go go1.27.x): exit-status record status-go-go1.27.x.json names another leg, "
                    "v1-network (go registry)"])
        plant("status-wrong-toolchain",
              lambda d: cli_write_status(d / conf_leg.status, Leg(CONFORMANCE_JOB, "go", "go1.26.x"), 0),
              must=["v1-conformance (go go1.27.x): exit-status record status-go-go1.27.x.json names another leg, "
                    "v1-conformance (go go1.26.x)"])
        plant("leg-missing-entirely", remove(*conf_leg.files()),
              must=["v1-conformance (go go1.27.x): wrote nothing: no report and no exit-status record"],
              allowed=["v1-conformance (go go1.27.x): wrote nothing", "go: missing report for toolchain 'go1.27.x'",
                       "go/go1.27.x: missing result for case",
                       "fetch-v2 go: missing report for toolchain 'go1.27.x'",
                       "fetch-v2 go/go1.27.x: missing result for case"])
        plant("network-leg-missing-entirely", remove(*net_leg.files()),
              must=["v1-network (go registry): wrote nothing: no report and no exit-status record"],
              allowed=["v1-network (go registry): wrote nothing",
                       "go: registry-transport cases are required but no report"])
        plant("unexpected-leg-file",
              lambda d: cli_write_status(d / "status-go-go1.99.x.json", Leg(CONFORMANCE_JOB, "go", "go1.99.x"), 0),
              must=["unexpected file 'status-go-go1.99.x.json': no leg writes it"])
        plant("unexpected-other-file", lambda d: (d / "notes.txt").write_text("x"),
              must=["unexpected file 'notes.txt': no leg writes it"])

        # --- the fetch-v2 rows ---
        assert conf_leg.v2_report
        plant("v2-report-missing", remove(conf_leg.v2_report),
              must=["fetch-v2 go: missing report for toolchain 'go1.27.x'"],
              allowed=["fetch-v2 go: missing report for toolchain 'go1.27.x'",
                       "fetch-v2 go/go1.27.x: missing result for case"])
        plant("v2-row-failed", edit(conf_leg.v2_report, set_verdict("r", "http", "fail")),
              must=["fetch-v2 go/go1.27.x: case 'r' transport 'http' did not pass: ['fail']"])
        plant("v2-row-missing", edit(conf_leg.v2_report, lambda doc: doc.update(
                  results=[x for x in doc["results"] if (x["id"], x["transport"]) != ("r", "file")])),
              must=["fetch-v2 go/go1.27.x: missing result for case 'r' transport 'file'"])
        plant("v2-stale", edit(conf_leg.v2_report, lambda doc: doc.update(cases_sha256=cases_sha)),
              must=[f"fetch-v2 go/go1.27.x: cases_sha256 '{cases_sha}' does not match the head's fetch-v2 cases.json",
                    "— stale report"])
        plant("v2-unreadable-report", lambda d: (d / conf_leg.v2_report).write_text("[]"),
              must=["unreadable fetch-v2 report: v2-report-go-go1.27.x.json: not a JSON object"],
              allowed=["unreadable fetch-v2 report", "fetch-v2 go: missing report for toolchain 'go1.27.x'",
                       "fetch-v2 go/go1.27.x: missing result for case"])
        # A fetch-v1 report where the fetch-v2 one belongs is stale, never current.
        plant("v2-swapped-for-v1", lambda d: (d / conf_leg.v2_report).write_bytes((d / conf_leg.report).read_bytes()),
              must=["fetch-v2 go/go1.27.x: cases_sha256", "— stale report",
                    "fetch-v2 go/go1.27.x: missing result for case 'r'"],
              allowed=["fetch-v2 go/go1.27.x: cases_sha256", "fetch-v2 go/go1.27.x: missing result for case"])

        # --- registry rows only the v1-network leg may carry ---
        plant("v1-registry-row-in-toolchain-leg", edit(conf_leg.report, lambda doc: doc["results"].append(
                  {"id": "b", "transport": "registry", "verdict": "fail", "detail": ""})),
              must=["go/go1.27.x: registry-transport row in a toolchain leg's report"])
        plant("v2-registry-row-in-toolchain-leg", edit(conf_leg.v2_report, lambda doc: doc["results"].append(
                  {"id": "reg-one", "transport": "registry", "verdict": "fail", "detail": ""})),
              must=["fetch-v2 go/go1.27.x: registry-transport row in a toolchain leg's report"])

        # --- each job's own result ---
        not_success = "not success (a leg failed, was canceled or did not run)"
        # the workflow's own value for a canceled job, spelled as GitHub does
        gh_canceled = "cancel" + "led"
        plant("job-failure", lambda d: None, jobs={CONFORMANCE_JOB: "failure", NETWORK_JOB: "success"},
              must=[f"{CONFORMANCE_JOB}: job result is failure, {not_success}"])
        plant("job-canceled", lambda d: None, jobs={CONFORMANCE_JOB: "success", NETWORK_JOB: gh_canceled},
              must=[f"{NETWORK_JOB}: job result is {gh_canceled}, {not_success}"])
        plant("job-skipped", lambda d: None, jobs={CONFORMANCE_JOB: "skipped", NETWORK_JOB: "success"},
              must=[f"{CONFORMANCE_JOB}: job result is skipped, {not_success}"])
        plant("job-result-missing", lambda d: None, jobs={CONFORMANCE_JOB: "success"},
              must=[f"{NETWORK_JOB}: job result is (not given), {not_success}"])

        # --- the enrolled set must be every binding ---
        for name, edir, want in (("none-enrolled", empty_enrolled, "(none)"),
                                 ("three-enrolled", three_enrolled, "['go', 'python', 'ts']")):
            code, out, problems = evaluate(cases_path, edir, green, None, v2_cases_path, green_jobs)
            assert code != 0 and out.splitlines()[-1].startswith("v1-parity: FAIL ("), f"{name}: not refused:\n{out}"
            assert f"the enrolled set is {want}, want every binding ['go', 'python', 'rust', 'ts']" in out, f"{name}:\n{out}"
            assert len(problems) == 1, f"{name}: {problems}"
            planted += 1

        # --- the real command line, as the v1-parity job runs it ---
        def cli(reports: Path, env_extra: dict[str, str] | None = None, jobs: dict[str, str] | None = None):
            env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
            env.update(env_extra or {})
            cmd = [sys.executable, str(Path(__file__).resolve()), "--reports-dir", str(reports),
                   "--cases", str(cases_path), "--v2-cases", str(v2_cases_path), "--enrolled-dir", str(enrolled_dir),
                   "--base-ref", "HEAD"]
            for name, result in (green_jobs if jobs is None else jobs).items():
                cmd += ["--job-result", f"{name}={result}"]
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
            return done, (done.stdout.splitlines() or [""])[-1]

        done, last = cli(green)
        assert done.returncode == 0 and last.startswith("v1-parity: pass ("), \
            f"the real command line on the green set: rc {done.returncode}, last {last!r}\n{done.stdout}{done.stderr}"
        failing = tmp / "plant-status-nonzero"
        assert failing.is_dir(), f"the command-line check's failing plant {failing} is gone; it would fail for another reason"
        done, last = cli(failing)
        assert done.returncode == 1 and last.startswith("v1-parity: FAIL ("), \
            f"the real command line on a failing plant: rc {done.returncode}, last {last!r}\n{done.stdout}{done.stderr}"
        done, last = cli(green, jobs={CONFORMANCE_JOB: gh_canceled, NETWORK_JOB: "success"})
        assert done.returncode == 1 and last.startswith("v1-parity: FAIL ("), (done.returncode, last)
        # A repeated or unknown --job-result is refused before anything is judged.
        rep_cmd_jobs = [("--job-result", f"{CONFORMANCE_JOB}=failure"), ("--job-result", f"{CONFORMANCE_JOB}=success"),
                        ("--job-result", f"{NETWORK_JOB}=success")]
        cmd = [sys.executable, str(Path(__file__).resolve()), "--reports-dir", str(green), "--cases", str(cases_path),
               "--v2-cases", str(v2_cases_path), "--enrolled-dir", str(enrolled_dir), "--base-ref", "HEAD"]
        done = subprocess.run(cmd + [x for pair in rep_cmd_jobs for x in pair], capture_output=True, text=True, timeout=120)
        assert done.returncode == 2 and "is given twice" in done.stderr, ("repeated --job-result", done.returncode, done.stderr)
        done = subprocess.run(cmd + ["--job-result", f"{CONFORMANCE_JOB}=success", "--job-result", f"{NETWORK_JOB}=success",
                                     "--job-result", "v1-other=failure"], capture_output=True, text=True, timeout=120)
        assert done.returncode == 2 and "not one of" in done.stderr, ("unknown --job-result", done.returncode, done.stderr)
        # A record naming another leg with an unencodable character still ends in the verdict line.
        surr = tmp / "cli-surrogate"
        shutil.copytree(green, surr)
        rec_path = surr / conf_leg.status
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        rec["toolchain"] = "x\ud800"
        rec_path.write_text(json.dumps(rec), encoding="utf-8")
        done, last = cli(surr)
        assert done.returncode == 1 and last.startswith("v1-parity: FAIL ("), ("surrogate in a record", done.returncode, last, done.stderr[-400:])
        # an unexpected error still ends in a FAIL verdict line, and exit 1
        crash = tmp / "plant-crash"
        shutil.copytree(green, crash)
        edit(conf_leg.report, lambda doc: doc.update(results={"a": 1}))(crash)
        done, last = cli(crash)
        assert done.returncode == 1 and last.startswith("v1-parity: FAIL (internal error: AttributeError: "), \
            f"a crash must end in the internal-error verdict: rc {done.returncode}, last {last!r}\n{done.stdout}{done.stderr}"
        planted += 1
        # a step summary that cannot be written never leaves a pass line behind
        unwritable = tmp / "summary-is-a-directory"
        unwritable.mkdir()
        done, last = cli(green, {"GITHUB_STEP_SUMMARY": str(unwritable)})
        assert done.returncode == 1 and last.startswith("v1-parity: FAIL (internal error: "), \
            f"an unwritable summary must end in the internal-error verdict: rc {done.returncode}, last {last!r}"
        assert not any(line.startswith("v1-parity: pass") for line in done.stdout.splitlines()), done.stdout
        planted += 1
        written = tmp / "summary.md"
        done, last = cli(green, {"GITHUB_STEP_SUMMARY": str(written)})
        assert done.returncode == 0 and last.startswith("v1-parity: pass (") and last in written.read_text(), \
            "the step summary must hold the verdict the run printed"

        # --- the writer refuses what it cannot name ---
        done = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--write-status", str(tmp / "never.json"),
             "--job", "v1-somethingelse", "--binding", "go", "--toolchain", "go1.27.x", "--exit-code", "0"],
            capture_output=True, text=True, timeout=60,
        )
        assert done.returncode == 2 and "is not 'v1-conformance' or 'v1-network'" in done.stderr, \
            f"--write-status must refuse an unknown job: {done.returncode} {done.stderr!r}"
        assert not (tmp / "never.json").exists(), "--write-status refused and still wrote a record"

        # An enrolled binding with an EMPTY reports directory: every leg wrote nothing.
        code, out, problems = evaluate(cases_path, enrolled_dir, tmp / "reports-empty", None, v2_cases_path, green_jobs)
        assert code != 0, f"an enrolled binding with no files at all must fail:\n{out}"
        for leg in all_legs:
            assert f"{leg.name}: wrote nothing" in out, f"{leg.name} is not named as having written nothing:\n{out}"

        # a base ref that cannot be read FAILS, never skips.
        def unreadable_enrolled_at_ref(ref: str) -> set[str] | None:
            return None

        global enrolled_at_ref
        original = enrolled_at_ref
        enrolled_at_ref = unreadable_enrolled_at_ref  # type: ignore[assignment]
        try:
            code, out = run(cases_path, enrolled_dir, green, "no-such-ref", v2_cases_path, green_jobs)
            assert code != 0 and "could not read" in out and "never a skip" in out, \
                f"an unreadable base ref should fail:\n{out}"
        finally:
            enrolled_at_ref = original  # type: ignore[assignment]
        # the real function on a ref git does not have, and on one it does.
        assert enrolled_at_ref("refs/heads/no-such-branch-for-selftest") is None, "a missing ref must read as None"
        assert isinstance(enrolled_at_ref("HEAD"), set), "HEAD must read as a set, empty or not"

        # enrolled-shrink: base had every binding; now only "go", "python" and "ts".
        def fake_enrolled_at_ref(ref: str) -> set[str] | None:
            return set(BINDINGS)

        original = enrolled_at_ref
        enrolled_at_ref = fake_enrolled_at_ref  # type: ignore[assignment]
        try:
            code, out = run(cases_path, three_enrolled, green, "fake-ref", v2_cases_path, green_jobs)
            assert code != 0 and "never be un-enrolled" in out, f"a shrunk enrolled set should fail:\n{out}"
        finally:
            enrolled_at_ref = original  # type: ignore[assignment]

    print(f"parity.py --selftest: OK ({planted} planted refusals, each with its own message; "
          "the all-green set passes; the real command line ends in its verdict)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    ap.add_argument("--v2-cases", type=Path, default=DEFAULT_V2_CASES)
    ap.add_argument("--enrolled-dir", type=Path, default=DEFAULT_ENROLLED_DIR)
    ap.add_argument("--reports-dir", type=Path)
    ap.add_argument("--base-ref", default="origin/main")
    ap.add_argument("--no-base-ref", action="store_true", help="skip the enrolled-shrink check entirely")
    ap.add_argument("--write-status", type=Path, metavar="PATH",
                    help="write one leg's exit-status record to PATH (with --job, --binding, --toolchain, --exit-code)")
    ap.add_argument("--job-result", action="append", default=[], metavar="NAME=RESULT",
                    help="a job's own result (needs.<job>.result); required for v1-conformance and v1-network")
    ap.add_argument("--job")
    ap.add_argument("--binding")
    ap.add_argument("--toolchain")
    ap.add_argument("--exit-code", type=int)
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return 0

    if args.write_status:
        if args.job is None or args.binding is None or args.toolchain is None or args.exit_code is None:
            print("parity.py: --write-status needs --job, --binding, --toolchain and --exit-code", file=sys.stderr)
            return 2
        try:
            write_status(args.write_status, args.job, args.binding, args.toolchain, args.exit_code)
        except ValueError as e:
            print(f"parity.py: --write-status: {e}", file=sys.stderr)
            return 2
        leg = Leg(args.job, args.binding, args.toolchain)
        print(f"parity.py: {leg.name}: the runner command exited {args.exit_code}; recorded in {args.write_status}")
        return 0

    if not args.reports_dir:
        print("parity.py: --reports-dir is required (unless --selftest or --write-status)", file=sys.stderr)
        return 2

    job_results: dict[str, str] = {}
    for item in args.job_result:
        name, sep, result = item.partition("=")
        if not sep or not name:
            print(f"parity.py: --job-result {item!r} is not NAME=RESULT", file=sys.stderr)
            return 2
        if name not in REQUIRED_JOBS:
            print(f"parity.py: --job-result names {name!r}, not one of {list(REQUIRED_JOBS)}", file=sys.stderr)
            return 2
        if name in job_results:
            print(f"parity.py: --job-result {name!r} is given twice; a later one must not replace the first",
                  file=sys.stderr)
            return 2
        job_results[name] = result

    # The last line printed is always the verdict: the evaluation and the
    # summary write are both inside the guard, and the summary is written
    # before the verdict line is printed.
    try:
        code, out = run(args.cases, args.enrolled_dir, args.reports_dir,
                        None if args.no_base_ref else args.base_ref, args.v2_cases, job_results)
    except Exception as e:  # noqa: BLE001 — any failure must end in a FAIL verdict line
        print(f"v1-parity: FAIL (internal error: {type(e).__name__}: {e})")
        return 1
    # Text read from an uploaded file may hold characters no stream can encode
    # (a lone surrogate): escape them, so printing can never raise past the verdict.
    out = out.encode("utf-8", "backslashreplace").decode("utf-8")
    body, _, verdict = out.rpartition("\n")
    try:
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("```\n" + out + "\n```\n")
    except Exception as e:  # noqa: BLE001
        if body:
            print(body)
        print(f"v1-parity: FAIL (internal error: {type(e).__name__}: {e})")
        return 1
    if body:
        print(body)
    print(verdict)
    return code


if __name__ == "__main__":
    sys.exit(main())
