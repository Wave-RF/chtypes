#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml==6.0.4"]
# ///
r"""verdict-job-result.py: a gate that judges another job's records also
requires that job's own result to be `success`.

    scripts/verdict-job-result.py --verdict NAME --job-result JOB=RESULT
                                              judge one result (standard library only)
    scripts/verdict-job-result.py --check-wiring
                                              each gate below hands its results in
    scripts/verdict-job-result.py --selftest  prove each refusal fires, on the command
                                              line and on changed copies of the workflows

The gates, and the jobs each one judges, are GATES below: three verdict jobs,
which call this script, and v1-parity and v1-abi-parity, which call their
parity.py. A report says what a leg's rows were; `needs.<job>.result` says
whether everything each leg ran passed. The gates rely on a matrix job's one
result being `success` only when each leg succeeded, beside their own reading
of each leg's record. A leg that skips by name ends in success, so its job does
too, and the gate lists the skip.

Anything but `success` (failure, canceled, skipped, an empty value, or no
option at all) is refused by the job's name. An unknown name, a repeated one,
or an argument that is not NAME=RESULT is a usage error (exit 2). The verdict
jobs and v1-abi-parity judge with the same two functions of
scripts/abi-v1/parity.py.

--check-wiring reads the workflows, in ci.yml's `checks` job on every pull
request and again in `lint-actions`, which needs no other job, so it says what
a gate's job lost even where that job would be skipped. For each gate it
requires:

  * the job needs each job it judges, and its `if:` is as written in GATES
    (`always()`, also written `${{ always() }}`);
  * neither the gate's job nor a judged job carries `continue-on-error`,
    whatever its value. A step may, in two places: an
    `actions/download-artifact@` step of a gate's job, because a record that is
    not there is refused by name, and a judged job's step whose id is in
    Gate.recorded. That such a step's outcome is in the record is not read here;
  * a judged job reads no `steps.ID.conclusion` of a step in Gate.recorded:
    under `continue-on-error` the conclusion of a failed step is `success`, and
    only its `outcome` says that it failed;
  * one step, and no second one, runs the gate's script or names --job-result
    (a `--selftest` call of that script is not counted). A verdict job's step
    is `if: always()`; a parity job's step has no `if:`;
  * that step has no key but name, if, run and env, so no `shell:` and no
    `continue-on-error`; its job sets no `defaults:`, and its workflow's
    default shell, if it sets one, is `bash`;
  * the last command of the step is the script, with only the gate's own
    options, and hands in `JOB=${{ needs.JOB.result }}` once per judged job: no
    shell operator, redirection, comment or further argument after it, so no
    `|| true`, `; exit 0` or `\` with more behind it;
  * no line before that command holds `exit`, `exec`, `trap`, `set`, `shopt`,
    `eval`, `source`, `alias`, `function`, `()` or `<<`, starts with `. `, or
    ends in `&&`, `|` or `||` (a comment behind it or not), which would carry on
    into the next line.

It also requires ci.yml's `checks` job to be `if: always()`, and every job of
GATE_WORKFLOWS that hands in a job result to be in GATES. In `checks`, one step,
and no second one, runs the built-package gate (`check-test-material.py
--gate`); it is `if: always()`, so an earlier red step does not leave the
`packages` job unread, and it does not carry `continue-on-error`. Its run text is
not read here.

It reads these forms; it is not a shell parser.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELF = "scripts/verdict-job-result.py"
ALWAYS = "always()"
PACKAGE_GATE = "check-test-material.py --gate"
# Read whole, whether or not a row of GATES names them: a gate whose row is gone is still seen.
GATE_WORKFLOWS = ("v1.yml", "v1-abi.yml", "v1-goldens.yml", "v1-real.yml")


@dataclass(frozen=True)
class Gate:
    workflow: str
    judged: tuple[str, ...]  # the jobs whose results it hands in
    script: str = SELF
    options: tuple[str, ...] = ("--verdict", "--job-result")  # what its command may carry
    condition: str = ALWAYS  # the gate job's `if:`, without `${{ }}`
    step_condition: str | None = ALWAYS  # the judging step's `if:`; None: it has none
    recorded: tuple[str, ...] = ()  # step ids of a judged job that may continue on error


VERDICTS = {
    "v1-goldens-verdict": Gate("v1-goldens.yml", ("v1-goldens-run",)),
    "v1-real-goldens-verdict": Gate("v1-real.yml", ("v1-real-goldens",), condition="always() && inputs.goldens"),
    "v1-real-verdict": Gate("v1-real.yml", ("v1-real-leg",),
                            recorded=("fetch", "verify", "list", "where", "tour", "fingerprint")),
}
GATES = VERDICTS | {
    "v1-parity": Gate("v1.yml", ("v1-conformance", "v1-network"), "scripts/fetch-v1/parity.py",
                      ("--reports-dir", "--base-ref", "--job-result"), step_condition=None),
    "v1-abi-parity": Gate("v1-abi.yml", ("v1-abi-conformance",), "scripts/abi-v1/parity.py",
                          ("--reports-dir", "--job-result"), step_condition=None),
}


def handed_in(job: str) -> str:
    return f"{job}=${{{{ needs.{job}.result }}}}"


def abi_parity():
    """scripts/abi-v1/parity.py, for its two job-result functions."""
    sys.path.insert(0, str(ROOT / "scripts" / "abi-v1"))
    import parity

    return parity


def judge(verdict: str, job_results: list[str]) -> int:
    parity, jobs = abi_parity(), VERDICTS[verdict].judged
    try:
        results = parity.parse_job_results(job_results, jobs)
    except ValueError as e:
        print(f"{verdict}: {e}", file=sys.stderr)
        return 2
    problems = parity.check_job_results(results, jobs)
    for p in problems:
        print(f"{verdict}: {p}", file=sys.stderr)
    if problems:
        return 1
    print(f"{verdict}: ok: job result success: {', '.join(jobs)}")
    return 0


# ------------------------------------------------------------------- wiring


def load_workflows() -> dict[str, dict]:
    import yaml  # not needed to judge a result, so a verdict job needs no install

    names = ("ci.yml", *GATE_WORKFLOWS)
    return {n: yaml.safe_load((ROOT / ".github" / "workflows" / n).read_text(encoding="utf-8")) for n in names}


def condition_of(value: object) -> object:
    """An `if:` without the `${{ }}` that may surround it."""
    if isinstance(value, str) and (m := re.fullmatch(r"\$\{\{(.*)\}\}", value.strip(), re.DOTALL)):
        return m[1].strip()
    return value


def shell_lines(run: str) -> list[str]:
    """A step's commands, one per line: lines that end in a backslash are
    joined to the next, and blank and comment lines are dropped."""
    out: list[str] = []
    held = ""
    for line in run.splitlines():
        if not held and (not line.strip() or line.strip().startswith("#")):
            continue
        if line.endswith("\\"):
            held += line[:-1] + " "
        else:
            out.append((held + line).strip())
            held = ""
    if held:
        out.append(held.strip())
    return [line for line in out if line]


# What before the judging command could keep its exit status from the step.
BEFORE_RE = re.compile(r"(?<![\w-])(exit|exec|trap|set|shopt|eval|source|alias|function)(?![\w-])|\(\)|<<|^\.\s|(&&|\|)\s*(#.*)?$")


def command_problem(name: str, gate: Gate, run: str) -> str | None:
    """Why the judging step's run text could lose the verdict, or None."""
    lines = shell_lines(run)
    if not lines:
        return "the judging step runs nothing"
    for line in lines[:-1]:
        if BEFORE_RE.search(line):
            return f"a line before the judging command could keep its exit status from the step: {line!r}"
    m = re.fullmatch(rf"(?:python3|uv run --no-project --python 3\.\d+) {re.escape(gate.script)}(?: (.*))?", lines[-1])
    if m is None:
        return f"the last command of the judging step is not `python3 {gate.script} ...`: {lines[-1]!r}"
    held: list[str] = []

    def hold(found: re.Match) -> str:
        held.append(found[0])
        return f"\x00{len(held) - 1}\x00"

    rest = re.sub(r"\$\{\{[^{}]*\}\}", hold, m[1] or "")
    if re.search(r"[|&;<>()`#\\]", rest):
        return f"the judging command holds more than the script's arguments: {lines[-1]!r}"
    try:
        words = [re.sub("\x00(\\d+)\x00", lambda f: held[int(f[1])], w) for w in shlex.split(rest)]
    except ValueError as e:
        return f"the judging command cannot be read ({e}): {lines[-1]!r}"
    pairs = list(zip(words[::2], words[1::2]))
    if len(words) % 2 or any(option not in gate.options for option, _ in pairs):
        return f"the judging command takes only {', '.join(gate.options)}, each with a value: {lines[-1]!r}"
    if any(option == "--verdict" and value != name for option, value in pairs):
        return f"the judging command does not name its own verdict, {name}: {lines[-1]!r}"
    want = sorted(handed_in(job) for job in gate.judged)
    if sorted(value for option, value in pairs if option == "--job-result") != want:
        return f"the judging command does not hand in each of {want} exactly once: {lines[-1]!r}"
    return None


def judging_steps(gate: Gate, job: dict) -> list[dict]:
    selftest = re.compile(rf"(?:python3|uv run(?: --no-project --python 3\.\d+)?) {re.escape(gate.script)} --selftest")
    return [s for s in job.get("steps", [])
            if (gate.script in str(s.get("run", "")) or "--job-result" in str(s.get("run", "")))
            and not selftest.fullmatch(str(s["run"]).strip())]


def strings(value: object):
    """Every string a job holds, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def package_gate_steps(job: dict) -> list[dict]:
    return [s for s in job.get("steps", []) if PACKAGE_GATE in str(s.get("run", ""))]


def wiring_problems(workflows: dict[str, dict]) -> list[str]:
    problems: list[str] = []
    checks = workflows["ci.yml"]["jobs"].get("checks", {})
    if condition_of(checks.get("if")) != ALWAYS:
        problems.append(f"ci.yml: job checks: its `if:` is {checks.get('if')!r}, not {ALWAYS!r}, so it could be "
                        "skipped with the packages job")
    package_gates = package_gate_steps(checks)
    if len(package_gates) != 1:
        problems.append(f"ci.yml: job checks: {len(package_gates)} steps run {PACKAGE_GATE}, not one")
    else:
        step = package_gates[0]
        if condition_of(step.get("if")) != ALWAYS:
            problems.append(f"ci.yml: job checks: the {PACKAGE_GATE} step's `if:` is {step.get('if')!r}, not "
                            f"{ALWAYS!r}, so an earlier red step would skip it")
        if "continue-on-error" in step:
            problems.append(f"ci.yml: job checks: the {PACKAGE_GATE} step names continue-on-error")
    for file in GATE_WORKFLOWS:
        problems += [f"{file}: job {n}: hands in a job result and is not in GATES"
                     for n, job in workflows[file]["jobs"].items() if n not in GATES
                     and any("--job-result" in str(s.get("run", "")) for s in job.get("steps", []))]
    for name, gate in GATES.items():
        workflow = workflows[gate.workflow]
        jobs = workflow["jobs"]
        absent = [n for n in (name, *gate.judged) if n not in jobs]
        if absent:
            problems += [f"{gate.workflow}: no job {n}" for n in absent]
            continue
        here = f"{gate.workflow}: job {name}"
        job = jobs[name]
        needs = job.get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        problems += [f"{here}: does not need {j}" for j in gate.judged if j not in needs]
        if condition_of(job.get("if")) != gate.condition:
            problems.append(f"{here}: its `if:` is {job.get('if')!r}, not {gate.condition!r}, so a failed job "
                            "could leave it skipped")
        if "continue-on-error" in job:
            problems.append(f"{here}: names continue-on-error")
        if "defaults" in job or workflow.get("defaults", {}).get("run", {}).get("shell", "bash") != "bash":
            problems.append(f"{here}: its default shell is not plain `bash`, or the job sets `defaults:`")
        for n, step in enumerate(job.get("steps", []), 1):
            if "continue-on-error" in step and not str(step.get("uses", "")).startswith("actions/download-artifact@"):
                problems.append(f"{here}: step {step.get('id') or n} names continue-on-error, and is no download")
        steps = judging_steps(gate, job)
        if len(steps) != 1:
            problems.append(f"{here}: {len(steps)} steps run {gate.script} or hand in a job result, not one")
        else:
            step = steps[0]
            if condition_of(step.get("if")) != gate.step_condition:
                problems.append(f"{here}: the judging step's `if:` is {step.get('if')!r}, not "
                                f"{gate.step_condition!r}")
            other = sorted(set(step) - {"name", "if", "run", "env", "continue-on-error"})
            if other:
                problems.append(f"{here}: the judging step carries {other}")
            if problem := command_problem(name, gate, str(step.get("run", ""))):
                problems.append(f"{here}: {problem}")
        for judged_name in gate.judged:
            here = f"{gate.workflow}: job {judged_name}"
            judged = jobs[judged_name]
            if "continue-on-error" in judged:
                problems.append(f"{here}: names continue-on-error, which lets a leg that failed count as success")
            text = "\n".join(strings(judged))
            problems += [f"{here}: reads steps.{i}.conclusion, which is `success` for a failed step that may "
                         "continue on error; its record needs `outcome`" for i in gate.recorded
                         if re.search(rf"\bsteps\.{re.escape(i)}\.conclusion\b", text, re.IGNORECASE)]
            for n, step in enumerate(judged.get("steps", []), 1):
                if "continue-on-error" in step and step.get("id") not in gate.recorded:
                    problems.append(f"{here}: step {step.get('id') or n} names continue-on-error, and no record "
                                    "carries its outcome")
    return problems


def check_wiring(workflows: dict[str, dict] | None = None) -> int:
    problems = wiring_problems(load_workflows() if workflows is None else workflows)
    for p in problems:
        print(f"verdict-job-result: {p}", file=sys.stderr)
    if problems:
        return 1
    print(f"verdict-job-result: ok: {len(GATES)} gates hand in the result of each job they judge "
          f"({', '.join(GATES)})")
    return 0


# ----------------------------------------------------------------- selftest


def selftest() -> int:
    fails: list[str] = []
    ran = 0

    def cli(*argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = main(list(argv))
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
        return rc, out.getvalue()

    def expect(what: str, got: tuple[int, str], rc: int, text: str) -> None:
        nonlocal ran
        ran += 1
        if got[0] != rc or text not in got[1]:
            fails.append(f"{what}: want exit {rc} and {text!r}, got exit {got[0]}: {got[1]!r}")

    refusal = "not success (a leg failed, was canceled or did not run)"
    gh_canceled = "cancel" + "led"  # the workflow's own value, spelled as GitHub does
    for verdict, gate in VERDICTS.items():
        (job,) = gate.judged
        head = ("--verdict", verdict)
        expect(f"{verdict}: success", cli(*head, "--job-result", f"{job}=success"), 0,
               f"{verdict}: ok: job result success: {job}")
        for value, shown in (("failure", "failure"), (gh_canceled, gh_canceled), ("skipped", "skipped"),
                             ("", "(empty)"), ("Success", "Success"), ("successful", "successful")):
            expect(f"{verdict}: job result {value!r}", cli(*head, "--job-result", f"{job}={value}"), 1,
                   f"{verdict}: {job}: job result is {shown}, {refusal}")
        expect(f"{verdict}: no job result", cli(*head), 1, f"{verdict}: {job}: job result is (not given), {refusal}")
        for what, args, text in (
            ("another job", [f"{job}-other=success"], "not one of"),
            ("given twice", [f"{job}=failure", f"{job}=success"], "is given twice"),
            ("no equals sign", ["success"], "is not NAME=RESULT"),
            ("no name", ["=success"], "is not NAME=RESULT"),
        ):
            expect(f"{verdict}: {what}", cli(*head, *(x for a in args for x in ("--job-result", a))), 2, text)
    expect("an unknown verdict", cli("--verdict", "v1-other", "--job-result", "x=success"), 2, "invalid choice")
    expect("no verdict", cli("--job-result", "x=success"), 2, "--verdict")

    real = load_workflows()
    problems = wiring_problems(real)
    ran += 1
    if problems:  # every plant below changes one thing in workflows that pass
        for p in problems:
            print(f"SELFTEST FAILED: the workflows as they are: {p}", file=sys.stderr)
        return 1

    broken = copy.deepcopy(real)
    broken["ci.yml"]["jobs"]["checks"].pop("if")
    out = io.StringIO()
    with contextlib.redirect_stderr(out):
        rc = check_wiring(broken)
    expect("--check-wiring, `checks` without its `if:`", (rc, out.getvalue()), 1, "ci.yml: job checks: its `if:` is None")
    for what, change, text in (
        ("no `if:`", lambda steps, s: s.pop("if"), "`if:` is None"),
        (f"`if: !{gh_canceled}()`", lambda steps, s: s.update({"if": f"!{gh_canceled}()"}), f"`if:` is '!{gh_canceled}()'"),
        ("a further condition", lambda steps, s: s.update({"if": "always() && success()"}), "&& success()', not"),
        ("continue-on-error", lambda steps, s: s.update({"continue-on-error": True}), "names continue-on-error"),
        ("the step is gone", lambda steps, s: steps.remove(s), f"0 steps run {PACKAGE_GATE}"),
        ("two steps", lambda steps, s: steps.append(dict(s)), f"2 steps run {PACKAGE_GATE}"),
    ):
        w = copy.deepcopy(real)
        steps = w["ci.yml"]["jobs"]["checks"]["steps"]
        change(steps, package_gate_steps(w["ci.yml"]["jobs"]["checks"])[0])
        got = wiring_problems(w)
        ran += 1
        if len(got) != 1 or text not in got[0]:
            fails.append(f"the package gate, {what}: want one problem saying {text!r}, got {got}")
    unlisted = copy.deepcopy(real)
    unlisted["v1.yml"]["jobs"]["other"] = unlisted["v1.yml"]["jobs"]["v1-parity"]
    ran += 1
    if wiring_problems(unlisted) != ["v1.yml: job other: hands in a job result and is not in GATES"]:
        fails.append("a gate that is not in GATES was not refused")

    def planted(name: str, mutate) -> tuple[dict, list[str]] | None:
        """`mutate(workflow, gate job, judging step, first judged job)` on a copy."""
        w = copy.deepcopy(real)
        gate = GATES[name]
        jobs = w[gate.workflow]["jobs"]
        steps = judging_steps(gate, jobs[name])
        if len(steps) != 1:
            return None
        mutate(w[gate.workflow], jobs[name], steps[0], jobs[gate.judged[0]])
        return w, wiring_problems(w)

    def plant(what: str, name: str, mutate, text: str) -> None:
        """One change, refused with one problem that says `text`."""
        nonlocal ran
        ran += 1
        got = planted(name, mutate)
        # v1-real.yml holds two gates: a change to what they share is said for each.
        mine = [] if got is None else [p for p in got[1] if f"job {name}:" in p or f"job {GATES[name].judged[0]}:" in p]
        if got is None or got[0] == real or len(mine) != 1 or text not in mine[0]:
            fails.append(f"{what} ({name}): want one problem saying {text!r}, got {None if got is None else got[1]}")

    def run_(change):
        return lambda w, g, s, j: s.update(run=change(s["run"].rstrip("\n")))

    def before(line: str):
        return run_(lambda r: f"{line}\n{r}")

    def judged_step(**step):
        return lambda w, g, s, j: j["steps"].append({"run": "true", "continue-on-error": True} | step)

    for name, gate in GATES.items():
        job = gate.judged[0]
        expr = f"${{{{ needs.{job}.result }}}}"
        many = "steps run"
        more = "holds more than the script's arguments"
        keeps = "could keep its exit status from the step"
        no_hand_in = "does not hand in each of"
        ran += 1
        got = planted(name, lambda w, g, s, j: g.update({"if": "${{ " + gate.condition + " }}"}))
        if got is None or got[1]:
            fails.append(f"{name}: `if:` written as an expression was refused: {got}")

        plant("no `if:`", name, lambda w, g, s, j: g.pop("if", None), "its `if:` is None")
        plant("another condition", name, lambda w, g, s, j: g.update({"if": "success()"}), "its `if:` is 'success()'")
        plant("a further condition", name, lambda w, g, s, j: g.update({"if": gate.condition + " && success()"}),
              "&& success()', not")
        plant("another step of the gate continues on error", name,
              lambda w, g, s, j: g["steps"].insert(0, {"run": "true", "continue-on-error": True}),
              "names continue-on-error, and is no download")
        for what, mutate, where in (
            ("the gate", lambda w, g, s, j: g, name),
            ("the judged job", lambda w, g, s, j: j, job),
        ):
            plant(f"{what} continues on error by an expression", name,
                  lambda w, g, s, j, of=mutate: of(w, g, s, j).update({"continue-on-error": "${{ true }}"}),
                  f"job {where}: names continue-on-error")
        plant("a judged step continues on error by an expression", name,
              judged_step(**{"continue-on-error": "${{ true }}"}), "no record carries")
        plant("another action of the gate continues on error", name,
              lambda w, g, s, j: g["steps"].insert(0, {"uses": "actions/checkout@v7", "continue-on-error": "${{ true }}"}),
              "names continue-on-error, and is no download")
        plant("output sent elsewhere", name, run_(lambda r: r + " > /dev/null"), more)
        plant("input taken from a file", name, run_(lambda r: r + " < x"), more)
        plant("`exec` before", name, before("exec true"), keeps)
        plant("`shopt` before", name, before("shopt -s expand_aliases"), keeps)
        plant("a function that stands in for the command", name, before("python3() { :; }; uv() { :; }"), keeps)
        plant("a `working-directory` of the step's own", name, lambda w, g, s, j: s.update({"working-directory": "x"}),
              "carries ['working-directory']")
        plant("a comment behind the command", name, run_(lambda r: r + " # note"), more)
        plant("no needs", name, lambda w, g, s, j: g.update(needs=[n for n in gate.judged if n != job]),
              f"does not need {job}")
        plant("the gate continues on error", name, lambda w, g, s, j: g.update({"continue-on-error": True}),
              f"job {name}: names continue-on-error")
        plant("the judging step is gone", name, lambda w, g, s, j: g["steps"].remove(s), f"0 {many}")
        plant("two hand-in steps", name, lambda w, g, s, j: g["steps"].append(dict(s)), f"2 {many}")
        plant("a second hand-in by another route", name,
              lambda w, g, s, j: g["steps"].append({"run": f"other --job-result {job}=success"}), f"2 {many}")
        plant("the judging step's own `if:`", name, lambda w, g, s, j: s.update({"if": "success()"}),
              "the judging step's `if:` is 'success()'")
        plant("the judging step continues on error", name, lambda w, g, s, j: s.update({"continue-on-error": True}),
              "names continue-on-error, and is no download")
        plant("a shell of the step's own", name, lambda w, g, s, j: s.update(shell="bash {0}"), "carries ['shell']")
        plant("a default shell for the job", name,
              lambda w, g, s, j: g.update(defaults={"run": {"shell": "bash {0}"}}), "default shell")
        plant("a default shell for the workflow", name,
              lambda w, g, s, j: w.update(defaults={"run": {"shell": "bash {0}"}}), "default shell")
        if "--verdict" in gate.options:
            plant("another gate's verdict", name, run_(lambda r, n=name: r.replace(f"--verdict {n}", "--verdict x")),
                  "does not name its own verdict")
        plant("a literal success", name, run_(lambda r: r.replace(expr, "success")), no_hand_in)
        plant("a result handed in twice", name, run_(lambda r: f"{r} --job-result {job}={expr}"), no_hand_in)
        plant("`|| true` on the same line", name, run_(lambda r: r + " || true"), more)
        plant("`|| true` on the next line", name, run_(lambda r: r + "\n|| true"), "the last command")
        plant("`|| true` after a backslash", name, run_(lambda r: r + " \\\n  || true"), more)
        plant("a backslash with another argument behind", name, run_(lambda r: r + " \\\n  --selftest"),
              "takes only")
        plant("`--help` behind", name, run_(lambda r: r + " --help"), "takes only")
        plant("`; exit 0` behind", name, run_(lambda r: r + "; exit 0"), more)
        plant("`exit 0` after", name, run_(lambda r: r + "\nexit 0"), "the last command")
        plant("`exit 0` before", name, before("exit 0"), keeps)
        plant("a trap before", name, before("trap 'true' EXIT"), keeps)
        plant("`set +e` before", name, before("set +e"), keeps)
        plant("a heredoc that takes the command in", name, before("cat <<X"), keeps)
        plant("an `||` that carries on into the command", name, before("true ||"), keeps)
        plant("an `||` with a comment behind it", name, before("true || # note"), keeps)
        plant("a file sourced with a dot", name, before(". ./env.sh"), keeps)
        plant("an `&&` that carries on into the command", name, before("false &&"), keeps)
        plant("the command only echoed", name, run_(lambda r: r.replace("python3 ", "echo python3 ").replace(
                  "uv run ", "echo uv run ")), "the last command")
        plant("the judged job continues on error", name, lambda w, g, s, j: j.update({"continue-on-error": True}),
              f"job {job}: names continue-on-error")
        for what, step in (("without an id", {}), ("with an id of its own", {"id": "other"}),
                           ("with an empty id", {"id": ""})):
            plant(f"a judged step {what} continues on error", name, judged_step(**step), "no record carries")
        if "fetch" not in gate.recorded:
            plant("a judged step under another gate's recorded id", name, judged_step(id="fetch"), "no record carries")

    # Each recorded step, read by its conclusion where its record is written.
    for name, gate in GATES.items():
        for step_id in gate.recorded:
            ran += 1
            w = copy.deepcopy(real)
            steps = w[gate.workflow]["jobs"][gate.judged[0]]["steps"]
            read = f"steps.{step_id}.outcome"
            hit = [s for s in steps if read in str(s.get("run", ""))]
            for s in hit:
                s["run"] = s["run"].replace(read, f"steps.{step_id}.conclusion")
            got = wiring_problems(w)
            if not hit or len(got) != 1 or f"reads steps.{step_id}.conclusion" not in got[0]:
                fails.append(f"{name}: {step_id} read by its conclusion: want one problem, got {got}")

    for name, gate in GATES.items():
        for missing in (name, *gate.judged):
            ran += 1
            w = copy.deepcopy(real)
            del w[gate.workflow]["jobs"][missing]
            got = wiring_problems(w)
            if f"{gate.workflow}: no job {missing}" not in got:
                fails.append(f"job {missing} gone: got {got}")

    for f in fails:
        print(f"SELFTEST FAILED: {f}", file=sys.stderr)
    if fails:
        print(f"verdict-job-result: selftest: {len(fails)} of {ran} expectation(s) failed", file=sys.stderr)
        return 1
    print(f"verdict-job-result: selftest ok: {ran} expectations")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest", action="store_true")
    mode.add_argument("--check-wiring", action="store_true")
    mode.add_argument("--verdict", choices=sorted(VERDICTS))
    ap.add_argument("--job-result", action="append", default=[], metavar="NAME=RESULT")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.check_wiring:
        return check_wiring()
    return judge(args.verdict, args.job_result)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
